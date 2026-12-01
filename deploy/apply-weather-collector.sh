#!/usr/bin/env bash
# Weather DB phase 2: minute collector (deploy/compose.weather.yaml profile "collector").
#   sudo bash deploy/apply-weather-collector.sh              # prepare DB schema/role, build, one verified cycle, start
#   sudo bash deploy/apply-weather-collector.sh --verify-only # prepare + build + one cycle, nothing started
#   sudo bash deploy/apply-weather-collector.sh --disable     # stop and remove the collector (stored minutes stay in the DB)
# Needs: the Agent stack's internal DB (oreumit-bootstrap postgres, jeju_sandbox) running,
#        deploy/.local/weather.env with WEATHER_REFRESH_SECRET (phase 1) and KMA_API_KEY (set-weather-secret.sh --kma-key),
#        and the app deployed with POST /api/cron/weather/hourly.
# The refresh trigger (phase 1) and the Agent stack are not restarted. Secrets are never printed.
set +x
set -euo pipefail
cd "$(dirname "$0")"
mode="apply"
case "${1:-}" in
  "") ;;
  --verify-only) mode="verify" ;;
  --disable) mode="disable" ;;
  *) echo "사용법: $0 [--verify-only|--disable]" >&2; exit 2 ;;
esac
compose=(docker compose -p oreumit-weather -f compose.weather.yaml --profile collector)
PG_CONTAINER="${WEATHER_PG_CONTAINER:-oreumit-bootstrap-postgres-1}"

if [[ "$mode" == "disable" ]]; then
  "${compose[@]}" rm -sf weather-collector
  echo '{"stage":"weather-collector-disabled","note":"쌓인 매분 자료는 jeju_sandbox 의 weather 스키마에 그대로 남습니다. 앱은 시간별 요약 없이 예전처럼 동작합니다"}'
  exit 0
fi

has() { [[ -f .local/weather.env ]] && grep -q "^$1=..*" .local/weather.env; }
if ! has WEATHER_REFRESH_SECRET; then echo '먼저 1단계 비밀이 필요합니다: deploy/.local/weather.env 에 WEATHER_REFRESH_SECRET 이 없습니다 (docs/36).' >&2; exit 2; fi
if ! has KMA_API_KEY; then echo '기상청 키가 없습니다: sudo bash deploy/set-weather-secret.sh --kma-key' >&2; exit 2; fi
if [[ "$(stat -c '%a' .local/weather.env)" != "600" ]]; then echo 'chmod 600 deploy/.local/weather.env 후 다시 실행해 주세요.' >&2; exit 2; fi
if [[ "$(docker inspect -f '{{.State.Running}}' "$PG_CONTAINER" 2>/dev/null || echo false)" != "true" ]]; then
  echo "내부 DB 컨테이너($PG_CONTAINER)가 실행 중이 아닙니다." >&2; exit 2
fi

# 1. collector role password (generated once, stays on this server)
umask 077
if [[ ! -f .local/weather-db.env ]]; then
  pw="$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
  printf 'WEATHER_DB_PASSWORD=%s\n' "$pw" > .local/weather-db.env
  chmod 600 .local/weather-db.env
  unset pw
fi
pw="$(sed -n 's/^WEATHER_DB_PASSWORD=//p' .local/weather-db.env)"
[[ "$pw" =~ ^[0-9a-f]{48}$ ]] || { echo '.local/weather-db.env 형식이 올바르지 않습니다. 지우고 다시 실행해 주세요.' >&2; exit 2; }

# 2. schema, role, grants — idempotent, through stdin (the password never appears in process arguments)
echo '{"stage":"database","note":"jeju_sandbox 에 weather 스키마 · weather_collector 역할을 준비합니다"}'
{
  echo '\set ON_ERROR_STOP on'
  cat weather/schema.sql
  echo "do \$\$ begin if not exists (select 1 from pg_roles where rolname = 'weather_collector') then create role weather_collector login; end if; end \$\$;"
  printf "alter role weather_collector with login password '%s' connection limit 4;\n" "$pw"
  cat weather/grant.sql
  echo "select json_build_object('stage','database-ready','rows',(select count(*) from weather.aws_minute))::text;"
} | docker exec -i "$PG_CONTAINER" sh -eu -c 'PGPASSWORD="$POSTGRES_PASSWORD" psql -X -q -t -A -h 127.0.0.1 -U bootstrap_admin -d jeju_sandbox'
unset pw

# 3. build (pinned base image + hash-pinned psycopg)
"${compose[@]}" build -q weather-collector

# 4. one cycle: one KMA minute → DB, hourly summaries → app
echo '{"stage":"verify","note":"기상청 1분 자료를 받아 저장하고 시간별 요약을 앱에 보냅니다 (최대 2분)"}'
set +e
out="$("${compose[@]}" run --rm --no-deps -T weather-collector --once)"
code=$?
set -e
printf '%s\n' "$out" | tail -n 3
if [[ $code -ne 0 ]]; then
  echo '한 번 실행이 실패했습니다. 위 JSON 의 latest.status(기상청) · hourly.status(앱)를 확인해 주세요. 앱 401 은 비밀 불일치, 404 는 앱이 아직 배포 전입니다.' >&2
  exit 1
fi
[[ "$mode" == "verify" ]] && { echo '{"stage":"verified","started":false}'; exit 0; }

# 5. start the minute loop (only this service)
"${compose[@]}" up -d --no-deps weather-collector
sleep 3
"${compose[@]}" ps --format 'table {{.Name}}\t{{.Status}}'
echo '{"stage":"weather-collector-applied","logs":"sudo docker logs --tail 5 oreumit-weather-weather-collector-1"}'
