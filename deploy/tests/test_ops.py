"""deploy/ops (backup + alerts) without Docker or AWS: SigV4, S3/SNS/Kakao calls against a local fake,
monitor state machine, and an encrypted bundle round trip with real gpg. The Docker path is
deploy/tests/ops-docker-e2e.sh."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "ops"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = free_port()
TMP = Path(tempfile.mkdtemp(prefix="ops-test-"))
os.environ.update(OPS_LOCAL_DIR=str(TMP / "local"), OPS_STATE_DIR=str(TMP / "state"), OPS_WORK_DIR=str(TMP / "work"),
                  OPS_TEST_KAKAO_AUTH=f"http://127.0.0.1:{PORT}", OPS_TEST_KAKAO_API=f"http://127.0.0.1:{PORT}")
import awssig  # noqa: E402
import ops  # noqa: E402
import ops_fake_services as fake  # noqa: E402

FAKE = TMP / "fake"
SERVER = fake.serve(FAKE, PORT)
ENV = {"OPS_AWS_REGION": "ap-northeast-2", "OPS_AWS_ACCESS_KEY_ID": "AKIDEXAMPLE", "OPS_AWS_SECRET_ACCESS_KEY": "s" * 40,
       "OPS_S3_BUCKET": "b", "OPS_SNS_TOPIC_ARN": "arn:aws:sns:ap-northeast-2:1:t",
       "OPS_TEST_S3_ENDPOINT": f"http://127.0.0.1:{PORT}", "OPS_TEST_SNS_ENDPOINT": f"http://127.0.0.1:{PORT}",
       "OPS_KAKAO_REST_KEY": "rest", "OPS_KAKAO_REDIRECT_URI": "https://localhost"}


def reset():
    shutil.rmtree(FAKE, ignore_errors=True)
    FAKE.mkdir(parents=True)
    for d in ("local", "state", "work"):
        shutil.rmtree(TMP / d, ignore_errors=True)
        (TMP / d).mkdir()
    fake.Handler.refresh_count = 0


class SigV4(unittest.TestCase):
    def test_matches_aws_published_s3_example(self):
        # docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html — GET Object example
        h = awssig.sign("GET", "examplebucket.s3.amazonaws.com", "/test.txt", {}, {"range": "bytes=0-9"},
                        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855", "us-east-1", "s3",
                        "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", datetime(2013, 5, 24, tzinfo=timezone.utc))
        self.assertTrue(h["authorization"].endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))


class Calls(unittest.TestCase):
    def setUp(self):
        reset()

    def test_put_object_and_publish(self):
        f = TMP / "x.bin"
        f.write_bytes(b"hello" * 1000)
        r = ops.aws_client(ENV).put_object("b", "daily/2026/12/x.bin", str(f))
        self.assertEqual(r["status"], 200)
        self.assertEqual((FAKE / "s3/daily/2026/12/x.bin").read_bytes(), f.read_bytes())
        p = ops.aws_client(ENV).sns_publish(ENV["OPS_SNS_TOPIC_ARN"], "제목", "본문")
        self.assertEqual(p["messageId"], "m-1")
        recs = fake.records(FAKE)
        self.assertEqual(recs[0]["sse"], "AES256")
        self.assertTrue(recs[1]["signed"])

    def test_kakao_code_refresh_rotation_and_send(self):
        k = ops.Kakao(ENV, TMP / "local/ops-kakao.json", now=lambda: 1_000_000)
        with self.assertRaisesRegex(RuntimeError, "KOE320"):
            k.exchange_code("bad")
        k.exchange_code("good-code")
        self.assertEqual(oct(os.stat(k.path).st_mode & 0o777), "0o600")
        self.assertAlmostEqual(k.refresh_days_left(), 60, delta=0.1)
        k.send("시험")  # access token still valid → no refresh
        k.now = lambda: 1_000_000 + 30_000  # access expired
        k.send("두 번째")  # refresh #1: no new refresh token
        self.assertEqual(json.loads(k.path.read_text())["refresh_token"], "rt-1")
        k.now = lambda: 1_000_000 + 60_000
        k.send("세 번째")  # refresh #2: rotated
        self.assertEqual(json.loads(k.path.read_text())["refresh_token"], "rt-2")
        sends = [r for r in fake.records(FAKE) if r["kind"] == "kakao-send"]
        self.assertEqual([s["auth"] for s in sends], ["Bearer at-1", "Bearer at-r1", "Bearer at-r2"])

    def test_notify_reports_each_channel(self):
        (TMP / "local").mkdir(exist_ok=True)
        ops.Kakao(ENV, ops.KAKAO_FILE).exchange_code("good-code")
        r = ops.notify(ENV, "제목", "본문", "짧게")
        self.assertEqual(r, {"email": "ok", "kakao": "ok"})
        bad = dict(ENV, OPS_TEST_SNS_ENDPOINT="http://127.0.0.1:9")  # nothing listens → email fails, Kakao still goes
        r = ops.notify(bad, "제목", "본문", "짧게")
        self.assertTrue(r["email"].startswith("fail"))
        self.assertEqual(r["kakao"], "ok")


T0 = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc).timestamp() - 9 * 3600  # 08:00 KST


class Config(unittest.TestCase):
    """configure — 칸이 밀린 입력(리전 칸에 버킷 이름) 거절, SNS 는 주제 ARN 의 리전으로"""
    def setUp(self):
        reset()

    def run_configure(self, lines):
        import io
        old = sys.stdin
        sys.stdin = io.StringIO("\n".join(lines) + "\n")
        try:
            return ops.cmd_configure(None)
        finally:
            sys.stdin = old

    def test_shifted_input_is_rejected_then_saved(self):
        lines = ["oreumit-backup-616040526484-ap-northeast-2", "ap-northeast-2",      # 리전 칸에 버킷 → 다시 물음
                 "oreumit-backup-616040526484-ap-northeast-2", "S3 버킷 이름: x", "oreumit-backup-616040526484-ap-northeast-2",
                 "arn:aws:sns:us-east-1:616040526484:oreumit-ops-alerts", "AKIAABCDEFGHIJKLMNOP", "s" * 40, "", "", ""]
        self.assertEqual(self.run_configure(lines), 0)
        env = ops.read_env()
        self.assertEqual(env["OPS_AWS_REGION"], "ap-northeast-2")
        self.assertEqual(env["OPS_S3_BUCKET"], "oreumit-backup-616040526484-ap-northeast-2")
        # 잘못 저장돼 있던 값은 기본값으로 내놓지 않는다
        ops.write_private(ops.ENV_FILE, "OPS_AWS_REGION=oreumit-backup-x\n")
        self.run_configure(["", "b-ok-bucket", "arn:aws:sns:ap-northeast-2:616040526484:t", "AKIAABCDEFGHIJKLMNOP", "s" * 40, "", "", ""])
        self.assertEqual(ops.read_env()["OPS_AWS_REGION"], "ap-northeast-2")

    def test_sns_uses_topic_region(self):
        import awssig as a
        seen = {}
        orig = a.sign
        def spy(method, host, path, query, headers, payload_hash, region, service, *rest, **kw):
            seen["host"], seen["region"] = host, region
            return orig(method, host, path, query, headers, payload_hash, region, service, *rest, **kw)
        a.sign = spy
        try:
            ops.aws_client(dict(ENV, OPS_AWS_REGION="ap-northeast-2")).sns_publish("arn:aws:sns:us-east-1:616040526484:oreumit-ops-alerts", "s", "m")
        finally:
            a.sign = orig
        self.assertEqual(seen, {"host": "sns.us-east-1.amazonaws.com", "region": "us-east-1"})

    def test_unreachable_bucket_is_a_clear_error(self):
        bad = dict(ENV, OPS_TEST_S3_ENDPOINT="http://no-such-host.invalid")
        f = TMP / "x.bin"
        f.write_bytes(b"x")
        with self.assertRaisesRegex(awssig.AwsError, "연결 실패"):
            ops.aws_client(bad).put_object("b", "k", str(f))


def facts(**over):
    base = {"containers": [{"name": "w-radar", "project": "oreumit-weather", "service": "weather-radar", "status": "running", "health": "healthy", "restarts": 0},
                           {"name": "gw", "project": "oreumit-bootstrap", "service": "agent-gateway", "status": "running", "health": "healthy", "restarts": 0}],
            "probes": {"minuteAge": 60, "radarAge": 900}, "disk": {"usedRatio": 0.4, "freeGb": 80}, "memAvailableKb": 4_000_000,
            "backup": {"lastOk": T0 - 3600, "lastAttempt": T0 - 3600, "lastError": None}, "backupTimer": True}
    base.update(over)
    return base


class Monitor(unittest.TestCase):
    def setUp(self):
        reset()
        self.sent = []
        self.send = lambda env, subject, body, short, channels=("email", "kakao"): self.sent.append((subject, body, channels)) or {"email": "ok"}
        self.logs = lambda name: '{"status": 403}'
        # 08:00 KST so the daily summary does not fire unless a test asks
        self.t0 = T0

    def run_pass(self, f, t):
        return ops.monitor_pass(ENV, f, t, send=self.send, logs=self.logs)

    def test_needs_two_passes_then_resolves_once(self):
        stale = facts(probes={"minuteAge": 60, "radarAge": 3600})
        r1 = self.run_pass(stale, self.t0)
        self.assertEqual(r1["new"], [])
        self.assertEqual(self.sent, [])
        r2 = self.run_pass(stale, self.t0 + 300)
        self.assertEqual(r2["new"], ["weather:radar"])
        self.assertIn("레이더 자료가 60분째", self.sent[0][1])
        self.assertIn("403", self.sent[0][1])
        self.run_pass(stale, self.t0 + 600)  # still active → no repeat
        self.assertEqual(len(self.sent), 1)
        r4 = self.run_pass(facts(), self.t0 + 900)
        self.assertEqual(r4["resolved"], ["weather:radar"])
        self.assertEqual(self.sent[1][0], "해결됨")

    def test_flap_does_not_alert(self):
        self.run_pass(facts(disk={"usedRatio": 0.9, "freeGb": 3}), self.t0)
        self.run_pass(facts(), self.t0 + 300)
        self.run_pass(facts(disk={"usedRatio": 0.9, "freeGb": 3}), self.t0 + 600)
        self.assertEqual(self.sent, [])

    def test_restart_event_container_down_and_backup(self):
        self.run_pass(facts(), self.t0)
        f = facts()
        f["containers"][1]["restarts"] = 2
        self.run_pass(f, self.t0 + 300)
        self.assertIn("다시 시작됨 (누적 2회)", self.sent[0][1])
        down = facts(backup={"lastOk": self.t0 - 30 * 3600, "lastAttempt": self.t0 - 30 * 3600, "lastError": None})
        down["containers"][0]["status"] = "exited"
        self.run_pass(down, self.t0 + 600)
        self.run_pass(down, self.t0 + 900)
        body = self.sent[-1][1]
        self.assertIn("weather-radar 가 exited", body)
        self.assertIn("마지막 성공 백업이", body)

    def test_backup_failure_and_untouched_before_timers(self):
        p = ops.evaluate(facts(backup={"lastOk": 1, "lastAttempt": 2, "lastError": "HTTP 403: AccessDenied"}), 3)
        self.assertEqual(p["backup"], "백업 실패: HTTP 403: AccessDenied")
        self.assertNotIn("backup", ops.evaluate(facts(backup=None, backupTimer=False), 3))
        self.assertIn("weather:minute", ops.evaluate(facts(probes={"minuteAge": -1}), 3, logs=self.logs))

    def test_daily_summary_once_per_day_and_kakao_expiry_warning(self):
        nine = datetime(2026, 12, 2, 9, 3, tzinfo=ops.KST).timestamp()
        self.run_pass(facts(), nine)
        self.run_pass(facts(), nine + 300)
        daily = [s for s in self.sent if s[0] == "매일 점검"]
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0][2], ("kakao",))
        # Kakao token near expiry → one reminder per day
        (TMP / "local").mkdir(exist_ok=True)
        ops.write_private(ops.KAKAO_FILE, json.dumps({"refresh_token": "x", "refresh_expires_at": nine + 5 * 86400}))
        self.run_pass(facts(), nine + 600)
        self.run_pass(facts(), nine + 900)
        warn = [s for s in self.sent if "kakao-auth" in s[1]]
        self.assertEqual(len(warn), 1)


@unittest.skipUnless(shutil.which("gpg"), "gpg not installed")
class Bundle(unittest.TestCase):
    PASS = "correct horse battery staple"

    def setUp(self):
        reset()
        import subprocess
        self.home = tempfile.mkdtemp()
        os.chmod(self.home, 0o700)
        g = ["gpg", "--batch", "--quiet", "--homedir", self.home, "--pinentry-mode", "loopback", "--passphrase-fd", "0"]
        subprocess.run(g + ["--quick-gen-key", "t <t@invalid>", "default", "default", "never"], input=self.PASS, text=True, check=True, capture_output=True)
        fpr = next(l.split(":")[9] for l in subprocess.run(["gpg", "--homedir", self.home, "--with-colons", "--list-keys"], capture_output=True, text=True).stdout.splitlines() if l.startswith("fpr:"))
        ops.write_private(ops.PUBLIC_KEY, subprocess.run(["gpg", "--homedir", self.home, "--armor", "--export", fpr], capture_output=True, text=True).stdout)
        self.priv = TMP / "priv.asc"
        self.priv.unlink(missing_ok=True)  # gpg --batch will not overwrite
        subprocess.run(g + ["--armor", "--output", str(self.priv), "--export-secret-keys", fpr], input=self.PASS, text=True, check=True, capture_output=True)
        (TMP / "local/ops.env").write_text("X=1\n")

    def fake_collect(self, tmp, only):
        (tmp / "langflow-db.sql.gz").write_bytes(b"lf" * 100)
        (tmp / "local-config.tar.gz").write_bytes(b"cfg")
        parts = [{"name": "langflow-db.sql.gz", "bytes": 200}, {"name": "local-config.tar.gz", "bytes": 3}]
        if only != "langflow":
            (tmp / "postgres.sql.gz").write_bytes(b"pg" * 100)
            parts.append({"name": "postgres.sql.gz", "bytes": 200})
        parts.append({"name": "gateway-state.sqlite.gz", "skipped": "agent-gateway 컨테이너가 없습니다"})
        return parts

    def test_upload_prefixes_weekly_and_round_trip(self):
        sunday = datetime(2026, 12, 6, 4, 20, tzinfo=ops.KST)
        r = ops.backup_once(ENV, "auto", None, None, now=sunday, collect=self.fake_collect)
        self.assertEqual([u["key"] for u in r["uploaded"]],
                         ["daily/2026/12/oreumit-20261206-042000-auto.tar.gpg", "weekly/2026/oreumit-20261206-042000-auto.tar.gpg"])
        pre = ops.backup_once(ENV, "pre-change", "apply-agent-rule-action", "langflow", now=datetime(2026, 12, 6, 5, 0, tzinfo=ops.KST), collect=self.fake_collect)
        self.assertEqual([u["key"] for u in pre["uploaded"]], ["pre-change/2026/12/oreumit-20261206-050000-pre-change-langflow.tar.gpg"])
        # encrypted at rest: no plaintext marker in the uploaded object
        blob = (FAKE / "s3" / r["uploaded"][0]["key"]).read_bytes()
        self.assertNotIn(b"lflflf", blob)
        out = Path(tempfile.mkdtemp())
        m = ops.verify_bundle(ops.decrypt(FAKE / "s3" / r["uploaded"][0]["key"], self.priv, out, self.PASS), out)
        self.assertEqual(m["label"], "auto")
        self.assertEqual((out / "postgres.sql.gz").read_bytes(), b"pg" * 100)
        self.assertTrue(any("skipped" in p for p in m["parts"]))
        # tampering is caught
        (out / "postgres.sql.gz").write_bytes(b"x")
        out2 = Path(tempfile.mkdtemp())
        plain = ops.decrypt(FAKE / "s3" / pre["uploaded"][0]["key"], self.priv, out2, self.PASS)
        self.assertEqual(ops.verify_bundle(plain, out2)["only"], "langflow")

    def test_keeps_only_newest_local_bundles(self):
        for h in range(4):
            ops.backup_once(ENV, "daily", None, None, upload=False, now=datetime(2026, 12, 2, h, 0, tzinfo=ops.KST), collect=self.fake_collect)
        self.assertEqual(len(list(ops.WORK.glob("oreumit-*.tar.gpg"))), ops.KEEP_LOCAL)
        self.assertEqual(list(ops.WORK.glob("tmp-*")), [])


if __name__ == "__main__":
    unittest.main()
