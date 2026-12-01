#!/usr/bin/env bash
# Apply / verify / disable the weather refresh trigger (deploy/compose.weather.yaml).
#   sudo bash deploy/apply-weather-refresh.sh              # one verified call, then start the 5-minute loop
#   sudo bash deploy/apply-weather-refresh.sh --verify-only # one call only, nothing started or changed
#   sudo bash deploy/apply-weather-refresh.sh --disable     # stop and remove the trigger (the app keeps working)
# Separate compose project "oreumit-weather": the Agent stack (oreumit-bootstrap) is never touched.
# Never prints the secret. The app decides which weather keys are due; this only keeps time.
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
compose=(docker compose -p oreumit-weather -f compose.weather.yaml)

if [[ "$mode" == "disable" ]]; then
  "${compose[@]}" rm -sf weather-refresh
  echo '{"stage":"weather-refresh-disabled","note":"앱은 예전처럼 사용자 요청이 직접 받는 방식으로 동작합니다"}'
  exit 0
fi

if [[ ! -f .local/weather.env ]]; then
  echo '먼저 sudo bash deploy/set-weather-secret.sh 로 비밀을 저장해 주세요.' >&2
  exit 2
fi
perm="$(stat -c '%a' .local/weather.env)"
if [[ "$perm" != "600" ]]; then
  echo ".local/weather.env 권한이 $perm 입니다. chmod 600 deploy/.local/weather.env 후 다시 실행해 주세요." >&2
  exit 2
fi
"${compose[@]}" config --quiet

echo '{"stage":"verify","note":"앱의 /api/cron/weather 를 한 번 부릅니다 (최대 150초)"}'
set +e
out="$("${compose[@]}" run --rm --no-deps -T weather-refresh python -u /opt/oreumit/refresh-loop.py --once)"
code=$?
set -e
printf '%s\n' "$out"
kind="$(printf '%s' "$out" | python3 -c 'import json,sys
try: print(json.loads(sys.stdin.read().strip().splitlines()[-1]).get("kind",""))
except Exception: print("")')"
case "$kind" in
  ok) ;;
  partial) echo '{"note":"앱에는 닿았고 일부 기상청·예보 자료를 받지 못했습니다. 주기 호출은 그대로 진행해도 됩니다 (기상청 쪽 일시 문제는 앱이 다시 시도)"}' ;;
  unauthorized) echo 'Vercel 의 WEATHER_REFRESH_SECRET 과 다른 값입니다. set-weather-secret.sh 로 같은 값을 다시 저장해 주세요.' >&2; exit 1 ;;
  unconfigured) echo 'Vercel Production 에 WEATHER_REFRESH_SECRET 이 없거나 다시 배포하지 않았습니다.' >&2; exit 1 ;;
  blocked) echo 'Vercel 보안 검사(Firewall)에 막혔습니다. docs/36 의 「Vercel 보안 검사에 막힐 때」를 따라 주세요.' >&2; exit 1 ;;
  *) echo "앱에 닿지 못했거나 예상 밖 응답입니다 (exit $code)." >&2; exit 1 ;;
esac
[[ "$mode" == "verify" ]] && { echo '{"stage":"verified","started":false}'; exit 0; }

"${compose[@]}" up -d --no-deps weather-refresh
sleep 3
"${compose[@]}" ps --format 'table {{.Name}}\t{{.Status}}'
echo '{"stage":"weather-refresh-applied","interval":"300s","logs":"sudo docker compose -p oreumit-weather -f deploy/compose.weather.yaml logs --tail 20"}'
