#!/usr/bin/env bash
# Save the weather refresh secret for the Lightsail trigger (deploy/compose.weather.yaml).
#   sudo bash deploy/set-weather-secret.sh --generate   # make a new secret here, save it, show it ONCE to copy into Vercel
#   sudo bash deploy/set-weather-secret.sh              # paste an existing value (hidden prompt)
#   sudo bash deploy/set-weather-secret.sh --kma-key    # paste the KMA API hub key for the minute collector (hidden prompt)
# The value is written only to deploy/.local/weather.env (mode 600), never logged or
# passed as a process argument. Vercel Production WEATHER_REFRESH_SECRET must hold the same value.
set +x
set -euo pipefail
cd "$(dirname "$0")"

# save NAME VALUE — sets one line in .local/weather.env and keeps the other lines (600, atomic)
save() {
  mkdir -p .local
  umask 077
  local tmp
  tmp="$(mktemp .local/weather.env.XXXXXX)"
  if [[ -f .local/weather.env ]]; then grep -v "^$1=" .local/weather.env > "$tmp" || true; fi
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chmod 600 "$tmp"
  mv -f "$tmp" .local/weather.env
}

case "${1:-}" in
  --generate)
    secret="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
    save WEATHER_REFRESH_SECRET "$secret"
    echo '새 비밀을 만들어 deploy/.local/weather.env (권한 600) 에 저장했습니다.'
    echo '아래 한 줄을 Vercel → Settings → Environment Variables → Production 의 WEATHER_REFRESH_SECRET 에 넣고 Redeploy 하세요.'
    echo '이 값은 채팅·문서·스크린숏에 남기지 마세요. 다시 보려면: sudo cat deploy/.local/weather.env'
    echo
    printf '%s\n' "$secret"
    echo
    unset secret
    echo '다음: Vercel Redeploy 가 끝난 뒤  sudo bash deploy/apply-weather-refresh.sh'
    exit 0
    ;;
  --kma-key)
    if [[ ! -t 0 ]]; then echo '터미널에서 직접 실행해 주세요.' >&2; exit 2; fi
    key=''
    # 보이는 입력 — AWS 브라우저 SSH 는 숨김 입력란에 붙여 넣기가 되지 않았다(받은 길이 0자, 2026-12-01).
    #   저장 뒤 입력한 줄을 화면에서 지운다. 값은 명령 기록(history)에 남지 않는다
    if ! IFS= read -r -p '기상청 API허브 인증키 (앱 KMA_API_KEY 와 같은 값, 붙여 넣고 Enter): ' key; then
      echo >&2; echo '입력을 받지 못했습니다(취소·입력 끝). 다시 실행해 붙여 넣은 뒤 Enter 를 누르세요.' >&2; exit 2
    fi
    printf '\033[1A\033[2K' >&2  # 키가 보이던 줄을 지운다
    key="${key//[[:space:]]/}"
    if (( ${#key} < 16 )) || [[ ! "$key" =~ ^[A-Za-z0-9_-]+$ ]]; then
      echo "받은 값이 인증키 형식이 아닙니다 (길이 ${#key}자). 영문·숫자·_- 16자 이상이어야 합니다." >&2
      unset key; exit 2
    fi
    save KMA_API_KEY "$key"
    echo "저장했습니다: KMA_API_KEY (받은 길이 ${#key}자) → deploy/.local/weather.env (권한 600)"
    unset key
    exit 0
    ;;
  "") ;;
  *) echo "사용법: $0 [--generate|--kma-key]" >&2; exit 2 ;;
esac

if [[ ! -t 0 ]]; then
  echo '터미널에서 직접 실행해 주세요. 붙여 넣기가 어려우면 --generate 를 쓰세요.' >&2
  exit 2
fi
secret=''
if ! IFS= read -r -s -p 'WEATHER_REFRESH_SECRET (Vercel 에 넣은 값, 입력은 표시되지 않음): ' secret; then
  echo >&2
  echo '입력을 받지 못했습니다(취소·입력 끝). 붙여 넣기가 어려우면: sudo bash deploy/set-weather-secret.sh --generate' >&2
  exit 2
fi
echo >&2
secret="${secret//[[:space:]]/}"
if (( ${#secret} < 32 )); then
  unset secret
  echo '32자 이상이어야 합니다. 붙여 넣기가 어려우면: sudo bash deploy/set-weather-secret.sh --generate' >&2
  exit 2
fi
if [[ ! "$secret" =~ ^[A-Za-z0-9._~+/=-]+$ ]]; then
  unset secret
  echo '영문·숫자와 ._~+/=- 만 쓸 수 있습니다' >&2
  exit 2
fi
save WEATHER_REFRESH_SECRET "$secret"
unset secret
echo '저장했습니다: deploy/.local/weather.env (권한 600). 다음: sudo bash deploy/apply-weather-refresh.sh'
