# 36. 날씨 주기 갱신 트리거 (날씨 DB 1단계)

기준일: 2026-12-01 한국 시간. 앱 쪽 구현은 `OREUM-IT/jeju-tour`의 `/api/cron/weather`(앱 문서 `docs/weather-refresh.md`)이고, 이 저장소에는 그 주소를 5분마다 부르는 Lightsail 컨테이너와 적용 도구를 둔다.

## 왜 이 구조인가

- 앱에는 이미 기상청 응답을 Supabase `app_kma_cache`에 두고 인스턴스 사이 임대로 한 곳만 받는 캐시가 있다.
- 그런데 그 캐시를 채우는 것이 사용자 요청이라, 저장분이 오래되거나 없으면 사용자가 기상청을 기다렸다. 운영 기록으로는 기상청이 늦을 때 27·52초, 예보를 새로 받을 때 16·22초가 걸렸다.
- 그래서 바깥 시계가 사용자보다 먼저 캐시를 채운다. 기상청을 언제·누가 부를지는 앱의 기존 정책이 그대로 정한다. 그래서 응답 해석 코드가 두 벌 생기지 않고, 주기 호출을 자주 보내도 기상청 호출은 늘지 않는다.
- Vercel 예약 실행은 지금 하루 1번(환율)만 쓰고 있어 5분 주기에 맞지 않는다. 이미 운영 중인 Lightsail에 작은 컨테이너 하나를 더한다.
- 확인된 서버 여유(사용자 제공 출력, 2026-12-01): 메모리 7.6 GB 중 사용 가능 5.3 GB, 디스크 146 GB 남음. 컨테이너별 사용량은 Langflow 1.72 GB, 나머지 각 150 MB 이하였다.

## 구성

| 파일 | 역할 |
|---|---|
| `deploy/compose.weather.yaml` | compose 프로젝트 `oreumit-weather`. Agent 묶음(`oreumit-bootstrap`)과 분리되어 있다. 포트·볼륨·DB 접근이 없다. `python:3.13-alpine` 고정 digest, nobody 사용자, 읽기 전용, 메모리 64 MB |
| `deploy/weather/refresh-loop.py` | 표준 라이브러리만 쓴다. 5분마다 `GET /api/cron/weather`를 부르고 결과를 JSON 한 줄로 남긴다. 비밀은 Authorization 머리글에만 쓰고 기록하지 않는다 |
| `deploy/set-weather-secret.sh` | 보이지 않는 입력으로 비밀을 받아 `deploy/.local/weather.env`(권한 600)에만 저장한다 |
| `deploy/apply-weather-refresh.sh` | 한 번 불러 확인한 뒤 시작한다. `--verify-only`는 호출만 하고 시작하지 않는다. `--disable`은 멈추고 지운다 |
| `deploy/tests/test_weather_refresh_loop.py` | 로컬 HTTP 서버로 결과 분류, 대기, healthcheck, 비밀이 기록에 없는지 검사한다 |

### 결과 분류와 다음 호출

| kind | 뜻 | 다음 호출 |
|---|---|---|
| `ok` | 모두 정상 | 5분 뒤 |
| `partial` | 앱에는 닿았고 일부 기상청·예보 실패. 다시 시도는 앱 캐시가 한다 | 5분 뒤 |
| `unauthorized` | 비밀이 Vercel과 다르다 | 30분 뒤 |
| `unconfigured` | Vercel에 비밀이 없거나 다시 배포하지 않았다 | 30분 뒤 |
| `blocked` | Vercel 보안 검사(HTML 403·429) | 30분 뒤 |
| `network` · `unexpected` | 앱에 닿지 못함 · 예상 밖 응답 | 10·20·40분…(최대 30분) |

## 적용 순서 (사용자 실행)

비밀은 Lightsail에서 만들어 저장한다. 서버 터미널(특히 AWS 브라우저 SSH)에서는 보이지 않는 입력란에 붙여 넣기가 잘 안 되기 때문이다. 만든 값은 Vercel에 한 번 붙여 넣는다. 이 값은 채팅·문서·스크린숏에 남기지 않는다. 남았으면 `--generate`로 새로 만들고 Vercel 값도 바꾼다.

1. Lightsail의 저장소 폴더(`~/oreumit-agent`)를 최신으로 받는다. 이후 명령은 모두 그 폴더에서 실행한다.
   ```bash
   cd ~/oreumit-agent && git diff --quiet && git diff --cached --quiet && git fetch origin refs/heads/main:refs/remotes/origin/main && git merge --ff-only origin/main
   ```
2. 비밀을 만들어 저장한다. `deploy/.local/weather.env`(권한 600)에 저장되고, 값이 한 번 표시된다.
   ```bash
   sudo bash deploy/set-weather-secret.sh --generate
   ```
   다시 보려면 `sudo cat deploy/.local/weather.env`. 이미 가진 값을 쓰려면 `--generate` 없이 실행해 붙여 넣는다.
3. 표시된 값을 Vercel → jeju-tour → Settings → Environment Variables → **Production**의 `WEATHER_REFRESH_SECRET`에 넣고(이미 있으면 바꾸고) Redeploy 한다. 앱 PR이 병합·배포된 뒤여야 한다.
4. 확인 뒤 시작한다.
   ```bash
   sudo bash deploy/apply-weather-refresh.sh
   ```
   첫 줄 결과의 `kind`가 `ok`나 `partial`이면 5분 주기가 시작된다.
5. 기록을 본다.
   ```bash
   sudo docker compose -p oreumit-weather -f deploy/compose.weather.yaml logs --tail 20
   ```

끄기: `sudo bash deploy/apply-weather-refresh.sh --disable`. 앱은 예전처럼 사용자 요청이 직접 받는다. 날씨가 끊기지는 않고 첫 요청이 다시 느려질 뿐이다.

## Vercel 보안 검사에 막힐 때

`kind: "blocked"`이면 Vercel Firewall이 Lightsail의 자동 요청을 검사 화면으로 막은 것이다. Vercel → Firewall → Custom Rules에서 **Request Path가 `/api/cron/weather`와 같으면 Bypass** 규칙을 하나 더한다. 이 주소는 32자 이상 비밀 없이는 401·503만 돌려준다.

## 이 작업 환경에서 확인한 것 (2026-12-01)

- 앱 쪽: 단위·PGlite 통합 시험 통과. 빌드한 서버의 인증(비밀 없음 503, 틀린 값 401)과 응답 형식을 외부 호출을 모두 막은 상태로 확인했다.
- 이 저장소: `test_weather_refresh_loop.py` 6건 통과.
- 실제 Docker 29.10(이 작업 환경의 데몬)으로 다음을 확인했다. 모두 외부 호출을 막은 로컬 앱 서버를 상대로 했다.
  - 고정 이미지를 받았다.
  - `--verify-only`와 적용(`up -d`)이 동작했다. 컨테이너는 uid 65534, 읽기 전용, 64 MB, cap ALL 제거 상태였고 healthcheck가 통과했다.
  - 틀린 비밀이면 `unauthorized`로 멈췄다.
  - `--disable`로 컨테이너가 지워졌다.
  - `set-weather-secret.sh`는 가상 터미널에서 저장(권한 600)되고, 짧은 값과 터미널이 아닌 입력은 거부했다.
- 확인하지 않은 것: AWS Lightsail에서의 실행, 운영 Vercel·기상청 호출, Vercel Firewall이 Lightsail 요청을 막는지 여부.

## AWS 적용 결과 (사용자 제공 출력, 2026-12-01)

작성자가 AWS에서 직접 실행한 결과가 아니다.

- 처음 세 번은 `unauthorized`(401)였다. Vercel 값을 바꾼 뒤 Redeploy가 끝나기 전에 실행한 것으로 본다(추정). 이후 `--generate`로 만든 값을 Vercel Production에 넣고 다시 배포하자 통과했다. 같은 응답이 Lightsail에서는 Vercel 보안 검사에 막히지 않았다(`blocked` 아님).
- 첫 확인(18:00 KST): `status:200`·`kind:ok`·`ms:733`·`refreshOk:28`(AWS 1 + 특보 1 + 홈 13지점 × 실황·예보 26)·`refreshFail:0`·`inline:28`. `inline`은 Redeploy 직후 새 인스턴스의 첫 DB 읽기가 2초를 넘겨 캐시가 임대 없이 바로 받은 것으로 본다(코드 경로상 추정).
- 이후 5회(18:05~18:25 KST): 모두 `ok`, `inline:0`, 앱 처리 425~1036 ms, 왕복 0.5~1.5초.
  - `refreshOk`는 2(AWS 3분·특보 5분 주기)였다.
  - 18:15 회차만 15였다. 2에 13지점 초단기실황(매시 HH:15 갱신 정책)이 더해진 값이다.
  - 주기 호출이 기존 캐시 정책대로만 기상청을 부르는 것을 확인했다.
  - `forecast`는 모두 `fresh`였다.
- 컨테이너는 26분째 `healthy`였다.
- 확인하지 않은 것: 사용자 화면에서 첫 날씨 요청이 빨라졌는지(요청 Server-Timing 비교), 예보가 30분 뒤 이 호출로 새로 받아지는지, 기상청 하루 호출량.

## 다음 단계 (아직 안 함)

- 2단계: Halla-GeoData 수집기로 AWS 매분 원자료를 Lightsail 내부 DB(`jeju_sandbox`, 사용 35 MB)에 쌓고, 시간별 요약만 Supabase로 보낸다.
- 3단계: 레이더 500 m 격자와 경사로 한라산 코스·구간별 강수·운무 정보를 만든다.
