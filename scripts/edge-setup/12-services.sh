#!/usr/bin/env bash
# Phase 12 services (P2 STUB): enable edge-hermes-gateway.service and friends.
# P4 implements the units. This skeleton records state and prints the TODO.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="12-services"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

log "TODO(P4): enable edge-hermes-gateway.service (+ edge-health.timer)"
if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN $PHASE ok (stub, no changes)"
  exit 0
fi
mark_done "$PHASE" "$hash" "stub=P4"
log "done $PHASE (stub)"