#!/usr/bin/env bash
# Read-only verification that an isolated workshop profile has no cloud
# fallback/auxiliary route and that the facilitator service stays loopback-only.
# Prints only redacted values; never prints config values from secret files.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HERMES_HOME_DIR="${HERMES_HOME:-}"
LAUNCH_HOME="${HOME_PARTICIPANTE:-}"
EXPECTED_MODEL="${EXPECTED_MODEL:-lfm3-harbor-hermes}"
BIN="$HERMES_HOME_DIR/hermes-agent/.hermes/bin/hermes"
fail() { echo "NO_FALLBACK_FAIL: $*" >&2; exit 1; }
[[ -n "$HERMES_HOME_DIR" && -n "$LAUNCH_HOME" ]] ||
  fail 'set HERMES_HOME and HOME_PARTICIPANTE to the isolated paths'
[[ -x "$BIN" ]] || fail "isolated hermes executable missing: $BIN"
CFG=""
for c in "$HERMES_HOME_DIR/profiles/participant/config.yaml" "$HERMES_HOME_DIR/config.yaml"; do
  [[ -r "$c" ]] && { CFG="$c"; break; }
done
[[ -n "$CFG" ]] || fail 'no readable isolated config.yaml'
command -v ss curl python3 >/dev/null || fail 'need ss, curl and python3'

# Effective values through the exact isolated binary with BOTH homes set, not
# the caller's PATH hermes. Only named keys are read; api_key is never read.
get_effective() {
  HERMES_HOME="$HERMES_HOME_DIR" HOME="$LAUNCH_HOME" "$BIN" -p participant config get "$1" 2>/dev/null
}
fb="$(get_effective fallback_providers)" || fail 'config get fallback_providers failed'
[[ "$(printf '%s' "$fb" | tr -d '[:space:]')" == '[]' ]] || fail "fallback_providers is not empty (redacted: ${#fb} bytes)"

# Report presence only, never the matching line: a recursive grep could expose
# a credential-bearing line into evidence.
for pat in cloudflare openrouter 'workers.dev' 'WORKSHOP_CF_KEY' 'OPENROUTER_API_KEY'; do
  if grep -Rqi -- "$pat" "$HERMES_HOME_DIR/profiles" "$CFG" 2>/dev/null; then
    fail "forbidden route/credential reference present: $pat"
  fi
done
for pat in cloudflare openrouter 'workers.dev'; do
  if grep -qi -- "$pat" "$ROOT/config/workshop-lean.yaml"; then fail 'unexpected route in lean config'; fi
done

# Enumerate every listener on 8080; reject any non-loopback bind.
mapfile -t listeners < <(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E '(:8080$|\.8080$)' || true)
(( ${#listeners[@]} > 0 )) || fail 'no listener on port 8080'
for addr in "${listeners[@]}"; do
  case "$addr" in
    127.0.0.1:8080|\[::1\]:8080) ;;
    *) fail "non-loopback listener on 8080: $addr" ;;
  esac
done

model="$(curl -fsS --max-time 10 http://127.0.0.1:8080/v1/models |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["data"][0]["id"])')" ||
  fail 'local /v1/models unreachable'
[[ "$model" == "$EXPECTED_MODEL" ]] || fail "unexpected local model id: $model"

echo "NO_FALLBACK_OK model=$EXPECTED_MODEL listeners=${#listeners[@]} config=$(basename "$CFG")"
