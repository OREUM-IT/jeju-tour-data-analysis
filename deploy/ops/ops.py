#!/usr/bin/env python3
"""Lightsail operations: encrypted S3 backups and alerts (email via SNS, KakaoTalk "나에게 보내기").

Runs on the host as root (it drives `docker exec`), stdlib only. docs/37-ops-backup-alerts.md.

  ops.py configure            # AWS key (write-only S3 + SNS publish), bucket, topic, Kakao app (interactive)
  ops.py keygen               # backup key pair: public key stays here, passphrase-protected private key → S3 keys/
  ops.py kakao-auth           # one-time Kakao login → refresh token (rotated automatically afterwards)
  ops.py notify-test          # one message to every configured channel
  ops.py backup [--label auto|daily|pre-change] [--reason TEXT] [--only langflow]
  ops.py monitor              # one pass (systemd timer, every 5 min): alerts only on state changes
  ops.py status
  ops.py restore-fetch --url URL           # presigned URL (made in CloudShell) → /var/backups/oreumit/restore/
  ops.py restore-drill --file F --key K    # decrypt + verify + load into a throwaway PostgreSQL, then wipe
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import getpass
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
import awssig  # noqa: E402

KST = timezone(timedelta(hours=9))
DEPLOY = Path(__file__).resolve().parents[1]
LOCAL = Path(os.environ.get("OPS_LOCAL_DIR", DEPLOY / ".local"))
ENV_FILE = LOCAL / "ops.env"
KAKAO_FILE = LOCAL / "ops-kakao.json"
PUBLIC_KEY = LOCAL / "backup-public.asc"
STATE = Path(os.environ.get("OPS_STATE_DIR", "/var/lib/oreumit-ops"))
WORK = Path(os.environ.get("OPS_WORK_DIR", "/var/backups/oreumit"))
PROJECTS = ("oreumit-bootstrap", "oreumit-weather")
KEEP_LOCAL = 2

# Alert thresholds (seconds / ratios). A condition must hold on two consecutive passes before it alerts.
MINUTE_STALE = 15 * 60
RADAR_STALE = 45 * 60
BACKUP_STALE = 27 * 3600
DISK_RATIO = 0.85
MEM_MIN_KB = 300 * 1024


def log(**kw) -> None:
    print(json.dumps({"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **kw}, ensure_ascii=False), flush=True)


def kst(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), KST).strftime("%Y-%m-%d %H:%M KST")


# ── config ──────────────────────────────────────────────────
def read_env(path: Path = ENV_FILE) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def aws_client(env: dict[str, str]) -> awssig.Aws:
    need = ["OPS_AWS_REGION", "OPS_AWS_ACCESS_KEY_ID", "OPS_AWS_SECRET_ACCESS_KEY"]
    missing = [k for k in need if not env.get(k)]
    if missing:
        raise SystemExit(f"설정이 없습니다: {', '.join(missing)} — 먼저 ops.py configure")
    return awssig.Aws(env["OPS_AWS_REGION"], env["OPS_AWS_ACCESS_KEY_ID"], env["OPS_AWS_SECRET_ACCESS_KEY"],
                      endpoint_s3=env.get("OPS_TEST_S3_ENDPOINT"), endpoint_sns=env.get("OPS_TEST_SNS_ENDPOINT"))


def ask(prompt: str, default: str = "", secret: bool = False) -> str:
    """Visible input. For secrets the line is erased after Enter (AWS browser SSH cannot paste into hidden prompts)."""
    # prompts on stderr so stdout stays one JSON line per result
    sys.stderr.write(f"{prompt}{f' [{default}]' if default else ''}: ")
    sys.stderr.flush()
    v = sys.stdin.readline().strip()
    if secret and sys.stderr.isatty():
        sys.stderr.write("\033[1A\033[2K")
        sys.stderr.write(f"{prompt}: (받음, {len(v)}자)\n")
    elif not sys.stdin.isatty():
        sys.stderr.write("\n")
    return v or default


# 칸이 밀려 들어가는 실수(리전 칸에 버킷 이름 등)를 막는 모양 검사 — 2026-12-01 실제로 있었다
FORMATS = {
    "OPS_AWS_REGION": (re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$"), "예: ap-northeast-2"),
    "OPS_S3_BUCKET": (re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$"), "예: oreumit-backup-123456789012-ap-northeast-2 (「S3 버킷 이름:」 뒤 값만)"),
    "OPS_SNS_TOPIC_ARN": (re.compile(r"^arn:aws:sns:[a-z0-9-]+:\d{12}:[A-Za-z0-9_-]{1,256}$"), "예: arn:aws:sns:ap-northeast-2:123456789012:oreumit-ops-alerts"),
    "OPS_AWS_ACCESS_KEY_ID": (re.compile(r"^(AKIA|ASIA)[A-Z0-9]{16}$"), "AKIA 로 시작하는 20자"),
}


def ask_valid(key: str, prompt: str, default: str = "") -> str:
    pat, hint = FORMATS[key]
    for _ in range(5):
        v = ask(prompt, default)
        if not v or pat.match(v):
            return v
        sys.stderr.write(f"  형식이 맞지 않습니다 — {hint}. 다시 넣어 주세요.\n")
    raise SystemExit(f"{prompt}: 형식이 맞지 않아 멈춥니다 ({hint})")


def cmd_configure(args) -> int:
    env = read_env()
    print("AWS CloudShell 에서 deploy/ops/aws-setup.sh 가 출력한 값을 넣습니다. 각 줄의 콜론(:) 뒤 값만. 빈칸으로 Enter 하면 [기존 값]을 유지합니다.")
    keep = lambda k, d="": env.get(k, d) if FORMATS[k][0].match(env.get(k, d) or "") else ""  # noqa: E731  (잘못 들어간 기존 값은 기본값으로 내놓지 않음)
    env["OPS_AWS_REGION"] = ask_valid("OPS_AWS_REGION", "AWS 리전", keep("OPS_AWS_REGION", "ap-northeast-2") or "ap-northeast-2")
    env["OPS_S3_BUCKET"] = ask_valid("OPS_S3_BUCKET", "S3 버킷 이름", keep("OPS_S3_BUCKET"))
    env["OPS_SNS_TOPIC_ARN"] = ask_valid("OPS_SNS_TOPIC_ARN", "SNS 주제 ARN", keep("OPS_SNS_TOPIC_ARN"))
    env["OPS_AWS_ACCESS_KEY_ID"] = ask_valid("OPS_AWS_ACCESS_KEY_ID", "Access key ID", keep("OPS_AWS_ACCESS_KEY_ID"))
    sec = ask("Secret access key (붙여 넣은 줄은 지워집니다)", "", secret=True)
    if sec:
        env["OPS_AWS_SECRET_ACCESS_KEY"] = sec
    print("카카오톡 알림(선택): Kakao Developers 앱의 REST API 키와 등록한 Redirect URI. 건너뛰려면 빈칸으로 Enter.")
    env["OPS_KAKAO_REST_KEY"] = ask("Kakao REST API 키", env.get("OPS_KAKAO_REST_KEY", ""), secret=True) or env.get("OPS_KAKAO_REST_KEY", "")
    env["OPS_KAKAO_REDIRECT_URI"] = ask("Kakao Redirect URI", env.get("OPS_KAKAO_REDIRECT_URI", "https://localhost"))
    cs = ask("Kakao Client Secret (켜 두지 않았으면 빈칸)", "", secret=True)
    if cs:
        env["OPS_KAKAO_CLIENT_SECRET"] = cs
    bad = [k for k in ("OPS_S3_BUCKET", "OPS_SNS_TOPIC_ARN", "OPS_AWS_ACCESS_KEY_ID", "OPS_AWS_SECRET_ACCESS_KEY") if not env.get(k)]
    write_private(ENV_FILE, "".join(f"{k}={v}\n" for k, v in env.items() if v))
    log(kind="configured", file=str(ENV_FILE), missing=bad, kakao=bool(env.get("OPS_KAKAO_REST_KEY")))
    return 1 if bad else 0


# ── notifications ───────────────────────────────────────────
KAKAO_AUTH = os.environ.get("OPS_TEST_KAKAO_AUTH", "https://kauth.kakao.com")
KAKAO_API = os.environ.get("OPS_TEST_KAKAO_API", "https://kapi.kakao.com")


def _post_form(url: str, data: dict, headers: dict | None = None, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"{}")
        except ValueError:
            body = {}
        # error / error_code only — never the token or request
        raise RuntimeError(f"HTTP {e.code} {body.get('error_code') or body.get('code') or ''} {body.get('error') or body.get('msg') or ''}".strip()) from None


class Kakao:
    """KakaoTalk "나에게 보내기". The refresh token lasts ~2 months and Kakao issues a new one on refresh once
    less than a month is left; every refresh response is saved so the chain never lapses while alerts run."""

    def __init__(self, env: dict[str, str], path: Path = KAKAO_FILE, now=time.time):
        self.env, self.path, self.now = env, path, now

    @property
    def configured(self) -> bool:
        return bool(self.env.get("OPS_KAKAO_REST_KEY")) and self.path.exists()

    def _client(self) -> dict:
        d = {"client_id": self.env["OPS_KAKAO_REST_KEY"]}
        if self.env.get("OPS_KAKAO_CLIENT_SECRET"):
            d["client_secret"] = self.env["OPS_KAKAO_CLIENT_SECRET"]
        return d

    def authorize_url(self) -> str:
        return f"{KAKAO_AUTH}/oauth/authorize?" + urllib.parse.urlencode({
            "client_id": self.env["OPS_KAKAO_REST_KEY"], "redirect_uri": self.env.get("OPS_KAKAO_REDIRECT_URI", "https://localhost"),
            "response_type": "code", "scope": "talk_message"})

    def _save(self, tok: dict, old: dict | None = None) -> dict:
        now = self.now()
        cur = dict(old or {})
        cur["access_token"] = tok["access_token"]
        cur["access_expires_at"] = now + int(tok.get("expires_in", 0)) - 120
        if tok.get("refresh_token"):
            cur["refresh_token"] = tok["refresh_token"]
            cur["refresh_expires_at"] = now + int(tok.get("refresh_token_expires_in", 0))
        write_private(self.path, json.dumps(cur))
        return cur

    def exchange_code(self, code: str) -> dict:
        tok = _post_form(f"{KAKAO_AUTH}/oauth/token", {"grant_type": "authorization_code", "redirect_uri": self.env.get("OPS_KAKAO_REDIRECT_URI", "https://localhost"),
                                                      "code": code, **self._client()})
        return self._save(tok)

    def token(self) -> str:
        cur = json.loads(self.path.read_text())
        if cur.get("access_expires_at", 0) > self.now() and cur.get("access_token"):
            return cur["access_token"]
        tok = _post_form(f"{KAKAO_AUTH}/oauth/token", {"grant_type": "refresh_token", "refresh_token": cur["refresh_token"], **self._client()})
        return self._save(tok, cur)["access_token"]

    def refresh_days_left(self) -> float | None:
        try:
            cur = json.loads(self.path.read_text())
            return (cur.get("refresh_expires_at", 0) - self.now()) / 86400
        except (OSError, ValueError):
            return None

    def send(self, text: str, link: str = "https://www.oreumit.com") -> dict:
        tmpl = {"object_type": "text", "text": text[:200], "link": {"web_url": link, "mobile_web_url": link}, "button_title": "열기"}
        return _post_form(f"{KAKAO_API}/v2/api/talk/memo/default/send", {"template_object": json.dumps(tmpl, ensure_ascii=False)},
                          {"Authorization": f"Bearer {self.token()}"})


def notify(env: dict[str, str], subject: str, body: str, short: str, channels=("email", "kakao")) -> dict:
    """Send to every configured channel; a failing channel is reported through the others."""
    out: dict[str, str] = {}
    host = socket.gethostname()
    full = f"{body}\n\n시각 {kst()} · 서버 {host}"
    if "email" in channels and env.get("OPS_SNS_TOPIC_ARN"):
        try:
            aws_client(env).sns_publish(env["OPS_SNS_TOPIC_ARN"], f"[오름잇 서버] {subject}", full)
            out["email"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["email"] = f"fail {e}"[:160]
    kk = Kakao(env)
    if "kakao" in channels and kk.configured:
        try:
            kk.send(f"[오름잇 서버] {short}\n{kst()}")
            out["kakao"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["kakao"] = f"fail {e}"[:160]
    return out


def cmd_notify_test(args) -> int:
    env = read_env()
    r = notify(env, "알림 시험", "알림 시험입니다. 이 메일이 보이면 이메일 알림이 동작합니다.", "알림 시험입니다 — 카카오톡 알림 동작")
    log(kind="notify-test", result=r)
    return 0 if r and all(v == "ok" for v in r.values()) else 1


def cmd_kakao_auth(args) -> int:
    env = read_env()
    if not env.get("OPS_KAKAO_REST_KEY"):
        raise SystemExit("OPS_KAKAO_REST_KEY 가 없습니다 — 먼저 ops.py configure")
    kk = Kakao(env)
    print("1) 아래 주소를 휴대폰이나 PC 브라우저에서 열고 카카오 계정으로 로그인·동의합니다.")
    print("   " + kk.authorize_url())
    print("2) 이동한 주소(접속 오류 화면이어도 됩니다)의 code= 뒤 값을 복사해 붙여 넣습니다. 한 번만, 몇 분 안에 써야 합니다.")
    raw = ask("code 또는 이동한 전체 주소", secret=True)
    code = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query).get("code", [raw])[0] if "code=" in raw else raw
    kk.exchange_code(code.strip())
    kk.send(f"[오름잇 서버] 카카오톡 알림이 연결됐습니다\n{kst()}")
    log(kind="kakao-connected", refreshDaysLeft=round(kk.refresh_days_left() or 0, 1))
    return 0


# ── docker helpers ──────────────────────────────────────────
def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, **kw)


def container(project: str, service: str) -> str | None:
    r = run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}", "--filter", f"label=com.docker.compose.service={service}",
             "--filter", "label=com.docker.compose.oneoff=False", "--format", "{{.Names}}"], capture_output=True, text=True)
    names = [n for n in r.stdout.split() if n]
    return names[0] if names else None


def exec_to_file(name: str, shell: str, dest: Path, compress: bool) -> int:
    """docker exec <name> sh -c <shell> → dest (gzip if compress). Returns bytes written."""
    with subprocess.Popen(["docker", "exec", name, "sh", "-eu", "-c", shell], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        opener = gzip.open(dest, "wb", compresslevel=6) if compress else open(dest, "wb")
        with opener as out:
            shutil.copyfileobj(p.stdout, out, 1 << 20)
        err = p.stderr.read().decode("utf-8", "replace")
        if p.wait() != 0:
            raise RuntimeError(f"{name}: exit {p.returncode} {err.strip()[-300:]}")
    return dest.stat().st_size


# ── backup ──────────────────────────────────────────────────
DUMPALL = 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dumpall -h 127.0.0.1 -U "$POSTGRES_USER" --clean --if-exists'
SQLITE_BACKUP = ("node -e \"const {DatabaseSync,backup}=require('node:sqlite');"
                 "const db=new DatabaseSync(process.env.GATEWAY_STATE_PATH||'/app/state/gateway.sqlite');"
                 "backup(db,'/tmp/ops-backup.sqlite').then(()=>{db.close()}).catch(e=>{console.error(e.message);process.exit(1)})\""
                 " && cat /tmp/ops-backup.sqlite && rm -f /tmp/ops-backup.sqlite")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1 << 20), b""):
            h.update(c)
    return h.hexdigest()


def collect_parts(tmp: Path, only: str | None) -> list[dict]:
    """Each part is a file in tmp. Missing optional services are recorded, not fatal; DB dumps are required."""
    parts: list[dict] = []

    def add(name: str, fn, required: bool):
        t = time.time()
        try:
            size = fn(tmp / name)
            parts.append({"name": name, "bytes": size, "sec": round(time.time() - t, 1)})
        except Exception as e:  # noqa: BLE001
            if required:
                raise
            parts.append({"name": name, "skipped": str(e)[:200]})

    def pg(project: str, service: str):
        def f(dest: Path) -> int:
            name = container(project, service)
            if not name:
                raise RuntimeError(f"{project}/{service} 컨테이너가 없습니다")
            return exec_to_file(name, DUMPALL, dest, compress=True)
        return f

    def gateway(dest: Path) -> int:
        name = container("oreumit-bootstrap", "agent-gateway")
        if not name:
            raise RuntimeError("agent-gateway 컨테이너가 없습니다")
        return exec_to_file(name, SQLITE_BACKUP, dest, compress=True)

    def langflow_data(dest: Path) -> int:
        name = container("oreumit-bootstrap", "langflow")
        if not name:
            raise RuntimeError("langflow 컨테이너가 없습니다")
        with open(dest, "wb") as out:
            p = run(["docker", "cp", f"{name}:/app/data", "-"], stdout=out, stderr=subprocess.PIPE)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.decode()[-200:])
        return dest.stat().st_size

    def local_config(dest: Path) -> int:
        with tarfile.open(dest, "w:gz") as t:
            for p in sorted(LOCAL.iterdir()):
                if p.name.endswith(".tmp"):
                    continue
                t.add(p, arcname=f".local/{p.name}")
        return dest.stat().st_size

    add("langflow-db.sql.gz", pg("oreumit-bootstrap", "langflow-db"), True)
    add("gateway-state.sqlite.gz", gateway, False)
    add("local-config.tar.gz", local_config, True)
    if only != "langflow":
        add("postgres.sql.gz", pg("oreumit-bootstrap", "postgres"), True)
        add("langflow-data.tar", langflow_data, False)
    return parts


def git_head() -> str | None:
    r = run(["git", "-C", str(DEPLOY.parent), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() or None


def encrypt(src: Path, dest: Path, public_key: Path) -> None:
    with tempfile.TemporaryDirectory() as home:
        r = run(["gpg", "--batch", "--quiet", "--homedir", home, "--trust-model", "always", "--compress-algo", "none",
                 "--recipient-file", str(public_key), "--output", str(dest), "--encrypt", str(src)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("gpg: " + r.stderr.strip()[-300:])


def backup_once(env: dict[str, str], label: str, reason: str | None, only: str | None, upload=True, now: datetime | None = None,
                collect=collect_parts) -> dict:
    if not PUBLIC_KEY.exists():
        raise SystemExit(f"{PUBLIC_KEY} 가 없습니다 — 먼저 ops.py keygen")
    t0 = time.time()
    now = now or datetime.now(KST)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    WORK.mkdir(parents=True, exist_ok=True)
    os.chmod(WORK, 0o700)
    tmp = Path(tempfile.mkdtemp(prefix=f"tmp-{stamp}-", dir=WORK))
    try:
        parts = collect(tmp, only)
        for p in parts:
            if "bytes" in p:
                p["sha256"] = sha256(tmp / p["name"])
        manifest = {"createdAt": now.isoformat(), "label": label, "reason": reason, "only": only, "host": socket.gethostname(),
                    "repoHead": git_head(), "parts": parts, "format": 1}
        (tmp / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1))
        plain = tmp / "bundle.tar"
        with tarfile.open(plain, "w") as t:
            for p in ["manifest.json"] + [p["name"] for p in parts if "bytes" in p]:
                t.add(tmp / p, arcname=p)
        name = f"oreumit-{stamp}-{label}{'-' + only if only else ''}.tar.gpg"
        enc = WORK / name
        encrypt(plain, enc, PUBLIC_KEY)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    result = {"file": str(enc), "bytes": enc.stat().st_size, "parts": [{k: v for k, v in p.items() if k != "sha256"} for p in parts]}
    if upload:
        client, bucket = aws_client(env), env.get("OPS_S3_BUCKET")
        if not bucket:
            raise SystemExit("OPS_S3_BUCKET 이 없습니다")
        prefix = "pre-change" if label == "pre-change" else "daily"
        keys = [f"{prefix}/{now:%Y/%m}/{name}"]
        if label != "pre-change" and now.weekday() == 6:  # Sunday → also kept longer
            keys.append(f"weekly/{now:%Y}/{name}")
        result["uploaded"] = []
        for key in keys:
            r = client.put_object(bucket, key, str(enc))
            result["uploaded"].append({"key": key, "status": r["status"]})
    # keep only the newest few encrypted bundles locally (restore without downloading)
    olds = sorted(WORK.glob("oreumit-*.tar.gpg"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in olds[KEEP_LOCAL:]:
        p.unlink(missing_ok=True)
    result["sec"] = round(time.time() - t0, 1)
    return result


def record_backup(ok: bool, detail: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "backup.json"
    cur = json.loads(path.read_text()) if path.exists() else {}
    cur["lastAttempt"] = time.time()
    cur["lastOk"] = cur.get("lastOk") if not ok else time.time()
    cur["lastError"] = None if ok else detail.get("error")
    cur["last"] = detail
    write_private(path, json.dumps(cur, ensure_ascii=False))


def cmd_backup(args) -> int:
    env = read_env()
    label = args.label
    try:
        r = backup_once(env, label, args.reason, args.only, upload=not args.no_upload)
    except (Exception, SystemExit) as e:  # noqa: BLE001
        err = str(e)[:300]
        if label != "pre-change":
            record_backup(False, {"error": err})
        log(kind="backup", label=label, ok=False, error=err)
        return 1
    if label != "pre-change":
        record_backup(True, r)
    log(kind="backup", label=label, ok=True, **r)
    return 0


# ── key pair ────────────────────────────────────────────────
def cmd_keygen(args) -> int:
    env = read_env()
    if PUBLIC_KEY.exists() and not args.force:
        raise SystemExit(f"{PUBLIC_KEY} 가 이미 있습니다. 새로 만들면 이전 백업은 이전 키로만 풀립니다 (--force)")
    client, bucket = aws_client(env), env.get("OPS_S3_BUCKET")
    print("백업 복호화 암호를 정합니다. 복원할 때만 필요하고 서버에는 저장하지 않습니다. 비밀번호 관리자에 적어 두세요 (12자 이상).")
    if args.visible:
        p1 = ask("암호", secret=True)
        p2 = ask("암호 한 번 더", secret=True)
    else:
        p1 = getpass.getpass("암호(입력이 보이지 않습니다): ")
        p2 = getpass.getpass("암호 한 번 더: ")
    if p1 != p2 or len(p1) < 12:
        raise SystemExit("두 입력이 다르거나 12자보다 짧습니다. 붙여 넣기가 안 되면 --visible")
    with tempfile.TemporaryDirectory() as home:
        os.chmod(home, 0o700)
        g = ["gpg", "--batch", "--quiet", "--homedir", home, "--pinentry-mode", "loopback", "--passphrase-fd", "0"]
        r = run(g + ["--quick-gen-key", "oreumit-backup <backup@oreumit.invalid>", "default", "default", "never"], input=p1, text=True, capture_output=True)
        if r.returncode != 0:
            raise SystemExit("gpg 키 생성 실패: " + r.stderr[-300:])
        fpr = run(["gpg", "--homedir", home, "--with-colons", "--list-keys"], capture_output=True, text=True).stdout
        fpr = next(l.split(":")[9] for l in fpr.splitlines() if l.startswith("fpr:"))
        pub = run(["gpg", "--homedir", home, "--armor", "--export", fpr], capture_output=True, text=True).stdout
        sec_path = Path(home) / "private.asc"
        r = run(g + ["--armor", "--output", str(sec_path), "--export-secret-keys", fpr], input=p1, text=True, capture_output=True)
        if r.returncode != 0 or not sec_path.exists():
            raise SystemExit("개인 키 내보내기 실패: " + r.stderr[-300:])
        key = f"keys/oreumit-backup-{fpr[-16:]}.asc"
        try:
            up = client.put_object(bucket, key, str(sec_path), "application/pgp-keys")
        except awssig.AwsError as e:
            hint = ("버킷 이름·리전이 맞는지 확인하세요 (sudo python3 deploy/ops/ops.py configure)" if e.status in (0, 301, 404) or e.detail in ("PermanentRedirect", "NoSuchBucket")
                    else "Access key · Secret 이 맞는지 확인하세요" if e.status == 403 else "")
            raise SystemExit(f"S3 업로드 실패 ({e}). {hint} — 서버에는 아무것도 저장하지 않았습니다") from None
    write_private(PUBLIC_KEY, pub)
    log(kind="keygen", fingerprint=fpr, publicKey=str(PUBLIC_KEY), privateKeyS3=f"s3://{bucket}/{key}", uploadStatus=up["status"],
        note="개인 키는 암호로 잠긴 채 S3 에만 있습니다. 서버에는 공개 키만 남았습니다")
    return 0


# ── monitor ─────────────────────────────────────────────────
def psql(name: str, *sql: str) -> str:
    """One -c per statement (a single -c with several statements returns only the last result)."""
    cs = " ".join(f'-c "${i + 1}"' for i in range(len(sql)))
    r = run(["docker", "exec", name, "sh", "-eu", "-c",
             f'PGPASSWORD="$POSTGRES_PASSWORD" psql -X -q -t -A -h 127.0.0.1 -U "$POSTGRES_USER" -d jeju_sandbox {cs}', "psql", *sql],
            capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-200:])
    return r.stdout.strip()


def last_log(name: str) -> str:
    r = run(["docker", "logs", "--tail", "1", name], capture_output=True, text=True, timeout=15)
    line = (r.stdout or r.stderr).strip().splitlines()[-1:] or [""]
    return re.sub(r"(authKey|key|secret|token)=\S+", r"\1=…", line[0])[:200]


def gather() -> dict:
    """Facts only; judged by evaluate(). Every probe failure becomes a fact, never an exception."""
    facts: dict = {"containers": [], "probes": {}}
    for proj in PROJECTS:
        r = run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={proj}", "--filter", "label=com.docker.compose.oneoff=False",
                 "--format", "{{.Names}}"], capture_output=True, text=True)
        for name in r.stdout.split():
            i = run(["docker", "inspect", "--format",
                     "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{index .Config.Labels \"com.docker.compose.service\"}}", name],
                    capture_output=True, text=True)
            st, health, restarts, svc = (i.stdout.strip().split("|") + ["", "", "0", ""])[:4]
            facts["containers"].append({"name": name, "project": proj, "service": svc, "status": st, "health": health,
                                        "restarts": int(restarts or 0)})
    svc = {c["service"] for c in facts["containers"] if c["project"] == "oreumit-weather" and c["status"] == "running"}
    pg = container("oreumit-bootstrap", "postgres")
    if pg and svc & {"weather-collector", "weather-radar"}:
        try:
            a, b = psql(pg, "select coalesce(extract(epoch from now()-max(tm))::int,-1) from weather.aws_minute where tm > now()-interval '2 days'",
                        "select coalesce(extract(epoch from now()-max(fetched_at))::int,-1) from weather.radar_frame where fetched_at > now()-interval '2 days'").split("\n")[:2]
            if "weather-collector" in svc:
                facts["probes"]["minuteAge"] = int(a)
            if "weather-radar" in svc:
                facts["probes"]["radarAge"] = int(b)
        except Exception as e:  # noqa: BLE001
            facts["probes"]["weatherError"] = str(e)[:200]
    du = shutil.disk_usage("/")
    facts["disk"] = {"usedRatio": round(du.used / du.total, 3), "freeGb": round(du.free / 1e9, 1)}
    try:
        mem = dict(l.split(":", 1) for l in Path("/proc/meminfo").read_text().splitlines() if ":" in l)
        facts["memAvailableKb"] = int(mem["MemAvailable"].split()[0])
    except (OSError, KeyError, ValueError):
        pass
    b = STATE / "backup.json"
    facts["backup"] = json.loads(b.read_text()) if b.exists() else None
    facts["backupTimer"] = (STATE / "timers-installed").exists()
    return facts


def _tail(logs, name: str | None) -> str:
    line = logs(name) if name else ""
    return f" (마지막 로그: {line})" if line else ""


def evaluate(facts: dict, now: float, logs=last_log) -> dict[str, str]:
    """Problem key → Korean description. Keys stay stable across passes so state changes are detectable."""
    probs: dict[str, str] = {}
    for c in facts["containers"]:
        if c["status"] != "running":
            probs[f"container:{c['name']}"] = f"컨테이너 {c['service'] or c['name']} 가 {c['status']} 상태"
        elif c["health"] == "unhealthy":
            probs[f"container:{c['name']}"] = f"컨테이너 {c['service'] or c['name']} 상태 검사 실패(unhealthy)"
    names = {c["service"]: c["name"] for c in facts["containers"]}
    p = facts["probes"]
    if "weatherError" in p:
        probs["weather:db"] = f"날씨 DB 조회 실패: {p['weatherError']}"
    if p.get("minuteAge") is not None and (p["minuteAge"] < 0 or p["minuteAge"] > MINUTE_STALE):
        age = "기록 없음" if p["minuteAge"] < 0 else f"{p['minuteAge'] // 60}분째"
        probs["weather:minute"] = f"기상청 매분 관측이 {age} 들어오지 않음{_tail(logs, names.get('weather-collector'))}"
    if p.get("radarAge") is not None and (p["radarAge"] < 0 or p["radarAge"] > RADAR_STALE):
        age = "기록 없음" if p["radarAge"] < 0 else f"{p['radarAge'] // 60}분째"
        probs["weather:radar"] = f"레이더 자료가 {age} 들어오지 않음{_tail(logs, names.get('weather-radar'))}"
    if facts["disk"]["usedRatio"] >= DISK_RATIO:
        probs["disk"] = f"디스크 사용 {facts['disk']['usedRatio']:.0%} (남은 {facts['disk']['freeGb']} GB)"
    if facts.get("memAvailableKb") is not None and facts["memAvailableKb"] < MEM_MIN_KB:
        probs["memory"] = f"남은 메모리 {facts['memAvailableKb'] // 1024} MB"
    b = facts.get("backup")
    if facts.get("backupTimer"):
        if not b or not b.get("lastOk"):
            if b and b.get("lastError"):
                probs["backup"] = f"백업 실패: {b['lastError']}"
        elif b.get("lastError") and b.get("lastAttempt", 0) > b["lastOk"]:
            probs["backup"] = f"백업 실패: {b['lastError']}"
        elif now - b["lastOk"] > BACKUP_STALE:
            probs["backup"] = f"마지막 성공 백업이 {int((now - b['lastOk']) // 3600)}시간 전"
    return probs


def monitor_pass(env: dict[str, str], facts: dict, now: float, send=notify, logs=last_log) -> dict:
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "monitor.json"
    st = json.loads(path.read_text()) if path.exists() else {}
    seen: dict = st.get("seen", {})        # key → consecutive passes observed
    active: dict = st.get("active", {})    # key → {since, text} (already alerted)
    restarts: dict = st.get("restarts", {})
    probs = evaluate(facts, now, logs)
    events: list[str] = []
    for c in facts["containers"]:
        prev = restarts.get(c["name"])
        if prev is not None and c["restarts"] > prev:
            events.append(f"컨테이너 {c['service'] or c['name']} 가 다시 시작됨 (누적 {c['restarts']}회)")
        restarts[c["name"]] = c["restarts"]
    for k in list(restarts):
        if k not in {c["name"] for c in facts["containers"]}:
            restarts.pop(k)
    seen = {k: seen.get(k, 0) + 1 for k in probs}
    new = {k: probs[k] for k in probs if seen[k] >= 2 and k not in active}
    gone = {k: active[k]["text"] for k in list(active) if k not in probs}
    for k in gone:
        active.pop(k)
    for k, v in new.items():
        active[k] = {"since": now, "text": v}
    sent = None
    # Kakao refresh token health: a reminder well before it lapses (re-run kakao-auth)
    kk = Kakao(env)
    days = kk.refresh_days_left() if kk.configured else None
    if days is not None and days < 14 and st.get("kakaoWarned", 0) < now - 86400:
        events.append(f"카카오 알림 토큰이 {max(days, 0):.0f}일 뒤 만료 — 서버에서 ops.py kakao-auth 를 다시 실행하세요")
        st["kakaoWarned"] = now
    if new or gone or events:
        lines = []
        if new:
            lines += ["문제 발생:"] + [f"- {v}" for v in new.values()]
        if events:
            lines += ["알림:"] + [f"- {v}" for v in events]
        if gone:
            lines += ["해결됨:"] + [f"- {v}" for v in gone.values()]
        if active and not new:
            lines += ["계속되는 문제:"] + [f"- {v['text']}" for k, v in active.items() if k not in new]
        subject = f"문제 {len(new)}건 발생" if new else ("해결됨" if gone and not events else "알림")
        short = "; ".join(list(new.values())[:2] + events[:1] + [f"해결: {v}" for v in list(gone.values())[:1]])
        sent = send(env, subject, "\n".join(lines), short)
    # daily summary (proves the alert path itself still works)
    today = datetime.fromtimestamp(now, KST)
    want = env.get("OPS_DAILY_SUMMARY", "kakao")
    if want != "off" and today.hour >= 9 and st.get("dailyDate") != today.strftime("%Y-%m-%d"):
        running = sum(1 for c in facts["containers"] if c["status"] == "running")
        b = facts.get("backup") or {}
        last = kst(b["lastOk"]) if b.get("lastOk") else "없음"
        text = f"매일 점검: 컨테이너 {running}/{len(facts['containers'])} 실행 · 문제 {len(active)}건 · 마지막 백업 {last} · 디스크 {facts['disk']['usedRatio']:.0%}"
        send(env, "매일 점검", text, text, channels=("kakao",) if want == "kakao" else ("email",) if want == "email" else ("email", "kakao"))
        st["dailyDate"] = today.strftime("%Y-%m-%d")
    st.update(seen=seen, active=active, restarts=restarts, lastRun=now)
    write_private(path, json.dumps(st, ensure_ascii=False))
    return {"problems": probs, "new": list(new), "resolved": list(gone), "events": events, "sent": sent}


def cmd_monitor(args) -> int:
    env = read_env()
    r = monitor_pass(env, gather(), time.time())
    log(kind="monitor", **{k: v for k, v in r.items() if v})
    return 0


def cmd_status(args) -> int:
    f = gather()
    b = f.get("backup") or {}
    log(kind="status", containers=[f"{c['service']}:{c['status']}{'/' + c['health'] if c['health'] else ''}" for c in f["containers"]],
        probes=f["probes"], disk=f["disk"], backupLastOk=kst(b["lastOk"]) if b.get("lastOk") else None,
        problems=evaluate(f, time.time()), kakaoRefreshDaysLeft=Kakao(read_env()).refresh_days_left())
    return 0


# ── restore ─────────────────────────────────────────────────
def cmd_restore_fetch(args) -> int:
    dest_dir = WORK / "restore"
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = Path(urllib.parse.urlparse(args.url).path).name or "download"
    dest = dest_dir / name
    with urllib.request.urlopen(args.url, timeout=600) as r, open(dest, "wb") as out:
        shutil.copyfileobj(r, out, 1 << 20)
    log(kind="restore-fetch", file=str(dest), bytes=dest.stat().st_size)
    return 0


def decrypt(file: Path, key: Path, out_dir: Path, passphrase: str) -> Path:
    with tempfile.TemporaryDirectory() as home:
        os.chmod(home, 0o700)
        g = ["gpg", "--batch", "--quiet", "--homedir", home, "--pinentry-mode", "loopback", "--passphrase-fd", "0"]
        r = run(g + ["--import", str(key)], input=passphrase, text=True, capture_output=True)
        if r.returncode != 0:
            raise SystemExit("개인 키 가져오기 실패: " + r.stderr[-200:])
        plain = out_dir / "bundle.tar"
        r = run(g + ["--output", str(plain), "--decrypt", str(file)], input=passphrase, text=True, capture_output=True)
        if r.returncode != 0:
            raise SystemExit("복호화 실패(암호 또는 키가 다름): " + r.stderr[-200:])
    return plain


def verify_bundle(plain: Path, out_dir: Path) -> dict:
    with tarfile.open(plain) as t:
        t.extractall(out_dir, filter="data")
    m = json.loads((out_dir / "manifest.json").read_text())
    bad = [p["name"] for p in m["parts"] if "bytes" in p and sha256(out_dir / p["name"]) != p["sha256"]]
    if bad:
        raise SystemExit(f"체크섬 불일치: {bad}")
    return m


DRILL_COUNTS = {
    "jeju_sandbox": "select 'aws_minute', count(*) from weather.aws_minute union all select 'radar_frame', count(*) from weather.radar_frame",
    "langflow": "select 'flow', count(*) from flow union all select 'message', count(*) from message",
}


def cmd_restore_drill(args) -> int:
    file, key = Path(args.file), Path(args.key)
    passphrase = ask("백업 암호", secret=True) if args.visible else getpass.getpass("백업 암호: ")
    out_dir = Path(tempfile.mkdtemp(prefix="drill-", dir=WORK))
    os.chmod(out_dir, 0o700)
    name = f"oreumit-restore-drill-{secrets.token_hex(3)}"
    report: dict = {"file": file.name}
    try:
        m = verify_bundle(decrypt(file, key, out_dir, passphrase), out_dir)
        report.update(createdAt=m["createdAt"], label=m["label"], repoHead=m.get("repoHead"), checksums="ok",
                      parts=[p["name"] for p in m["parts"] if "bytes" in p])
        if (out_dir / "gateway-state.sqlite.gz").exists():
            import sqlite3
            db = out_dir / "gateway.sqlite"
            with gzip.open(out_dir / "gateway-state.sqlite.gz") as src, open(db, "wb") as dst:
                shutil.copyfileobj(src, dst)
            report["gatewaySqlite"] = sqlite3.connect(db).execute("pragma integrity_check").fetchone()[0]
        with tarfile.open(out_dir / "local-config.tar.gz") as t:
            report["localConfigFiles"] = len(t.getnames())
        src = container("oreumit-bootstrap", "postgres")
        image = run(["docker", "inspect", "--format", "{{.Config.Image}}", src], capture_output=True, text=True).stdout.strip() if src else ""
        if not image:
            raise SystemExit("postgres 이미지를 찾지 못했습니다 (oreumit-bootstrap postgres 컨테이너)")
        # Throwaway instance: no network, random password, removed in finally
        r = run(["docker", "run", "-d", "--rm", "--name", name, "--network", "none", "--memory", "1g",
                 "-e", f"POSTGRES_PASSWORD={secrets.token_hex(16)}", image], capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit("임시 DB 시작 실패: " + r.stderr[-200:])
        for _ in range(60):
            if run(["docker", "exec", name, "pg_isready", "-U", "postgres", "-q"]).returncode == 0:
                break
            time.sleep(2)
        time.sleep(2)
        loads = {}
        for dump in ("postgres.sql.gz", "langflow-db.sql.gz"):
            if not (out_dir / dump).exists():
                continue
            # raw .gz on stdin, decompressed inside the container (a GzipFile has no fd of its own)
            with open(out_dir / dump, "rb") as src_f:
                p = subprocess.run(["docker", "exec", "-i", name, "sh", "-c", "gunzip -c | psql -X -q -U postgres -d postgres"],
                                   stdin=src_f, capture_output=True)
            err = p.stderr.decode("utf-8", "replace")
            loads[dump] = {"exit": p.returncode, "errors": err.count("ERROR:"), "firstError": next((l for l in err.splitlines() if "ERROR:" in l), None)}
        report["load"] = loads
        counts = {}
        for db, sql in DRILL_COUNTS.items():
            r = run(["docker", "exec", name, "psql", "-X", "-t", "-A", "-F", "=", "-U", "postgres", "-d", db, "-c", sql], capture_output=True, text=True)
            counts[db] = dict(l.split("=", 1) for l in r.stdout.split() if "=" in l) if r.returncode == 0 else f"fail {r.stderr.strip()[-120:]}"
        report["counts"] = counts
    finally:
        run(["docker", "rm", "-f", name], capture_output=True)
        if args.keep:
            report["keptPlaintext"] = str(out_dir)
        else:
            shutil.rmtree(out_dir, ignore_errors=True)
    log(kind="restore-drill", **report)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("configure")
    k = sub.add_parser("keygen")
    k.add_argument("--force", action="store_true")
    k.add_argument("--visible", action="store_true")
    sub.add_parser("kakao-auth")
    sub.add_parser("notify-test")
    b = sub.add_parser("backup")
    b.add_argument("--label", default="auto", choices=["auto", "daily", "pre-change"])
    b.add_argument("--reason")
    b.add_argument("--only", choices=["langflow"])
    b.add_argument("--no-upload", action="store_true")
    sub.add_parser("monitor")
    sub.add_parser("status")
    f = sub.add_parser("restore-fetch")
    f.add_argument("--url", required=True)
    d = sub.add_parser("restore-drill")
    d.add_argument("--file", required=True)
    d.add_argument("--key", required=True)
    d.add_argument("--visible", action="store_true")
    d.add_argument("--keep", action="store_true", help="복호화한 원본을 남김(비밀 포함, 확인 뒤 직접 지우세요)")
    args = ap.parse_args(argv)
    fn = {"configure": cmd_configure, "keygen": cmd_keygen, "kakao-auth": cmd_kakao_auth, "notify-test": cmd_notify_test,
          "backup": cmd_backup, "monitor": cmd_monitor, "status": cmd_status, "restore-fetch": cmd_restore_fetch,
          "restore-drill": cmd_restore_drill}[args.cmd]
    if args.cmd in ("backup", "monitor", "keygen", "restore-drill") and hasattr(os, "geteuid") and os.geteuid() != 0 and not os.environ.get("OPS_ALLOW_NONROOT"):
        raise SystemExit("root 로 실행하세요 (sudo)")
    return fn(args)


if __name__ == "__main__":
    sys.exit(main())
