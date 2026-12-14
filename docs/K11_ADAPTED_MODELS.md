# K11: Agentic models, offline USB pack and Radeon 780M tuning


**New cross-hardware research:** [Which Strix Halo Bonsai optimizations transfer to Radeon 780M; format/version guards and reproducible K11 trials](K11_TERNARY_780M.md). The gfx1151 prebuilt runtime is not a drop-in K11 build, and Bonsai 2.5 Q2_0 requires upstream llama.cpp b11556+.

Updated 2026-11-29. Target: **GMKtec K11, Ryzen 9 8945HS (8C/16T), Radeon 780M (gfx1103), 32 GB DDR5-4800, Linux**. These models are **optional experiments**. Default safe `install.sh` profiles remain unchanged.

> **Additional repo audit (2026-11-29):** [K11 reusable benchmark projects and Strix Halo Bonsai lessons](K11_REUSE_BENCHMARK_REPOS.md) identifies a **different Bonsai model/checkpoint** used in the `gfx1151` DSpark release. Its prebuilt runtime, draft head and 2.06× speed-up must not be treated as compatible or measured on our `gfx1103` / 32 GB K11. It also ranks repeatable 780M benchmarking/router repositories to reuse before investing in custom AMD kernels.

## What is actually downloadable

| Pack group | File(s) on USB | Approx. base size | Intended use | Caveats |
| --- | --- | ---: | --- | --- |
| `bonsai` | [Ternary Bonsai 2.5 27B Q2_0](https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF) | **7.67 GB** | Lightweight high-quality tool use/coding | Stock llama.cpp; **not** the 5.99 GB PTQ1_0 packing (special fork). No verified K11 speed. |
| `inkling` | [Inkling 2 Mini IQ4_NL](https://huggingface.co/ggml-org/Inkling-2-Mini-GGUF) + [pi LoRA](https://huggingface.co/harness-hub/Inkling-2-Mini-pi-adapted-preview-GGUF) | **~17.6 GB + 27 MB** | Coding in pi harness, fewer tool calls | Training/evaluation used base BF16; quantized GGUF LoRA **not re-evaluated**. Best with reasoning effort `none`. |
| `qwen` | [Qwen3.8 27B Q4_K_M](https://huggingface.co/ggml-org/Qwen3.8-27B-GGUF) plus four [harness LoRAs](https://huggingface.co/collections/harness-hub/qwen38-27b-harness-adapters): pi, Hermes, OpenCode, super | **~19 GB + ~2 GB** | Quality comparison, harness-adapted coding; Hermes version uses fewer tokens | Dense/DDR5 bandwidth-limited (~3–8 tok/s is a **proxy**, not measured here). Q8 base better matches adapters but ~29 GB is impractical for 32 GB GTT; Q4 drift unverified. |
| `twil` | [TwIL-8B Q8_0](https://huggingface.co/mradermacher/TwIL-8B-GGUF) + three [harness LoRAs](https://huggingface.co/collections/harness-hub/twil-8b-harness-adapters) + individual templates | **~8–9 GB + 600 MB** | Faster small coding-harness/agent experiments | **webAI NON-COMMERCIAL license**; opt-in acknowledgement required. Trained at BF16; GGUF unvalidated. Hermes card expects 64K context for full tasks. |

**Adapter != complete model:** the .gguf LoRA needs its exact base GGUF, and TwIL additionally needs the harness-specific `chat_template.jinja`. Do not try to load an adapter alone. The model cards' success rates measure agent/harness setups; they are not measurements on AMD K11 or quantized llama.cpp.

**Bonsai ternary nuance:** PrismML reports **5.93 GB** for `PTQ1_0` and **~7.67 GB** for stock `Q2_0`. Current USB pack downloads **Q2_0**, because it uses the upstream llama.cpp Vulkan FWHT support; PTQ1_0 and PQ2_0 still require specialized support. Do not silently replace Q2_0 with PTQ1_0.

**Experimental, opt-in:** official Nanbeige4.3-3B GGUF (`nanbeige-q4`, `nanbeige-q6`, `nanbeige-q8`), pinned to an exact revision and SHA256 and never part of `--models all`. See [NANBEIGE_EDGE.md](NANBEIGE_EDGE.md).

## Laptop: add research models to workshop USB

After the standard [portable USB build](WORKSHOP_USB.md) is prepared, use:

```bash
# Only preview optional models (no download)
bash prepare-usb.sh --dry-run --include-k11

# Add Bonsai, Inkling-pi, Qwen3.8 base + adapters.
# Existing safe Pi/NUC/K11 USB profiles remain untouched.
bash prepare-usb.sh --usb /media/$USER/WORKSHOP --include-k11

# Include ALL groups, including TwIL's restricted-license weights:
bash prepare-usb.sh --usb /media/$USER/WORKSHOP \
  --include-k11 --k11-models all --accept-noncommercial

# Or later, without rebuilding/re-downloading the safe portable kit:
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP \
  --models twil --accept-noncommercial
```

The pack lives under `edge-llm-usb/extras/k11/models/<group>/<owner>/<repo>/<filename>`; per-file `.revision` (HF commit) and `.sha256` sidecars plus `provenance/index.tsv` are recorded. The downloader verifies exact file names, HF file size and official LFS SHA256 when supplied, uses resuming `.part` files, and does not download additional weights without an explicit group selection/approval.

**Do not use a 32GB USB for this extra pack.** A ≥128 GB SSD/USB is appropriate; the optional full pack can require **~70 GB additional** (plus base workshop files and headroom). Exact total varies with files and quantization.

Verify offline on laptop:

```bash
# Verify the default pack (Bonsai, Inkling and Qwen):
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP \
  --models bonsai,inkling,qwen --verify-only
# Only if you also downloaded TwIL:
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP \
  --models all --verify-only
bash scripts/rehearse-usb.sh --usb /media/$USER/WORKSHOP
```

The second command rehearses the **base safe portable kit**, not GPU Vulkan inference or specialized LoRA behavior. The K11 research pack verification checks checksums only.

## K11 target: run a packed model

**Prerequisite:** recent upstream llama.cpp compiled with `-DGGML_VULKAN=ON`, Mesa **RADV**, compatible glibc and access to the model USB. A laptop's portable kit builds generic CPU-only binaries; **it does not install a Vulkan-optimized K11 server**. The K11 model launcher uses an existing compatible server in `~/.local/share/edge-llm/src/llama.cpp/build-vulkan/bin/llama-server`, `/usr/local/bin/llama-server` or PATH, or accepts `--server /path`.

**Runtime compatibility is enforced, not assumed.** Ternary Bonsai 2.5 `Q2_0` needs upstream llama.cpp **b11556+** for Hadamard/FWHT support; an older binary can emit plausible-looking garbage instead of failing. Before serving, the launcher resolves one absolute `llama-server` path, reads its build (`version: bNNNNN`), validates the model's GGUF header and refuses a gated model when the build is too old **or cannot be determined**. `--self-test` is only for a build whose version **cannot be read**: a proven-too-old build has no override, because fluent output from an incompatible runtime is exactly what this gate exists to catch. The self-test requires the exact expected answer, runs the same backend flags as the real launch, and cleans up its whole process group. `--preflight` runs every check and exits without launching; it cannot be combined with `--dry-run`. `--dry-run` still touches nothing: no model, no GPU, no network.

```bash
python3 scripts/serve_k11_pack.py --dry-run --model bonsai
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model bonsai --preflight
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model bonsai --self-test
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model bonsai

# Adapter experiments. The default port 8081 avoids the existing local edge-llm service.
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model inkling-pi
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model qwen-hermes --gpu-layers 16
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP \
  --model twil-hermes --accept-noncommercial

curl http://127.0.0.1:8081/v1/models
```

Supported `--model`: `bonsai`, `inkling-pi`, `qwen-base`, `qwen-pi`, `qwen-hermes`, `qwen-opencode`, `qwen-super`, `twil-pi`, `twil-hermes`, `twil-opencode`. Run **one model at a time**. The launcher validates SHA256 on every input, binds localhost only, never modifies systemd/kernel settings, and runs in the foreground. It does *not* make the main `install.sh --offline --model ...` flags work; that offline path is still for safe profiles.

### Evidence-based Radeon 780M baseline

From [amd-ryzen-inference-testing](https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing), the [llama.cpp Vulkan/ROCm comparison](https://github.com/ggml-org/llama.cpp/discussions/32165), and [the K11 report](K11_OFFLINE_AI_RESEARCH.md):

| Parameter | Start here | What to test and why |
| --- | --- | --- |
| Runtime | **Upstream llama.cpp, Vulkan/Mesa RADV** | Inspect build version and `llama-server --list-devices`; don't assume CUDA/NInfer-all works on AMD. Re-test ROCm on gfx1103 separately only with reversible changes. |
| Memory | **Verify dual-channel DDR5-4800** | Run `sudo dmidecode -t memory` and confirm actually configured MHz/channel layout. Single-channel can make GPU slower than CPU. |
| GPU budget | **Read `mem_info_gtt_total`** | 32 GB total RAM does not mean 32 GB Vulkan offload. Do **not** change BIOS UMA or `ttm.pages_limit` automatically. Large Qwen/Inkling may require partial `--gpu-layers`. |
| CPU threads | **8** physical, not 16 SMT | Compare `-t 6`, `-t 8` (prefill and decode). Don't equate more threads with more throughput. |
| Context | **8192 initially**, one slot | Try 4K/8K/16K, measure KV memory and quality. TwIL Hermes and harness reports assume 64K+ context, which is a separate memory/latency feasibility test. |
| Flash attention | **`-fa on`** | Usually worthwhile, but benchmark with same context and version. |
| KV | **`-ctk q8_0 -ctv q8_0`** | Test `f16` or asymmetric K/V types in controlled runs; performance varies by model and backend. |
| Microbatch | **`-ub 256`** | Safer at long context; some 780M owners saw GPU queue timeout at 512. Compare 128/256 only with recovery plan. |
| GPU offload | **`-ngl 99` if it fits** | If allocation fails, test `-ngl 16` and record actual speed; partial offload can be much slower. |
| Speculative/MTP | **Disabled by default** | Some models benefit dramatically, others regress. Stock Bonsai Q2 pack does not include an MTP head; adapter GGUFs are not draft heads. |
| Thermals/power | **Log GPU/CPU temperature, clocks, throttling** | Compare cold and 10-minute sustained performance; avoid automatic firmware/TDP changes. |
| Safety | **No public API, no silent system changes** | `127.0.0.1:8081`, check model integrity and leave existing :8080 service alone. |

**No published benchmark establishes the best combination of these new adapted files on your exact 8945HS/DDR5-4800.** The correct next step is a reproducible local matrix: prompt prefill, generation tok/s, RAM/GTT peak, tool-call validity, **successful coding tasks per minute**, number of turns/tool calls, accuracy in Portuguese, and long-context stability. Repeat at least 3 warm runs per model after separately recording cold load time.

**Specific adapter settings:** Inkling pi LoRA: `--jinja`, `{"reasoning_effort":"none"}`; Qwen pi/Hermes/OpenCode: `{"enable_thinking":false}`; Qwen **super adapter** is designed for thinking-on and several harnesses (but 64–131K context is expensive); TwIL: harness-specific chat template, card recommends Q8 base, and Hermes card requests 64K for full agent tasks. Keep these experimental profiles separate from the stable general-purpose defaults.

## Sources

- [Bonsai 2.5 model card and upstream FWHT support](https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF)
- [Inkling pi GGUF LoRA and evaluation caveat](https://huggingface.co/harness-hub/Inkling-2-Mini-pi-adapted-preview-GGUF)
- [Qwen3.8 harness GGUF adapter collection](https://huggingface.co/collections/harness-hub/qwen38-27b-harness-adapters)
- [TwIL-8B harness adapter collection and license](https://huggingface.co/collections/harness-hub/twil-8b-harness-adapters)
- [Radeon 780M reproducible benchmarks](https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing)
- [Comparison of Vulkan/RADV and ROCm](https://github.com/ggml-org/llama.cpp/discussions/32165)
