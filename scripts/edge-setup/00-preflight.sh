#!/usr/bin/env bash
# Phase 00 preflight (P2): architecture, glibc, systemd, os-release, kit sums.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="00-preflight"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap
: "${EDGE_SETUP_KIT_ROOT:=${EDGE_SETUP_REPO_ROOT:-$(cd "$HERE/../.." && pwd)}}"

hash="$(phase_input_hash "$PHASE" "$(profiles_json)" "$EDGE_SETUP_KIT_ROOT/SHA256SUMS")"
# --plan always recomputes; only a real run may SKIP on matching state.
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

arch="$(uname -m 2>/dev/null || printf unknown)"
case "$arch" in
  aarch64|x86_64) log "arch ok: $arch" ;;
  *) fail "$PHASE" "unsupported architecture $arch" ;;
esac

# `|| true` keeps pipefail from aborting the run when getconf is unavailable.
glibc="$( { getconf GNU_LIBC_VERSION 2>/dev/null || true; } | awk '{print $2}')"
if [[ "$glibc" =~ ^[0-9]+\.[0-9]+$ ]] \
   && [[ "$(printf '%s\n' 2.36 "$glibc" | sort -V | head -1)" == 2.36 ]]; then
  log "glibc ok: $glibc"
else
  if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
    log "PLAN glibc ${glibc:-unknown} < 2.36 (would fail)"
  else
    fail "$PHASE" "glibc ${glibc:-unknown} < 2.36"
  fi
fi

if [[ -d /run/systemd/system ]] || command -v systemctl >/dev/null 2>&1; then
  log "systemd present"
else
  if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
    log "PLAN systemd not present (would fail closed on a real run)"
  else
    fail "$PHASE" "systemd not present"
  fi
fi

os_id=""; os_ver=""
# shellcheck disable=SC1091
. /etc/os-release 2>/dev/null || true
os_id="${ID:-}"; os_ver="${VERSION_ID:-}"
log "os-release: ${os_id:-unknown} ${os_ver:-unknown}"
if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN os-deps: offline apt from kit debs (recorded, not installed)"
fi

# The kit's SHA256SUMS must verify; a missing or mismatched file fails closed.
sums="$EDGE_SETUP_KIT_ROOT/SHA256SUMS"
if [[ -f "$sums" ]] && (cd "$EDGE_SETUP_KIT_ROOT" && sha256sum --strict -c SHA256SUMS >/dev/null 2>&1); then
  log "kit SHA256SUMS ok"
else
  if (( ${EDGE_SETUP_PLAN:-0} == 1 )) && [[ ! -f "$sums" ]]; then
    log "PLAN kit SHA256SUMS absent in $EDGE_SETUP_KIT_ROOT (would fail closed)"
  else
    fail "$PHASE" "kit SHA256SUMS missing or mismatched in $EDGE_SETUP_KIT_ROOT"
  fi
fi

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi
mark_done "$PHASE" "$hash" "arch=$arch" "glibc=$glibc" "os=${os_id}:${os_ver}"
log "done $PHASE"