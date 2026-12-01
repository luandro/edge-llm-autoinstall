#!/usr/bin/env bash
# Phase 03 swap (P2): zram from the profile, swapfile when root is not SD/eMMC.
# In --plan and in tests this phase prints the target config and changes
# nothing. The swapfile is capped at min(RAM, 4 GiB).
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="03-swap"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

# 01-detect.done is an input: a --profile change (which rewrites it) must
# invalidate the swap phase too.
hash="$(phase_input_hash "$PHASE" "$(profiles_json)" "${EDGE_SETUP_STATE_DIR}/01-detect.done")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

profile="${EDGE_SETUP_PROFILE:-}"
ram="${EDGE_SETUP_RAM_GB:-}"
if [[ -z "$profile" || -z "$ram" ]]; then
  if [[ -f "${EDGE_SETUP_STATE_DIR}/01-detect.done" ]]; then
    [[ -n "$profile" ]] || profile="$(awk -F= '$1=="EDGE_PROFILE" {print $2; exit}' \
      "${EDGE_SETUP_STATE_DIR}/01-detect.done" 2>/dev/null || true)"
    [[ -n "$ram" ]] || ram="$(awk -F= '$1=="RAM_GB" {print $2; exit}' \
      "${EDGE_SETUP_STATE_DIR}/01-detect.done" 2>/dev/null || true)"
  fi
fi
# A plan run has no state file yet; detect on the fly (read-only) so the plan
# shows the real profile's swap shape.
if [[ -z "$profile" || -z "$ram" ]]; then
  # shellcheck source=detect.sh
  source "$HERE/detect.sh"
  block="$(detect_profile 2>/dev/null || true)"
  [[ -n "$profile" ]] || profile="$(awk -F= '$1=="EDGE_PROFILE" {print $2}' <<<"$block")"
  [[ -n "$ram" ]] || ram="$(awk -F= '$1=="RAM_GB" {print $2}' <<<"$block")"
fi

# Fail closed: never default to pi5-4gb / 4 GiB when detection could not resolve.
if [[ -z "$profile" || -z "$ram" ]]; then
  fail "$PHASE" "cannot resolve profile/RAM (profile='${profile:-}' ram='${ram:-}')"
fi

swap_kind="$(python3 - "$(profiles_json)" "$profile" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print(d["swap"])
PY
)" || fail "$PHASE" "unknown profile '$profile' in $(profiles_json)"

# zram size: 100% RAM on D1 (zram-only), min(RAM/2, 8 GiB) on D2/D3.
if [[ "$swap_kind" == "zram-only" ]]; then
  zram_mb=$((ram * 1024))
else
  zram_mb=$((ram * 512))
  (( zram_mb > 8192 )) && zram_mb=8192
fi

# Swapfile size is capped at min(RAM, 4 GiB) = 4096 MiB, never ram*1024.
swapfile_mb=$((ram * 1024))
(( swapfile_mb > 4096 )) && swapfile_mb=4096

conf="/etc/systemd/zram-generator.conf"
log "profile=$profile swap=$swap_kind zram=${zram_mb}MiB swapfile=${swapfile_mb}MiB zstd priority=100"

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  printf '[zram0]\nzram-size = %s\ncompression-algorithm = zstd\nswap-priority = 100\n' "$zram_mb"
  if [[ "$swap_kind" == "zram+swapfile" ]]; then
    printf '# swapfile /swapfile size=%sMiB pri=10 (not on SD/eMMC)\n' "$swapfile_mb"
  fi
  printf '# /etc/sysctl.d/90-edge.conf: vm.swappiness=%s vm.page-cluster=0\n' \
    "$([[ "$swap_kind" == zram-only ]] && printf 150 || printf 60)"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

install -d -m 0755 /etc/systemd
printf '[zram0]\nzram-size = %s\ncompression-algorithm = zstd\nswap-priority = 100\n' \
  "$zram_mb" >"$conf"
chmod 0644 -- "$conf"
install -d -m 0755 /etc/sysctl.d
printf 'vm.swappiness=%s\nvm.page-cluster=0\n' \
  "$([[ "$swap_kind" == zram-only ]] && printf 150 || printf 60)" \
  >/etc/sysctl.d/90-edge.conf
chmod 0644 -- /etc/sysctl.d/90-edge.conf
systemctl daemon-reload 2>/dev/null || true
mark_done "$PHASE" "$hash" "swap=$swap_kind" "zram_mb=$zram_mb" "swapfile_mb=$swapfile_mb"
log "done $PHASE"