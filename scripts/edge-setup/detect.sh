#!/usr/bin/env bash
# Profile detection for edge-setup (P2). Source this file; it defines
# detect_profile and prints a KEY=VALUE block on stdout.
#
# Input: EDGE_SETUP_SYSROOT (a fixture root used by the tests) or the real
# /proc/device-tree/model and /proc/meminfo. Output keys:
#   EDGE_PROFILE ARCH RAM_GB CPU_MODEL DRM_VENDOR VULKAN PROFILE_SOURCE
#   EDGE_RAM_MIN_GB EDGE_PROFILE_NOTE
# An explicit EDGE_SETUP_PROFILE_REQUEST (the --profile flag) is applied here,
# allowed only when the detected RAM is at least the profile minimum from the
# P1 data. Detection fails closed (nonzero) when nothing matches.

edge_detect_root() {
  printf '%s\n' "${EDGE_SETUP_SYSROOT:-}"
}

edge_detect_arch() {
  local root arch
  root="$(edge_detect_root)"
  if [[ -n "$root" && -f "$root/proc/device-tree/arch" ]]; then
    arch="$(cat -- "$root/proc/device-tree/arch" 2>/dev/null || true)"
  fi
  # An x86_64 fixture has no device-tree/arch; uname describes the test host.
  [[ -n "$arch" ]] || arch="$(uname -m)"
  printf '%s\n' "$arch"
}

edge_detect_ram_gb() {
  local root mem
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
  local root
  root="$(edge_detect_root)"
  if [[ -n "$root" ]]; then
    awk -F': ' '/^model name|^Model/ {print $2; exit}' \
      "$root/proc/cpuinfo" 2>/dev/null || true
  else
    awk -F': ' '/^model name|^Model/ {print $2; exit}' /proc/cpuinfo 2>/dev/null || true
  fi
}

edge_detect_drm_vendor() {
  local root vendor card
  root="$(edge_detect_root)"
  for vendor in "$root/sys/class/drm" /sys/class/drm; do
    [[ -d "$vendor" ]] || continue
    for card in "$vendor"/card*/device/vendor; do
      [[ -f "$card" ]] || continue
      case "$(cat -- "$card" 2>/dev/null)" in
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

# detect_profile: echo the KEY=VALUE block. Returns nonzero when unknown or
# when an explicit override is rejected.
detect_profile() {
  local arch ram model drm vulkan profile src note ram_min dt
  arch="$(edge_detect_arch)"
  ram="$(edge_detect_ram_gb)"
  model="$(edge_detect_cpu_model)"
  drm="$(edge_detect_drm_vendor)"
  vulkan="$(edge_detect_vulkan)"

  dt=""
  if [[ -n "${EDGE_SETUP_SYSROOT:-}" ]]; then
    dt="$(cat -- "$EDGE_SETUP_SYSROOT/proc/device-tree/model" 2>/dev/null || true)"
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
    # An explicit override still gets the RAM-minimum guard before the unknown
    # verdict, so a rejected override is reported as such.
    local ov
    if ov="$(edge_profile_override "$ram")"; then
      printf 'EDGE_PROFILE=\n'
      printf 'ARCH=%s\n' "$arch"
      printf 'RAM_GB=%s\n' "$ram"
      printf '%s\n' "$ov"
      printf 'EDGE_PROFILE_ERROR=unknown\n'
    else
      printf 'EDGE_PROFILE=\n'
      printf 'ARCH=%s\n' "$arch"
      printf 'RAM_GB=%s\n' "$ram"
      printf '%s\n' "$ov"
    fi
    return 1
  fi

  local ov block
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