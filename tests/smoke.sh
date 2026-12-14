#!/usr/bin/env bash
set -Eeuo pipefail
cd "$(dirname "$0")/.."
bash -n install.sh

check() {
  local profile="$1" mode="$2" expected="$3" out
  out="$(EDGE_LLM_TEST_PROFILE="$profile" bash install.sh --mode "$mode" --dry-run --model-dir /tmp/edge-llm-ci-models)"
  grep -Fq "Model:     $expected" <<<"$out" || {
    printf 'FAILED: %s %s expected %s\n%s\n' "$profile" "$mode" "$expected" "$out" >&2
    exit 1
  }
  printf 'PASS: %-5s %-4s %s\n' "$profile" "$mode" "$expected"
}
check pi4 safe 'Qwen3.5 0.8B Q4_K_M'
check pi4 best 'Qwen3.5 2B Q4_K_M'
check pi8 safe 'Qwen3.5 2B Q4_K_M'
check pi8 best 'Qwen3 30B-A3B'
check pi16 safe 'Qwen3.5 4B Q4_K_M'
check pi16 best 'Qwen3.6 35B-A3B CPU-3'
check nuc16 safe 'Qwen3.5 4B Q4_K_M'
check nuc16 best 'Qwen3.6 35B-A3B CPU-2'
check k11 best 'Gemma 4 26B-A4B Q4_K_M'
check k11 safe 'Gemma 4 E4B Q4_K_M'
for spec in 'inkling|Inkling 2 Mini' 'qwen38|Qwen3.8 27B' 'qwen36|Qwen3.6 35B-A3B UD-Q4_K_M' 'gemma4|Gemma 4 26B-A4B' 'gemma4-e4b|Gemma 4 E4B Q4_K_M' 'gptoss20b|gpt-oss 20B MXFP4' 'qwen35-9b|Qwen3.5 9B'; do
  choice="${spec%%|*}"
  expected="${spec#*|}"
  out="$(EDGE_LLM_TEST_PROFILE=k11 bash install.sh --model "$choice" --dry-run --model-dir /tmp/edge-llm-ci-models)"
  grep -Fq "Model:     $expected" <<<"$out" || { printf 'FAILED: k11 %s\n%s\n' "$choice" "$out" >&2; exit 1; }
  printf 'PASS: k11 --model %s\n' "$choice"
done
for backend in auto vulkan cpu; do
  out="$(EDGE_LLM_TEST_PROFILE=k11 bash install.sh --model qwen38 --backend "$backend" --gpu-layers 16 --context 4096 --dry-run --model-dir /tmp/edge-llm-ci-models)"
  grep -Fq 'Context:   4096' <<<"$out" || { echo 'FAILED: context override' >&2; exit 1; }
  grep -Fq "Backend:   $backend" <<<"$out" || { echo 'FAILED: backend override' >&2; exit 1; }
done
if EDGE_LLM_TEST_PROFILE=pi8 bash install.sh --dry-run --model inkling --mode safe --model-dir /tmp/edge-llm-ci-models >/dev/null 2>&1; then
  echo 'FAILED: non-K11 --model should be rejected' >&2; exit 1
fi
echo 'PASS: K11 backend/context options and non-K11 option validation'

# Auto mode deliberately prioritizes safe, no-tuning use on K11.
auto_out="$(EDGE_LLM_TEST_PROFILE=k11 bash install.sh --dry-run --model-dir /tmp/edge-llm-ci-models)"
grep -Fq 'Mode:      safe' <<<"$auto_out" || { echo 'FAILED: k11 auto must be safe' >&2; exit 1; }
grep -Fq 'Model:     Gemma 4 E4B' <<<"$auto_out" || { echo 'FAILED: k11 auto model' >&2; exit 1; }
# All explicit selection paths should be consistent and accepted.
if EDGE_LLM_TEST_PROFILE=k11 bash install.sh --model lfm25 --dry-run >/dev/null 2>&1; then
  echo 'FAILED: unsupported model unexpectedly accepted' >&2; exit 1
fi
echo 'PASS: K11 auto-safe default and unsupported-model validation'

# Pi 4 GB must default to safe and reject RAM-heavy context overrides.
pi4_auto="$(EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --dry-run --model-dir /tmp/edge-llm-ci-models)"
grep -Fq 'Mode:      safe' <<<"$pi4_auto" || { echo 'FAILED: pi4 auto mode' >&2; exit 1; }
grep -Fq 'Context:   4096' <<<"$pi4_auto" || { echo 'FAILED: pi4 safe context' >&2; exit 1; }
if EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --mode best --context 8192 --dry-run >/dev/null 2>&1; then
  echo 'FAILED: pi4 context should be capped at 4096' >&2; exit 1
fi
grep -Fq 'Context:   2048' <<<"$(EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --mode best --dry-run --model-dir /tmp/edge-llm-ci-models)" || { echo 'FAILED: pi4 best context' >&2; exit 1; }
echo 'PASS: Pi 4GB automatic/safe, best context and memory guard'

# Specialized agents are explicitly opt-in on every hardware class; safe/best stay unchanged.
for profile in pi4 pi8 pi16 nuc16 k11; do
  for agent in botpsy mini-agent; do
    out="$(EDGE_LLM_TEST_PROFILE="$profile" bash install.sh --agent-model "$agent" --dry-run --model-dir /tmp/edge-llm-ci-models)"
    grep -Fq 'Mode:      agent' <<<"$out" || { echo "FAIL: $profile $agent mode"; exit 1; }
    case "$agent:$profile" in
      botpsy:pi4) expected='botpsy-0.8b-q4_k_m-imat.gguf'; grep -Fq 'Context:   4096' <<<"$out" || exit 1 ;;
      botpsy:*) expected='botpsy-0.8b-q8_0.gguf' ;;
      mini-agent:pi4) expected='mini-agent-v2-Q4_K_M.gguf' ;;
      mini-agent:*) expected='mini-agent-v2-Q5_K_M.gguf' ;;
    esac
    grep -Fq "GGUF:      $expected" <<<"$out" || { echo "FAIL: $profile $agent GGUF filename"; exit 1; }
    grep -Fq 'API:       http://127.0.0.1:8080/v1' <<<"$out" || { echo "FAIL: $profile $agent API"; exit 1; }
    echo "PASS: $profile agent=$agent ($expected)"
  done
done
if EDGE_LLM_TEST_PROFILE=k11 bash install.sh --dry-run --agent-model botpsy --model gemma4 >/dev/null 2>&1; then
  echo 'FAIL: --agent-model and --model should be mutually exclusive'; exit 1
fi
if EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --dry-run --agent-model fake >/dev/null 2>&1; then
  echo 'FAIL: invalid agent should be rejected'; exit 1
fi
echo 'PASS: agent model flags and mutually exclusive model selection'

# USB fixtures; no network or real device.
for f in prepare-usb.sh install-stt.sh scripts/usb-common.sh; do bash -n "$f"; done
source scripts/usb-common.sh
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
root="$tmp/USB space/edge-llm-usb"
mkdir -p "$root"
touch "$root/.edge-llm-usb-v1"
[[ "$(usb_root "$tmp/USB space")" == "$root" ]]
[[ "$(usb_select "$root" 1 1 "$PWD")" == "$root" ]]
if usb_select "$tmp/missing" 1 1 "$PWD"; then exit 1; fi
model=Qwen3.5-0.8B-Q4_K_M.gguf
bundle="$root/llm/$(usb_platform)/pi4/$model"
mkdir -p "$bundle"
printf 'fake binary' > "$bundle/llama-server"
printf 'GGUF fixture' > "$bundle/$model"
(cd "$bundle" && sha256sum llama-server "$model" > SHA256SUMS)
usb_check "$bundle" llama-server "$model"
out="$(EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --offline --usb "$root" --dry-run)"
grep -Fq 'Offline USB:' <<<"$out"
grep -Fq 'Mode:      safe' <<<"$out"
if EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --offline --usb "$root" --mode best --dry-run; then exit 1; fi
if EDGE_LLM_TEST_PROFILE=pi8 bash install.sh --offline --usb "$root" --dry-run; then exit 1; fi
printf 'corruption' >> "$bundle/$model"
if usb_check "$bundle" llama-server "$model"; then exit 1; fi
echo 'PASS: USB selection, profile matching, corruption rejection'

# Laptop preparation requires no supported hardware and no USB for plan.
bash -n scripts/rehearse-usb.sh
plan="$(bash prepare-usb.sh --dry-run)"
grep -q 'linux/amd64 + linux/arm64' <<<"$plan"
while IFS='|' read -r profile repo filename; do
  [[ "$profile" != \#* && "$profile" != stt && -n "$profile" ]] || continue
  if [[ "$profile" == lfm3 || "$profile" == lfm3-lora ]]; then
    grep -Fq "$filename" install.sh
    continue
  fi
  out="$(EDGE_LLM_TEST_PROFILE="$profile" bash install.sh --online --mode safe --dry-run)"
  grep -Fq "GGUF:      $filename" <<<"$out"
done < scripts/usb-build/models.tsv
# Portable v2 selects correct architecture without matching OS directory.
portable="$root/portable/$(uname -m)/llm/$model"
mkdir -p "$portable"
cp "$bundle/llama-server" "$portable/"
printf 'GGUF fixture' > "$portable/$model"
(cd "$portable" && sha256sum llama-server "$model" > SHA256SUMS)
touch "$root/.portable-complete"
out="$(EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --offline --usb "$root" --dry-run)"
grep -Fq "$portable" <<<"$out"
echo 'PASS: portable laptop plan, catalog, v2 bundle lookup'

printf 'edge-llm-usb v2\n' > "$root/.edge-llm-usb-v1"
rm "$root/.portable-complete"
if EDGE_LLM_TEST_PROFILE=pi4 bash install.sh --offline --usb "$root" --dry-run; then echo 'FAIL: incomplete v2 accepted'; exit 1; fi
echo 'PASS: incomplete v2 fails closed even with legacy bundle present'

for profile in pi4 pi8 pi16 nuc16; do
  out="$(EDGE_LLM_TEST_PROFILE="$profile" bash install.sh --online --agent-model lfm3-hermes --dry-run --model-dir /tmp/edge-llm-ci-models)"
  grep -Fq 'LFM3-1.7B-Q4_K_M.gguf' <<<"$out"
  grep -Fq 'LFM3-1.7B-harbor-hermes-lora-F16.gguf' <<<"$out"
  if [[ "$profile" == nuc16 ]]; then grep -Fq 'Context:   65536' <<<"$out"; fi
  if [[ "$profile" == pi4 ]]; then grep -Fq 'Context:   4096' <<<"$out"; fi
done
echo 'PASS: LFM3 Hermes Pi/NUC plans'

# Artifact manifest: read-only, offline checker and its unittest suite.
python3 -m py_compile scripts/usb_manifest.py scripts/usb-build/rehearse.py tests/test_usb_manifest.py
python3 -m unittest tests.test_usb_manifest >/dev/null
echo 'PASS: artifact manifest unittest suite'

# v2 consumers read the merged manifest, with a TSV fallback only when it is
# absent. The v2-rows CLI must match the legacy TSV rows in manifest mode and
# fail closed (nonzero, empty stdout) on an invalid manifest.
v2rows="$(python3 scripts/usb_manifest.py v2-rows)"
[[ "$(printf '%s\n' "$v2rows" | wc -l)" -eq 8 ]] || { echo 'FAIL: v2-rows count'; exit 1; }
grep -Fq 'k11|unsloth/gemma-4-E4B-it-GGUF|gemma-4-E4B-it-Q4_K_M.gguf|x86_64' <<<"$v2rows" || { echo 'FAIL: v2-rows k11 arch'; exit 1; }
grep -Fq 'pi4|unsloth/Qwen3.5-0.8B-GGUF|Qwen3.5-0.8B-Q4_K_M.gguf|aarch64,x86_64' <<<"$v2rows" || { echo 'FAIL: v2-rows pi4 arch'; exit 1; }
# Absent manifest falls back to the TSV with identical ordered rows.
fallback="$(python3 scripts/usb_manifest.py v2-rows --manifest "$tmp/absent.json")"
[[ "$fallback" == "$v2rows" ]] || { echo 'FAIL: v2-rows fallback parity'; exit 1; }
# An existing-but-invalid manifest fails closed even with a usable TSV present.
printf '{not json' > "$tmp/bad.json"
if out="$(python3 scripts/usb_manifest.py v2-rows --manifest "$tmp/bad.json" 2>/dev/null)"; then
  echo 'FAIL: invalid manifest should fail closed'; exit 1
fi
[[ -z "$out" ]] || { echo 'FAIL: invalid manifest wrote stdout'; exit 1; }
echo 'PASS: v2-rows manifest/fallback/fail-closed'

# Device profiles (P1): offline validator and per-device plan, no downloads.
python3 -m py_compile scripts/usb_manifest.py tests/test_device_profiles.py
python3 -m unittest tests.test_device_profiles >/dev/null
echo 'PASS: device profiles unittest suite'
python3 scripts/usb_manifest.py device-profiles validate > "$tmp/device-profiles-validate.txt"
grep -Fq 'OK edge-device-profiles/1: 3 device profiles' <<<"$(cat "$tmp/device-profiles-validate.txt")"
for device in pi5-4gb nuc-16gb gmktec-32gb; do
  python3 scripts/usb_manifest.py device-plan --device "$device" > "$tmp/device-plan-$device.txt"
  grep -Fq "device $device:" <<<"$(cat "$tmp/device-plan-$device.txt")"
done
echo 'PASS: device-profiles validate and per-device plan'
# A negative: an unknown device id must fail closed.
if python3 scripts/usb_manifest.py device-plan --device no-such-device >/dev/null 2>&1; then
  echo 'FAIL: unknown device id should fail closed'; exit 1
fi
echo 'PASS: device-plan unknown id fails closed'
# Optional K11 research bundle offline checks; no downloads/hardware needed.
python3 -m py_compile scripts/k11_usb_pack.py scripts/serve_k11_pack.py scripts/k11_runtime.py
# The dedicated K11 suites run here too, not only in CI: they are the
# strongest gate coverage and must not be skippable.
python3 -m unittest tests.test_k11_serve tests.test_k11_usb_pack >/dev/null
k11_preview="$(python3 scripts/k11_usb_pack.py --dry-run --models bonsai,inkling,qwen)"
grep -Fq 'Files: 8' <<<"$k11_preview"
k11_full="$(python3 scripts/k11_usb_pack.py --dry-run --models all)"
grep -Fq 'Files: 15' <<<"$k11_full"
if python3 scripts/k11_usb_pack.py --usb "$root" --models twil --yes >/dev/null 2>&1; then
  echo 'FAIL: TwIL download did not require license acknowledgment'; exit 1
fi
python3 scripts/serve_k11_pack.py --dry-run --model inkling-pi > "$tmp/k11-dryrun.txt"
grep -Fq 'reasoning_effort' "$tmp/k11-dryrun.txt"
if python3 scripts/serve_k11_pack.py --dry-run --model twil-hermes >/dev/null 2>&1; then
  echo 'FAIL: TwIL launcher license gate'; exit 1
fi
# A dry run must not probe the runtime or the model: an absent binary and a
# missing USB still only print the plan.
python3 scripts/serve_k11_pack.py --dry-run --model bonsai --server /nonexistent/llama-server > "$tmp/k11-dryrun-bonsai.txt"
grep -Fq 'K11 model: bonsai' "$tmp/k11-dryrun-bonsai.txt"
if grep -Fq 'llama-server:' "$tmp/k11-dryrun-bonsai.txt"; then
  echo 'FAIL: dry run probed the runtime'; exit 1
fi
# Bonsai 2.5 Q2_0 needs llama.cpp b11556+: an old or unreadable runtime must
# fail closed, never serve a model whose format it cannot handle.
mkdir -p "$tmp/k11bin"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "version: b11000 (abc)"\n' > "$tmp/k11bin/llama-server-old"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "llama-server"\n' > "$tmp/k11bin/llama-server-unknown"
chmod +x "$tmp/k11bin/llama-server-old" "$tmp/k11bin/llama-server-unknown"
k11model="$root/extras/k11/models/bonsai/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/Ternary-Bonsai-2.5-27B-Q2_0.gguf"
mkdir -p "$(dirname "$k11model")"
printf 'GGUF\x03\x00\x00\x00' > "$k11model"
head -c 256 /dev/zero >> "$k11model"
sha256sum "$k11model" | cut -d' ' -f1 > "$k11model.sha256"
if python3 scripts/serve_k11_pack.py --usb "$root" --model bonsai --server "$tmp/k11bin/llama-server-old" >/dev/null 2>&1; then
  echo 'FAIL: old llama.cpp accepted for Bonsai Q2_0'; exit 1
fi
if python3 scripts/serve_k11_pack.py --usb "$root" --model bonsai --server "$tmp/k11bin/llama-server-unknown" >/dev/null 2>&1; then
  echo 'FAIL: unknown llama.cpp version accepted for Bonsai Q2_0'; exit 1
fi
# --self-test is only for an unverifiable version. A proven-too-old build must
# still refuse: its fluent output is exactly what the gate exists to catch.
if python3 scripts/serve_k11_pack.py --usb "$root" --model bonsai --server "$tmp/k11bin/llama-server-old" --self-test >/dev/null 2>&1; then
  echo 'FAIL: --self-test overrode a proven-too-old llama.cpp'; exit 1
fi
# Conflicting modes would report a success they did not perform.
if python3 scripts/serve_k11_pack.py --dry-run --preflight --model bonsai >/dev/null 2>&1; then
  echo 'FAIL: --dry-run --preflight accepted'; exit 1
fi
echo 'PASS: K11 runtime preflight fails closed on old/unknown llama.cpp'
bash prepare-usb.sh --dry-run --include-k11 --k11-models bonsai,inkling,qwen > "$tmp/k11-prepare-plan.txt"
grep -Fq 'Optional K11 model pack requested' "$tmp/k11-prepare-plan.txt"
# One fake local checksum fixture validates zero-network verification.
mkdir -p "$root/extras/k11/models/bonsai/prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
k11file="$root/extras/k11/models/bonsai/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/Ternary-Bonsai-2.5-27B-Q2_0.gguf"
printf 'GGUF model test only' > "$k11file"
sha256sum "$k11file" | cut -d' ' -f1 > "$k11file.sha256"
printf '%040d\n' 0 > "$k11file.revision"
python3 scripts/k11_usb_pack.py --usb "$root" --models bonsai --verify-only > "$tmp/k11-verified.txt"
grep -Fq 'Verified 1 files offline' "$tmp/k11-verified.txt"
printf 'corruption' >> "$k11file"
if python3 scripts/k11_usb_pack.py --usb "$root" --models bonsai --verify-only >/dev/null 2>&1; then
  echo 'FAIL: K11 research pack accepted corrupted file'; exit 1
fi
echo 'PASS: K11 addon catalog, preview, license, checksums and corruption rejection'

# Optional Parakeet PT-BR STT pack: offline checks only, no downloads.
python3 -m py_compile scripts/stt-pack/build_parakeet_pack.py scripts/stt-pack/transcribe.py tests/test_stt_pack.py
bash -n scripts/stt-pack/rehearse-parakeet.sh
python3 -m unittest tests.test_stt_pack >/dev/null
echo 'PASS: STT Parakeet pack unittest suite'
stt_plan="$(python3 scripts/stt-pack/build_parakeet_pack.py --staging "$tmp/stt" --dry-run)"
grep -Fq 'parakeet-tdt-ptbr-30s-int8' <<<"$stt_plan"
if python3 scripts/stt-pack/build_parakeet_pack.py --staging "$PWD/scripts" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: STT pack accepted a repo staging path'; exit 1
fi
if python3 scripts/stt-pack/build_parakeet_pack.py --staging "$PWD" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: STT pack accepted the repo root as staging'; exit 1
fi
if python3 scripts/stt-pack/build_parakeet_pack.py --staging "$PWD/docs" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: STT pack accepted a docs/ staging path'; exit 1
fi
echo 'PASS: STT Parakeet pack dry-run plan and staging rejection'

# Optional OPUS-MT EN->pt-BR translation pack: offline checks only, no downloads.
python3 -m py_compile scripts/translation-pack/build_translation_pack.py scripts/translation-pack/translate.py tests/test_translation_pack.py
bash -n scripts/translation-pack/rehearse-translation.sh
python3 -m unittest tests.test_translation_pack >/dev/null
echo 'PASS: translation OPUS pack unittest suite'
tp_plan="$(python3 scripts/translation-pack/build_translation_pack.py --staging "$tmp/tp" --dry-run)"
grep -Fq 'opus-mt-en-ptbr-ct2-int8' <<<"$tp_plan"
if python3 scripts/translation-pack/build_translation_pack.py --staging "$PWD/scripts" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: translation pack accepted a repo staging path'; exit 1
fi
if python3 scripts/translation-pack/build_translation_pack.py --staging "$PWD" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: translation pack accepted the repo root as staging'; exit 1
fi
if python3 scripts/translation-pack/build_translation_pack.py --staging "$PWD/docs" --dry-run >/dev/null 2>&1; then
  echo 'FAIL: translation pack accepted a docs/ staging path'; exit 1
fi
echo 'PASS: translation OPUS pack dry-run plan and staging rejection'

# Edge-setup P2 skeleton: syntax, detect unit tests, and --plan against a
# fixture sysroot (no root, no block device, no changes).
bash -n edge-setup.sh scripts/rehearse-edge-vm.sh
for f in scripts/edge-setup/*.sh; do bash -n "$f"; done
python3 -m py_compile tests/test_edge_setup_detect.py
python3 -m unittest tests.test_edge_setup_detect >/dev/null
echo 'PASS: edge-setup syntax and detect unittest suite'
es_tmp="$(mktemp -d)"
# Append to the existing EXIT trap (line ~90) instead of replacing it, so the
# earlier USB fixture cleanup still runs.
trap 'rm -rf -- "$es_tmp"' EXIT
es_root="$es_tmp/sysroot"
mkdir -p "$es_root/proc/device-tree"
printf 'x86_64' > "$es_root/proc/device-tree/arch"
printf 'MemTotal:        16384000 kB\n' > "$es_root/proc/meminfo"
es_plan="$(EDGE_SETUP_SYSROOT="$es_root" EDGE_SETUP_STATE_DIR="$es_tmp/state" \
  EDGE_SETUP_LOG_DIR="$es_tmp/log" EDGE_SETUP_FAILED_FILE="$es_tmp/FAILED" \
  bash scripts/edge-setup/edge-setup.sh --plan 2>&1)"
grep -Fq 'profile=nuc-16gb' <<<"$es_plan" || { echo 'FAIL: edge-setup --plan profile'; exit 1; }
if EDGE_SETUP_SYSROOT="$es_root" EDGE_SETUP_STATE_DIR="$es_tmp/state" \
   EDGE_SETUP_LOG_DIR="$es_tmp/log" EDGE_SETUP_FAILED_FILE="$es_tmp/FAILED" \
   bash scripts/edge-setup/edge-setup.sh --plan --profile gmktec-32gb >/dev/null 2>&1; then
  echo 'FAIL: edge-setup --plan accepted an override below the RAM minimum'; exit 1
fi
# An unknown --profile must fail the plan closed (nonzero), not print a plan.
if EDGE_SETUP_SYSROOT="$es_root" EDGE_SETUP_STATE_DIR="$es_tmp/state" \
   EDGE_SETUP_LOG_DIR="$es_tmp/log" EDGE_SETUP_FAILED_FILE="$es_tmp/FAILED" \
   bash scripts/edge-setup/edge-setup.sh --plan --profile no-such-profile >/dev/null 2>&1; then
  echo 'FAIL: edge-setup --plan accepted an unknown profile'; exit 1
fi
# The plan must print the model byte totals from the P1 device-plan.
grep -Fq 'known artifact bytes' <<<"$es_plan" || { echo 'FAIL: edge-setup --plan byte totals'; exit 1; }
# A --plan run must leave ZERO state/log/FAILED files behind.
[[ -z "$(find "$es_tmp/state" -type f 2>/dev/null)" ]] || { echo 'FAIL: --plan wrote state'; exit 1; }
[[ -z "$(find "$es_tmp/log" -type f 2>/dev/null)" ]] || { echo 'FAIL: --plan wrote a log'; exit 1; }
[[ ! -e "$es_tmp/FAILED" ]] || { echo 'FAIL: --plan wrote FAILED'; exit 1; }
echo 'PASS: edge-setup --plan against a fixture sysroot'

# Edge-setup P3 (08 llm + 09 stt): syntax, the offline unittest suite, and a
# --plan fixture run for each phase (no root, no copy, no server start).
bash -n scripts/edge-setup/08-llm.sh scripts/edge-setup/09-stt.sh
python3 -m py_compile tests/test_edge_setup_llm_stt.py
python3 -m unittest tests.test_edge_setup_llm_stt >/dev/null
echo 'PASS: edge-setup 08/09 unittest suite'
p3_tmp="$(mktemp -d)"
trap 'rm -rf -- "$p3_tmp"' EXIT
p3_root="$p3_tmp/sysroot"
mkdir -p "$p3_root/proc/device-tree"
printf 'x86_64' > "$p3_root/proc/device-tree/arch"
printf 'MemTotal:        16384000 kB\n' > "$p3_root/proc/meminfo"
p3_kit="$p3_tmp/kit"
mkdir -p "$p3_kit/portable/$(uname -m)"
printf '#!/bin/true\n' > "$p3_kit/portable/$(uname -m)/llama-server"
# A --plan run of 08 against a fixture kit prints the copy/args plan, no change.
p3_llm_plan="$(EDGE_SETUP_PLAN=1 EDGE_SETUP_PROFILE=nuc-16gb \
  EDGE_SETUP_SYSROOT="$p3_root" EDGE_SETUP_KIT_ROOT="$p3_kit" \
  EDGE_SETUP_STATE_DIR="$p3_tmp/state" EDGE_SETUP_LOG_DIR="$p3_tmp/log" \
  EDGE_SETUP_FAILED_FILE="$p3_tmp/FAILED" EDGE_SETUP_PROFILES_JSON="$PWD/scripts/usb-build/device-profiles.json" \
  bash scripts/edge-setup/08-llm.sh 2>&1)"
grep -Fq 'PLAN would copy lfm3-17b-q4' <<<"$p3_llm_plan" || { echo 'FAIL: 08 --plan copy'; exit 1; }
grep -Fq 'PLAN would render' <<<"$p3_llm_plan" || { echo 'FAIL: 08 --plan render'; exit 1; }
# A --plan run of 09 prints the unzip/wrapper plan, no change.
p3_stt_plan="$(EDGE_SETUP_PLAN=1 EDGE_SETUP_PROFILE=nuc-16gb \
  EDGE_SETUP_SYSROOT="$p3_root" EDGE_SETUP_KIT_ROOT="$p3_kit" \
  EDGE_SETUP_STATE_DIR="$p3_tmp/state" EDGE_SETUP_LOG_DIR="$p3_tmp/log" \
  EDGE_SETUP_FAILED_FILE="$p3_tmp/FAILED" EDGE_SETUP_PROFILES_JSON="$PWD/scripts/usb-build/device-profiles.json" \
  bash scripts/edge-setup/09-stt.sh 2>&1)"
grep -Fq 'PLAN would unzip' <<<"$p3_stt_plan" || { echo 'FAIL: 09 --plan unzip'; exit 1; }
# A --plan run must leave ZERO state/log/FAILED behind for both phases.
[[ -z "$(find "$p3_tmp/state" -type f 2>/dev/null)" ]] || { echo 'FAIL: P3 --plan wrote state'; exit 1; }
[[ ! -e "$p3_tmp/FAILED" ]] || { echo 'FAIL: P3 --plan wrote FAILED'; exit 1; }
# A negative: 08 with an explicit missing kit root fails closed on the kit
# check itself (an empty value would fall back to the repo root in lib.sh).
p3_neg_rc=0
p3_neg="$(EDGE_SETUP_PLAN=0 EDGE_SETUP_PROFILE=nuc-16gb \
   EDGE_SETUP_SYSROOT="$p3_root" EDGE_SETUP_KIT_ROOT="$p3_tmp/no-such-kit" \
   EDGE_SETUP_STATE_DIR="$p3_tmp/state2" EDGE_SETUP_LOG_DIR="$p3_tmp/log2" \
   EDGE_SETUP_FAILED_FILE="$p3_tmp/FAILED2" EDGE_SETUP_PROFILES_JSON="$PWD/scripts/usb-build/device-profiles.json" \
   bash scripts/edge-setup/08-llm.sh 2>&1)" || p3_neg_rc=$?
(( p3_neg_rc != 0 )) || { echo 'FAIL: 08 real run without a kit should fail closed'; exit 1; }
grep -Fq 'kit root not set or missing' <<<"$p3_neg" || { echo 'FAIL: 08 missing-kit refusal message'; printf '%s\n' "$p3_neg"; exit 1; }
echo 'PASS: edge-setup 08/09 --plan fixtures and negative'
