#!/usr/bin/env bash
# Save the weather refresh secret for the Lightsail trigger (deploy/compose.weather.yaml).
# Paste the SAME value you put in Vercel Production WEATHER_REFRESH_SECRET.
# The value is read with a hidden prompt and written only to deploy/.local/weather.env
# (mode 600). It is never printed, logged or passed as a process argument.
set +x
set -euo pipefail
cd "$(dirname "$0")"
if [[ ! -t 0 ]]; then
  echo '터미널에서 직접 실행해 주세요. 비밀 값은 화면에 표시되지 않는 입력으로만 받습니다.' >&2
  exit 2
fi
IFS= read -r -s -p 'WEATHER_REFRESH_SECRET (Vercel 에 넣은 값, 입력은 표시되지 않음): ' secret
echo >&2
secret="${secret//[[:space:]]/}"
if (( ${#secret} < 32 )); then
  unset secret
  echo '32자 이상이어야 합니다. 예: openssl rand -hex 32 로 만든 값' >&2
  exit 2
fi
if [[ ! "$secret" =~ ^[A-Za-z0-9._~+/=-]+$ ]]; then
  unset secret
  echo '영문·숫자와 ._~+/=- 만 쓸 수 있습니다 (openssl rand -hex 32 권장)' >&2
  exit 2
fi
mkdir -p .local
umask 077
tmp="$(mktemp .local/weather.env.XXXXXX)"
printf 'WEATHER_REFRESH_SECRET=%s\n' "$secret" > "$tmp"
unset secret
chmod 600 "$tmp"
mv -f "$tmp" .local/weather.env
echo '저장했습니다: deploy/.local/weather.env (권한 600). 다음: sudo bash deploy/apply-weather-refresh.sh'
