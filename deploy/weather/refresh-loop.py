"""Periodic weather refresh trigger (phase 1 of the weather DB plan).

Calls the app's GET /api/cron/weather every WEATHER_REFRESH_INTERVAL seconds so the
shared weather cache (Supabase app_kma_cache) is refreshed before users ask. The app
decides which keys are due and calls KMA itself; this loop only keeps time.

Standard library only. The secret is read from the environment and sent only in the
Authorization header; it is never logged. One JSON line per call goes to stdout.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request

URL = os.environ.get("WEATHER_REFRESH_URL", "https://www.oreumit.com/api/cron/weather").strip()
SECRET = os.environ.get("WEATHER_REFRESH_SECRET", "").strip()
INTERVAL = min(3600, max(120, int(os.environ.get("WEATHER_REFRESH_INTERVAL", "300"))))
TIMEOUT = min(170, max(30, int(os.environ.get("WEATHER_REFRESH_TIMEOUT", "150"))))
STATE = os.environ.get("WEATHER_REFRESH_STATE", "/tmp/weather-refresh.json")
UA = "oreumit-weather-refresh/1"
MAX_BACKOFF = 1800

_stop = False


def _on_term(_signum, _frame):
    global _stop
    _stop = True


def call(url: str = URL, secret: str = SECRET, timeout: int = TIMEOUT) -> dict:
    """One refresh call. Returns a log record; never raises for HTTP or network errors."""
    started = time.time()
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {secret}", "User-Agent": UA, "Accept": "application/json"})
    status, body, ctype = 0, b"", ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            status, body, ctype = res.status, res.read(64 * 1024), res.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        status, ctype = e.code, e.headers.get("content-type", "") if e.headers else ""
        try:
            body = e.read(64 * 1024)
        except Exception:  # noqa: BLE001 - body is optional diagnostics
            body = b""
    except Exception as e:  # noqa: BLE001 - network errors are reported, not raised
        return {"at": _iso(started), "status": 0, "kind": "network", "error": type(e).__name__ + ": " + str(e)[:160], "sec": round(time.time() - started, 1)}
    rec: dict = {"at": _iso(started), "status": status, "sec": round(time.time() - started, 1)}
    data = None
    if "json" in ctype:
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError:
            data = None
    if status == 401:
        rec["kind"] = "unauthorized"  # secret differs from Vercel WEATHER_REFRESH_SECRET
    elif status == 503 and isinstance(data, dict) and "WEATHER_REFRESH_SECRET" in str(data.get("message", "")):
        rec["kind"] = "unconfigured"  # Vercel has no secret yet (or not redeployed)
    elif status in (403, 429) and "html" in ctype:
        rec["kind"] = "blocked"  # Vercel firewall / security checkpoint in front of the app
    elif isinstance(data, dict) and isinstance(data.get("data"), dict):
        d = data["data"]
        rec["kind"] = "ok" if d.get("ok") else "partial"
        rec.update({k: d.get(k) for k in ("ms", "forecast", "drained", "kma")})
        errors = d.get("errors") or []
        rec["errors"] = len(errors)
        if errors:
            rec["firstError"] = str(errors[0])[:160]
    else:
        rec["kind"] = "unexpected"
        rec["body"] = body[:160].decode("utf-8", "replace")
    return rec


def next_delay(kind: str, failures: int) -> int:
    """Normal cadence for ok/partial (KMA trouble is the app's to back off). Config and
    reachability problems back off exponentially so a wrong secret does not hammer the app."""
    if kind in ("ok", "partial"):
        return INTERVAL
    if kind in ("unauthorized", "unconfigured", "blocked"):
        return MAX_BACKOFF
    return min(MAX_BACKOFF, INTERVAL * 2 ** min(failures, 4))


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _save_state(rec: dict, last_ok: float | None) -> None:
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump({"last": rec, "lastReachedAt": last_ok, "interval": INTERVAL}, f)
    except OSError:
        pass


def healthy(now: float | None = None) -> bool:
    """Docker healthcheck: the app answered (ok or partial) within three intervals."""
    try:
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError):
        return False
    t = s.get("lastReachedAt")
    return isinstance(t, (int, float)) and (now or time.time()) - t < 3 * s.get("interval", INTERVAL) + 60


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--health":
        return 0 if healthy() else 1
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        rec = call()
        print(json.dumps(rec, ensure_ascii=False), flush=True)
        return 0 if rec.get("kind") in ("ok", "partial") else 1
    if len(SECRET) < 32:
        print(json.dumps({"kind": "config", "error": "WEATHER_REFRESH_SECRET missing or shorter than 32 characters"}), flush=True)
        return 2
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    failures, last_ok = 0, None
    print(json.dumps({"kind": "start", "url": URL, "interval": INTERVAL}), flush=True)
    while not _stop:
        rec = call()
        if rec["kind"] in ("ok", "partial"):
            failures, last_ok = 0, time.time()
        else:
            failures += 1
        print(json.dumps(rec, ensure_ascii=False), flush=True)
        _save_state(rec, last_ok)
        wait = next_delay(rec["kind"], failures)
        end = time.time() + wait
        while not _stop and time.time() < end:
            time.sleep(min(5, end - time.time()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
