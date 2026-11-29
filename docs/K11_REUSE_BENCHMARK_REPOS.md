# K11: reuse working 780M research before any GPU experiment

Updated 2026-11-29. **Target:** GMKtec K11 / Ryzen 9 8945HS, Radeon 780M **gfx1103**, 32 GB dual-channel DDR5-4800. **Decision:** keep upstream `llama.cpp` + Mesa RADV/Vulkan as the safe baseline. Do not install Strix Halo `gfx1151` ROCm binaries on this machine or automatically change BIOS/kernel memory limits.

## What the Strix Halo Bonsai project does and does not prove

[jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo](https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo) is a reproducible **`gfx1151`** runtime (Ryzen AI Max+ 395 / Radeon 8060S) for Prism's exact **`Ternary-Bonsai-27B-Q2_0.gguf`** and matching **`Ternary-Bonsai-27B-dspark-Q4_1.gguf`**.

- Same-hardware A/B: optimized DSpark weighted decode **15.864 → 32.758 tok/s (2.06x)**, exact 39,693 generated tokens and matching hashes. These are **NOT K11 speed projections**.
- Includes source patch series, executable/runtime-library checks, locked HF weight SHA-256s, preflight validation, model-accuracy gates, RAM/VRAM/GTT accounting, startup/cleanup checks and two explicit serving lanes (stable AR; opt-in DSpark for shorter prompts).
- Specific engineering ideas: keep Gated DeltaNet recurrent state resident, reuse quantized normalized activations, reduce extra GPU transfers/dispatches, bound DSpark history/workspace to its trained span, preserve stable full-context fallback, and choose speculative decoding by *end-to-end latency* rather than decode-only throughput.
- **Do not reuse the `gfx1151` low-bit kernels, prebuilt TheRock ROCm closure or DSpark sidecar by assumption.** To use them on `gfx1103` requires a separate build, driver/memory validation and correctness/performance requalification. Source patches may already be in upstream llama.cpp; compare commits rather than applying the entire series.
- **Checkpoint mismatch:** this repo's existing USB option is `prism-ml/Ternary-Bonsai-2.5-27B-GGUF` with `Ternary-Bonsai-2.5-27B-Q2_0.gguf`. The Strix Halo project uses `prism-ml/Ternary-Bonsai-27B-gguf` without `2.5` and a target-matched drafter. Never pair these artifacts as if interchangeable. Keep separate manifests, tags, revisions and SHA-256.

Sources: [release card](https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo), [SOURCE.md](https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo/blob/main/SOURCE.md), [RELEASE.json](https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo/blob/main/RELEASE.json), [Prism community benchmark methodology](https://github.com/danm-gh/PrismML-Eng-Bonsai-demo/blob/main/community-benchmarks/README.md).

## Ranked repositories to reuse

| Priority | Project | Relevant verified scope | Reuse in edge-llm-autoinstall | Caveat |
| --- | --- | --- | --- | --- |
| **1** | [cyberpuffin-digital/amd-ryzen-inference-testing](https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing) | Radeon 780M/32 GB, upstream Vulkan with reproducible model sweeps | `bench/capture-env.sh`, pinned model `tsv`, `models/fetch.sh` revision checks, `bench/run.sh`, run reports, privacy-redaction checks, same-model 0/8K/16K prefill+decode comparisons | Numbers come from another system: CPU, DDR speed and GTT may differ |
| **2** | [tomasastary/llama-amd-alpine](https://github.com/tomasastary/llama-amd-alpine) | Radeon 780M/Vulkan, 24 GB RAM, one-script multi-model router on Alpine | On-demand `models.ini`, one loaded model, per-model context/KV/MTP rules, evidence for failures at overlarge context | OpenRC/Alpine; **do not copy** aggressive power/GTT/swap tweaks to systemd Debian/Ubuntu |
| **3** | [r1cht4/llama-cpp-780m](https://github.com/r1cht4/llama-cpp-780m) | `gfx1103` custom TheRock ROCm router | Model swapping, no-model-at-start, unload/idle timeout, diagnostics for **silent CPU fallback**; test only as isolated opt-in ROCm baseline | Custom TheRock runtime has more driver/library risk than stock RADV Vulkan |
| **4** | [vaskes/llama.cpp-rocm-780m](https://github.com/vaskes/llama.cpp-rocm-780m) | Ryzen 8700G/780M, ROCm and Vulkan comparison | ROCm Docker reproducibility; actual GPU offload verification; compatible ROCm wheel and library diagnostics | Author recommends host Vulkan for production on that APU |
| **5** | [vahpetr/llama.cpp-s1-fork](https://github.com/vahpetr/llama.cpp-s1-fork) | Vulkan `gfx1151` and `gfx1103` kernels; long-context agent serving | Graph-cache, prompt/recurrent checkpoint reuse, GTT admission and per-model tuning **ideas**; investigate only after simple benchmark baseline | Published 780M 'hands' recipe uses 96 GB RAM and ~78 GiB GTT; **not reproducible as-is on K11 32 GB** |
| **6** | [jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo](https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo) | **gfx1151 only**, Bonsai 27B + DSpark | Quality-preserving optimization strategy, source provenance, deterministic A/B protocol and CI acceptance gates | Runtime/model pairing does not match K11 or Bonsai 2.5 pack |

## Minimal, high-confidence first experiment on the physical K11

1. **Inventory:** check two populated RAM channels and actual 4800 MT/s, power/thermals, kernel and Mesa RADV, `vulkaninfo --summary`, `llama-server --list-devices`, `cat /sys/class/drm/card*/device/mem_info_gtt_{total,used}` where present. Save environment, system load and exact model revision.
2. **Reuse Cyberpuffin's bench scripts** without host tuning, after reading the code. Benchmark three models already in our pack: Gemma 4 E4B (safe control), gpt-oss 20B (tool baseline), Bonsai **2.5** Q2_0 (new candidate). Keep model hashes, input prompts and quantization fixed. Optional step: Gemma 26B once GTT permits without unsafe changes.
3. **For every run:** capture pp512/pp4096/pp8192, tg128, cold-load delay, chat API TTFT, 100–300 token generation, peak RSS/GTT, memory faults, `dmesg` GPU resets, CPU/GPU temperatures and sustained throughput. Run ≥3 warm trials; also measure 10–15 minutes of sustained operation.
4. **Optimize one variable at a time:** 4K/8K context; `-ub 128/256`; `-t 6/8`; q8_0 versus f16 K/V; flash attention on/off; `-ngl` full or smaller only if GTT headroom. Compare total task time and correctness, not just generated tok/s.
5. **Optional DSpark experiment:** only after a same-checkpoint **official 27B** target + drafter are available, exact hashes checked, compatible **gfx1103** runtime/kernels built, and baseline AR is stable. Measure acceptance rate, extra memory and end-to-end wall time. It may be **slower** on 780M because its GPU and DDR bandwidth differ greatly from Strix Halo. Stop on OOM, kernel GPU reset or mismatched outputs.
6. **Agent-quality gate:** real Hermes/Pi tool schemas, valid JSON, ≥10 coding/tool tasks, no invented file edits, retries/turns/tool calls, accurate Portuguese summaries/translation. A model promoted as 'best agent' must win **successful tasks per minute**, not a synthetic speed test.
7. **No production mutation before evidence:** do not auto-edit `ttm.pages_limit`, BIOS UMA, GRUB/initramfs, ROCm drivers, permissions or systemd. Keep :8080 baseline intact; use a separate loopback test port; keep downloaded model files in the existing USB pack with revisions and checksums.

For context, [llama.cpp discussion #32165](https://github.com/ggml-org/llama.cpp/discussions/32165) is an exact `gfx1103` Vulkan-vs-ROCm A/B, but on **128 GB DDR5**—helpful for relative backend behavior, not exact K11 token-speed predictions. Model-specific patch/kernels from Strix Halo should be assessed against current upstream `llama.cpp` and the K11's measured resource budget before considering a fork.

**Action tracking:** [issue #6](https://github.com/luandro/edge-llm-autoinstall/issues/6) owns the K11 benchmark/tuning checklist. This document adds references and go/no-go gates; it does **not** change default models or drivers.
