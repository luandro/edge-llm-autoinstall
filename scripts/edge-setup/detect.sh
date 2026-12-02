#!/usr/bin/env bash
# Profile detection for edge-setup (P2). Source this file; it defines
# detect_profile and prints a KEY=VALUE block on stdout.
#
# Input: EDGE_SETUP_SYSROOT (a fixture root honoured ONLY when EDGE_SETUP_PLAN=1)
# or the real /proc/device-tree/model and /proc/meminfo. Output keys:
#   EDGE_PROFILE ARCH RAM_GB CPU_MODEL DRM_VENDOR VULKAN PROFILE_SOURCE
#   EDGE_RAM_MIN_GB EDGE_PROFILE_NOTE
# An explicit EDGE_SETUP_PROFILE_REQUEST (the --profile flag) is applied here,
# allowed only when the detected RAM is at least the profile minimum from the
# P1 data. Detection fails closed (nonzero) when nothing matches.
#
# Every optional variable is read with ${VAR:-} so the file is safe to source
# under `set -u` on a real host.

edge_detect_root() {
  # The fixture is a test seam: a real run must detect from /proc, never from a
  # stale fixture left in the environment.
  if [[ "${EDGE_SETUP_PLAN:-0}" == 1 ]]; then
    printf '%s\n' "${EDGE_SETUP_SYSROOT:-}"
  else
    printf '%s\n' ""
  fi
}

edge_detect_arch() {
  local root="${EDGE_SETUP_SYSROOT:-}" arch=""
  if [[ "${EDGE_SETUP_PLAN:-0}" == 1 && -n "$root" && -f "$root/proc/device-tree/arch" ]]; then
    arch="$(cat -- "$root/proc/device-tree/arch" 2>/dev/null || true)"
  fi
  # An x86_64 fixture has no device-tree/arch; uname describes the test host.
  [[ -n "$arch" ]] || arch="$(uname -m 2>/dev/null || printf unknown)"
  printf '%s\n' "$arch"
}

edge_detect_ram_gb() {
  local root mem=""
  root="$(edge_detect_root)"
  if [[ -n "$root" ]]; then
    mem="$(awk '/^MemTotal:/ {print $2}' "$root/proc/meminfo" 2>/dev/null || true)"
  else
    mem="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || true)"
  fi
  [[ "$mem" =~ ^[0-9]+$ ]] || { printf '0\n'; return 0; }
  # GiB, rounded to the nearest whole GiB.
  awk -v kb="$mem" 'BEGIN { printf "%d\n", (kb / 1048576) + 0.5 }'
}

edge_detect_cpu_model() {
  local root model=""
  root="$(edge_detect_root)"
  if [[ -n "$root" ]]; then
    model="$(awk -F': ' '/^model name|^Model/ {print $2; exit}' \
      "$root/proc/cpuinfo" 2>/dev/null || true)"
  else
    model="$(awk -F': ' '/^model name|^Model/ {print $2; exit}' /proc/cpuinfo 2>/dev/null || true)"
  fi
  printf '%s\n' "${model:-unknown}"
}

edge_detect_drm_vendor() {
  local root="" vendor card
  # The sysroot fixture is honoured ONLY in --plan mode; a real run must read
  # the real /sys, never a stale fixture left in the environment.
  if [[ "${EDGE_SETUP_PLAN:-0}" == 1 ]]; then
    root="${EDGE_SETUP_SYSROOT:-}"
  fi
  for vendor in "$root/sys/class/drm" /sys/class/drm; do
    [[ -n "$vendor" && -d "$vendor" ]] || continue
    for card in "$vendor"/card*/device/vendor; do
      [[ -f "$card" ]] || continue
      case "$(cat -- "$card" 2>/dev/null || true)" in
        0x1002) printf 'amd\n'; return 0 ;;
        0x8086) printf 'intel\n'; return 0 ;;
      esac
    done
  done
  printf 'none\n'
}

edge_detect_vulkan() {
  local root
  root="$(edge_detect_root)"
  if [[ -z "$root" ]] && command -v vulkaninfo >/dev/null 2>&1; then
    if vulkaninfo --summary >/dev/null 2>&1; then
      printf 'present\n'; return 0
    fi
  fi
  printf 'absent\n'
}

# edge_profile_override <ram>: apply EDGE_SETUP_PROFILE_REQUEST, if any, and
# echo the override lines. Returns 0 when the override is allowed (or absent),
# 1 when it is rejected. The caller turns a rejection into a fail-closed exit.
edge_profile_override() {
  local ram="$1" req req_min
  req="${EDGE_SETUP_PROFILE_REQUEST:-auto}"
  [[ -n "$req" && "$req" != auto ]] || return 0
  req_min="$(profile_ram_min_gb "${EDGE_SETUP_PROFILES_JSON:-}" "$req" 2>/dev/null)" || req_min=""
  if [[ -z "$req_min" ]]; then
    printf 'EDGE_PROFILE_ERROR=unknown-profile\n'
    return 1
  fi
  if (( ram < req_min )); then
    printf 'EDGE_PROFILE_ERROR=override-below-min\n'
    printf 'EDGE_OVERRIDE_MIN_GB=%s\n' "$req_min"
    return 1
  fi
  printf 'EDGE_PROFILE=%s\n' "$req"
  printf 'PROFILE_SOURCE=override\n'
  printf 'EDGE_RAM_MIN_GB=%s\n' "$req_min"
  return 0
}

# detect_profile: echo the KEY=VALUE block. Returns nonzero when unknown and no
# valid --profile override applies, or when an explicit override is rejected.
detect_profile() {
  local arch ram model drm vulkan profile src note ram_min dt ov
  arch="$(edge_detect_arch)"
  ram="$(edge_detect_ram_gb)"
  model="$(edge_detect_cpu_model)"
  drm="$(edge_detect_drm_vendor)"
  vulkan="$(edge_detect_vulkan)"

  dt=""
  if [[ -n "$(edge_detect_root)" ]]; then
    dt="$(cat -- "$(edge_detect_root)/proc/device-tree/model" 2>/dev/null || true)"
  elif [[ -r /proc/device-tree/model ]]; then
    dt="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || true)"
  fi

  src="auto"
  note="detected"
  if [[ "$arch" == aarch64 && "$dt" == *"Raspberry Pi 5"* ]] \
     && (( ram >= 3 && ram <= 6 )); then
    profile="pi5-4gb"; src="device-tree+meminfo"; ram_min=4
  elif [[ "$arch" == x86_64 ]] && (( ram >= 13 && ram <= 20 )); then
    profile="nuc-16gb"; src="meminfo"; ram_min=16
  elif [[ "$arch" == x86_64 ]] && (( ram >= 27 )); then
    profile="gmktec-32gb"; src="meminfo"; ram_min=32
  else
    # Nothing matched. A valid --profile override still succeeds (fail closed
    # only when the override is unknown or below the profile RAM minimum), so an
    # operator can force a profile on a host the auto rules do not recognise.
    if ov="$(edge_profile_override "$ram")" && [[ -n "$ov" ]]; then
      printf 'ARCH=%s\n' "$arch"
      printf 'RAM_GB=%s\n' "$ram"
      printf 'CPU_MODEL=%s\n' "${model:-unknown}"
      printf 'DRM_VENDOR=%s\n' "$drm"
      printf 'VULKAN=%s\n' "$vulkan"
      printf '%s\n' "$ov"
      printf 'EDGE_PROFILE_NOTE=override-on-unmatched-host\n'
      return 0
    fi
    printf 'EDGE_PROFILE=\n'
    printf 'ARCH=%s\n' "$arch"
    printf 'RAM_GB=%s\n' "$ram"
    printf '%s\n' "$ov"
    printf 'EDGE_PROFILE_ERROR=unknown\n'
    return 1
  fi

  if ! ov="$(edge_profile_override "$ram")"; then
    printf '%s\n' "$ov"
    return 1
  fi

  block="$(
    printf 'EDGE_PROFILE=%s\n' "$profile"
    printf 'ARCH=%s\n' "$arch"
    printf 'RAM_GB=%s\n' "$ram"
    printf 'CPU_MODEL=%s\n' "${model:-unknown}"
    printf 'DRM_VENDOR=%s\n' "$drm"
    printf 'VULKAN=%s\n' "$vulkan"
    printf 'PROFILE_SOURCE=%s\n' "$src"
    printf 'EDGE_RAM_MIN_GB=%s\n' "$ram_min"
    printf 'EDGE_PROFILE_NOTE=%s\n' "$note"
  )"

  if [[ -n "$ov" ]]; then
    awk -F= -v ov="$ov" '
      BEGIN { n = split(ov, line, "\n"); for (i = 1; i <= n; i++) {
        split(line[i], kv, "="); over[kv[1]] = line[i] } }
      ($1 in over) { print over[$1]; next }
      { print }
    ' <<<"$block"
  else
    printf '%s\n' "$block"
  fi
  return 0
}

# resolve_profile <profiles.json> <requested>: apply --profile on top of the
# detected block (read from stdin). An override is allowed only when the
# detected RAM is at least the profile minimum from the P1 data.
resolve_profile() {
  local file="$1" requested="$2" block ram id min
  block="$(cat)"
  ram="$(awk -F= '$1=="RAM_GB" {print $2}' <<<"$block")"
  if [[ "$requested" == "auto" || -z "$requested" ]]; then
    printf '%s\n' "$block"
    return 0
  fi
  id="$requested"
  min="$(profile_ram_min_gb "${EDGE_SETUP_PROFILES_JSON:-}" "$id" 2>/dev/null)" || min=""
  if [[ -z "$min" ]]; then
    printf 'EDGE_PROFILE_ERROR=unknown-profile\n'
    return 1
  fi
  if (( ram < min )); then
    printf 'EDGE_PROFILE_ERROR=override-below-min\n'
    return 1
  fi
  awk -F= -v id="$id" -v min="$min" '
    $1=="EDGE_PROFILE" {print "EDGE_PROFILE=" id; next}
    $1=="EDGE_RAM_MIN_GB" {print "EDGE_RAM_MIN_GB=" min; next}
    $1=="PROFILE_SOURCE" {print "PROFILE_SOURCE=override"; next}
    {print}
  ' <<<"$block"
}