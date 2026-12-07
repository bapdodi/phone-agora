#!/usr/bin/env bash
# Drop-in compatibility wrapper for legacy `devlock.sh` callers:
#   devlock-compat.sh acquire <device> <owner> <purpose> [wait_sec=900] [ttl_sec=1500]
#   devlock-compat.sh release <device> <owner> [handoff_note]
#   devlock-compat.sh status
set -euo pipefail

AGORA_BIN="${PHONE_AGORA_BIN:-phone-agora}"
cmd="${1:-status}"

case "$cmd" in
  acquire)
    dev="${2:?device required}"
    owner="${3:?owner required}"
    purpose="${4:-}"
    wait_sec="${5:-900}"
    ttl_sec="${6:-1500}"
    exec "$AGORA_BIN" claim "$dev" --owner "$owner" --purpose "$purpose" --wait "$wait_sec" --ttl "$ttl_sec" --pid "${DEVLOCK_PID:-0}"
    ;;
  release)
    dev="${2:?device required}"
    owner="${3:?owner required}"
    handoff="${4:-}"
    exec "$AGORA_BIN" release "$dev" --owner "$owner" --handoff "$handoff"
    ;;
  status)
    exec "$AGORA_BIN" board
    ;;
  *)
    echo "Usage: $0 {acquire|release|status} ..." >&2
    exit 1
    ;;
esac
