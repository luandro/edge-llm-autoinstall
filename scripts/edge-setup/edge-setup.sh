#!/usr/bin/env bash
# edge-setup main driver (P2 skeleton). One idempotent root entrypoint.
#
#   sudo bash scripts/edge-setup/edge-setup.sh [--plan] [--profile auto|<id>] \
#        [--token-file PATH]
#
# --plan prints the detected profile, the disk/swap/deps/model plan and the
# byte totals, then exits 0 WITHOUT changes. A real run executes the NN-*.sh
# phases in order, records state and stops at the first failure.
set -Eeuo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$HERE/../.." && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"

PLAN=0
PROFILE=auto
TOKEN_FILE=""
MARKER=".edge-llm-usb-v3"

while (($#)); do
  case "$1" in
    --plan) PLAN=1 ;;
    --profile) PROFILE="${2:-}"; shift ;;
    --profile=*) PROFILE="${1#*=}" ;;
    --token-file) TOKEN_FILE="${2:-}"; shift ;;
    --token-file=*) TOKEN_FILE="${1#*=}" ;;
    -h|--help)
      sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

if [[ -n "$TOKEN_FILE" && ! -f "$TOKEN_FILE" ]]; then
  printf 'token file not found: %s\n' "$TOKEN_FILE" >&2
  exit 2
fi

export EDGE_SETUP_PLAN="$PLAN"
export EDGE_SETUP_PROFILE_REQUEST="$PROFILE"
export EDGE_SETUP_PROFILES_JSON="$REPO_ROOT/scripts/usb-build/device-profiles.json"
export EDGE_SETUP_TOKEN_FILE="$TOKEN_FILE"
export EDGE_SETUP_REPO_ROOT="$REPO_ROOT"
export EDGE_SETUP_KIT_REV="${EDGE_SETUP_KIT_REV:-$(cd "$REPO_ROOT" && git rev-parse --short HEAD 2>/dev/null || printf 'unknown')}"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
export EDGE_SETUP_LOG_DIR="${EDGE_SETUP_LOG_DIR:-/var/log/edge-setup}"
export EDGE_SETUP_LOG_FILE="${EDGE_SETUP_LOG_DIR}/${TS}.log"
export EDGE_SETUP_FAILED_FILE="${EDGE_SETUP_FAILED_FILE:-/var/lib/edge-setup/FAILED}"
export EDGE_SETUP_PHASE="main"

# The log is 0600. A plan run (or a test log dir that does not exist yet) keeps
# log() writing to stderr only; log() checks the directory before appending.
if (( PLAN == 0 )); then
  mkdir -p -- "$EDGE_SETUP_LOG_DIR" 2>/dev/null || true
  if [[ -d "$EDGE_SETUP_LOG_DIR" ]]; then
    : >>"$EDGE_SETUP_LOG_FILE" 2>/dev/null || true
    chmod 0600 -- "$EDGE_SETUP_LOG_FILE" 2>/dev/null || true
  fi
  rm -f -- "$EDGE_SETUP_FAILED_FILE" 2>/dev/null || true
fi

require_root
refuse_frozen_archive "$REPO_ROOT"

PHASES=(
  00-preflight.sh
  01-detect.sh
  02-disk.sh
  03-swap.sh
  04-os-deps.sh
  05-time.sh
  06-network.sh
  07-users.sh
  12-services.sh
)

if (( PLAN == 1 )); then
  log "PLAN mode: no phase will change anything"
  for phase in "${PHASES[@]}"; do
    export EDGE_SETUP_PHASE="${phase%.sh}"
    log "--- plan ${EDGE_SETUP_PHASE}"
    bash "$HERE/$phase"
  done
  # The model/deps byte totals come from the P1 manifest tool.
  plan_profile="$(cat "${EDGE_SETUP_STATE_DIR}/01-detect.done" 2>/dev/null \
    | awk -F= '$1=="EDGE_PROFILE" {print $2; exit}' || true)"
  if [[ -z "$plan_profile" ]]; then
    plan_profile="$(EDGE_SETUP_PLAN=1 bash "$HERE/01-detect.sh" 2>/dev/null \
      | awk -F= '$1=="EDGE_PROFILE" {print $2; exit}' || true)"
  fi
  if [[ -n "$plan_profile" ]] \
     && python3 "$REPO_ROOT/scripts/usb_manifest.py" device-plan \
          --device "$plan_profile" 2>/dev/null; then
    log "PLAN byte totals above (usb_manifest.py device-plan)"
  else
    log "PLAN byte totals unavailable for profile '${plan_profile:-unknown}'"
  fi
  log "PLAN complete; no changes made"
  exit 0
fi

for phase in "${PHASES[@]}"; do
  export EDGE_SETUP_PHASE="${phase%.sh}"
  log "--- phase ${EDGE_SETUP_PHASE}"
  bash "$HERE/$phase"
done

log "edge-setup complete"