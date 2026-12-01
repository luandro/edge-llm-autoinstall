#!/usr/bin/env bash
# Offline OPUS-MT EN->pt-BR translation rehearsal. Read-only pack + samples,
# --network none. Does not change host services, the frozen kit, or any USB.
set -Eeuo pipefail

pack="" kit="" plat=amd64
while (($#)); do
  case "$1" in
    --pack) (($# >= 2)) || exit 2; pack="$2"; shift 2 ;;
    --kit) (($# >= 2)) || exit 2; kit="$2"; shift 2 ;;
    --platform) (($# >= 2)) || exit 2; plat="$2"; shift 2 ;;
    -h|--help)
      echo 'Usage: bash scripts/translation-pack/rehearse-translation.sh --pack /staging/opus-mt-en-ptbr-ct2-int8 [--kit /frozen/edge-llm-usb] [--platform amd64]'
      exit 0 ;;
    *) exit 2 ;;
  esac
done

[[ -n "$pack" ]] || { echo 'Provide --pack /staging/opus-mt-en-ptbr-ct2-int8' >&2; exit 2; }
pack="$(realpath -e -- "$pack")"
[[ -f "$pack/SHA256SUMS" ]] || { echo "Incomplete pack: $pack" >&2; exit 1; }

# Read the frozen kit's EN/PT references read-only, after checking their checksums.
if [[ -z "$kit" ]]; then
  kit=/home/luandro/edge-workshop-kit-archive/edge-llm-usb
fi
samples="$kit/samples"
# Resolve the sample dir (relative --kit resolves from the caller's CWD) before
# the checksum check and the docker bind mount, so both use a canonical path.
samples="$(realpath -e -- "$samples")"
[[ -f "$samples/SHA256SUMS" ]] || { echo "No sample checksums at $samples" >&2; exit 1; }
( cd "$samples" && sha256sum --strict -c SHA256SUMS >/dev/null )
# REFERENCES.txt must itself be pinned by a REAL SHA256SUMS row (not merely some
# other sample, and not a comment line such as "# REFERENCES.txt"): a non-comment
# line whose 64-hex digest is followed by the STANDARD sha256sum separator (exactly
# two spaces, or one space + "*" for binary mode) and a FILENAME field equal to
# REFERENCES.txt (exactly, with no directory prefix). `sha256sum --strict -c` ignores
# comment lines, so a bare "# REFERENCES.txt" would let the references go
# unverified. Arbitrary whitespace runs and a trailing space are rejected. Fail before docker.
grep -qE '^[0-9a-fA-F]{64}(  | \*)REFERENCES\.txt$' "$samples/SHA256SUMS" \
  || { echo "No SHA256SUMS checksum row for REFERENCES.txt at $samples" >&2; exit 1; }

# Exactly one nonempty EN: line must exist before docker is invoked. The text
# after "EN:" must be non-whitespace (an empty EN: line is rejected).
[[ -f "$samples/REFERENCES.txt" ]] || { echo "No REFERENCES.txt at $samples" >&2; exit 1; }
en_count="$(grep -c '^EN:' "$samples/REFERENCES.txt" || true)"
[[ "$en_count" -eq 1 ]] || { echo "Expected exactly one EN: line in REFERENCES.txt, found $en_count" >&2; exit 1; }
en_text="$(sed -n 's/^EN://p' "$samples/REFERENCES.txt")"
[[ -n "${en_text//[[:space:]]/}" ]] || { echo "EN: line in REFERENCES.txt is empty" >&2; exit 1; }

# Platform handling: amd64 runs; arm64 is NOT-RUN (exit 0); anything else exits 2.
case "$plat" in
  amd64) ;;
  arm64)
    echo "NOT-RUN: aarch64 rehearsal (no arm64 image; LLM EN->PT via qwen35-08b-q4 stays the fallback)"
    exit 0 ;;
  *)
    echo "Unsupported --platform '$plat' (expected amd64 or arm64)" >&2
    exit 2 ;;
esac

docker image inspect edge-usb-rehearsal:amd64 >/dev/null
docker run --rm --pull never --platform linux/amd64 --network none \
  --mount "type=bind,source=$pack,target=/pack,readonly" \
  --mount "type=bind,source=$samples,target=/samples,readonly" \
  edge-usb-rehearsal:amd64 \
  python3 /pack/run/translate.py --text-file /samples/REFERENCES.txt --en-line --expect-pt