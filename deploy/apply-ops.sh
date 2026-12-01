#!/usr/bin/env bash
# Ops: daily encrypted S3 backup (04:20 KST) + monitor every 5 minutes (email via SNS, KakaoTalk).
#   sudo bash deploy/apply-ops.sh             # notify test → first backup → install and start systemd timers
#   sudo bash deploy/apply-ops.sh --verify-only   # notify test + status, nothing installed
#   sudo bash deploy/apply-ops.sh --disable       # stop and remove the timers (S3 objects and local state stay)
# Before: ops.py configure (AWS values from ops/aws-setup.sh), ops.py keygen, optionally ops.py kakao-auth.
# docs/37-ops-backup-alerts.md
set +x
set -euo pipefail
cd "$(dirname "$0")"
mode=apply
case "${1:-}" in
  "") ;;
  --verify-only) mode=verify ;;
  --disable) mode=disable ;;
  *) echo "사용법: $0 [--verify-only|--disable]" >&2; exit 2 ;;
esac
[[ "$(id -u)" == 0 ]] || { echo 'sudo 로 실행하세요' >&2; exit 1; }
units=(oreumit-ops-backup.service oreumit-ops-backup.timer oreumit-ops-monitor.service oreumit-ops-monitor.timer)
state=/var/lib/oreumit-ops

if [[ "$mode" == disable ]]; then
  systemctl disable --now oreumit-ops-backup.timer oreumit-ops-monitor.timer 2>/dev/null || true
  for u in "${units[@]}"; do rm -f "/etc/systemd/system/$u"; done
  systemctl daemon-reload
  rm -f "$state/timers-installed"
  echo '{"stage":"ops-disabled","note":"S3 백업과 /var/lib/oreumit-ops 상태는 남습니다"}'
  exit 0
fi

for f in .local/ops.env .local/backup-public.asc; do
  [[ -f "$f" ]] || { echo "$f 가 없습니다. 먼저 sudo python3 deploy/ops/ops.py configure / keygen" >&2; exit 1; }
done
command -v gpg >/dev/null || { echo 'gpg 가 없습니다: sudo apt-get install -y gnupg' >&2; exit 1; }

echo '{"stage":"notify-test","note":"이메일(SNS)·카카오톡으로 시험 알림을 보냅니다"}'
python3 ops/ops.py notify-test || { echo '알림 시험이 실패했습니다. 메일 구독 확인(Confirm subscription)·키 값·kakao-auth 를 확인하세요.' >&2; exit 1; }
if [[ "$mode" == verify ]]; then
  python3 ops/ops.py status
  echo '{"stage":"ops-verified","installed":false}'
  exit 0
fi

echo '{"stage":"first-backup","note":"전체 백업을 한 번 만들어 S3 에 올립니다 (DB 크기에 따라 몇 분)"}'
python3 ops/ops.py backup --label daily

ops="$(pwd)/ops/ops.py"
cat > /etc/systemd/system/oreumit-ops-backup.service <<UNIT
[Unit]
Description=OREUM IT encrypted backup to S3 (docs/37)
After=docker.service
Wants=docker.service
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $ops backup --label auto
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=3h
UNIT
cat > /etc/systemd/system/oreumit-ops-backup.timer <<'UNIT'
[Unit]
Description=Daily OREUM IT backup at 04:20 KST
[Timer]
OnCalendar=*-*-* 04:20:00 Asia/Seoul
RandomizedDelaySec=300
Persistent=true
[Install]
WantedBy=timers.target
UNIT
cat > /etc/systemd/system/oreumit-ops-monitor.service <<UNIT
[Unit]
Description=OREUM IT monitor pass (docs/37)
After=docker.service
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $ops monitor
TimeoutStartSec=4min
UNIT
cat > /etc/systemd/system/oreumit-ops-monitor.timer <<'UNIT'
[Unit]
Description=OREUM IT monitor every 5 minutes
[Timer]
OnBootSec=3min
OnCalendar=*:0/5
Persistent=false
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
systemctl enable --now oreumit-ops-backup.timer oreumit-ops-monitor.timer
mkdir -p "$state" && chmod 700 "$state" && touch "$state/timers-installed"
systemctl start oreumit-ops-monitor.service
python3 ops/ops.py status
systemctl list-timers 'oreumit-ops-*' --no-pager
echo '{"stage":"ops-applied","backup":"매일 04:20 KST","monitor":"5분마다","logs":"sudo journalctl -u oreumit-ops-monitor -u oreumit-ops-backup --since today"}'
