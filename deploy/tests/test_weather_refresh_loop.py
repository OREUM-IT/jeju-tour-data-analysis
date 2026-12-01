"""Weather refresh trigger (deploy/weather/refresh-loop.py) against a local HTTP server.

No network beyond 127.0.0.1, no Docker. Checks classification of every outcome the
apply helper branches on, back-off, the healthcheck, and that the secret never
appears in what the loop prints.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / 'weather' / 'refresh-loop.py'
spec = importlib.util.spec_from_file_location('weather_refresh_loop', MODULE_PATH)
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)

SECRET = 's' * 40
SUMMARY = {'ok': True, 'ms': 1200, 'points': 13, 'forecast': 'fresh', 'drained': True,
           'kma': {'refreshOk': 2, 'refreshFail': 0, 'claimLost': 0, 'queueDropped': 0, 'inline': 0}, 'errors': []}


class Handler(BaseHTTPRequestHandler):
    reply = (200, 'application/json', json.dumps({'success': True, 'data': SUMMARY}))
    seen = []

    def do_GET(self):  # noqa: N802
        Handler.seen.append({'path': self.path, 'auth': self.headers.get('Authorization'), 'ua': self.headers.get('User-Agent')})
        status, ctype, body = Handler.reply
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_args):
        pass


class WeatherRefreshLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_address[1]}/api/cron/weather'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Handler.seen = []

    def call(self, reply):
        Handler.reply = reply
        return loop.call(self.url, SECRET, 5)

    def test_ok_summary_is_logged_without_the_secret(self):
        rec = self.call((200, 'application/json; charset=utf-8', json.dumps({'success': True, 'data': SUMMARY})))
        self.assertEqual(rec['kind'], 'ok')
        self.assertEqual(rec['forecast'], 'fresh')
        self.assertEqual(rec['kma']['refreshOk'], 2)
        self.assertEqual(Handler.seen[0]['auth'], f'Bearer {SECRET}')
        self.assertEqual(Handler.seen[0]['ua'], 'oreumit-weather-refresh/1')
        self.assertNotIn(SECRET, json.dumps(rec))

    def test_partial_when_kma_failed(self):
        data = {**SUMMARY, 'ok': False, 'errors': ['AWS: HTTP 503 ' + 'x' * 400]}
        rec = self.call((503, 'application/json', json.dumps({'success': False, 'data': data})))
        self.assertEqual(rec['kind'], 'partial')
        self.assertEqual(rec['errors'], 1)
        self.assertLessEqual(len(rec['firstError']), 160)

    def test_config_and_reachability_outcomes(self):
        self.assertEqual(self.call((401, 'application/json', '{"success":false,"message":"Unauthorized"}'))['kind'], 'unauthorized')
        self.assertEqual(self.call((503, 'application/json', '{"success":false,"message":"WEATHER_REFRESH_SECRET 가 설정되지 않았습니다"}'))['kind'], 'unconfigured')
        self.assertEqual(self.call((403, 'text/html; charset=utf-8', '<html>Vercel Security Checkpoint</html>'))['kind'], 'blocked')
        odd = self.call((200, 'text/plain', 'hello'))
        self.assertEqual(odd['kind'], 'unexpected')
        self.assertEqual(odd['body'], 'hello')

    def test_network_error_is_reported_not_raised(self):
        rec = loop.call('http://127.0.0.1:9/none', SECRET, 2)
        self.assertEqual(rec['kind'], 'network')
        self.assertNotIn(SECRET, json.dumps(rec))

    def test_backoff(self):
        self.assertEqual(loop.next_delay('ok', 0), loop.INTERVAL)
        self.assertEqual(loop.next_delay('partial', 3), loop.INTERVAL)
        self.assertEqual(loop.next_delay('unauthorized', 1), loop.MAX_BACKOFF)
        self.assertEqual(loop.next_delay('blocked', 1), loop.MAX_BACKOFF)
        self.assertEqual(loop.next_delay('network', 1), min(loop.MAX_BACKOFF, loop.INTERVAL * 2))
        self.assertEqual(loop.next_delay('network', 10), loop.MAX_BACKOFF)

    def test_healthcheck_follows_last_reached_time(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'state.json')
            old = loop.STATE
            loop.STATE = path
            try:
                self.assertFalse(loop.healthy())
                loop._save_state({'kind': 'ok'}, time.time())
                self.assertTrue(loop.healthy())
                self.assertFalse(loop.healthy(time.time() + 3 * loop.INTERVAL + 61))
                loop._save_state({'kind': 'network'}, None)
                self.assertFalse(loop.healthy())
            finally:
                loop.STATE = old


if __name__ == '__main__':
    unittest.main()
