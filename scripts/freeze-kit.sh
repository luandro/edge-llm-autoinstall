#!/usr/bin/env bash
# Corrected A3: freeze a prepared USB kit into a DURABLE location, with secret
# preflight, an explicit expected manifest set, and verification of the copy.
# This script never archives Hermes homes, profiles or .env files.
set -Eeuo pipefail
fail() { echo "FREEZE_FAIL: $*" >&2; exit 1; }
(($# == 2)) || { echo 'Usage: bash scripts/freeze-kit.sh KIT_DIR DURABLE_DEST' >&2; exit 2; }
KIT="$(realpath -e "$1")" || fail 'KIT_DIR does not exist'
DEST="$(realpath -m "$2")"
[[ "$DEST" != / && "$DEST" != /tmp/* && "$DEST" != "$KIT" ]] || fail 'DEST must be a durable path outside /tmp and not the kit itself'
mkdir -p "$DEST"
DEST="$(realpath -e "$DEST")"
[[ "$KIT" != "$DEST" && "$KIT" != "$DEST"/* && "$DEST" != "$KIT"/* ]] || fail 'KIT and DEST must not contain each other'

# 1. Secret preflight BEFORE any copy. Names only, never contents.
if find "$KIT" -type f \( -name '*.env' -o -name 'auth.json' -o -iname '*secret*' -o -iname '*token*' -o -iname '*credential*' \) -print -quit |
    grep -q .; then fail 'kit contains a credential-like filename; refusing to freeze'; fi
if find "$KIT" -type f -size -1M -print0 |
    xargs -0 -r grep -IlE 'sk-[A-Za-z0-9]{20,}|GROQ_API_KEY[[:space:]]*=' 2>/dev/null | grep -q .; then
  fail 'kit contains a credential-like value in a small text file'
fi

# 2. Required identity files and marker contents.
for f in .edge-llm-usb-v1 .portable-complete START-HERE.txt \
         provenance/sources.lock provenance/base.lock provenance/models.lock; do
  [[ -s "$KIT/$f" ]] || fail "missing identity file: $f"
done
[[ "$(cat "$KIT/.edge-llm-usb-v1")" == 'edge-llm-usb v2' ]] || fail 'bad kit marker'
REV="$(tr -d '[:space:]' < "$KIT/.portable-complete")"
[[ "$REV" =~ ^[0-9a-f]{7,40}$ ]] || fail 'bad .portable-complete revision'

# 3. Nonempty expected manifest set; check each from its PARENT directory.
mapfile -d '' manifests < <(find "$KIT" -type f -name SHA256SUMS -print0)
(( ${#manifests[@]} > 0 )) || fail 'no SHA256SUMS manifests found'
for m in "${manifests[@]}"; do
  (cd "$(dirname "$m")" && sha256sum --strict -c "$(basename "$m")" >/dev/null) || fail "checksum failure: ${m#$KIT/}"
done

# 4. Record identity, then copy only the kit (no Hermes homes/profiles).
{
  printf '%s\n' "# kit=$KIT"
  printf '%s\n' "# revision=$REV"
  for f in .edge-llm-usb-v1 .portable-complete START-HERE.txt \
           provenance/sources.lock provenance/base.lock provenance/models.lock; do
    (cd "$KIT" && sha256sum "$f")
  done
  for m in "${manifests[@]}"; do (cd "$KIT" && sha256sum "${m#$KIT/}"); done
} > "$DEST/kit-identity-$REV.txt"

TARGET="$DEST/edge-llm-usb"
mkdir -p "$TARGET"
rsync -a --delete --exclude='*.env' --exclude='profiles/' --exclude='auth.json' "$KIT/" "$TARGET/"

# 5. Verify the COPY independently: identity, marker and every manifest.
[[ "$(tr -d '[:space:]' < "$TARGET/.portable-complete")" == "$REV" ]] || fail 'copied marker differs'
mapfile -d '' copied < <(find "$TARGET" -type f -name SHA256SUMS -print0)
(( ${#copied[@]} == ${#manifests[@]} )) || fail 'copied manifest count differs'
for m in "${copied[@]}"; do
  (cd "$(dirname "$m")" && sha256sum --strict -c "$(basename "$m")" >/dev/null) || fail "copy checksum failure: ${m#$TARGET/}"
done
sha256sum "$DEST/kit-identity-$REV.txt" > "$DEST/kit-identity-$REV.txt.sha256"
echo "FREEZE_OK kit=$KIT dest=$TARGET revision=$REV manifests=${#copied[@]}"

# Small, secret-free metadata archive only (never profiles or .env).
tar -C "$KIT" -czf "$DEST/kit-metadata-$REV.tar.gz" \
  .edge-llm-usb-v1 .portable-complete START-HERE.txt provenance samples hermes/SHA256SUMS hermes/install.sh
if tar -tzf "$DEST/kit-metadata-$REV.tar.gz" | grep -Eq '(^|/)\.env$|profiles/'; then fail 'metadata archive contains a forbidden path'; fi
echo "METADATA_OK $DEST/kit-metadata-$REV.tar.gz"
