#!/usr/bin/env bash
# Shared helpers for the edge-setup phases (P2 skeleton).
#
# Sourced by scripts/edge-setup/edge-setup.sh and by every NN-*.sh phase. It
# never runs a phase and never writes outside the paths the phase asks for.
# State lives in /var/lib/edge-setup/state/<phase>.done and holds the kit
# revision plus the phase input hash, so an unchanged phase is SKIPPED on
# rerun. Logs go to /var/log/edge-setup/<ts>.log (0600); secrets are never
# logged.
#
# Test seams (never set in production):
#   EDGE_SETUP_STATE_DIR   state directory (default /var/lib/edge-setup/state)
#   EDGE_SETUP_LOG_DIR     log directory (default /var/log/edge-setup)
#   EDGE_SETUP_SYSROOT     fake root for detection (honoured by detect.sh)
#   EDGE_SETUP_PLAN=1      dry run: phases print the plan, change nothing

edge_lib_dir() {
  # shellcheck disable=SC1090
  cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd
}

# profiles_json: path to the P1 device profiles, from the driver's export or the
# repo layout, so a phase run on its own still resolves it.
profiles_json() {
  if [[ -n "${EDGE_SETUP_PROFILES_JSON:-}" && -f "${EDGE_SETUP_PROFILES_JSON}" ]]; then
    printf '%s\n' "$EDGE_SETUP_PROFILES_JSON"
  else
    printf '%s\n' "$(cd -- "$(edge_lib_dir)/../.." && pwd)/scripts/usb-build/device-profiles.json"
  fi
}

: "${EDGE_SETUP_STATE_DIR:=/var/lib/edge-setup/state}"
: "${EDGE_SETUP_LOG_DIR:=/var/log/edge-setup}"
: "${EDGE_SETUP_PLAN:=0}"
# A phase run on its own (tests, debugging) still needs these; the driver
# exports them for a normal run.
: "${EDGE_SETUP_KIT_REV:=$(cd -- "$(edge_lib_dir)/../.." && git rev-parse --short HEAD 2>/dev/null || printf unknown)}"
: "${EDGE_SETUP_KIT_ROOT:=$(cd -- "$(edge_lib_dir)/../.." && pwd)}"
: "${EDGE_SETUP_LOG_FILE:=${EDGE_SETUP_LOG_DIR}/manual.log}"
: "${EDGE_SETUP_FAILED_FILE:=/var/lib/edge-setup/FAILED}"

# log <message...>: one line to stderr and to the run log. The log file is
# created 0600 and never receives a secret: callers pass the token only as a
# path or a file descriptor.
log() {
  local line ts
  line="[edge-setup] $*"
  ts="${EDGE_SETUP_LOG_FILE:-}"
  printf '%s\n' "$line" >&2
  if [[ -n "$ts" && -d "$(dirname -- "$ts")" ]]; then
    # A log file is created 0600 on first write; an existing file is never
    # widened.
    if [[ ! -e "$ts" ]]; then
      (umask 077; : >>"$ts") 2>/dev/null || :
    fi
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$line" >>"$ts" 2>/dev/null || :
  fi
}

# fail <phase> <message...>: report, drop the FAILED marker and stop the run.
# A --plan run writes nothing, not even the marker: it only reports and exits.
fail() {
  local phase="$1"; shift
  log "FAIL $phase: $*"
  if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && [[ -n "${EDGE_SETUP_FAILED_FILE:-}" ]]; then
    printf 'phase=%s\nlog=%s\nreason=%s\n' \
      "$phase" "${EDGE_SETUP_LOG_FILE:-}" "$*" >"$EDGE_SETUP_FAILED_FILE" 2>/dev/null || :
  fi
  exit 1
}

# require_root: the real entrypoint needs root; a --plan run does not.
require_root() {
  if [[ "${EDGE_SETUP_PLAN}" == 1 ]]; then
    return 0
  fi
  if [[ "$(id -u)" -ne 0 ]]; then
    fail "${EDGE_SETUP_PHASE:-preflight}" "must run as root (or pass --plan)"
  fi
}

# phase_input_hash <phase> <file...>: sha256 over the phase script itself plus
# the named inputs (profile json, config, ...). Missing inputs hash as empty so
# an added input still changes the digest.
phase_input_hash() {
  local phase="$1"; shift
  local dir f
  dir="$(edge_lib_dir)"
  {
    sha256sum -- "$dir/${phase}.sh" 2>/dev/null || printf 'missing-phase-script\n'
    for f in "$@"; do
      if [[ -f "$f" ]]; then
        sha256sum -- "$f"
      else
        printf 'absent %s\n' "$f"
      fi
    done
  } | sha256sum | awk '{print $1}'
}

# state_is_done <phase> <input-hash>: true when the recorded state matches the
# kit revision and the input hash.
state_is_done() {
  local phase="$1" hash="$2" file
  file="${EDGE_SETUP_STATE_DIR}/${phase}.done"
  [[ -f "$file" ]] || return 1
  grep -qx "kit_rev=${EDGE_SETUP_KIT_REV:-}" "$file" 2>/dev/null || return 1
  grep -qx "input_hash=${hash}" "$file" 2>/dev/null || return 1
  return 0
}

# mark_done <phase> <input-hash> [note...]: record the state atomically.
mark_done() {
  local phase="$1" hash="$2"; shift 2
  local dir tmp
  dir="${EDGE_SETUP_STATE_DIR}"
  mkdir -p -- "$dir"
  tmp="$(mktemp "${dir}/.${phase}.XXXXXX")"
  {
    printf 'phase=%s\n' "$phase"
    printf 'kit_rev=%s\n' "${EDGE_SETUP_KIT_REV:-}"
    printf 'input_hash=%s\n' "$hash"
    printf 'finished=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    local note
    for note in "$@"; do printf '%s\n' "$note"; done
  } >"$tmp"
  chmod 0644 -- "$tmp"
  mv -fT -- "$tmp" "${dir}/${phase}.done"
}

# kit_is_read_only <kit-root>: true when findmnt reports the kit mount read-only.
# A kit that is not a separate mount (a repo checkout, a test fixture) counts as
# read-only for the purposes of this check; the caller still treats it as
# read-only and never writes into it.
kit_is_read_only() {
  local root="$1" opts src
  src="$(findmnt -no SOURCE --target "$root" 2>/dev/null || true)"
  [[ -n "$src" ]] || return 0
  opts="$(findmnt -no OPTIONS --target "$root" 2>/dev/null || true)"
  [[ ",${opts}," == *",ro,"* || "${opts}" == ro* ]] && return 0
  return 1
}

# refuse_block_device_writes <path>: fail closed when a path is a block device.
# edge-setup only ever writes to the root filesystem's own disk through the
# phase scripts, and never to a raw block device.
refuse_block_device_writes() {
  local path="$1"
  if [[ -b "$path" ]]; then
    fail "${EDGE_SETUP_PHASE:-preflight}" "refusing to write to block device $path"
  fi
}

# refuse_frozen_archive <path>: the frozen v2 kit is read-only reference data.
# realpath -m resolves a path that does not exist yet without prefixing PWD, so
# an absolute path is matched as written; the exact archive and its children are
# both refused.
refuse_frozen_archive() {
  local path="$1" resolved
  resolved="$(realpath -m -- "$path" 2>/dev/null || printf '%s' "$path")"
  case "$resolved" in
    /home/luandro/edge-workshop-kit-archive|/home/luandro/edge-workshop-kit-archive/*)
      fail "${EDGE_SETUP_PHASE:-preflight}" \
        "refusing to run from the frozen kit archive: $resolved" ;;
  esac
}

# path_inside_frozen_archive <path>: true when a path is the frozen archive or a
# child of it. Used for the --token-file guard (no secrets on the kit/archive).
path_inside_frozen_archive() {
  local resolved
  resolved="$(realpath -m -- "$1" 2>/dev/null || printf '%s' "$1")"
  case "$resolved" in
    /home/luandro/edge-workshop-kit-archive|/home/luandro/edge-workshop-kit-archive/*)
      return 0 ;;
  esac
  return 1
}

# path_is_within <path> <dir>: true when <path> is <dir> or a child of it.
path_is_within() {
  local path="$1" dir="$2" rp rd
  rp="$(realpath -m -- "$path" 2>/dev/null || printf '%s' "$path")"
  rd="$(realpath -m -- "$dir" 2>/dev/null || printf '%s' "$dir")"
  [[ "$rp" == "$rd" || "$rp" == "$rd"/* ]]
}

# on_err: ERR trap body. A phase that dies on an unexpected command failure
# writes the FAILED marker (phase, log path, failing line) so a rerun and the
# operator both see where it stopped. Never fires in --plan mode: a plan run
# must leave no state, no log and no FAILED file.
on_err() {
  local rc="$1" line="$2" cmd="$3"
  (( ${EDGE_SETUP_PLAN:-0} == 1 )) && return 0
  local phase="${EDGE_SETUP_PHASE:-preflight}"
  log "ERROR $phase: command failed (rc=$rc) at line $line: $cmd"
  if [[ -n "${EDGE_SETUP_FAILED_FILE:-}" ]]; then
    printf 'phase=%s\nlog=%s\nreason=rc=%s line=%s cmd=%s\n' \
      "$phase" "${EDGE_SETUP_LOG_FILE:-}" "$rc" "$line" "$cmd" \
      >"$EDGE_SETUP_FAILED_FILE" 2>/dev/null || :
  fi
  return "$rc"
}

# install_err_trap: arm on_err for the current shell (and, with set -E, for the
# functions and subshells it calls).
install_err_trap() {
  trap 'on_err "$?" "$LINENO" "$BASH_COMMAND"' ERR
}

# profile_ram_min_gb <profiles.json> <profile id>: RAM minimum from P1 data.
# The profiles path falls back to the repo copy so a phase run without the
# driver's exports still resolves it.
profile_ram_min_gb() {
  local file="$1" id="$2"
  [[ -n "$file" && -f "$file" ]] || \
    file="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)/scripts/usb-build/device-profiles.json"
  python3 - "$file" "$id" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
dev = data.get("devices", {}).get(sys.argv[2])
if not dev:
    sys.exit(1)
print(int(dev["ram_min_gb"]))
PY
}