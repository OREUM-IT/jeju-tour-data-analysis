#!/usr/bin/env bash
# Real Docker end-to-end for deploy/ops: containers carrying the same compose labels as the server,
# backup → (fake) S3 → restore drill into a throwaway PostgreSQL → monitor alerts. No AWS, no Kakao.
#   bash deploy/tests/ops-docker-e2e.sh      (needs docker, gpg, python3; run with sudo where docker needs it)
set -euo pipefail
cd "$(dirname "$0")/.."
D="$(pwd)"
W="$(mktemp -d)"
S="e2e$RANDOM"
PORT=$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1])')
# Same pinned images the server runs (postgres service, agent-gateway base)
PG_IMAGE=${OPS_E2E_PG_IMAGE:-$(grep -o 'pgvector/pgvector:pg17@sha256:[0-9a-f]*' postgres/Dockerfile)}
NODE_IMAGE=${OPS_E2E_NODE_IMAGE:-$(grep -o 'node:[^ ]*@sha256:[0-9a-f]*' ../services/agent-gateway/Dockerfile)}
pids=()
cleanup() {
  docker rm -f "$S-langflow-db" "$S-postgres" "$S-gateway" "$S-langflow" "$S-collector" "$S-radar" >/dev/null 2>&1 || true
  docker ps -aq --filter name=oreumit-restore-drill | xargs -r docker rm -f >/dev/null 2>&1 || true
  for p in "${pids[@]}"; do kill "$p" 2>/dev/null || true; done
  rm -rf "$W"
}
trap cleanup EXIT
lab() { printf -- '--label com.docker.compose.project=%s --label com.docker.compose.service=%s --label com.docker.compose.oneoff=False' "$1" "$2"; }
step() { printf '\n== %s\n' "$*"; }

python3 tests/ops_fake_services.py "$W/fake" "$PORT" & pids+=($!)
export OPS_LOCAL_DIR="$W/local" OPS_STATE_DIR="$W/state" OPS_WORK_DIR="$W/work" OPS_ALLOW_NONROOT=1 \
  OPS_TEST_KAKAO_AUTH="http://127.0.0.1:$PORT" OPS_TEST_KAKAO_API="http://127.0.0.1:$PORT"
mkdir -p "$OPS_LOCAL_DIR"
cat > "$OPS_LOCAL_DIR/ops.env" <<ENV
OPS_AWS_REGION=ap-northeast-2
OPS_AWS_ACCESS_KEY_ID=AKIDEXAMPLE
OPS_AWS_SECRET_ACCESS_KEY=$(python3 -c 'import secrets;print(secrets.token_hex(20))')
OPS_S3_BUCKET=e2e-bucket
OPS_SNS_TOPIC_ARN=arn:aws:sns:ap-northeast-2:000000000000:oreumit-ops-alerts
OPS_TEST_S3_ENDPOINT=http://127.0.0.1:$PORT
OPS_TEST_SNS_ENDPOINT=http://127.0.0.1:$PORT
OPS_KAKAO_REST_KEY=e2e-rest
OPS_KAKAO_REDIRECT_URI=https://localhost
OPS_DAILY_SUMMARY=off
ENV
echo 'other=1' > "$OPS_LOCAL_DIR/gateway.env"

step "containers with the server's compose labels"
docker run -d --name "$S-langflow-db" $(lab oreumit-bootstrap langflow-db) -e POSTGRES_USER=langflow_admin -e POSTGRES_PASSWORD=lf-e2e-pw "$PG_IMAGE" >/dev/null
docker run -d --name "$S-postgres" $(lab oreumit-bootstrap postgres) -e POSTGRES_USER=bootstrap_admin -e POSTGRES_PASSWORD=pg-e2e-pw -e POSTGRES_DB=jeju_sandbox "$PG_IMAGE" >/dev/null
docker run -d --name "$S-gateway" $(lab oreumit-bootstrap agent-gateway) "$NODE_IMAGE" sh -c \
  "mkdir -p /app/state && node -e \"const {DatabaseSync}=require('node:sqlite');const d=new DatabaseSync('/app/state/gateway.sqlite');d.exec('PRAGMA journal_mode=WAL;create table usage(k int primary key, n int);insert into usage values (1,1),(2,2)');\" && sleep 3600" >/dev/null
docker run -d --name "$S-langflow" $(lab oreumit-bootstrap langflow) "$NODE_IMAGE" sh -c 'mkdir -p /app/data/langflow && echo e2e > /app/data/langflow/secret_key && sleep 3600' >/dev/null
docker run -d --name "$S-collector" $(lab oreumit-weather weather-collector) "$NODE_IMAGE" sleep 3600 >/dev/null
docker run -d --name "$S-radar" $(lab oreumit-weather weather-radar) "$NODE_IMAGE" sleep 3600 >/dev/null
for c in langflow-db postgres; do
  for _ in $(seq 1 60); do docker exec "$S-$c" pg_isready -q -h 127.0.0.1 2>/dev/null && break; sleep 1; done
done
sleep 2
pgx() { docker exec -i "$S-$1" sh -eu -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U "$POSTGRES_USER" -d "$0"' "$2"; }
echo 'create database langflow' | pgx langflow-db postgres
printf '%s\n' 'create table flow(id int primary key, name text);' "insert into flow values (1,'gateway'),(2,'overtourism');" \
  'create table message(id int primary key);' 'insert into message select generate_series(1,5);' | pgx langflow-db langflow
pgx postgres jeju_sandbox < weather/schema.sql
printf '%s\n' "insert into weather.aws_minute (stn, tm) select 184, date_trunc('minute', now()) - make_interval(mins => g) from generate_series(0,2) g;" \
  "insert into weather.radar_frame (tm, acc, i0, j0, nx, ny, data, nodata, wet, max_mm100) values (date_trunc('hour', now()), 60, 1144, 614, 1, 1, '\\x00', 0, 0, 0);" | pgx postgres jeju_sandbox

step "keygen (passphrase via visible input), Kakao connect, notify test"
PASS='e2e passphrase long'
printf '%s\n%s\n' "$PASS" "$PASS" | python3 ops/ops.py keygen --visible | tail -1
python3 - <<PY
import sys; sys.path.insert(0, 'ops'); import ops
ops.Kakao(ops.read_env()).exchange_code('good-code')
PY
python3 ops/ops.py notify-test | tail -1

step "pre-change hook (as the apply helpers call it)"
( source ops/pre-change.sh; OPS_PY=ops/ops.py ops_pre_change_backup 'e2e pre-change' ) | tail -1

step "full backup"
python3 ops/ops.py backup --label daily | tail -1

step "restore drill from what reached the fake S3"
bundle=$(find "$W/fake/s3/daily" -name '*.tar.gpg' | head -1)
key=$(find "$W/fake/s3/keys" -name '*.asc' | head -1)
printf '%s\n' "$PASS" | python3 ops/ops.py restore-drill --file "$bundle" --key "$key" --visible | tail -1 > "$W/drill.json"
cat "$W/drill.json"

step "monitor: healthy, then radar stale + collector stopped"
python3 ops/ops.py monitor | tail -1
echo "update weather.radar_frame set fetched_at = now() - interval '2 hours';" | pgx postgres jeju_sandbox
docker stop -t 1 "$S-collector" >/dev/null
python3 ops/ops.py monitor | tail -1
python3 ops/ops.py monitor | tail -1 > "$W/mon2.json"
cat "$W/mon2.json"
docker start "$S-collector" >/dev/null
echo "update weather.radar_frame set fetched_at = now();" | pgx postgres jeju_sandbox
python3 ops/ops.py monitor | tail -1 > "$W/mon3.json"
cat "$W/mon3.json"

step "assertions"
python3 - "$W" <<'PY'
import json, sys
from pathlib import Path
W = Path(sys.argv[1])
sys.path.insert(0, 'tests'); import ops_fake_services as f
recs = f.records(W / 'fake')
puts = [r['key'] for r in recs if r['kind'] == 's3-put']
assert any(k.startswith('keys/oreumit-backup-') for k in puts), puts
assert any(k.startswith('pre-change/') and k.endswith('-pre-change-langflow.tar.gpg') for k in puts), puts
assert any(k.startswith('daily/') for k in puts), puts
assert all(r['sse'] == 'AES256' for r in recs if r['kind'] == 's3-put')
drill = json.loads((W / 'drill.json').read_text())
assert drill['checksums'] == 'ok', drill
assert set(drill['parts']) >= {'langflow-db.sql.gz', 'postgres.sql.gz', 'gateway-state.sqlite.gz', 'local-config.tar.gz', 'langflow-data.tar'}, drill
assert drill['gatewaySqlite'] == 'ok', drill
assert drill['counts']['jeju_sandbox'] == {'aws_minute': '3', 'radar_frame': '1'}, drill
assert drill['counts']['langflow'] == {'flow': '2', 'message': '5'}, drill
mon2 = json.loads((W / 'mon2.json').read_text())
assert set(mon2['new']) >= {'weather:radar'} and any(k.startswith('container:') for k in mon2['new']), mon2
mon3 = json.loads((W / 'mon3.json').read_text())
assert set(mon3['resolved']) == set(mon2['new']), (mon2, mon3)
sns = [r for r in recs if r['kind'] == 'sns']
kakao = [r for r in recs if r['kind'] == 'kakao-send']
assert any('weather-collector' in r['message'] and '레이더 자료가' in r['message'] for r in sns), sns
assert any(r['subject'].endswith('해결됨') for r in sns), [r['subject'] for r in sns]
assert len(kakao) >= 3, kakao   # test + problem + resolved
for r in recs:   # no secret material in anything sent
    assert 'e2e passphrase' not in json.dumps(r, ensure_ascii=False)
assert not list((W / 'work').glob('drill-*')), 'plaintext left behind'
print(json.dumps({'status': 'passed', 'scope': 'ops-docker-e2e', 's3Objects': len(puts), 'sns': len(sns), 'kakao': len(kakao),
                  'drill': drill['counts']}, ensure_ascii=False))
PY
