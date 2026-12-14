#!/usr/bin/env bash
# Phase 08 llm (P3): install the profile's primary + alternative LLMs offline.
#
# Copies each referenced LLM artifact's GGUF(s) (including non-standalone adapter
# dependencies, e.g. lfm3-hermes-lora-f16 needs lfm3-17b-q4) and the matching
# llama-server binary (CPU build, or the Vulkan build when accel==vulkan) from
# the read-only kit (EDGE_SETUP_KIT_ROOT) into /opt/edge/llm/, then renders one
# <id>.args per primary+alt, writes the systemd units and runs the G1 health
# check (GET /v1/models must report n_ctx >= 64000).
#
# --plan prints what WOULD be copied / rendered / checked and changes nothing.
# A real run needs root and a verified kit. No downloads: the kit packs are
# operator-provided at P5; tests drive this with a fixture kit + --plan.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
# shellcheck source=usb-common.sh
source "$(cd -- "$HERE/../.." && pwd)/scripts/usb-common.sh"
PHASE="08-llm"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE" "$(profiles_json)" "${EDGE_SETUP_STATE_DIR}/01-detect.done")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

# --- Resolve the profile from 01-detect state (or live detection under --plan).
profile="${EDGE_SETUP_PROFILE:-}"
accel=""
context=""
if [[ -z "$profile" && -f "${EDGE_SETUP_STATE_DIR}/01-detect.done" ]]; then
  profile="$(awk -F= '$1=="EDGE_PROFILE" {print $2; exit}' \
    "${EDGE_SETUP_STATE_DIR}/01-detect.done" 2>/dev/null || true)"
fi
if [[ -z "$profile" ]]; then
  # shellcheck source=detect.sh
  source "$HERE/detect.sh"
  block="$(detect_profile 2>/dev/null || true)"
  profile="$(awk -F= '$1=="EDGE_PROFILE" {print $2}' <<<"$block")"
fi
if [[ -z "$profile" ]]; then
  fail "$PHASE" "cannot resolve profile (fail closed)"
fi

# arch accel context -> one line, read straight from the P1 profile.
read -r accel context < <(python3 - "$(profiles_json)" "$profile" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print(d["accel"], int(d["context"]))
PY
) || fail "$PHASE" "unknown profile '$profile' in $(profiles_json)"

kit="${EDGE_SETUP_KIT_ROOT:-}"
if [[ -z "$kit" || ! -d "$kit" ]]; then
  fail "$PHASE" "kit root not set or missing: '${kit:-}'"
fi
refuse_frozen_archive "$kit"
arch="$(uname -m)"
# Test seam: a real run uses /opt/edge/llm and /etc/systemd/system; tests point
# these at a temp root so a real run never touches the host.
dest="${EDGE_LLM_DEST:-/opt/edge/llm}"
units="${EDGE_LLM_UNITS_DIR:-/etc/systemd/system}"
edgectl="${EDGE_LLM_EDGECTL:-/usr/local/bin/edgectl}"
bin_name="llama-server"
[[ "$accel" == vulkan ]] && bin_name="llama-server-vulkan"

# Free-space check (reuses install.sh:360-364 logic): sum the referenced
# artifact bytes from the P1 manifest and require that much free on $dest.
need_bytes="$(python3 - "$(profiles_json)" "$profile" "$(cd -- "$HERE/../.." && pwd)/scripts/usb-build/artifacts.json" <<'PY'
import json, sys
prof = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
art = {a["id"]: a for a in json.load(open(sys.argv[3], encoding="utf-8"))["artifacts"]}
seen, total = set(), 0
# tier2_llm is the optional Tier-2 router (D2/D3): its GGUF must be on disk too,
# so it counts toward the free-space requirement.
for role in ("primary_llm", "alt_llm_a", "alt_llm_b", "tier2_llm"):
    for aid in prof["roles"].get(role, []):
        if aid in seen or aid not in art:
            continue
        seen.add(aid)
        total += int(art[aid].get("bytes") or 0)
print(total)
PY
)" || fail "$PHASE" "could not compute required bytes"

free_check() {
  # $1 = required bytes; echoes free bytes on the filesystem holding $dest.
  local parent
  parent="$(dirname -- "$dest")"
  [[ -d "$parent" ]] || parent="/"
  df -B1 -- "$parent" 2>/dev/null | awk 'NR==2 {print $4}'
}

# Render the full llama-server argument string for one artifact id to stdout.
# The LFM3 base+LoRA pair runs merged (base + --lora); a standalone id runs on
# its own. Vulkan adds -ngl 99 -fa on -ctk/-ctv q8_0; CPU keeps the default KV.
# $2 (optional) overrides the port (the Tier-2 router uses 8081).
# $3 (optional) == 1 forces CPU args (no -ngl/-fa/q8_0) regardless of accel: the
# Tier-2 router always runs on the CPU while the main LLM owns the iGPU.
render_args() {
  local id="$1" standalone="$2" port="${3:-8080}" force_cpu="${4:-0}" base="" lora=""
  if [[ "$standalone" == 1 ]]; then
    printf -- '-m %s/%s -c %s -t 4 --ubatch-size 128 --host 127.0.0.1 --port %s --alias %s' \
      "$dest" "$(artifact_filename "$id")" "$context" "$port" "$id"
  else
    # Non-standalone: first dependency is the base, this id is the LoRA adapter.
    base="$(artifact_filename "$(role_first "$id")")"
    lora="$(artifact_filename "$id")"
    printf -- '-m %s/%s --lora %s/%s -c %s -t 4 --ubatch-size 128 --host 127.0.0.1 --port %s --alias %s' \
      "$dest" "$base" "$dest" "$lora" "$context" "$port" "$id"
  fi
  if [[ "$accel" == vulkan && "$force_cpu" != 1 ]]; then
    printf ' -ngl 99 -fa on -ctk q8_0 -ctv q8_0'
  fi
}

artifact_filename() {
  python3 - "$(cd -- "$HERE/../.." && pwd)/scripts/usb-build/artifacts.json" "$1" <<'PY'
import json, sys
art = {a["id"]: a for a in json.load(open(sys.argv[1], encoding="utf-8"))["artifacts"]}
print(art[sys.argv[2]]["filename"])
PY
}

artifact_standalone() {
  python3 - "$(cd -- "$HERE/../.." && pwd)/scripts/usb-build/artifacts.json" "$1" <<'PY'
import json, sys
art = {a["id"]: a for a in json.load(open(sys.argv[1], encoding="utf-8"))["artifacts"]}
print(1 if art[sys.argv[2]].get("standalone_load", True) else 0)
PY
}

# role_first <adapter-id>: the base dependency id for a non-standalone adapter.
role_first() {
  python3 - "$(cd -- "$HERE/../.." && pwd)/scripts/usb-build/artifacts.json" "$1" <<'PY'
import json, sys
art = {a["id"]: a for a in json.load(open(sys.argv[1], encoding="utf-8"))["artifacts"]}
deps = art[sys.argv[2]].get("dependencies", [])
print(deps[0] if deps else "")
PY
}

# artifact_kit_path <id>: the kit-relative path (with {arch} filled in).
artifact_kit_path() {
  python3 - "$(cd -- "$HERE/../.." && pwd)/scripts/usb-build/artifacts.json" "$1" "$arch" <<'PY'
import json, sys
art = {a["id"]: a for a in json.load(open(sys.argv[1], encoding="utf-8"))["artifacts"]}
print(art[sys.argv[2]]["kit_path"].replace("{arch}", sys.argv[3]))
PY
}

# primary/alt id lists from the profile.
mapfile -t primary_ids < <(python3 - "$(profiles_json)" "$profile" primary_llm <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print("\n".join(d["roles"].get(sys.argv[3], [])))
PY
)
mapfile -t alt_a_ids < <(python3 - "$(profiles_json)" "$profile" alt_llm_a <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print("\n".join(d["roles"].get(sys.argv[3], [])))
PY
)
mapfile -t alt_b_ids < <(python3 - "$(profiles_json)" "$profile" alt_llm_b <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print("\n".join(d["roles"].get(sys.argv[3], [])))
PY
)
mapfile -t tier2_ids < <(python3 - "$(profiles_json)" "$profile" tier2_llm <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print("\n".join(d["roles"].get(sys.argv[3], [])))
PY
)

# The unique artifact ids to copy (primary + alts + the Tier-2 router). The
# router (tier2_llm, D2/D3) is copied too: edge-router-llm.service points at it.
copy_ids=()
for id in "${primary_ids[@]}" "${alt_a_ids[@]}" "${alt_b_ids[@]}" "${tier2_ids[@]}"; do
  [[ -n "$id" ]] || continue
  copy_ids+=("$id")
  # Pull in non-standalone adapter dependencies (the base GGUF).
  if [[ "$(artifact_standalone "$id")" == 0 ]]; then
    dep="$(role_first "$id")"
    [[ -n "$dep" ]] && copy_ids+=("$dep")
  fi
done

log "profile=$profile accel=$accel context=$context arch=$arch bin=$bin_name"
log "copy ids: ${copy_ids[*]}"

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN would free-space check >= ${need_bytes} bytes on $(dirname -- "$dest")"
  for id in "${copy_ids[@]}"; do
    log "PLAN would copy $id -> $dest/$(artifact_filename "$id")"
  done
  log "PLAN would copy $kit/$bin_name -> $dest/$bin_name"
  if [[ "$accel" == vulkan ]] && (( ${#tier2_ids[@]} )) && [[ -n "${tier2_ids[0]:-}" ]]; then
    log "PLAN would copy $kit/llama-server (CPU) -> $dest/llama-server (Tier-2 router binary)"
  fi
  for id in "${primary_ids[@]}" "${alt_a_ids[@]}" "${alt_b_ids[@]}"; do
    [[ -n "$id" ]] || continue
    log "PLAN would render $dest/$id.args + launcher $dest/$id.sh: $(render_args "$id" "$(artifact_standalone "$id")")"
  done
  log "PLAN would write edge-llm.service (primary ${primary_ids[0]:-none}) + edge-llm@.service (alts, disabled)"
  if (( ${#tier2_ids[@]} )) && [[ -n "${tier2_ids[0]:-}" ]]; then
    log "PLAN would render $dest/${tier2_ids[0]}.router.args + launcher (CPU args) and write edge-router-llm.service on 127.0.0.1:8081 (disabled, D2/D3)"
  fi
  log "PLAN would health-check GET /v1/models (n_ctx >= 64000, polling up to 300 s); D1 -> qwen35-08b-q4 fallback if below; D2/D3 fail closed"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

# --- Real run: free-space, copy, render, units, health.
free="$(free_check)"
if [[ -z "$free" || "$free" -lt "$need_bytes" ]]; then
  fail "$PHASE" "insufficient free space: need ${need_bytes}, have ${free:-unknown}"
fi

install -d -m 0755 -o root -g root "$dest"
copied=()
for id in "${copy_ids[@]}"; do
  src="$kit/$(artifact_kit_path "$id")"
  [[ -f "$src" ]] || fail "$PHASE" "missing kit artifact for $id: $src"
  out="$dest/$(artifact_filename "$id")"
  usb_copy "$src" "$out" 0644 || fail "$PHASE" "copy failed for $id"
  copied+=("$id")
done
# find_kit_server <name>: the kit path of a llama-server binary, or empty.
# prepare-usb.sh and build-arm64-cross.sh publish the CPU build inside each
# model bundle (portable/<arch>/llm/<gguf>/llama-server), the layout the
# rehearsal also loads, so the selected artifacts' bundles are searched after
# the flat portable/<arch>/ and kit-root layouts.
find_kit_server() {
  local name="$1" id rel cand
  for cand in "$kit/portable/$arch/$name" "$kit/$name"; do
    [[ -f "$cand" ]] && { printf '%s' "$cand"; return 0; }
  done
  [[ "$name" == llama-server ]] || return 0
  for id in "${copy_ids[@]}"; do
    rel="$(artifact_kit_path "$id")"
    cand="$kit/$(dirname -- "$rel")/llama-server"
    [[ -f "$cand" ]] && { printf '%s' "$cand"; return 0; }
  done
  return 0
}
# The llama-server binary: Vulkan build for accel==vulkan, else the CPU build.
src_bin="$(find_kit_server "$bin_name")"
[[ -n "$src_bin" ]] || fail "$PHASE" "missing $bin_name in kit"
usb_copy "$src_bin" "$dest/$bin_name" 0755 || fail "$PHASE" "copy failed for $bin_name"
# On a Vulkan profile with a Tier-2 router, the router runs on the CPU binary
# while the main LLM owns the iGPU, so the CPU llama-server must also be present.
if [[ "$accel" == vulkan ]] && (( ${#tier2_ids[@]} )) && [[ -n "${tier2_ids[0]:-}" ]]; then
  src_cpu="$(find_kit_server llama-server)"
  [[ -n "$src_cpu" ]] || fail "$PHASE" "missing CPU llama-server for the Tier-2 router"
  usb_copy "$src_cpu" "$dest/llama-server" 0755 || fail "$PHASE" "copy failed for CPU llama-server"
fi
log "copied ${#copied[@]} artifact(s) + $bin_name"

# Render one .args per primary + alt AND a small launcher <id>.sh that reads the
# .args and execs the binary with them. systemd does NOT expand @file for a
# non-executable argument and llama-server does NOT read @file argfiles, so the
# unit ExecStart runs the launcher (never a literal @file).
render_argfile() { render_args "$1" "$(artifact_standalone "$1")" "${2:-8080}" "${3:-0}" | tr ' ' '\n'; }
# render_launcher <id> <args-file> <launcher-file> [binary]: write a launcher that
# reads the rendered .args (one token per line) and execs the binary with them.
render_launcher() {
  local id="$1" argsfile="$2" out="$3" bin="${4:-$bin_name}"
  cat >"$out" <<EOF
#!/usr/bin/env bash
# Launcher for $id: read the rendered .args (one token per line) and exec the
# llama-server binary with them (systemd/llama-server do not expand @file).
set -Eeuo pipefail
mapfile -t argv < "$argsfile"
exec "$dest/$bin" "\${argv[@]}"
EOF
  chmod 0755 -- "$out"
}
render_ids=("${primary_ids[@]}" "${alt_a_ids[@]}" "${alt_b_ids[@]}")
for id in "${render_ids[@]}"; do
  [[ -n "$id" ]] || continue
  render_argfile "$id" >"$dest/$id.args"
  chmod 0644 -- "$dest/$id.args"
  render_launcher "$id" "$dest/$id.args" "$dest/$id.sh"
done

# --- systemd units.
# The primary is the merged Hermes model when the role carries a non-standalone
# adapter (base + --lora); otherwise the first id. The base alone stays as a
# rendered alternative.
primary=""
for id in "${primary_ids[@]}"; do
  [[ -n "$id" ]] || continue
  if [[ "$(artifact_standalone "$id")" == 0 ]]; then primary="$id"; break; fi
done
[[ -n "$primary" ]] || primary="${primary_ids[0]:-}"
[[ -n "$primary" ]] || fail "$PHASE" "profile has no primary_llm"
install -d -m 0755 "$units"
render_argfile "$primary" >"$dest/$primary.args"
chmod 0644 -- "$dest/$primary.args"
cat >"$units/edge-llm.service" <<EOF
[Unit]
Description=edge local LLM (primary $primary)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=edge
Group=edge
ExecStart=$dest/$primary.sh
Restart=on-failure
RestartSec=3
WorkingDirectory=/var/lib/edge
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/edge
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 -- "$units/edge-llm.service"

# Alternatives template: disabled; `edgectl ab <id>` swaps the primary unit.
cat >"$units/edge-llm@.service" <<EOF
[Unit]
Description=edge local LLM (alternative %i)
After=network-online.target

[Service]
Type=simple
User=edge
Group=edge
ExecStart=$dest/%i.sh
Restart=on-failure
RestartSec=3
WorkingDirectory=/var/lib/edge
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/edge
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 -- "$units/edge-llm@.service"

# Optional Tier-2 router LLM on :8081 (D2/D3), disabled by default. The router
# ALWAYS runs on the CPU binary with CPU args (no -ngl/-fa/q8_0) regardless of
# the profile accel: on a Vulkan profile the main LLM owns the iGPU.
if (( ${#tier2_ids[@]} )) && [[ -n "${tier2_ids[0]:-}" ]]; then
  r="${tier2_ids[0]}"
  render_argfile "$r" 8081 1 >"$dest/$r.router.args"
  chmod 0644 -- "$dest/$r.router.args"
  render_launcher "$r (router)" "$dest/$r.router.args" "$dest/$r.router.sh" "llama-server"
  cat >"$units/edge-router-llm.service" <<EOF
[Unit]
Description=edge Tier-2 router LLM ($r)
After=network-online.target

[Service]
Type=simple
User=edge
Group=edge
ExecStart=$dest/$r.router.sh
Restart=on-failure
RestartSec=3
WorkingDirectory=/var/lib/edge
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/edge
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
  chmod 0644 -- "$units/edge-router-llm.service"
fi

# Small A/B helper: `edgectl ab <id>` switches edge-llm.service to <id>.args.
cat >"$edgectl" <<EOF
#!/usr/bin/env bash
# edgectl ab <id>: switch the primary edge-llm.service to an alternative .args.
set -Eeuo pipefail
case "\${1:-}" in
  ab)
    id="\${2:?usage: edgectl ab <id>}"
    f="$dest/\$id.args"
    [[ -f "\$f" ]] || { echo "no such alternative: \$id" >&2; exit 1; }
    sed -i "s#^ExecStart=.*#ExecStart=$dest/\$id.sh#" \\
      "$units/edge-llm.service"
    systemctl daemon-reload
    systemctl restart edge-llm.service
    ;;
  *) echo "usage: edgectl ab <id>" >&2; exit 2 ;;
esac
EOF
chmod 0755 -- "$edgectl"

systemctl daemon-reload 2>/dev/null || true
# Enabling the primary is required: without the boot link the phase would be
# recorded done while the service never starts after a reboot.
systemctl enable edge-llm.service >/dev/null 2>&1 \
  || fail "$PHASE" "systemctl enable edge-llm.service failed"
# Alternatives + router stay disabled by default.
systemctl disable edge-llm@.service edge-router-llm.service >/dev/null 2>&1 || true
systemctl restart edge-llm.service 2>/dev/null || true

# --- G1 health check: GET /v1/models must report n_ctx >= 64000 (real metadata).
# Read the live n_ctx from the server: data[0].n_ctx, else data[0].meta.n_ctx
# (llama-server nests the live value there), else /props
# default_generation_settings.n_ctx. n_ctx_train is NEVER used (it is the
# training cap, not the running context).
health_n_ctx() {
  # $1 = per-request time limit in seconds (default 5).
  local models mn props mt="${1:-5}"
  models="$(curl -fsS --max-time "$mt" http://127.0.0.1:8080/v1/models 2>/dev/null || true)"
  mn="$(printf '%s' "$models" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
    m=d["data"][0]
    print(int(m.get("n_ctx") or (m.get("meta") or {}).get("n_ctx") or 0))
except Exception:
    print(0)' 2>/dev/null || printf 0)"
  [[ "${mn:-0}" -gt 0 ]] && { printf '%s' "$mn"; return 0; }
  props="$(curl -fsS --max-time "$mt" http://127.0.0.1:8080/props 2>/dev/null || true)"
  printf '%s' "$props" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
    print(int((d.get("default_generation_settings") or {}).get("n_ctx") or 0))
except Exception:
    print(0)' 2>/dev/null || printf 0
}
# wait_n_ctx: poll the health endpoint until the server reports a positive n_ctx
# or EDGE_LLM_HEALTH_TIMEOUT seconds elapse (default 300). Echoes the n_ctx (0 on
# timeout). A single curl while the model is still loading would be refused and
# read as 0, causing a false G1 fallback / fail, so we must wait for readiness.
# The timeout is an elapsed-time deadline (SECONDS), so time spent inside the
# HTTP probes counts; each request is capped to the remaining budget.
wait_n_ctx() {
  local timeout="${EDGE_LLM_HEALTH_TIMEOUT:-300}" deadline left n
  deadline=$((SECONDS + timeout))
  while :; do
    left=$((deadline - SECONDS))
    (( left > 5 )) && left=5
    (( left < 1 )) && left=1
    n="$(health_n_ctx "$left" || printf 0)"
    [[ "${n:-0}" -gt 0 ]] && { printf '%s' "$n"; return 0; }
    (( SECONDS >= deadline )) && { printf 0; return 0; }
    sleep 1
  done
}
log "health check: GET /v1/models (n_ctx >= 64000, polling up to ${EDGE_LLM_HEALTH_TIMEOUT:-300}s)"
n_ctx="$(wait_n_ctx || printf 0)"
if [[ "$n_ctx" -lt 64000 ]]; then
  if [[ "$profile" == pi5-4gb ]]; then
    # Gate G1 fallback (D1): primary becomes qwen35-08b-q4 @64K; record it.
    fb="qwen35-08b-q4"
    log "G1 FAIL on $profile: n_ctx=$n_ctx < 64000 -> D1 fallback primary=$fb @${context}"
    render_argfile "$fb" >"$dest/$fb.args"
    chmod 0644 -- "$dest/$fb.args"
    render_launcher "$fb" "$dest/$fb.args" "$dest/$fb.sh"
    sed -i "s#^ExecStart=.*#ExecStart=$dest/$fb.sh#" \
      "$units/edge-llm.service"
    systemctl daemon-reload 2>/dev/null || true
    systemctl restart edge-llm.service 2>/dev/null || true
    # Re-check the fallback: do not mark done without a healthy fallback.
    fb_ctx="$(wait_n_ctx || printf 0)"
    if [[ "$fb_ctx" -lt 64000 ]]; then
      fail "$PHASE" "G1 fallback also below 64000 on $profile: n_ctx=$fb_ctx < 64000"
    fi
    mark_done "$PHASE" "$hash" "profile=$profile" "accel=$accel" \
      "g1_fallback=$fb" "primary=$fb" "n_ctx=$fb_ctx"
    log "done $PHASE (D1 G1 fallback to $fb, n_ctx=$fb_ctx)"
    exit 0
  fi
  fail "$PHASE" "G1 fail-closed on $profile: n_ctx=$n_ctx < 64000"
fi
mark_done "$PHASE" "$hash" "profile=$profile" "accel=$accel" \
  "primary=$primary" "n_ctx=$n_ctx"
log "done $PHASE (n_ctx=$n_ctx)"