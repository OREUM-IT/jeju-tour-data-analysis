"""Weather DB phase 3: KMA radar composite (PCPH, 60-minute accumulation) for the Jeju window.

Every RADAR_INTERVAL_MIN (default 10) minutes: request the national 500 m radar composite
(API hub nph-rdr_cmp1_api, cmp=PCPH qcd=MSK acc=60 unit=MM disp=A — the same request as
Halla-GeoData kma_client.py, ~47 MB of ASCII), stream it line by line and keep only the Jeju
window (i 1144–1303, j 614–721, 1-based; Halla-GeoData jeju grid). The window is stored on the
Lightsail internal DB (weather.radar_frame, int16 mm×100, zlib) and sent to the app
(POST /api/cron/weather/radar), which samples it along the Hallasan trails.

Grid (Halla-GeoData work/radar_to_frame.py, verified with the official lat/lon API): x fastest,
south to north, cell (i, j) centre at ((i-1121)*500, (j-1681)*500) m in LCC 30/60, 126E/38N, WGS84.
Values: unit=MM → mm×100 accumulated over `acc` minutes (acc=60 → mean mm/h). -25000 (no echo) is 0;
-30000 (outside range) and every other negative code are nodata (stored as -1).
Rows are recognised by the '=' row terminator; a frame is accepted only when the header is the
expected 2305×2881, every window row has exactly nx values and the row count equals ny.
"""
from __future__ import annotations

import array
import base64
import io
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector as base  # noqa: E402  (connect, log, Budget, KST, kst_stamp)

KST = base.KST
RADAR_URL = os.environ.get("WEATHER_RADAR_HUB", "https://apihub.kma.go.kr/api/typ01/cgi-bin/url/nph-rdr_cmp1_api")
PUSH_URL = os.environ.get("WEATHER_RADAR_URL", "https://www.oreumit.com/api/cron/weather/radar").strip()
INTERVAL_MIN = max(5, min(60, int(os.environ.get("RADAR_INTERVAL_MIN", "10"))))
LAG_MIN = max(10, min(120, int(os.environ.get("RADAR_LAG_MIN", "20"))))
DAILY_CAP = max(24, int(os.environ.get("RADAR_DAILY_CAP", "200")))
RETENTION_DAYS = max(2, int(os.environ.get("RADAR_RETENTION_DAYS", "30")))
EXPECT = (2305, 2881)
WINDOW = {"i0": 1144, "i1": 1303, "j0": 614, "j1": 721}  # 1-based inclusive, Halla-GeoData jeju grid bounds
ACC = 60
NUM = re.compile(r"[+-]?\d+")

_stop = False


class FrameError(Exception):
    pass


def encode(v: int) -> int:
    if v >= 0:
        return min(v, 32767)
    return 0 if v == -25000 else -1


def parse_stream(lines, window: dict = WINDOW, expect: tuple[int, int] | None = EXPECT) -> dict:
    """Iterate text lines of a radar ASCII response; return the window as int16 values (south→north rows)."""
    nx = ny = None
    row = 0  # 1-based index of the row being read
    pending: list[str] = []  # tokens of the current window row
    out = array.array("h")
    wi0, wi1, wj0, wj1 = window["i0"], window["i1"], window["j0"], window["j1"]
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if nx is None:
            head = [int(x) for x in NUM.findall(line)]
            if len(head) != 2:
                raise FrameError("격자 크기 헤더가 없습니다 (인증 · 활용신청 · 자료 시각 확인)")
            nx, ny = head
            if expect and (nx, ny) != expect:
                raise FrameError(f"격자 크기 {nx}x{ny} 가 예상 {expect[0]}x{expect[1]} 와 다릅니다")
            row = 1
            continue
        parts = line.split("=")
        for k, part in enumerate(parts):
            if wj0 <= row <= wj1:
                pending.extend(NUM.findall(part))
            if k < len(parts) - 1:  # a '=' ended this row
                if wj0 <= row <= wj1:
                    if len(pending) != nx:
                        raise FrameError(f"{row}번째 행의 값이 {len(pending)}개 (예상 {nx})")
                    out.extend(encode(int(v)) for v in pending[wi0 - 1:wi1])
                    pending = []
                row += 1
    if nx is None:
        raise FrameError("빈 응답")
    if row - 1 != ny:
        raise FrameError(f"행 수 {row - 1} (예상 {ny}) — 응답이 끊겼거나 행 끝 표시('=')가 없습니다")
    w, h = wi1 - wi0 + 1, wj1 - wj0 + 1
    if len(out) != w * h:
        raise FrameError("창 값 개수가 맞지 않습니다")
    vals = out.tolist()
    return {"i0": wi0, "j0": wj0, "nx": w, "ny": h, "values": out,
            "nodata": sum(1 for v in vals if v < 0), "wet": sum(1 for v in vals if v > 0), "max_mm100": max(vals)}


def pack(values: array.array) -> bytes:
    a = array.array("h", values)
    if sys.byteorder != "little":
        a.byteswap()
    return zlib.compress(a.tobytes(), 9)


def fetch_frame(tm: str, key: str = base.KMA_KEY, url: str = RADAR_URL, timeout: int = 180,
                window: dict = WINDOW, expect: tuple[int, int] | None = EXPECT) -> tuple[int, dict | None, str]:
    qs = urllib.parse.urlencode({"tm": tm, "cmp": "PCPH", "qcd": "MSK", "obs": "ECHO", "acc": ACC, "map": "HB",
                                 "disp": "A", "unit": "MM", "authKey": key})
    req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "oreumit-weather-radar/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            text = io.TextIOWrapper(res, encoding="utf-8", errors="replace")
            return res.status, parse_stream(text, window, expect), ""
    except urllib.error.HTTPError as e:
        return e.code, None, f"HTTP {e.code}"
    except FrameError as e:
        return 200, None, str(e)[:160]
    except Exception as e:  # noqa: BLE001
        return 0, None, type(e).__name__ + ": " + str(e)[:120]


def store(conn, tm: datetime, frame: dict, data: bytes) -> bool:
    with conn.cursor() as cur:
        cur.execute("""insert into weather.radar_frame (tm, acc, i0, j0, nx, ny, data, nodata, wet, max_mm100)
                       values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (tm, acc) do nothing""",
                    (tm, ACC, frame["i0"], frame["j0"], frame["nx"], frame["ny"], data, frame["nodata"], frame["wet"], frame["max_mm100"]))
        return (cur.rowcount or 0) > 0


def has_frame(conn, tm: datetime) -> bool:
    with conn.cursor() as cur:
        cur.execute("select 1 from weather.radar_frame where tm = %s and acc = %s", (tm, ACC))
        return cur.fetchone() is not None


def prune(conn, now: datetime, days: int = RETENTION_DAYS) -> int:
    with conn.cursor() as cur:
        cur.execute("delete from weather.radar_frame where tm < %s", (now - timedelta(days=days),))
        return cur.rowcount or 0


def push(tm: datetime, frame: dict, data: bytes, url: str = PUSH_URL, secret: str = base.SECRET, timeout: int = 30) -> tuple[int, str]:
    body = json.dumps({"tm": tm.isoformat(), "acc": ACC, "i0": frame["i0"], "j0": frame["j0"], "nx": frame["nx"], "ny": frame["ny"],
                       "data": base64.b64encode(data).decode()}).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {secret}", "Content-Type": "application/json", "User-Agent": "oreumit-weather-radar/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, ""
    except urllib.error.HTTPError as e:
        return e.code, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return 0, type(e).__name__ + ": " + str(e)[:120]


def slot(now: datetime) -> datetime:
    """The radar time to request: now − lag, floored to the interval (KST)."""
    t = now.astimezone(KST) - timedelta(minutes=LAG_MIN)
    return t.replace(minute=t.minute // INTERVAL_MIN * INTERVAL_MIN, second=0, microsecond=0)


class Radar:
    def __init__(self, conn_factory=base.connect, fetch=fetch_frame, sender=push, budget: base.Budget | None = None,
                 clock=lambda: datetime.now(KST), secret: str = base.SECRET):
        self.conn_factory, self.fetch, self.sender, self.clock, self.secret = conn_factory, fetch, sender, clock, secret
        self.budget = budget or base.Budget(DAILY_CAP)
        self.conn = None
        self.auth_block_until = 0.0
        self.last_prune_day = None
        self.schema_ready = False

    def db(self):
        if self.conn is None or getattr(self.conn, "closed", False):
            self.conn = self.conn_factory()
        if not self.schema_ready:
            with self.conn.cursor() as cur:
                cur.execute("select to_regclass('weather.radar_frame') is not null")
                self.schema_ready = bool(cur.fetchone()[0])
            if not self.schema_ready:
                raise RuntimeError("weather.radar_frame 표가 없습니다 — apply-weather-collector.sh 를 다시 실행하세요")
        return self.conn

    def cycle(self) -> dict:
        now = self.clock()
        tm = slot(now)
        out: dict = {"kind": "radar", "tm": base.kst_stamp(tm)}
        if has_frame(self.db(), tm):
            out["skipped"] = "stored"
            return out
        if time.time() < self.auth_block_until:
            out["skipped"] = "auth"
            return out
        if not self.budget.take(now):
            out["skipped"] = "daily_cap"
            return out
        started = time.time()
        status, frame, err = self.fetch(base.kst_stamp(tm))
        out.update({"status": status, "sec": round(time.time() - started, 1)})
        if status in (401, 403):
            self.auth_block_until = time.time() + 3600
            out["error"] = "KMA 레이더 인증 · 활용신청 실패 (1시간 쉼)"
            return out
        if frame is None:
            out["error"] = err or "자료 없음"
            return out
        data = pack(frame["values"])
        out.update({"stored": store(self.db(), tm, frame, data), "bytes": len(data), "wet": frame["wet"], "nodata": frame["nodata"],
                    "maxMmH": round(frame["max_mm100"] / 100, 1)})
        base._save_state(lastRadarAt=time.time(), lastRadarTm=base.kst_stamp(tm))
        if len(self.secret) >= 32:
            st, note = self.sender(tm, frame, data)
            out["push"] = {"status": st, **({"error": note} if note else {})}
        day = now.strftime("%Y%m%d")
        if now.hour == 4 and day != self.last_prune_day:
            self.last_prune_day = day
            out["pruned"] = prune(self.db(), now)
        out["kmaCallsToday"] = self.budget.used
        return out


def _on_term(_s, _f):
    global _stop
    _stop = True


def healthy(now: float | None = None) -> bool:
    try:
        with open(base.STATE, encoding="utf-8") as f:
            t = json.load(f).get("lastRadarAt")
    except (OSError, ValueError):
        return False
    return isinstance(t, (int, float)) and (now or time.time()) - t < 4 * INTERVAL_MIN * 60 + 300


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == "--health":
        return 0 if healthy() else 1
    if not base.KMA_KEY:
        base.log(kind="config", error="KMA_API_KEY 없음")
        return 2
    r = Radar()
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        try:
            rec = r.cycle()
        except Exception as e:  # noqa: BLE001
            base.log(kind="error", error=type(e).__name__ + ": " + str(e)[:200])
            return 1
        base.log(**rec)
        ok = rec.get("skipped") == "stored" or (rec.get("status") == 200 and "error" not in rec and rec.get("push", {}).get("status") in (200, None))
        return 0 if ok else 1
    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    base.log(kind="radar-start", intervalMin=INTERVAL_MIN, lagMin=LAG_MIN, window=WINDOW, dailyCap=DAILY_CAP)
    while not _stop:
        try:
            base.log(**r.cycle())
        except Exception as e:  # noqa: BLE001
            base.log(kind="error", error=type(e).__name__ + ": " + str(e)[:200])
            try:
                if r.conn is not None:
                    r.conn.close()
            except Exception:  # noqa: BLE001
                pass
            r.conn = None
        # wake 30 s after the next interval boundary
        now = time.time()
        step = INTERVAL_MIN * 60
        end = (int(now // step) + 1) * step + 30
        while not _stop and time.time() < end:
            time.sleep(min(5, max(0.1, end - time.time())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
