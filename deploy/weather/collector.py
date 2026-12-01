"""Weather minute collector (weather DB phase 2).

Every minute: fetch the KMA AWS minute snapshot (API hub nph-aws2_min, all stations, the
same call the app makes) and keep the 42 Jeju stations in the Lightsail internal database
(jeju_sandbox, schema weather). Missing minutes in the last 90 minutes are back-filled a few
at a time. Every 10 minutes: summarise the current and previous KST hour per station and
send the summaries to the app (POST /api/cron/weather/hourly), which keeps them in Supabase
for screens and the challenge weather evidence. Raw minutes stay on Lightsail.

Secrets (KMA_API_KEY, WEATHER_REFRESH_SECRET, WEATHER_DB_PASSWORD) come from the environment
and are never logged. One JSON line per event goes to stdout.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
HUB = os.environ.get("WEATHER_KMA_HUB", "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-aws2_min")  # override only in tests
UA = "oreumit-weather-collector/1"
# 42 Jeju stations — the same list as the app (jeju-tour prototype/src/shared/kma-stations.ts JEJU_STATIONS)
STATIONS = frozenset([182, 184, 185, 188, 189, 328, 329, 330, 331, 725, 726, 727, 751, 752, 753, 779, 780, 781, 782, 792,
                      793, 855, 861, 862, 863, 865, 867, 868, 869, 870, 871, 883, 885, 890, 892, 893, 960, 965, 980, 989,
                      990, 993])
# disp=0 column order (the app parses the same: prototype/src/kma.ts AWS_COLS)
COLS = ["TM", "STN", "WD1", "WS1", "WDS", "WSS", "WD10", "WS10", "TA", "RE", "RN_15M", "RN_60M", "RN_12H", "RN_DAY", "HM", "PA", "PS", "TD"]
DB_FIELDS = ["stn", "tm", "ta", "td", "hm", "ws1", "wd1", "ws10", "wd10", "wss", "rn15", "rn60", "rn12h", "rnday", "re", "pa", "ps"]

KMA_KEY = os.environ.get("KMA_API_KEY", "").strip()
SECRET = os.environ.get("WEATHER_REFRESH_SECRET", "").strip()
HOURLY_URL = os.environ.get("WEATHER_HOURLY_URL", "https://www.oreumit.com/api/cron/weather/hourly").strip()
RETENTION_DAYS = max(30, int(os.environ.get("WEATHER_RETENTION_DAYS", "400")))
DAILY_CAP = max(100, int(os.environ.get("KMA_DAILY_CAP", "2500")))
BACKFILL_WINDOW_MIN = 90
BACKFILL_PER_CYCLE = 3
BACKFILL_TRIES = 3
PUSH_CHUNK = 250
STATE = os.environ.get("WEATHER_COLLECTOR_STATE", "/tmp/weather-collector.json")

_stop = False


def log(**rec) -> None:
    print(json.dumps({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **rec}, ensure_ascii=False), flush=True)


def kst_stamp(dt: datetime) -> str:
    return dt.astimezone(KST).strftime("%Y%m%d%H%M")


def from_stamp(tm: str) -> datetime:
    return datetime(int(tm[0:4]), int(tm[4:6]), int(tm[6:8]), int(tm[8:10]), int(tm[10:12]), tzinfo=KST)


def _num(v: str) -> float | None:
    try:
        n = float(v.rstrip(","))
    except ValueError:
        return None
    return None if n <= -90 else n


def parse_aws(text: str) -> list[dict]:
    """KMA AWS minute text (disp=0, space separated) → rows for the Jeju stations only."""
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        if len(parts) < len(COLS):
            continue
        rec = dict(zip(COLS, (p.rstrip(",") for p in parts)))
        if len(rec["TM"]) != 12 or not rec["TM"].isdigit():
            continue
        try:
            stn = int(rec["STN"])
        except ValueError:
            continue
        if stn not in STATIONS:
            continue
        re_v = _num(rec["RE"])
        rows.append({
            "stn": stn, "tm": from_stamp(rec["TM"]),
            "ta": _num(rec["TA"]), "td": _num(rec["TD"]), "hm": _num(rec["HM"]),
            "ws1": _num(rec["WS1"]), "wd1": _num(rec["WD1"]), "ws10": _num(rec["WS10"]), "wd10": _num(rec["WD10"]),
            "wss": _num(rec["WSS"]), "rn15": _num(rec["RN_15M"]), "rn60": _num(rec["RN_60M"]), "rn12h": _num(rec["RN_12H"]),
            "rnday": _num(rec["RN_DAY"]), "re": None if re_v is None else int(re_v), "pa": _num(rec["PA"]), "ps": _num(rec["PS"]),
        })
    return rows


class Budget:
    """KMA calls per KST day — stops the collector from eating the key's quota if something loops."""

    def __init__(self, cap: int = DAILY_CAP):
        self.cap, self.day, self.used = cap, "", 0

    def take(self, now: datetime | None = None) -> bool:
        day = (now or datetime.now(KST)).astimezone(KST).strftime("%Y%m%d")
        if day != self.day:
            self.day, self.used = day, 0
        if self.used >= self.cap:
            return False
        self.used += 1
        return True


def fetch_minute(tm: str, key: str = KMA_KEY, timeout: int = 30, hub: str = HUB) -> tuple[int, list[dict], str]:
    """One minute for all stations. Returns (http status, Jeju rows, short error)."""
    qs = urllib.parse.urlencode({"tm2": tm, "stn": 0, "disp": 0, "help": 0, "authKey": key})
    req = urllib.request.Request(f"{hub}?{qs}", headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            status = res.status
    except urllib.error.HTTPError as e:
        return e.code, [], f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - reported, the loop decides what to do
        return 0, [], type(e).__name__ + ": " + str(e)[:120]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("euc-kr", "replace")
    return status, parse_aws(text), ""


# ── database ────────────────────────────────────────────────
def connect():
    import psycopg  # imported here so the parsing/summary code is testable without the driver

    return psycopg.connect(
        host=os.environ.get("WEATHER_DB_HOST", "postgres"), port=int(os.environ.get("WEATHER_DB_PORT", "5432")),
        dbname=os.environ.get("WEATHER_DB_NAME", "jeju_sandbox"), user=os.environ.get("WEATHER_DB_USER", "weather_collector"),
        password=os.environ.get("WEATHER_DB_PASSWORD", ""), connect_timeout=10, autocommit=True,
        application_name="oreumit-weather-collector")


def insert_rows(conn, rows: list[dict]) -> int:
    if not rows:
        return 0
    cols = ", ".join(DB_FIELDS)
    marks = ", ".join(f"%({f})s" for f in DB_FIELDS)
    with conn.cursor() as cur:
        cur.executemany(f"insert into weather.aws_minute ({cols}) values ({marks}) on conflict (stn, tm) do nothing", rows)
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def missing_minutes(conn, until: datetime, window_min: int = BACKFILL_WINDOW_MIN) -> list[datetime]:
    """Minutes in (until - window, until] with no stored row for any station, oldest first."""
    start = until - timedelta(minutes=window_min - 1)
    with conn.cursor() as cur:
        cur.execute("""select g from generate_series(%s::timestamptz, %s::timestamptz, interval '1 minute') g
                       where not exists (select 1 from weather.aws_minute m where m.tm = g) order by g""", (start, until))
        return [r[0] for r in cur.fetchall()]


def minute_rows(conn, start: datetime, end: datetime) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute("""select stn, tm, ta, hm, ws10, wss, rn15, rn60, rnday, re from weather.aws_minute
                       where tm >= %s and tm < %s order by stn, tm""", (start, end))
        names = [d.name for d in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]


def prune(conn, now: datetime, days: int = RETENTION_DAYS) -> int:
    with conn.cursor() as cur:
        cur.execute("delete from weather.aws_minute where tm < %s", (now - timedelta(days=days),))
        return cur.rowcount or 0


# ── hourly summary ──────────────────────────────────────────
def hour_floor(dt: datetime) -> datetime:
    return dt.astimezone(KST).replace(minute=0, second=0, microsecond=0)


def _r(v: float | None, nd: int = 1) -> float | None:
    return None if v is None else round(float(v), nd)


def summarize(rows: list[dict], hour: datetime) -> list[dict]:
    """Per-station summary of one KST hour [hour, hour+1h).

    rows: minute rows of that hour plus the previous hour's minutes (for the rain total).
    Hour rain = RN_DAY at the last minute of the hour − RN_DAY at the last minute before the hour
    (RN_DAY restarts at 00:00 KST, so the 00 hour uses RN_DAY directly). Without RN_DAY it falls back
    to RN_60M at the last minute (only exact for a full hour).
    """
    end = hour + timedelta(hours=1)
    by_stn: dict[int, list[dict]] = {}
    for r in rows:
        by_stn.setdefault(r["stn"], []).append(r)
    out = []
    for stn, rs in sorted(by_stn.items()):
        rs.sort(key=lambda r: r["tm"])
        inside = [r for r in rs if hour <= r["tm"] < end]
        if not inside:
            continue
        before = [r for r in rs if r["tm"] < hour]
        vals = lambda k: [r[k] for r in inside if r.get(k) is not None]  # noqa: E731
        ta, hm, ws, gust, rn15 = vals("ta"), vals("hm"), vals("ws10"), vals("wss"), vals("rn15")
        last = next((r for r in reversed(inside) if r.get("rnday") is not None), None)
        rain = None
        if last is not None:
            if hour.hour == 0:
                rain = last["rnday"]
            else:
                prev = next((r for r in reversed(before) if r.get("rnday") is not None), None)
                if prev is not None and prev["tm"] >= hour - timedelta(minutes=10):
                    rain = max(0.0, last["rnday"] - prev["rnday"])
        if rain is None:
            last60 = next((r for r in reversed(inside) if r.get("rn60") is not None), None)
            rain = last60["rn60"] if last60 is not None else None
        out.append({
            "stn": stn, "hour": hour.isoformat(), "n": len(inside),
            "ta_avg": _r(sum(ta) / len(ta)) if ta else None, "ta_min": _r(min(ta)) if ta else None, "ta_max": _r(max(ta)) if ta else None,
            "hm_avg": _r(sum(hm) / len(hm), 0) if hm else None,
            "rn": _r(rain), "rn15_max": _r(max(rn15)) if rn15 else None,
            "ws_avg": _r(sum(ws) / len(ws)) if ws else None, "ws_max": _r(max(ws)) if ws else None, "gust_max": _r(max(gust)) if gust else None,
            "rain_min": sum(1 for r in inside if r.get("re") == 1),
        })
    return out


def push_hourly(rows: list[dict], url: str = HOURLY_URL, secret: str = SECRET, timeout: int = 30) -> tuple[int, str]:
    """POST summaries to the app in chunks. Returns (last status, short note)."""
    status, note = 200, ""
    for i in range(0, len(rows), PUSH_CHUNK):
        body = json.dumps({"rows": rows[i:i + PUSH_CHUNK]}).encode()
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Authorization": f"Bearer {secret}", "Content-Type": "application/json", "User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                status = res.status
        except urllib.error.HTTPError as e:
            return e.code, f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            return 0, type(e).__name__ + ": " + str(e)[:120]
    return status, note


# ── loop ────────────────────────────────────────────────────
def _on_term(_s, _f):
    global _stop
    _stop = True


def _save_state(**kv) -> None:
    try:
        cur = {}
        if os.path.exists(STATE):
            with open(STATE, encoding="utf-8") as f:
                cur = json.load(f)
        cur.update(kv)
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(cur, f)
    except (OSError, ValueError):
        pass


def healthy(now: float | None = None) -> bool:
    """Docker healthcheck: a minute was stored within the last 15 minutes."""
    try:
        with open(STATE, encoding="utf-8") as f:
            t = json.load(f).get("lastStoredAt")
    except (OSError, ValueError):
        return False
    return isinstance(t, (int, float)) and (now or time.time()) - t < 15 * 60


class Collector:
    def __init__(self, conn_factory=connect, fetch=fetch_minute, push=push_hourly, budget: Budget | None = None, clock=lambda: datetime.now(KST), secret: str = SECRET):
        self.conn_factory, self.fetch, self.push, self.clock, self.secret = conn_factory, fetch, push, clock, secret
        self.budget = budget or Budget()
        self.conn = None
        self.tries: dict[datetime, int] = {}
        self.auth_block_until = 0.0
        self.last_push_slot = None
        self.last_prune_day = None

    def db(self):
        if self.conn is None or getattr(self.conn, "closed", False):
            self.conn = self.conn_factory()
        return self.conn

    def fetch_store(self, minute: datetime) -> dict:
        if time.time() < self.auth_block_until:
            return {"tm": kst_stamp(minute), "skipped": "auth"}
        if not self.budget.take(self.clock()):
            return {"tm": kst_stamp(minute), "skipped": "daily_cap"}
        status, rows, err = self.fetch(kst_stamp(minute))
        if status in (401, 403):
            self.auth_block_until = time.time() + 1800  # key or 활용신청 problem — do not hammer
            return {"tm": kst_stamp(minute), "status": status, "error": "KMA 인증·활용신청 실패"}
        stored = insert_rows(self.db(), rows) if rows else 0
        if rows:
            _save_state(lastStoredAt=time.time(), lastMinute=kst_stamp(minute))
            self.tries.pop(minute, None)
        else:
            self.tries[minute] = self.tries.get(minute, 0) + 1
        return {"tm": kst_stamp(minute), "status": status, "rows": len(rows), "stored": stored, **({"error": err} if err else {})}

    def cycle(self) -> dict:
        now = self.clock()
        latest = now.replace(second=0, microsecond=0) - timedelta(minutes=2)  # the newest minute is often still empty
        out = {"kind": "cycle", "latest": self.fetch_store(latest)}
        # back-fill a few gaps (oldest first), each minute at most BACKFILL_TRIES times
        gaps = [m for m in missing_minutes(self.db(), latest - timedelta(minutes=1)) if self.tries.get(m, 0) < BACKFILL_TRIES]
        out["gaps"] = len(gaps)
        out["backfill"] = [self.fetch_store(m) for m in gaps[:BACKFILL_PER_CYCLE]]
        cutoff = now - timedelta(minutes=BACKFILL_WINDOW_MIN + 5)
        self.tries = {m: n for m, n in self.tries.items() if m >= cutoff}
        slot = (now.hour, now.minute // 10)
        if slot != self.last_push_slot:
            self.last_push_slot = slot
            out["hourly"] = self.push_hours(now)
        day = now.strftime("%Y%m%d")
        if now.hour == 4 and day != self.last_prune_day:
            self.last_prune_day = day
            out["pruned"] = prune(self.db(), now)
        out["kmaCallsToday"] = self.budget.used
        return out

    def push_hours(self, now: datetime) -> dict:
        cur = hour_floor(now)
        prev = cur - timedelta(hours=1)
        rows = minute_rows(self.db(), prev - timedelta(hours=1), cur + timedelta(hours=1))
        summary = summarize(rows, prev) + summarize(rows, cur)
        if len(self.secret) < 32:
            return {"rows": len(summary), "status": None, "error": "WEATHER_REFRESH_SECRET 없음 — 시간별 요약을 보내지 않음"}
        status, note = self.push(summary)
        return {"rows": len(summary), "status": status, **({"error": note} if note else {})}


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--health":
        return 0 if healthy() else 1
    if not KMA_KEY:
        log(kind="config", error="KMA_API_KEY 없음")
        return 2
    c = Collector()
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        try:
            rec = c.cycle()
        except Exception as e:  # noqa: BLE001
            log(kind="error", error=type(e).__name__ + ": " + str(e)[:200])
            return 1
        log(**rec)
        ok = rec["latest"].get("rows", 0) > 0 and (rec.get("hourly", {}).get("status") in (200, None))
        return 0 if ok else 1
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    log(kind="start", stations=len(STATIONS), retentionDays=RETENTION_DAYS, dailyCap=DAILY_CAP)
    while not _stop:
        started = time.time()
        try:
            log(**c.cycle())
        except Exception as e:  # noqa: BLE001 - DB or network trouble: reconnect next minute
            log(kind="error", error=type(e).__name__ + ": " + str(e)[:200])
            try:
                if c.conn is not None:
                    c.conn.close()
            except Exception:  # noqa: BLE001
                pass
            c.conn = None
        # wake at second 20 of the next minute (KMA usually has the minute T-2 by then)
        end = (int(started // 60) + 1) * 60 + 20
        while not _stop and time.time() < end:
            time.sleep(min(2, max(0.1, end - time.time())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
