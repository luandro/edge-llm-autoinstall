#!/usr/bin/env bash
# Phase 06 network (P2): DNS + HTTPS to api.telegram.org only. Never fatal.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="06-network"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

wan_ok=false
if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN would check DNS + HTTPS to api.telegram.org only"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

if getent hosts api.telegram.org >/dev/null 2>&1 \
   && curl -fsS --max-time 8 -o /dev/null https://api.telegram.org/ 2>/dev/null; then
  wan_ok=true
fi
log "wan_ok=$wan_ok (telegram phases defer when false)"
mark_done "$PHASE" "$hash" "wan_ok=$wan_ok"
log "done $PHASE"