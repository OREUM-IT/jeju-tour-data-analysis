"""Radar composite window extraction (deploy/weather/radar.py) — synthetic KMA ASCII, no network.

The database part runs only with WEATHER_TEST_DSN (disposable PostgreSQL) and psycopg installed.
"""
from datetime import datetime, timedelta
import array
import importlib.util
import os
from pathlib import Path
import sys
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1] / 'weather'
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('weather_radar', ROOT / 'radar.py')
radar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(radar)
KST = radar.KST

NX, NY = 12, 10
WIN = {'i0': 3, 'i1': 6, 'j0': 4, 'j1': 7}


def value(i, j):
    """1-based cell → raw code: a few special codes, otherwise mm×100 = i*100 + j"""
    if (i, j) == (4, 5):
        return -25000  # no echo → 0
    if (i, j) == (5, 6):
        return -30000  # outside range → nodata
    if (i, j) == (6, 7):
        return -20000  # unknown code → nodata
    return i * 100 + j


def ascii_lines(nx=NX, ny=NY, per_line=5, header=True, drop_last_eq=False):
    """KMA style: header 'nx, ny', then rows south→north, x fastest, comma separated, '=' ends a row (wrapped lines)."""
    lines = ['# KMA radar composite test']
    if header:
        lines.append(f'{nx}, {ny}')
    for j in range(1, ny + 1):
        vals = [str(value(i, j)) for i in range(1, nx + 1)]
        chunks = [vals[k:k + per_line] for k in range(0, nx, per_line)]
        for c, chunk in enumerate(chunks):
            end = '=' if c == len(chunks) - 1 and not (drop_last_eq and j == ny) else ''
            lines.append(', '.join(chunk) + (',' if not end else '') + end)
    return lines


class ParseTests(unittest.TestCase):
    def test_window_codes_and_order(self):
        f = radar.parse_stream(ascii_lines(), WIN, (NX, NY))
        self.assertEqual((f['i0'], f['j0'], f['nx'], f['ny']), (3, 4, 4, 4))
        v = f['values']
        at = lambda i, j: v[(j - WIN['j0']) * f['nx'] + (i - WIN['i0'])]  # noqa: E731
        self.assertEqual(at(3, 4), 304)
        self.assertEqual(at(6, 4), 604)
        self.assertEqual(at(4, 5), 0)    # -25000 no echo
        self.assertEqual(at(5, 6), -1)   # -30000 nodata
        self.assertEqual(at(6, 7), -1)   # -20000 nodata
        self.assertEqual(f['nodata'], 2)
        self.assertEqual(f['max_mm100'], 606)  # (6,7) is nodata

    def test_rejects_wrong_header_truncation_and_missing_row_marks(self):
        with self.assertRaisesRegex(radar.FrameError, '예상'):
            radar.parse_stream(ascii_lines(), WIN, (NX + 1, NY))
        with self.assertRaisesRegex(radar.FrameError, '헤더'):
            radar.parse_stream(ascii_lines(header=False), WIN, (NX, NY))
        with self.assertRaisesRegex(radar.FrameError, '행 수'):
            radar.parse_stream(ascii_lines()[:-3], WIN, (NX, NY))
        with self.assertRaisesRegex(radar.FrameError, '행 수'):
            radar.parse_stream(ascii_lines(drop_last_eq=True), WIN, (NX, NY))
        with self.assertRaisesRegex(radar.FrameError, '빈 응답'):
            radar.parse_stream(['# only comments'], WIN, (NX, NY))

    def test_pack_is_little_endian_int16_zlib(self):
        f = radar.parse_stream(ascii_lines(), WIN, (NX, NY))
        raw = zlib.decompress(radar.pack(f['values']))
        a = array.array('h')
        a.frombytes(raw)
        if sys.byteorder != 'little':
            a.byteswap()
        self.assertEqual(a.tolist(), f['values'].tolist())

    def test_slot_is_lagged_and_floored(self):
        self.assertEqual(radar.kst_stamp(radar.slot(datetime(2026, 12, 1, 18, 47, 30, tzinfo=KST))) if hasattr(radar, 'kst_stamp') else
                         radar.base.kst_stamp(radar.slot(datetime(2026, 12, 1, 18, 47, 30, tzinfo=KST))), '202612011820')

    def test_real_size_stream_is_fast_and_small(self):
        """2305×2881 like the real response (~6.6 M values) — only the window is kept."""
        import time
        nx, ny = radar.EXPECT
        row = ', '.join(['-25000'] * 100)

        def lines():
            yield f'{nx}, {ny}'
            for j in range(1, ny + 1):
                full, rest = divmod(nx, 100)
                for _ in range(full):
                    yield row + ','
                yield ', '.join(['15'] * rest) + '='
        t = time.time()
        f = radar.parse_stream(lines())
        took = time.time() - t
        self.assertEqual((f['nx'], f['ny']), (160, 108))
        self.assertEqual(f['wet'], 0)  # the window falls in the -25000 part (i ≤ 2300)
        self.assertLess(took, 60)


DSN = os.environ.get('WEATHER_TEST_DSN')


@unittest.skipUnless(DSN, 'WEATHER_TEST_DSN not set (disposable PostgreSQL)')
class DatabaseTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.conn = psycopg.connect(DSN, autocommit=True)
        with self.conn.cursor() as cur:
            cur.execute('drop schema if exists weather cascade')
            cur.execute((ROOT / 'schema.sql').read_text())

    def tearDown(self):
        self.conn.close()

    def test_cycle_fetches_once_per_slot_pushes_and_pauses_on_auth(self):
        now = datetime(2026, 12, 1, 18, 47, tzinfo=KST)
        calls, pushed = [], []
        frame = radar.parse_stream(ascii_lines(), WIN, (NX, NY))

        def fetch(tm):
            calls.append(tm)
            return 200, frame, ''
        r = radar.Radar(conn_factory=lambda: self.conn, fetch=fetch, sender=lambda tm, f, d: (pushed.append(tm) or (200, '')),
                        budget=radar.base.Budget(100), clock=lambda: now, secret='s' * 40)
        out = r.cycle()
        self.assertEqual(out['tm'], '202612011820')
        self.assertTrue(out['stored'])
        self.assertEqual(out['push'], {'status': 200})
        self.assertEqual(r.cycle()['skipped'], 'stored')
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(pushed), 1)
        # auth failure pauses
        later = now + timedelta(minutes=10)
        bad = radar.Radar(conn_factory=lambda: self.conn, fetch=lambda tm: (calls.append(tm) or (403, None, 'HTTP 403')),
                          sender=lambda *a: (200, ''), budget=radar.base.Budget(100), clock=lambda: later, secret='s' * 40)
        self.assertEqual(bad.cycle()['status'], 403)
        self.assertEqual(bad.cycle()['skipped'], 'auth')
        # retention
        self.assertEqual(radar.prune(self.conn, now + timedelta(days=40), 30), 1)


if __name__ == '__main__':
    unittest.main()
