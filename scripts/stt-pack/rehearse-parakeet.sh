#!/usr/bin/env bash
# Offline Parakeet STT rehearsal. Read-only pack + samples, --network none.
# Does not change host services, the frozen kit, or any prepared USB.
set -Eeuo pipefail

pack="" kit="" plat=amd64
while (($#)); do
  case "$1" in
    --pack) (($# >= 2)) || exit 2; pack="$2"; shift 2 ;;
    --kit) (($# >= 2)) || exit 2; kit="$2"; shift 2 ;;
    --platform) (($# >= 2)) || exit 2; plat="$2"; shift 2 ;;
    -h|--help)
      echo 'Usage: bash scripts/stt-pack/rehearse-parakeet.sh --pack /staging/parakeet-tdt-ptbr-30s-int8 [--kit /frozen/edge-llm-usb] [--platform amd64]'
      exit 0 ;;
    *) exit 2 ;;
  esac
done

[[ -n "$pack" ]] || { echo 'Provide --pack /staging/parakeet-tdt-ptbr-30s-int8' >&2; exit 2; }
pack="$(realpath -e -- "$pack")"
[[ -f "$pack/SHA256SUMS" ]] || { echo "Incomplete pack: $pack" >&2; exit 1; }

# Read the frozen kit's PT/EN samples read-only, after checking their checksums.
if [[ -z "$kit" ]]; then
  kit=/home/luandro/edge-workshop-kit-archive/edge-llm-usb
fi
samples="$kit/samples"
# Resolve the sample dir (relative --kit resolves from the caller's CWD) before
# the checksum check and the docker bind mount, so both use a canonical path.
samples="$(realpath -e -- "$samples")"
[[ -f "$samples/SHA256SUMS" ]] || { echo "No sample checksums at $samples" >&2; exit 1; }
( cd "$samples" && sha256sum --strict -c SHA256SUMS >/dev/null )

if [[ "$plat" != amd64 ]]; then
  echo "NOT-RUN: aarch64 rehearsal (no arm64 image available; Whisper base stays the aarch64 fallback)"
  exit 0
fi

docker image inspect edge-usb-rehearsal:amd64 >/dev/null
docker run --rm --pull never --platform linux/amd64 --network none \
  --mount "type=bind,source=$pack,target=/pack,readonly" \
  --mount "type=bind,source=$samples,target=/samples,readonly" \
  edge-usb-rehearsal:amd64 \
  python3 /pack/run/transcribe.py /samples/sample-pt.wav --expect-pt