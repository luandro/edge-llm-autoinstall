#!/usr/bin/env bash
# Phase 04 os-deps (P2 STUB): offline apt from the kit's per-OS deb set.
# P5 implements the file repo. This skeleton records state and prints the TODO.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="04-os-deps"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

log "TODO(P5): offline apt from kit debs (debs/<os-id>-<ver>/<arch>/)"
if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN $PHASE ok (stub, no changes)"
  exit 0
fi
mark_done "$PHASE" "$hash" "stub=P5"
log "done $PHASE (stub)"