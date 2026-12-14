#!/usr/bin/env bash
# Phase 09 stt (P3): offline Parakeet (or Whisper) speech-to-text.
#
# Unzips the Parakeet pack wheels into /opt/edge/stt/venv WITHOUT pip (stdlib
# zipfile, the scripts/stt-pack/transcribe.py pattern) plus the model, installs
# the /opt/edge/stt/hermes-stt wrapper (ffmpeg -> 16 kHz mono WAV -> <=28 s
# energy-based chunks -> transcribe.py per chunk -> <output_dir>/transcript.txt),
# and the whisper-cli + ggml-base.bin alt (EDGE_STT_ENGINE=whisper). A smoke
# test on the kit's samples/sample-pt.wav must produce a nonempty transcript.
#
# --plan prints what WOULD be installed / run and changes nothing. No downloads:
# the Parakeet pack is operator-provided at P5; tests use a fixture kit + --plan.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
# shellcheck source=usb-common.sh
source "$(cd -- "$HERE/../.." && pwd)/scripts/usb-common.sh"
PHASE="09-stt"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE" "$(profiles_json)" "${EDGE_SETUP_STATE_DIR}/01-detect.done")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

profile="${EDGE_SETUP_PROFILE:-}"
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

chunk_s="$(python3 - "$(profiles_json)" "$profile" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))["devices"][sys.argv[2]]
print(int(d["stt_chunk_seconds_max"]))
PY
)" || fail "$PHASE" "unknown profile '$profile' in $(profiles_json)"

kit="${EDGE_SETUP_KIT_ROOT:-}"
if [[ -z "$kit" || ! -d "$kit" ]]; then
  fail "$PHASE" "kit root not set or missing: '${kit:-}'"
fi
refuse_frozen_archive "$kit"
arch="$(uname -m)"
py="cp$(python3 -c 'import sys;print("%d%d"%sys.version_info[:2])')"
# Test seam: a real run installs under /opt/edge/stt; tests point this at a
# temp root so a real run never touches the host.
dest="${EDGE_STT_DEST:-/opt/edge/stt}"
pack="$kit/packs/stt-parakeet"
venv="$dest/venv"

log "profile=$profile chunk=${chunk_s}s arch=$arch py=$py"

if (( ${EDGE_SETUP_PLAN:-0} == 1 )); then
  log "PLAN would unzip $pack/wheels/$arch/$py/*.whl -> $venv (no pip)"
  log "PLAN would copy $pack/model -> $dest/model"
  log "PLAN would install $dest/hermes-stt wrapper (ffmpeg -> 16k mono -> <=${chunk_s}s chunks -> installed runner)"
  log "PLAN would install $dest/transcribe_installed.py (loads $dest/venv + $dest/model, prints ONLY transcript)"
  log "PLAN would install whisper-cli + ggml-base.bin alt (EDGE_STT_ENGINE=whisper)"
  log "PLAN would smoke-test $kit/samples/sample-pt.wav (nonempty transcript required)"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

# --- Real run.
install -d -m 0755 -o root -g root "$dest" "$venv"
whl_src="$pack/wheels/$arch/$py"
[[ -d "$whl_src" ]] || fail "$PHASE" "no Parakeet wheels for $arch/$py: $whl_src"
# Unzip every wheel with the stdlib (no pip on the target).
python3 - "$whl_src" "$venv" <<'PY' || fail "$PHASE" "wheel unzip failed"
import sys, zipfile
from pathlib import Path
src, dest = Path(sys.argv[1]), Path(sys.argv[2])
wheels = sorted(src.glob("*.whl"))
if not wheels:
    raise SystemExit(f"no wheels in {src}")
for wheel in wheels:
    with zipfile.ZipFile(wheel) as zf:
        for member in zf.namelist():
            pure = Path(member)
            if pure.is_absolute() or ".." in pure.parts:
                raise SystemExit(f"unsafe path in wheel {wheel.name}: {member}")
        zf.extractall(dest)
print(f"unzipped {len(wheels)} wheel(s) into {dest}")
PY

# The model directory (Parakeet INT8).
if [[ -d "$pack/model" ]]; then
  cp -a -- "$pack/model/." "$dest/model/" 2>/dev/null || {
    install -d -m 0755 "$dest/model"; cp -a -- "$pack/model/." "$dest/model/"; }
else
  fail "$PHASE" "missing Parakeet model: $pack/model"
fi

# The installed runner: transcribe one WAV with the Parakeet model ALREADY under
# $dest (venv + model). It loads from $dest/venv and $dest/model, never the kit,
# never re-verifies or re-unzips wheels, and prints ONLY the transcript (no
# "Verified ..." line) so the wrapper's empty-transcript check fails closed.
cat >"$dest/transcribe_installed.py" <<'PYEOF'
#!/usr/bin/env python3
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, "venv"))
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
import onnx_asr
model = onnx_asr.load_model("nemo-conformer-tdt", os.path.join(here, "model"), quantization="int8")
sys.stdout.write(model.recognize(sys.argv[1]) or "")
PYEOF
chmod 0755 -- "$dest/transcribe_installed.py"

# Whisper alt engine: whisper-cli + ggml-base.bin.
# prepare-usb.sh and build-arm64-cross.sh publish it in the STT bundle
# (portable/<arch>/stt/whisper-cli); the flat layouts are kept as fallbacks.
whisper_src="$kit/portable/$arch/stt/whisper-cli"
[[ -f "$whisper_src" ]] || whisper_src="$kit/portable/$arch/whisper-cli"
[[ -f "$whisper_src" ]] || whisper_src="$kit/whisper-cli"
if [[ -f "$whisper_src" ]]; then
  usb_copy "$whisper_src" "$dest/whisper-cli" 0755 || fail "$PHASE" "whisper-cli copy failed"
fi
base_src="$kit/portable/$arch/stt/ggml-base.bin"
[[ -f "$base_src" ]] || base_src="$kit/portable/$arch/ggml-base.bin"
if [[ -f "$base_src" ]]; then
  usb_copy "$base_src" "$dest/ggml-base.bin" 0644 || fail "$PHASE" "ggml-base.bin copy failed"
fi

# The hermes-stt wrapper. HERMES_LOCAL_STT_COMMAND calls it as
#   hermes-stt <input_path> <output_dir>
cat >"$dest/hermes-stt" <<EOF
#!/usr/bin/env bash
# hermes-stt <input> <output_dir>: ffmpeg -> 16 kHz mono WAV -> <=${chunk_s}s
# energy-based chunks -> transcribe.py per chunk -> <output_dir>/transcript.txt.
# EDGE_STT_ENGINE=whisper selects whisper-cli + ggml-base.bin instead of Parakeet.
set -Eeuo pipefail
in="\${1:?usage: hermes-stt <input> <output_dir>}"
out="\${2:?usage: hermes-stt <input> <output_dir>}"
engine="\${EDGE_STT_ENGINE:-parakeet}"
mkdir -p -- "\$out"
tmp="\$(mktemp -d "\${TMPDIR:-/tmp}/hermes-stt.XXXXXX")"
trap 'rm -rf -- "\$tmp"' EXIT
wav="\$tmp/a.wav"
ffmpeg -nostdin -v error -i "\$in" -ac 1 -ar 16000 -c:a pcm_s16le "\$wav"
chunk_dir="\$tmp/chunks"
mkdir -p -- "\$chunk_dir"
# Split into <=${chunk_s}s chunks on energy-based silence. audioop was removed in
# Python 3.13 (the kit ships cp313 wheels), so compute RMS manually from the
# 16-bit PCM frames with the stdlib array module (no audioop, host-Python safe).
# (No backticks in this block: the outer heredoc is unquoted and would run them.)
python3 - "\$wav" "\$chunk_dir" ${chunk_s} <<'PYEOF'
import sys, wave, contextlib, array
wav, outdir, chunk_s = sys.argv[1], sys.argv[2], int(sys.argv[3])
with contextlib.closing(wave.open(wav, "rb")) as w:
    rate = w.getframerate(); n = w.getnframes(); ch = w.getnchannels(); sw = w.getsampwidth()
    raw = w.readframes(n)
maxf = int(rate * chunk_s)
frame = ch * sw  # bytes per frame; a, b, p and win are FRAME indices

def rms(p, win):
    # RMS over the frames [p, p+win); 16-bit samples via array (no audioop).
    seg = raw[p * frame:(p + win) * frame]
    if not seg:
        return 0
    if sw == 2:
        a = array.array("h"); a.frombytes(seg)
        if not a:
            return 0
        return (sum(x * x for x in a) / len(a)) ** 0.5
    return sum(seg) / len(seg)  # fallback proxy for non-16-bit input

# Energy-based silence split: scan frames, cut at low-energy points near the cap.
cuts, start, pos = [], 0, 0
while pos + maxf < n:
    # Look for the quietest 0.25 s window in the last 2 s of the segment.
    win = int(rate * 0.25); best, bestcut = 1 << 31, pos + maxf
    scan = max(pos, pos + maxf - 2 * rate)
    p = scan
    while p + win <= pos + maxf:
        r = rms(p, win)
        if r < best:
            best, bestcut = r, p
        p += win
    cut = bestcut if best < 800 else pos + maxf
    cuts.append((start, cut)); start = cut; pos = cut
cuts.append((start, n))
idx = 0
for (a, b) in cuts:
    if b <= a:
        continue
    with contextlib.closing(wave.open(f"{outdir}/c{idx:04d}.wav", "wb")) as o:
        o.setnchannels(ch); o.setsampwidth(sw); o.setframerate(rate)
        o.writeframes(raw[a * frame:b * frame])
    idx += 1
print(idx)
PYEOF
# Every chunk must transcribe successfully: a failed chunk fails the whole run
# instead of publishing a transcript with a silent gap. A chunk that succeeds
# with empty text (silence) is fine; only the total must be nonempty.
text=""
for c in "\$chunk_dir"/*.wav; do
  [[ -f "\$c" ]] || continue
  if [[ "\$engine" == whisper ]]; then
    if ! seg="\$("$dest/whisper-cli" -m "$dest/ggml-base.bin" -f "\$c" -l pt -nt 2>"\$tmp/err")"; then
      echo "hermes-stt: whisper failed on \$(basename -- "\$c")" >&2
      cat -- "\$tmp/err" >&2 || true
      exit 1
    fi
  else
    # Installed runner (loads $dest/venv + $dest/model, prints ONLY the
    # transcript).
    if ! seg="\$(PYTHONPATH=$dest/venv python3 "$dest/transcribe_installed.py" "\$c" 2>"\$tmp/err")"; then
      echo "hermes-stt: parakeet failed on \$(basename -- "\$c")" >&2
      cat -- "\$tmp/err" >&2 || true
      exit 1
    fi
    # Filter any stray "Verified N pack files." line so the empty-transcript
    # check below still fails closed.
    seg="\$(printf '%s\\n' "\$seg" | grep -v -E '^Verified [0-9]+ pack files?\\.?\$' || true)"
  fi
  text="\$text \$seg"
done
printf '%s' "\$text" | sed 's/^ *//' >"\$tmp/transcript.txt"
# Fail closed on an empty transcript; publish only a complete, nonempty one.
if [[ -z "\$(tr -d '[:space:]' <"\$tmp/transcript.txt")" ]]; then
  echo "hermes-stt: empty transcript" >&2
  exit 1
fi
mv -f -- "\$tmp/transcript.txt" "\$out/transcript.txt"
EOF
chmod 0755 -- "$dest/hermes-stt"

# --- Smoke test on the kit's sample.
sample="$kit/samples/sample-pt.wav"
# The sample is required: completing without it would certify an untested
# install, and later unchanged runs would skip the phase.
[[ -f "$sample" ]] || fail "$PHASE" "missing STT smoke sample: $sample"
{
  smoke_out="$(mktemp -d "${TMPDIR:-/tmp}/stt-smoke.XXXXXX")"
  if ! "$dest/hermes-stt" "$sample" "$smoke_out"; then
    rm -rf -- "$smoke_out"
    fail "$PHASE" "STT smoke test failed on $sample"
  fi
  if [[ ! -s "$smoke_out/transcript.txt" ]]; then
    rm -rf -- "$smoke_out"
    fail "$PHASE" "STT smoke test produced an empty transcript"
  fi
  log "STT smoke test transcript: $(head -c 120 "$smoke_out/transcript.txt")"
  rm -rf -- "$smoke_out"
}

mark_done "$PHASE" "$hash" "profile=$profile" "chunk_s=$chunk_s" "engine=parakeet+whisper"
log "done $PHASE"