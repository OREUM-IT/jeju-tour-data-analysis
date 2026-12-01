#!/usr/bin/env bash
# Weather DB phase 3: radar composite collector (deploy/compose.weather.yaml service weather-radar, profile collector).
#   sudo bash deploy/apply-weather-radar.sh              # schema update + image rebuild via the minute collector helper, one verified radar cycle, start
#   sudo bash deploy/apply-weather-radar.sh --verify-only # one radar cycle only, nothing started
#   sudo bash deploy/apply-weather-radar.sh --disable     # stop and remove the radar collector (stored frames stay in the DB)
# Needs phase 2 applied (apply-weather-collector.sh: role, schema, image) and the app deployed with POST /api/cron/weather/radar.
# The KMA key must be approved for the radar composite API (API hub 「레이더 합성」 활용신청); otherwise the cycle reports 403.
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

if [[ "$mode" == "disable" ]]; then
  "${compose[@]}" rm -sf weather-radar
  echo '{"stage":"weather-radar-disabled","note":"쌓인 레이더 프레임은 jeju_sandbox 에 남습니다. 앱의 탐방로 레이더 카드는 자료가 오래되면 숨겨집니다"}'
  exit 0
fi

# Re-run the phase 2 helper first: it adds weather.radar_frame (idempotent schema/grants), rebuilds the
# image (now with radar.py) and restarts only the minute collector after its own verified cycle.
bash ./apply-weather-collector.sh

echo '{"stage":"radar-verify","note":"기상청 레이더 합성(약 47 MB)을 한 번 받아 제주 창을 저장하고 앱에 보냅니다 (최대 4분)"}'
set +e
out="$("${compose[@]}" run --rm --no-deps -T weather-radar --once)"
code=$?
set -e
printf '%s\n' "$out" | tail -n 2
if [[ $code -ne 0 ]]; then
  echo '레이더 한 번 실행이 실패했습니다. status 403 이면 API허브 「레이더 합성」 활용신청이 필요하고, push.status 404 면 앱이 아직 배포 전입니다.' >&2
  exit 1
fi
[[ "$mode" == "verify" ]] && { echo '{"stage":"radar-verified","started":false}'; exit 0; }

"${compose[@]}" up -d --no-deps weather-radar
sleep 3
"${compose[@]}" ps --format 'table {{.Name}}\t{{.Status}}'
echo '{"stage":"weather-radar-applied","intervalMin":10,"logs":"sudo docker logs --tail 3 oreumit-weather-weather-radar-1"}'
