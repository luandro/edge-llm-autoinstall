#!/usr/bin/env bash
# Regenerate docs/USB_INVENTORY.md from a prepared kit. Read-only on the kit:
# the generator prints to stdout and this wrapper only redirects it.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
(($# == 2)) || { echo 'Usage: bash scripts/generate-usb-inventory.sh KIT_DIR OUT_MD' >&2; exit 2; }
kit="$1"
out="$2"
[[ -d "$kit" ]] || { echo "not a directory: $kit" >&2; exit 1; }
case "$out" in
  /*) ;;
  *) out="$PWD/$out" ;;
esac
mkdir -p "$(dirname "$out")"
python3 scripts/usb_manifest.py inventory "$kit" > "$out"
printf 'wrote %s\n' "$out"