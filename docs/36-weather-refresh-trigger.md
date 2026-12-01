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

## 2단계: 매분 수집기 (2026-12-01 구현)

```
[Lightsail oreumit-weather] weather-collector (profile collector, 1분마다)
   │  기상청 API허브 nph-aws2_min (stn=0 · disp=0, 앱과 같은 호출) → 제주 42지점만
   ├─▶ 내부 DB jeju_sandbox · schema weather.aws_minute (지점 × 분, 기본 400일 보관)
   └─▶ 10분마다 지난 시간 · 지금 시간 지점별 요약 → 앱 POST /api/cron/weather/hourly
                                              → Supabase public.app_weather_hourly (400일)
[앱] 챌린지 기상 증빙: 고른 AWS 지점의 최근 약 1시간 최대 15분 강수 · 돌풍 · 풍속을 지금 값과 함께 판정
     GET /api/weather/history?stn=…&hours=… (지점별 지난 날씨)
```

| 파일 | 역할 |
|---|---|
| `deploy/weather/collector.py` | 매분 수집, 90분 안의 빈 분 채우기(한 번에 3분, 분마다 최대 3번 시도), 10분마다 시간별 요약 전송, 하루 기상청 호출 상한(`KMA_DAILY_CAP`, 기본 2,500), 401·403이면 30분 쉼, 매일 04시 보관 기간 지난 행 삭제 |
| `deploy/weather/schema.sql` · `grant.sql` | `weather` 스키마·표. `weather_collector` 역할은 이 두 표만 읽고 쓴다(새 표 생성·`public` 접근 불가). 로컬 PostgreSQL 16에서 확인 |
| `deploy/weather/Dockerfile` · `requirements.txt` | 1단계와 같은 `python:3.13-alpine` digest + psycopg 3.2.13(해시 고정, x86_64·aarch64) |
| `deploy/apply-weather-collector.sh` | 역할 비밀번호 생성(`.local/weather-db.env`, 600) → 스키마·역할·권한(표준 입력으로, 비밀번호가 명령 인자에 남지 않음) → 이미지 빌드 → 한 번 실행 확인 → 시작. `--verify-only`·`--disable`(쌓인 자료는 남김) |
| `deploy/set-weather-secret.sh --kma-key` | 기상청 키를 보이지 않는 입력으로 받아 `.local/weather.env`에 더한다(받은 길이만 보여 줌) |
| `deploy/tests/test_weather_collector.py` | 해석·시간별 요약·호출 상한·전송 나누기, `WEATHER_TEST_DSN`이 있으면 실제 PostgreSQL로 저장·빈 분 채우기·재시도 상한·인증 실패 쉼·보관 정리 |

- **기상청 호출:** 하루 약 1,440회에 빈 분 채우기가 더해진다. 1단계 주기 갱신(앱)과 같은 키를 쓰며, 상한 2,500회를 넘으면 그날은 멈춘다.
- **용량(추정):** 내부 DB는 하루 약 6만 행(약 8~10 MB)이라 400일이면 3~4 GB다(디스크 146 GB 남음). Supabase는 하루 약 1,000행(약 0.15 MB)이다.
- **시간 강수:** 일누적(`RN_DAY`) 차이로 계산한다. 그 시간 직전 10분 안의 기록이 없으면 마지막 분의 60분 누적(`RN_60M`)으로 대신하는데, 이 값은 덜 찬 시간에서 앞 시간을 포함할 수 있다.

### 2단계 적용 순서 (사용자 실행)

1. 앱 PR을 병합한다. Vercel이 배포하며, 새 환경변수는 없다(1단계 `WEATHER_REFRESH_SECRET`을 그대로 쓴다).
2. Lightsail 저장소를 최신으로 받는다.
   ```bash
   cd ~/oreumit-agent && git diff --quiet && git diff --cached --quiet && git fetch origin refs/heads/main:refs/remotes/origin/main && git merge --ff-only origin/main
   ```
3. 기상청 키를 저장한다. Vercel의 `KMA_API_KEY`와 같은 값이다. 붙여 넣은 값이 보이고 Enter를 누르면 그 줄을 지운 뒤 받은 길이만 표시한다(AWS 브라우저 SSH는 숨김 입력란에 붙여 넣기가 되지 않았다). `--generate`는 다시 실행하지 않는다(1단계 비밀이 바뀐다).
   ```bash
   sudo bash deploy/set-weather-secret.sh --kma-key
   ```
4. 준비·확인·시작한다.
   ```bash
   sudo bash deploy/apply-weather-collector.sh
   ```
5. 기록을 본다. `latest.stored`가 42에 가깝고 `hourly.status`가 200이면 정상이다.
   ```bash
   sudo docker logs --tail 5 oreumit-weather-weather-collector-1
   ```

### 2단계 AWS 적용 결과 (사용자 제공 출력, 2026-12-01)

작성자가 AWS에서 직접 실행한 결과가 아니다.

- 기상청 키 입력: 숨김 입력란에서는 받은 길이가 0자였고, `nano`로도 저장되지 않았다. 셸의 보이는 입력줄(`read -r -p`)로 저장했다. 이후 `--kma-key`도 보이는 입력으로 바꿨다.
- `apply-weather-collector.sh`:
  - `database-ready`(rows 0), 이미지 빌드 8.6초.
  - 한 번 실행에서 19:01 KST 분이 기상청 200·42행 저장됐다. 빈 분 채우기 3분(각 42행), 시간별 요약은 42행·앱 200, 기상청 호출 4회였다.
  - 이어 `weather-collector-applied`로 끝났다. 1단계 `weather-refresh`는 계속 `healthy`였다.
- 약 1시간 뒤(19:56~19:58 KST 분):
  - 매분 기상청 200·42행 저장, `gaps:0`. 90분 빈 분 채우기가 끝났다.
  - 20:00 KST 회차의 시간별 요약은 42행·앱 200이었다.
  - 그날 기상청 호출은 144회였다(시작 뒤 약 56분, 빈 분 채우기 포함).
- 확인하지 않은 것: 운영 Supabase `app_weather_hourly`의 행(작성자 쪽 요청은 Vercel 보안 검사에 막힘), 챌린지 증빙 실제 요청에서의 반영, 하루 전체 호출 수.

### 2단계에서 확인한 것 (이 작업 환경)

- 수집기 시험 11건(실제 PostgreSQL 16 포함)과 트리거 시험 6건이 통과했다.
- 로컬 PostgreSQL 16에 `schema.sql`·역할·권한을 적용했다. 수집기 역할은 `public`·`weather`에 새 표를 만들지 못했다.
- 가짜 기상청 → 수집기 → 저장 → 빈 분 채우기 → 빌드한 앱 서버의 `/api/cron/weather/hourly` → 앱 DB(로컬 PostgreSQL, Supabase 대신) → `GET /api/weather/history`까지 이어지는 것을 확인했다. 비밀 없는 요청은 401, 제주 밖 지점은 400이었다.
- 확인하지 못한 것:
  - Docker 이미지 빌드. Docker Hub가 요청 제한(429)에 걸려 이 환경에서는 하지 못했고, CI `weather-collector` 작업이 한다.
  - Lightsail 실행, 실제 기상청 매분 호출, 실제 Supabase 저장.
  - 챌린지 증빙 화면에서 최근 최대값이 반영되는지(실제 요청).

## 3단계: 레이더 합성 수집 (2026-12-01 구현)

```
[Lightsail oreumit-weather] weather-radar (profile collector, 10분마다)
   │  기상청 API허브 nph-rdr_cmp1_api (cmp=PCPH · acc=60 · qcd=MSK · map=HB · disp=A, 약 47 MB ASCII)
   │  → 줄 단위로 읽으며 제주 창(i 1144–1303 · j 614–721, 160×108칸)만 남김
   ├─▶ 내부 DB jeju_sandbox · weather.radar_frame (시각 × 누적, int16 mm×100 zlib, 기본 30일)
   └─▶ 앱 POST /api/cron/weather/radar → Supabase public.app_weather_radar (12시간)
[앱] GET /api/weather/trails: 6개 탐방로 구간별 지금 강수 · 3시간 누적 · 급경사 · 운무 · 주의 단계
     한라산 테마 「실시간 기상」 탭 카드
```

| 파일 | 역할 |
|---|---|
| `deploy/weather/radar.py` | 10분마다 (지금 − 20분)을 10분 단위로 내린 시각의 프레임을 받는다. 이미 저장한 시각은 다시 받지 않는다. 401·403이면 1시간 쉬고, 하루 요청 상한은 200회(`RADAR_DAILY_CAP`)다. `--once`·`--health` |
| `deploy/weather/schema.sql` · `grant.sql` | `weather.radar_frame` 표를 더한다. `weather_collector` 역할은 이 표도 읽고 쓴다 |
| `deploy/weather/Dockerfile` | 같은 이미지에 `radar.py`를 더한다. 새 의존성은 없다 |
| `deploy/compose.weather.yaml` | `weather-radar` 서비스(같은 이미지, 128 MB·CPU 0.5, 상태 검사 120초) |
| `deploy/apply-weather-radar.sh` | `apply-weather-collector.sh`를 다시 실행해 스키마·이미지를 맞춘다. 레이더를 한 번 받아 저장·앱 전송을 확인한 뒤 시작한다. `--verify-only`·`--disable`(쌓인 프레임은 남김) |
| `deploy/tests/test_weather_radar.py` | 창 자르기·특수 코드·헤더/행 수 검사·압축 형식·시각 계산과 실제 크기(2305×2881) 스트림을 시험한다. `WEATHER_TEST_DSN`이 있으면 PostgreSQL로 저장·중복 건너뛰기·인증 실패 쉼·보관 정리도 본다 |

- **격자·값:** 앱 `src/radar-grid.ts`와 같은 정의다(LCC 30°/60°, 원점 38°N 126°E, WGS84, 칸 중심 ((i−1121)×500, (j−1681)×500) m). 기상청 코드 −25000(에코 없음)은 0, 그 밖의 음수는 자료 없음(−1)으로 바꾼다. 각 행 끝의 `=` 수와 헤더 크기가 맞지 않으면 그 프레임을 버린다.
- **기상청 호출:** 하루 최대 144회이고, 하루 상한은 200회다. 매분 수집기와 같은 키를 쓴다. 키가 API허브 「레이더 합성」에 활용신청되어 있지 않으면 403이 나고 1시간마다 다시 시도한다.
- **받는 양(추정):** 한 번에 약 47 MB라 하루 약 6.8 GB를 받는다. Lightsail은 들어오는 전송량을 세지 않는다. 기상청 쪽 부담을 줄이려면 `RADAR_INTERVAL_MIN`을 20·30으로 늘린다. 그러면 3시간 누적은 60분 간격 프레임만 쓰므로 그대로다.
- **메모리:** 창 밖 값은 버리며 읽어서, 실제 크기 시험에서 약 0.1초·RSS 18 MB였다(작업 환경).
- **앱 쪽 구간 분석:** 앱 `docs/weather-refresh.md` 3단계 절에 있다. 주의 단계는 Halla-GeoData 규칙이다. 3시간 30/60/90 mm면 주의/경계/심각이고, 급경사가 없으면 한 단계 낮추며, 지금 10 mm/h 이상이면 적어도 주의다. 운무는 산지 AWS 기온을 구간 고도로 낮춘 추정이다. 공식 예보·통제가 아니다.

### 3단계 적용 순서 (사용자 실행)

1. API허브에서 같은 키로 「레이더 합성」(`nph-rdr_cmp1_api`) 활용신청이 되어 있는지 확인한다. 되어 있지 않으면 4단계의 한 번 실행이 403으로 멈춘다.
2. 앱 PR을 병합한다. Vercel이 배포하며, 새 환경변수는 없다.
3. Lightsail 저장소를 최신으로 받는다.
   ```bash
   cd ~/oreumit-agent && git diff --quiet && git diff --cached --quiet && git fetch origin refs/heads/main:refs/remotes/origin/main && git merge --ff-only origin/main
   ```
4. 적용한다. 앞부분은 2단계 helper가 다시 돌며(스키마·이미지·매분 수집기 한 번 실행), 이어 레이더를 한 번 받는다(최대 4분).
   ```bash
   sudo bash deploy/apply-weather-radar.sh
   ```
5. 기록을 본다. `stored:true`, `push.status` 200이면 정상이다.
   ```bash
   sudo docker logs --tail 3 oreumit-weather-weather-radar-1
   ```

### 3단계 AWS 적용 결과 (사용자 제공 출력, 2026-12-01)

작성자가 AWS에서 직접 실행한 결과가 아니다.

- `main@49f47ab`를 받은 뒤 `apply-weather-radar.sh`를 실행했다.
  - 앞부분(2단계 helper): `database-ready`(rows 14,322), 이미지 빌드 1.8초. 매분 수집기 한 번 실행은 23:13 KST 분이 기상청 200·42행이었다. 빈 분 1개(42행)를 채웠고, 시간별 요약은 84행·앱 200이었다.
  - 레이더 한 번 실행: 22:50 KST 프레임이 기상청 200·8.3초에 저장됐다(`stored:true`). 압축 55바이트, `wet:0`·`nodata:0`·`maxMmH:0.0`이었다. 제주 창에 비가 없었다는 뜻이고, 실제로 비가 없었는지는 따로 확인하지 않았다. 앱 전송은 200이었다.
  - 이어 `weather-radar-applied`(10분 주기)로 끝났다. `weather-collector`는 `healthy`, `weather-refresh`는 계속 `healthy`였다.
- 키의 「레이더 합성」 활용은 기상청 200으로 확인됐다.
- 작성자가 본 운영 API(2026-12-01 23시대 KST, 작업 환경에서 조회):
  - `GET /api/weather/trails`가 `available:true`·`tm` 13:50 UTC(22:50 KST)·6개 탐방로 11구간을 냈다. 모든 구간이 강수 0, 자료 없는 칸 0이었다. 60·120분 전 프레임이 없어 3시간 누적은 비어 있었다.
  - 운무 값에서 기온 역전 문제를 찾았다. 산지 AWS가 성판악(760 m) 10.2 ℃·습도 90%, 삼각봉(1,503 m) 11.5 ℃·10%였다. 수평으로 가장 가까운 관측소를 구간 평균 고도로 옮기는 추정이 관음사 아래 구간 이슬점 차를 35 ℃로 냈다. 고도가 비슷한 관측소를 점마다 고르게 고친 것이 앱 [OREUM-IT/jeju-tour#142](https://github.com/OREUM-IT/jeju-tour/pull/142)다.
- 확인하지 않은 것: 10분 주기가 이어지는지(다음 회차 로그), 비가 올 때의 값, 하루 호출 수.

### 3단계에서 확인한 것 (이 작업 환경)

- 레이더 시험 6건(실제 PostgreSQL 16 포함)과 앱 시험 8건이 통과했다.
- 앱 격자 변환은 Halla-GeoData 제주 격자 9,449칸 중심과 모두 같은 칸이었다.
- 합성 프레임 3개(지금·60분·120분 전)를 빌드한 앱 서버에 보내 `/api/weather/trails`를 확인했다(로컬 PostgreSQL, Supabase 대신). 6개 탐방로·15구간의 고도·급경사·단계가 나왔다.
  - 돈내코 선형은 정상 쪽에서 시작하고 5.12 km 끊긴 곳이 있었다. 입구부터 다시 이어 붙이게 고친 뒤 고도가 568→1,605 m로 이어졌다.
  - 어리목·영실 선형은 윗세 대피소에서 끝나 남벽분기점 구간은 만들지 않는다.
- 한라산 「실시간 기상」 탭의 카드를 로컬 화면으로 확인했다.
- 확인하지 못한 것:
  - 실제 기상청 레이더 응답. 작업 환경에서 기상청에 닿지 못해 Halla-GeoData가 기록한 형식(헤더 2305,2881, 행 끝 `=`)으로 만든 합성 응답으로만 시험했다.
  - 키의 레이더 합성 활용신청 상태, Lightsail 실행, 실제 Supabase 저장.
  - 운무 판정. 작업 환경에서는 산지 AWS 관측이 없어 비었다.
  - Docker 이미지 빌드(CI `weather-collector` 작업이 한다).
