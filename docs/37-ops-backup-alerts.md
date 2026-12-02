# 37. Lightsail 백업과 장애 알림 (2026-12-01 구현)

Lightsail 서버 1대에 다음이 함께 돌고 있다.
- Agent: Langflow, MCP, Gateway, Tunnel
- 날씨 수집기 3개: 1~3단계

내부 DB에는 매분 관측(400일)과 레이더(30일)가 쌓인다. 지금까지 백업 절차와 장애 알림이 없었다. 사용자가 정한 방향(2026-11-25)은 **백업은 AWS S3, 알림은 이메일과 카카오톡**이다. 1순위로 진행했다("1순위 백업·알림 진행해줘").

## 구성

```
[Lightsail 호스트, root, systemd 타이머]
  oreumit-ops-backup.timer   매일 04:20 KST ─▶ ops.py backup
      langflow-db · postgres(pg_dumpall) + Gateway SQLite(node:sqlite backup) + Langflow 데이터 볼륨 + deploy/.local
      → tar → gpg 공개 키 암호화 → S3 daily/ (일요일은 weekly/ 도)          ※ 서버의 AWS 키는 PutObject 만 가능
  oreumit-ops-monitor.timer  5분마다 ─▶ ops.py monitor → 상태가 바뀔 때만 이메일(SNS)·카카오톡
  흐름 교체 도구 4개 ─▶ 바꾸기 직전 ops.py backup --label pre-change --only langflow → S3 pre-change/
[바깥] UptimeRobot 등 ─▶ 앱 GET /api/ops/heartbeat (수집기 자료 나이, 늦으면 503) → 서버가 통째로 멈춘 경우
```

| 파일 | 역할 |
|---|---|
| `deploy/ops/ops.py` | `configure`·`keygen`·`kakao-auth`·`notify-test`·`backup`·`monitor`·`status`·`restore-fetch`·`restore-drill`. 표준 라이브러리와 호스트의 `gpg`·`docker`만 쓴다 |
| `deploy/ops/awssig.py` | S3 PutObject·SNS Publish용 SigV4 서명. Ubuntu 24.04에는 AWS CLI 패키지가 없어 직접 서명한다. AWS가 공개한 S3 예제 서명과 같다(시험) |
| `deploy/ops/aws-setup.sh` | **AWS CloudShell에서 한 번** 실행한다. 버킷·수명 규칙, SNS 주제와 이메일 구독, 쓰기 전용 IAM 사용자·키를 만든다 |
| `deploy/ops/pre-change.sh` | 흐름 교체 도구가 불러 쓰는 변경 직전 백업. 설정 전에는 아무것도 하지 않는다 |
| `deploy/apply-ops.sh` | 알림 시험 → 첫 전체 백업 → systemd 타이머 설치. `--verify-only`·`--disable`을 받는다 |
| `deploy/tests/test_ops.py`·`ops-docker-e2e.sh`·`ops_fake_services.py` | 단위 시험, 실제 Docker 종단 시험, 가짜 S3·SNS·카카오 |

## 백업

| 겹 | 무엇 | 언제 | S3 보관 |
|---|---|---|---|
| 전체 | 두 DB 전체(`pg_dumpall --clean`, 역할 포함), Gateway SQLite, Langflow 데이터 볼륨, `deploy/.local`(키·비밀번호·Langflow 암호화 키) | 매일 04:20 KST(±5분) | `daily/` 8일, 일요일분은 `weekly/`에도 36일 |
| 변경 직전 | Langflow DB, Gateway SQLite, `.local` | `apply-agent-rule-action.sh`(적용·`--rollback`), `apply-agent-call-budget.sh`, `apply-agent-message-store-off.sh`, `apply-overtourism-agent.sh`(처음 적용·`--replace-flow`)가 흐름을 바꾸기 직전 | `pre-change/` 31일 |
| 서버 통째 | Lightsail 자동 스냅샷 | 콘솔에서 켜기(선택, 이 도구 밖) | Lightsail |

- **암호화:** 서버에는 공개 키만 있다. 개인 키는 사용자가 정한 암호로 잠근 채 S3 `keys/`에만 둔다. 서버나 버킷이 새어도 백업 내용은 보이지 않는다. 복원할 때만 그 암호가 필요하니 **비밀번호 관리자에 적어 둔다.**
- **쓰기 전용 키:** 서버의 IAM 키는 `s3:PutObject`(이 버킷)와 `sns:Publish`(이 주제)만 할 수 있다. 서버가 털려도 백업을 읽거나 지울 수 없다. 버킷 버전 관리가 켜져 있어 같은 이름으로 덮어써도 이전 판이 30일 남는다.
- **실패:** 매일 백업이 실패하면 감시가 다음 회차에 알린다. 변경 직전 백업이 실패하면 그 적용 도구는 흐름을 바꾸지 않고 멈춘다. 백업 없이 진행하려면 `OPS_SKIP_PRE_CHANGE=1`을 붙인다.
- **로컬:** 암호화된 묶음 최신 2개를 `/var/backups/oreumit`(700)에 남긴다. 복원할 때 내려받지 않고 쓸 수 있다.
- **크기(추정):** 지금은 수십 MB다. 매분 관측이 400일 쌓이면 DB가 3~4 GB이고 압축 묶음은 1 GB 안팎일 것이다. 한 번 PUT의 상한은 5 GB라 그 전에 나누기를 손봐야 한다. S3 요금은 쌓인 양에 따른다(daily 8개 + weekly 5개 정도).

## 알림

5분마다 검사한다. **같은 문제가 두 번 연속(약 10분) 보이면** 「문제 발생」을 보내고, 없어지면 「해결됨」을 한 번 보낸다. 계속되는 문제는 다시 보내지 않는다.

| 검사 | 기준 |
|---|---|
| 컨테이너(`oreumit-bootstrap`·`oreumit-weather`) | 실행 중이 아님, unhealthy. 재시작 횟수가 늘면 그때 한 번 알린다 |
| 기상청 매분 관측 | `weather.aws_minute` 최신이 15분 넘음. 수집기 마지막 로그 한 줄을 붙인다(키 거부 401·403 확인용) |
| 레이더 | `weather.radar_frame` 최신 수신이 45분 넘음. 마지막 로그를 붙인다 |
| 디스크 | `/` 사용 85% 이상 |
| 메모리 | 사용 가능 300 MB 미만 |
| 백업 | 마지막 시도가 실패했거나, 마지막 성공이 27시간보다 오래됨 |
| 카카오 토큰 | 리프레시 토큰이 14일 안에 끝남. 하루 한 번 `kakao-auth`를 다시 하라고 알린다 |

- **매일 점검:** 09시 이후 첫 회차에 한 줄 요약을 카카오톡으로 보낸다. 컨테이너 수, 문제 수, 마지막 백업, 디스크를 담는다. 이 메시지가 오지 않으면 서버나 알림 경로가 멈춘 것이다. `OPS_DAILY_SUMMARY`는 `kakao`(기본)·`email`·`both`·`off`다.
- **채널:** 이메일은 SNS 주제 구독자에게 가고, 제목은 `[오름잇 서버] …`이다. 카카오톡은 「나에게 보내기」로 200자 안 요약을 보낸다. 한 채널이 실패해도 다른 채널은 보낸다.
- **카카오 토큰:** 리프레시 토큰은 약 2개월 쓸 수 있다. 1개월이 안 남았을 때 갱신하면 카카오가 새 토큰을 준다. 그때마다 `.local/ops-kakao.json`(600)에 저장하므로 알림이 돌고 있는 한 끊기지 않는다. 앱 연결을 끊었거나 오래 쓰지 않아 만료되면(KOE322) `kakao-auth`를 다시 한다.
- **서버 통째 장애:** 서버가 멈추면 이 감시도 멈춘다. 앱의 `GET /api/ops/heartbeat`(앱 저장소)를 바깥 감시 서비스에 걸어 둔다. 수집기 자료가 시간별 요약 30분·레이더 45분보다 늦으면 503이다. 예: UptimeRobot 무료, HTTP(s) 모니터, 5분 간격, 알림은 이메일. 매일 점검 카톡이 오지 않는 것도 같은 신호다.

## 적용 순서 (사용자 실행)

**1. AWS 준비 — 브라우저의 AWS 콘솔 → 오른쪽 위 CloudShell 아이콘**

```bash
curl -fsSLO https://raw.githubusercontent.com/OREUM-IT/jeju-tour-data-analysis/main/deploy/ops/aws-setup.sh
```
```bash
bash aws-setup.sh --email 알림받을주소
```
- 저장소가 비공개라 `curl`이 404면 CloudShell의 Actions → Upload file로 이 파일을 올린 뒤 실행한다.
- 출력 끝의 「ops.py configure 에 넣을 값」 4~5줄을 다음 단계에서 쓴다. Secret은 이때 한 번만 보이니 바로 붙여 넣는다. 채팅이나 메모에 남기지 않는다.
- 메일함의 「AWS Notification - Subscription Confirmation」에서 **Confirm subscription**을 누른다. 누르지 않으면 이메일이 오지 않는다.

**2. 카카오 앱 준비 — developers.kakao.com (선택, 카카오톡 알림을 쓸 때)**
1. 내 애플리케이션: 기존 앱을 쓰거나 새로 추가한다. [앱 키]의 **REST API 키**를 확인한다.
2. [카카오 로그인]을 **활성화**하고, Redirect URI에 `https://localhost`를 등록한다.
3. [동의항목] → **카카오톡 메시지 전송(talk_message)** → 「선택 동의」로 설정한다.
4. [플랫폼] → Web 사이트 도메인에 `https://www.oreumit.com`을 넣는다. 메시지의 「열기」 링크용이다.

**3. Lightsail 서버**

```bash
cd ~/oreumit-agent && git diff --quiet && git diff --cached --quiet && git fetch origin refs/heads/main:refs/remotes/origin/main && git merge --ff-only origin/main
```
```bash
sudo python3 deploy/ops/ops.py configure
```
```bash
sudo python3 deploy/ops/ops.py keygen
```
```bash
sudo python3 deploy/ops/ops.py kakao-auth
```
```bash
sudo bash deploy/apply-ops.sh
```
- `configure`: 1단계 값을 넣는다. 붙여 넣은 Secret 줄은 화면에서 지워진다. 카카오를 쓰면 REST API 키와 `https://localhost`도 넣는다.
- `keygen`: 백업 암호(12자 이상)를 두 번 넣는다. 입력이 보이지 않는 칸에 붙여 넣기가 안 되면 `keygen --visible`을 쓴다. **암호는 비밀번호 관리자에 적어 둔다.** 잃으면 백업을 풀 수 없다.
- `kakao-auth`: 출력된 주소를 휴대폰이나 PC 브라우저에서 열고 로그인·동의한다. 이동한 주소(접속 오류 화면이어도 됨)를 통째로 붙여 넣으면 「카카오톡 알림이 연결됐습니다」 카톡이 온다.
- `apply-ops.sh`: 시험 알림(메일·카톡) → 첫 전체 백업(S3 업로드) → 타이머 설치 순서로 돈다. 마지막 줄이 `ops-applied`이면 끝이다.
- 기록 보기:
```bash
sudo journalctl -u oreumit-ops-monitor -u oreumit-ops-backup --since today --no-pager | tail -20
```

**4. 바깥 감시 (선택)** — UptimeRobot 등에 `https://www.oreumit.com/api/ops/heartbeat` 를 HTTP 모니터(5분)로 등록. 앱 PR 배포 뒤.

## 복원

**연습(분기마다 권장, 운영에 영향 없음).** CloudShell에서 최신 백업과 개인 키의 임시 주소(1시간)를 만든다.

```bash
B=oreumit-backup-계정번호-ap-northeast-2   # aws-setup.sh 가 출력한 버킷
aws s3 ls s3://$B/daily/ --recursive | tail -3
aws s3 ls s3://$B/keys/
aws s3 presign s3://$B/daily/…/oreumit-…-auto.tar.gpg --expires-in 3600
aws s3 presign s3://$B/keys/oreumit-backup-….asc --expires-in 3600
```

서버에서 받은 뒤 연습한다. 연습은 다음 순서로 돈다.
1. 묶음을 풀고 체크섬을 확인한다.
2. Gateway SQLite `integrity_check`를 한다.
3. 네트워크 없는 임시 PostgreSQL(운영과 같은 pgvector 이미지)에 두 덤프를 넣는다.
4. 매분 관측·레이더·흐름·메시지 행 수를 센다.
5. 임시 DB와 풀린 원본을 지운다.

```bash
sudo python3 deploy/ops/ops.py restore-fetch --url '첫 번째 presign 주소'
sudo python3 deploy/ops/ops.py restore-fetch --url '두 번째 presign 주소'
sudo python3 deploy/ops/ops.py restore-drill --file /var/backups/oreumit/restore/oreumit-…tar.gpg --key /var/backups/oreumit/restore/oreumit-backup-….asc
```

**실제 복원(서버를 잃었을 때)** 은 자동화하지 않았다. 순서만 적는다.
1. 새 Lightsail에 Docker를 설치하고 이 저장소를 받는다(29 문서).
2. 위처럼 묶음을 풀어 `.local`을 `deploy/.local`로 되돌린다. `restore-drill --keep`으로 풀린 원본을 남길 수 있다.
3. DB 컨테이너만 빈 볼륨으로 띄운다.
4. `gunzip -c postgres.sql.gz | docker exec -i <postgres> psql -U bootstrap_admin -d postgres`로 넣는다. `langflow-db.sql.gz`도 같은 방법으로 넣는다.
5. Gateway SQLite를 `gateway_state` 볼륨에, Langflow 데이터 tar를 `langflow_data` 볼륨에 둔다.
6. 기존 적용 도구의 `--verify-only`로 확인한다.

처음 실제 복원은 연습 결과를 보며 함께 진행한다.

## AWS 적용 결과 (사용자 제공 출력, 2026-12-02)

작성자가 AWS에서 직접 실행한 결과가 아니다. 사용자는 카카오톡 알림을 쓰지 않기로 했다(운영 알림은 운영자 본인만 받으므로 이메일과 바깥 감시로 충분).

- 첫 시도 문제와 대응(이 PR):
  - CloudShell이 콘솔 리전을 `AWS_REGION`으로 정해 두어 SNS 주제가 `us-east-1`에 만들어졌다. `aws-setup.sh`가 `AWS_REGION`도 바꾸게 고쳤다. 다시 실행했더니 버킷 `ap-northeast-2` 확인, 서울에 주제 생성.
  - `configure`에서 리전 칸에 버킷 이름이 들어가 `keygen` 업로드가 주소를 못 찾았다. 모양 검사를 더했다.
  - 숨김 입력란 붙여 넣기 문제로 `keygen` 암호는 셸 `read`로 받아 표준 입력으로 넘겼다.
  - 설정 출력이 채팅에 붙여지면서 IAM 키 Secret 하나가 노출됐다. 사용자는 키를 바꾸지 않기로 했다(그 키는 이 버킷 PutObject와 이 주제 Publish만 가능). 쓰지 않는 키는 지우도록 안내했다.
- `apply-ops.sh`:
  - 시험 알림 `email: ok`
  - 첫 전체 백업: 10.3초, 암호화 묶음 43 MB, S3 `daily/2026/12/…-daily.tar.gpg` 200
    - langflow-db 33 MB
    - langflow 데이터 9 MB
    - postgres 0.7 MB
    - Gateway SQLite 17 KB
    - `.local` 0.4 MB
  - 타이머: 감시 5분, 백업 다음 실행 19:20 UTC(04:20 KST 무렵)
  - `status`:
    - 컨테이너 9개 모두 `running/healthy`
    - 매분 관측 175초 전, 레이더 320초 전
    - 디스크 6%
    - 문제 없음
  - 마지막 줄 `ops-applied`
- 확인하지 않은 것: 메일 실제 수신(구독 확인 여부), 다음 날 04:20 자동 백업, 운영에서의 복원 연습, 바깥 감시(UptimeRobot) 등록.

## 이 작업 환경에서 확인한 것 (2026-12-01)

- 단위 시험 11건이 통과했다.
  - SigV4가 AWS 공개 예제 서명과 같았다.
  - S3 PUT·SNS를 가짜 서버로 확인했다. SSE 헤더가 붙었다.
  - 카카오: 인가 코드 교환, 접근 토큰 재사용, 갱신, 리프레시 토큰 교체를 확인했다.
  - 감시: 두 번 연속 규칙, 흔들림 무시, 해결 알림, 재시작 알림, 백업 실패·오래됨, 매일 점검 1회, 카카오 만료 알림을 확인했다.
  - 실제 gpg로 암호화 묶음을 왕복했다. 평문이 S3 객체에 없었고, 일요일 `weekly/`와 로컬 2개 보관도 맞았다.
- **실제 Docker 종단 시험**(`ops-docker-e2e.sh`)도 통과했다. 서버와 같은 compose 라벨과 서버와 같은 고정 이미지(pgvector PG17 digest, Node 24.22.1 digest)를 썼다.
  - keygen → 시험 알림 → 변경 직전 백업 → 전체 백업 → 가짜 S3 → 복원 연습이 이어졌다. 덤프 적재 오류 0, 행 수 일치, SQLite `ok`, 풀린 원본 삭제를 확인했다.
  - 감시: 레이더를 2시간 늦추고 수집기를 멈추자 두 번째 회차에 메일·카톡이 갔다. 되살리자 「해결됨」이 갔다.
- 같은 종단 시험을 CI `ops-backup-alerts` 작업에 넣었다.
- 기존 deploy 시험 313건을 다시 돌렸다. 바꾼 적용 도구 4개의 시험은 모두 통과했다. 실패 1건은 main에서도 이 환경의 git 제한으로 실패하는 `test_export_catalog`다.
- 앱 `/api/ops/heartbeat`를 빌드한 서버와 로컬 PostgreSQL로 확인했다. 자료가 없을 때 503, 수집기 형식으로 보낸 뒤 200이었다.

## 확인하지 못한 것

- 실제 AWS(버킷·IAM·SNS)와 실제 카카오 API 호출. `aws-setup.sh`는 CloudShell에서 실행해 보지 않았다.
- Lightsail에서의 systemd 타이머 동작과 실제 DB 크기에서의 백업 시간.
- 운영에서의 복원 연습.
- 카카오 「나에게 보내기」 권한을 받는 데 앱 검수가 필요한지. 개발자 본인 계정은 보통 바로 쓰지만 앱 설정에 따라 다를 수 있다.
