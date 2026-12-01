"""Weather minute collector (deploy/weather/collector.py).

Parsing, hourly summary, the KMA call budget and the push format run without network or DB.
The database part runs only when WEATHER_TEST_DSN points at a disposable PostgreSQL database
(and psycopg is installed); it applies schema.sql there.
"""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1] / 'weather'
spec = importlib.util.spec_from_file_location('weather_collector', ROOT / 'collector.py')
col = importlib.util.module_from_spec(spec)
spec.loader.exec_module(col)
KST = col.KST


def line(tm, stn, *, ta=10.0, hm=70, ws10=3.0, wss=5.0, rn15=0.0, rn60=0.0, rnday=0.0, re=0):
    # TM STN WD1 WS1 WDS WSS WD10 WS10 TA RE RN_15M RN_60M RN_12H RN_DAY HM PA PS TD
    return f"{tm} {stn} 270.0 2.0 280.0 {wss} 275.0 {ws10} {ta} {re} {rn15} {rn60} 0.0 {rnday} {hm} 1000.0 1013.0 5.0="


SAMPLE = "\n".join([
    "# YYMMDDHHMI STN  WD1    WS1    WDS ...",
    line('202612011800', 184, ta=17.5),
    line('202612011800', 108, ta=3.0),            # Seoul — not a Jeju station
    line('202612011800', 871, ta=-99.9, hm=-99),  # missing values
    "#7777END",
])


class ParseTests(unittest.TestCase):
    def test_keeps_jeju_rows_and_nulls_missing_values(self):
        rows = col.parse_aws(SAMPLE)
        self.assertEqual([r['stn'] for r in rows], [184, 871])
        self.assertEqual(rows[0]['tm'], datetime(2026, 12, 1, 18, 0, tzinfo=KST))
        self.assertEqual(rows[0]['ta'], 17.5)
        self.assertIsNone(rows[1]['ta'])
        self.assertIsNone(rows[1]['hm'])
        self.assertEqual(rows[0]['re'], 0)

    def test_station_list_matches_the_app(self):
        self.assertEqual(len(col.STATIONS), 42)


def mrow(stn, hh, mm, **kv):
    base = {'stn': stn, 'tm': datetime(2026, 12, 1, hh, mm, tzinfo=KST), 'ta': 10.0, 'hm': 70.0, 'ws10': 3.0, 'wss': 5.0,
            'rn15': 0.0, 'rn60': 0.0, 'rnday': 0.0, 're': 0}
    base.update(kv)
    return base


class SummaryTests(unittest.TestCase):
    def test_hour_rain_is_the_day_total_difference(self):
        hour = datetime(2026, 12, 1, 18, tzinfo=KST)
        rows = [mrow(184, 17, 58, rnday=4.0), mrow(184, 17, 59, rnday=4.5),
                mrow(184, 18, 0, rnday=4.5, ta=9.0), mrow(184, 18, 30, rnday=6.0, rn15=1.5, wss=14.0, re=1, ta=11.0),
                mrow(184, 18, 59, rnday=7.0, ta=10.0)]
        [s] = col.summarize(rows, hour)
        self.assertEqual(s['stn'], 184)
        self.assertEqual(s['hour'], '2026-12-01T18:00:00+09:00')
        self.assertEqual(s['n'], 3)
        self.assertEqual(s['rn'], 2.5)
        self.assertEqual(s['rn15_max'], 1.5)
        self.assertEqual(s['gust_max'], 14.0)
        self.assertEqual((s['ta_min'], s['ta_max'], s['ta_avg']), (9.0, 11.0, 10.0))
        self.assertEqual(s['rain_min'], 1)

    def test_midnight_hour_uses_the_day_total_and_missing_previous_falls_back_to_rn60(self):
        midnight = datetime(2026, 12, 1, 0, tzinfo=KST)
        [s] = col.summarize([mrow(184, 0, 59, rnday=1.2)], midnight)
        self.assertEqual(s['rn'], 1.2)
        hour = datetime(2026, 12, 1, 18, tzinfo=KST)
        [s] = col.summarize([mrow(184, 18, 59, rnday=None, rn60=0.8)], hour)
        self.assertEqual(s['rn'], 0.8)
        # the previous reading is too old to difference against
        [s] = col.summarize([mrow(184, 17, 30, rnday=1.0), mrow(184, 18, 59, rnday=3.0, rn60=1.5)], hour)
        self.assertEqual(s['rn'], 1.5)

    def test_no_rows_inside_the_hour_gives_no_summary(self):
        self.assertEqual(col.summarize([mrow(184, 17, 59)], datetime(2026, 12, 1, 18, tzinfo=KST)), [])


class BudgetTests(unittest.TestCase):
    def test_daily_cap_resets_at_kst_midnight(self):
        b = col.Budget(cap=100)
        day1 = datetime(2026, 12, 1, 23, 59, tzinfo=KST)
        self.assertTrue(all(b.take(day1) for _ in range(100)))
        self.assertFalse(b.take(day1))
        self.assertTrue(b.take(day1 + timedelta(minutes=2)))


class PushTests(unittest.TestCase):
    def test_chunks_and_bearer(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append((self.headers['Authorization'], len(body['rows'])))
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"success":true}')

            def log_message(self, *_a):
                pass

        srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            rows = [{'stn': 184, 'hour': f'2026-12-01T{h:02d}:00:00+09:00'} for h in range(24)] * 25  # 600 rows
            status, _ = col.push_hourly(rows, f'http://127.0.0.1:{srv.server_address[1]}/', 'k' * 40, 5)
        finally:
            srv.shutdown()
        self.assertEqual(status, 200)
        self.assertEqual([n for _, n in seen], [250, 250, 100])
        self.assertTrue(all(a == 'Bearer ' + 'k' * 40 for a, _ in seen))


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

    def test_cycle_stores_minutes_backfills_gaps_and_pushes_hours(self):
        now = datetime(2026, 12, 1, 18, 30, 20, tzinfo=KST)
        calls, pushed = [], []

        def fetch(tm):
            calls.append(tm)
            m = int(tm[10:12])
            return 200, col.parse_aws(line(tm, 184, rnday=0.1 * m) + '\n' + line(tm, 871)), ''

        c = col.Collector(conn_factory=lambda: self.conn, fetch=fetch, push=lambda rows: (pushed.append(rows) or (200, '')),
                          budget=col.Budget(cap=100), clock=lambda: now, secret='s' * 40)
        out = c.cycle()
        self.assertEqual(out['latest']['tm'], '202612011828')
        self.assertEqual(out['latest']['stored'], 2)
        self.assertEqual(len(out['backfill']), col.BACKFILL_PER_CYCLE)  # oldest gaps first
        self.assertEqual(calls[1], '202612011658')  # 90-minute window ending at 18:27
        self.assertEqual(out['kmaCallsToday'], 1 + col.BACKFILL_PER_CYCLE)
        # a second cycle in the same minute stores nothing new and does not push again
        again = c.cycle()
        self.assertEqual(again['latest']['stored'], 0)
        self.assertNotIn('hourly', again)
        self.assertEqual(len(pushed), 1)
        stns = {r['stn'] for r in pushed[0]}
        self.assertEqual(stns, {184, 871})

    def test_empty_minutes_are_retried_a_few_times_only(self):
        now = datetime(2026, 12, 1, 18, 30, 20, tzinfo=KST)
        c = col.Collector(conn_factory=lambda: self.conn, fetch=lambda tm: (200, [], ''), push=lambda rows: (200, ''),
                          budget=col.Budget(cap=10000), clock=lambda: now)
        for _ in range(40):
            c.cycle()
        # 90 empty minutes × 3 tries + 40 latest calls, never more
        self.assertLessEqual(c.budget.used, 40 + 90 * col.BACKFILL_TRIES)

    def test_auth_failure_pauses_calls(self):
        now = datetime(2026, 12, 1, 18, 30, 20, tzinfo=KST)
        calls = []
        c = col.Collector(conn_factory=lambda: self.conn, fetch=lambda tm: (calls.append(tm) or (403, [], 'HTTP 403')),
                          push=lambda rows: (200, ''), budget=col.Budget(cap=100), clock=lambda: now)
        first = c.cycle()
        self.assertEqual(first['latest']['status'], 403)
        c.cycle()
        self.assertEqual(len(calls), 1)  # paused for 30 minutes after 401/403

    def test_prune_keeps_recent_rows(self):
        old = col.parse_aws(line('202501010000', 184))
        new = col.parse_aws(line('202612011800', 184))
        col.insert_rows(self.conn, old + new)
        self.assertEqual(col.prune(self.conn, datetime(2026, 12, 1, 18, tzinfo=KST), 400), 1)


if __name__ == '__main__':
    unittest.main()
