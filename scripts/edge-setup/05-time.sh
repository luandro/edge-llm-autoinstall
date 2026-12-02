#!/usr/bin/env bash
# Phase 05 time (P2): enable systemd-timesyncd, note a fake-hwclock floor.
# Never fatal. In tests/--plan this phase is a no-op that records the plan.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="05-time"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN would run: systemctl enable --now systemd-timesyncd"
  log "PLAN clock floor: kit build date if the clock is older (fake-hwclock)"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl enable --now systemd-timesyncd 2>/dev/null || log "timesyncd enable failed (non-fatal)"
fi

now_epoch="$(date +%s)"
kit_epoch="$(date -d "${EDGE_SETUP_KIT_BUILD_DATE:-2026-12-01}" +%s 2>/dev/null || printf 0)"
if (( kit_epoch > 0 && now_epoch < kit_epoch )); then
  log "clock ${now_epoch} older than kit build date; a fake-hwclock floor is noted (non-fatal)"
fi
log "timedatectl: $(timedatectl show -p NTPSynchronized --value 2>/dev/null || printf unknown)"

mark_done "$PHASE" "$hash" "ntp_requested=1"
log "done $PHASE"