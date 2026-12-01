#!/usr/bin/env bash
# Phase 07 users (P2): create the system user 'edge' when absent. Idempotent.
# In tests (EDGE_SETUP_SYSROOT) or --plan this phase only prints the plan.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="07-users"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

if (( ${EDGE_SETUP_PLAN:-0} == 1 )) || [[ -n "${EDGE_SETUP_SYSROOT:-}" ]]; then
  log "PLAN would run: useradd --system --no-create-home --home-dir /var/lib/edge --shell /usr/sbin/nologin edge"
  log "PLAN would create: /var/lib/edge, /var/lib/edge/workspace"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

if id edge >/dev/null 2>&1; then
  log "user edge already present"
else
  useradd --system --no-create-home --home-dir /var/lib/edge \
    --shell /usr/sbin/nologin edge || fail "$PHASE" "useradd edge failed"
  log "created user edge"
fi
install -d -m 0750 -o edge -g edge /var/lib/edge /var/lib/edge/workspace

mark_done "$PHASE" "$hash" "user=edge"
log "done $PHASE"