#!/usr/bin/env bash
# Regenerate docs/USB_INVENTORY.md from a prepared kit. Read-only on the kit:
# the generator prints to stdout and this wrapper only redirects it.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
(($# == 2)) || { echo 'Usage: bash scripts/generate-usb-inventory.sh KIT_DIR OUT_MD' >&2; exit 2; }
kit="$1"
out="$2"
[[ -d "$kit" ]] || { echo "not a directory: $kit" >&2; exit 1; }
# Resolve the kit so the destination check below cannot be fooled by a
# relative path or a symlink.
kit="$(realpath -e "$kit")"
case "$out" in
  /*) ;;
  *) out="$PWD/$out" ;;
esac
# Refuse to write inside the frozen kit. The Python snapshot cannot catch
# this: the shell would create the file before Python's 'before' snapshot.
# Resolve the destination's parent so a symlinked path is judged by where it
# really lands.
out_parent="$(realpath -m "$(dirname "$out")")"
out="$out_parent/$(basename "$out")"
case "$out" in
  "$kit"|"$kit"/*)
    echo "refusing to write inside the kit: $out" >&2
    exit 1
    ;;
esac
if [[ -L "$out" || -d "$out" ]]; then
  echo "refusing symlink or directory as output: $out" >&2
  exit 1
fi
mkdir -p "$out_parent"
# Write to a temp file beside the destination and move it into place only on
# success, so a generator failure never leaves an empty or partial document.
tmp="$(mktemp "$out_parent/.usb-inventory.XXXXXX")"
trap 'rm -f -- "$tmp"' EXIT
python3 scripts/usb_manifest.py inventory "$kit" > "$tmp"
mv -fT -- "$tmp" "$out"
trap - EXIT
printf 'wrote %s\n' "$out"
