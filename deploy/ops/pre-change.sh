# Sourced by the flow-changing apply helpers (cwd = deploy/). Backs up the Langflow DB, Gateway state and
# .local just before the flow is replaced, to S3 pre-change/ (31 days). docs/37-ops-backup-alerts.md
# No-op until ops is set up (.local/ops.env + .local/backup-public.asc). A failed backup stops the change;
# OPS_SKIP_PRE_CHANGE=1 proceeds without it (say so when you do).
ops_pre_change_backup() {
  local reason="$1" dir="${OPS_LOCAL_DIR:-.local}"
  if [[ ! -f "$dir/ops.env" || ! -f "$dir/backup-public.asc" ]]; then
    return 0
  fi
  if [[ "${OPS_SKIP_PRE_CHANGE:-}" == 1 ]]; then
    echo '{"stage":"pre-change-backup","skipped":"OPS_SKIP_PRE_CHANGE=1"}'
    return 0
  fi
  echo '{"stage":"pre-change-backup","note":"흐름을 바꾸기 전에 Langflow DB · Gateway 상태 · 설정을 S3 pre-change/ 에 백업합니다"}'
  if ! python3 "${OPS_PY:-ops/ops.py}" backup --label pre-change --only langflow --reason "$reason"; then
    echo '변경 전 백업이 실패해 변경하지 않았습니다. 원인을 고친 뒤 다시 실행하거나, 백업 없이 진행하려면 OPS_SKIP_PRE_CHANGE=1 을 붙이세요.' >&2
    return 1
  fi
}
