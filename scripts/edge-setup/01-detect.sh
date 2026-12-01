#!/usr/bin/env bash
# Phase 01 detect (P2): resolve the device profile and record the facts.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
# shellcheck source=detect.sh
source "$HERE/detect.sh"
PHASE="01-detect"
export EDGE_SETUP_PHASE="$PHASE"

hash="$(phase_input_hash "$PHASE" "$(profiles_json)")"
if state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

block="$(detect_profile)" || fail "$PHASE" "unknown profile (fail closed)"
block="$(resolve_profile "$(profiles_json)" "${EDGE_SETUP_PROFILE_REQUEST:-auto}" <<<"$block")" \
  || fail "$PHASE" "profile override rejected"

profile="$(awk -F= '$1=="EDGE_PROFILE" {print $2}' <<<"$block")"
ram="$(awk -F= '$1=="RAM_GB" {print $2}' <<<"$block")"
log "profile=$profile arch=$(awk -F= '$1=="ARCH" {print $2}' <<<"$block") ram=${ram}GiB"

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  printf '%s\n' "$block"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

notes=()
while IFS= read -r line; do notes+=("$line"); done <<<"$block"
mark_done "$PHASE" "$hash" "${notes[@]}"
log "done $PHASE"