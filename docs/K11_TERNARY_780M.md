# K11 Radeon 780M: Bonsai/Ternary optimization evidence and test order

Updated 2026-11-29. Target: Ryzen 9 8945HS, Radeon 780M `gfx1103`, 32 GB DDR5-4800. **Research and controlled evaluation only; not validated on the actual K11.** Keep the current safe install and `serve_k11_pack.py` behavior unchanged until a target benchmark passes.

## Important model/generation distinction

- Our USB model is **Ternary Bonsai 2.5 27B**, `prism-ml/Ternary-Bonsai-2.5-27B-GGUF`, `Ternary-Bonsai-2.5-27B-Q2_0.gguf`. Prism's model card says its Q2_0 runs on **upstream llama.cpp b11556+** after addition of Hadamard activation support. Older binaries can silently produce gibberish; check the binary version and verify output before measuring.
- The jcbtc/Ciru **Ternary Bonsai 27B AMD Strix Halo** release is a **different, earlier model**, a bundled Prism Q2 target plus *matched* DSpark drafter, and a **gfx1151/ROCm TheRock 7.15** binary closure. Its precompiled kernels and DSpark sidecar are **not supported / not validated on gfx1103**, and **not interchangeable with Bonsai 2.5**. Do not bundle the Strix binary/sidecar as K11 runtime.
- Older **Ternary Bonsai 27B** (without 2.5) has legacy and new GGUF layouts. Modern `prism-b10658+` uses group-64 `Ternary-Bonsai-27B-Q2_g64.gguf` for upstream/Vulkan and `PQ2_0` for supported fork backends; legacy `...Q2_0.gguf` uses incompatible group-128 layout. **This warning is for the older 27B line, not a reason to rename Bonsai 2.5 Q2_0.**
- Bonsai 2.5 `PTQ1_0` and `PQ2_0` require Prism's fork; vanilla llama.cpp does not decode those types. Check current Vulkan kernel support before considering alternatives to Q2_0.
- Model-specific MTP/DSpark draft heads must match their targets. The existing K11 USB bundle has plain Bonsai 2.5 Q2_0, **not** a compatible draft head, so no speculative mode is enabled by default.

Sources: https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF ; https://github.com/PrismML-Eng/Bonsai-demo/blob/main/MODEL-FORMATS.md ; https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo

## What is actually measured on Radeon 780M

- **Kindi (Bonsai 2 27B, not 2.5):** `gfx1103` ROCm, ~10.61 tok/s generation + 103.7 tok/s prompt read at 512-token context; ~9.99 / 95.6 at 8K; ~8.75 / 80.8 at 24K. Same-hardware Prism/llama.cpp ROCm: ~10.33 / 60.5 at 512; ~8.52 / 58.2 at 8K; ~6.13 / 54.5 at 24K. That supports testing caching/prompt-side improvements; **it is not a Bonsai 2.5 result, and the exact K11 speed remains unknown**. Kindi uses an alternative engine and specific ROCm settings, not our Vulkan stack.
- **Upstream Vulkan / 780M:** AMD Ryzen inference testing provides reproducible 780M baselines, raw output, pinned weights and a multi-model router. Published comparison: Gemma 4 E4B without MTP ~24 tok/s, Gemma 4 26B-A4B without MTP ~25 tok/s, Qwen3-30B-A3B ~36 tok/s, all on a 7840U/32 GB with GTT caveats. These are alternative models and benchmarks, not comparable Bonsai 27B quality scores.
- **Strix Halo Ciru:** specialized `gfx1151` DSpark pipeline measured 15.864 → 32.758 tok/s weighted over nine tests, with exact output tokens/hashes. *Do not transfer this tok/s or speedup to gfx1103.* The useful portable lessons are reduction of recurrent-state copies, quantized activation reuse, draft acceptance telemetry, bounded temporary buffers and a verified AR fallback.
- **Strix-Halo/strix-llama.cpp:** adaptive speculative decoding and Vulkan kernels show large potential on Radeon 8060S, but no demonstrated K11 gain. Keep for secondary A/B experiments only.

Sources: https://github.com/Pendia/Kindi-Local-AI-Engine/blob/main/docs/BENCHMARKS.md ; https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing ; https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo ; https://github.com/Strix-Halo/strix-llama.cpp

## Best repositories in priority order

1. **https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing** — closest hardware and reproducible upstream Vulkan build, thermal/memory provenance, model manifests, one-at-a-time router and benchmark baselines. Borrow methodology and compare same model/config.
2. **https://github.com/PrismML-Eng/Bonsai-demo** and **https://github.com/PrismML-Eng/llama.cpp** — authoritative Bonsai 2.5 model-format + runtime-version matrix, current known-good flags and benchmark templates. First reference for Q2_0 validation.
3. **https://github.com/Pendia/Kindi-Local-AI-Engine** — firsthand Radeon 780M Bonsai 2 tests, per-card tuning, prompt cache and correctness comparisons. Run separately only if the latest supported Kindi build works on actual hardware; treat ROCm kernel settings as risky, opt-in.
4. **https://github.com/tomasastary/llama-amd-alpine** — closest one-script/one-GPU router pattern, GTT and speculative-per-model config. Borrow configuration/operational ideas, not OpenRC scripts or system tweaks (our targets are systemd).
5. **https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo** (including `SOURCE.md`, `BUILD.md`, `evidence/`) — exact-output test gates, release asset integrity, full-stack profiling, stable AR vs DSpark serving policy. **No direct binary reuse on gfx1103**.
6. **https://github.com/ftoleedo/dartai** — prebuilt Vulkan ternary experiment, but published examples are 8060S and 890M, not 780M. Test only after upstream baseline and compare task quality.
7. **https://github.com/Strix-Halo/strix-llama.cpp** — optional advanced Vulkan/adaptive speculation research; tested 8060S, not our GPU.

## Minimize trial and error: gated experiment plan

**Phase 0 — inventory and safe baseline.** Record precise model, SHA-256, llama.cpp version, Mesa/RADV, kernel, DDR channel/speed, GPU GTT, temperature, CPU governor, SSD. Confirm `llama-server` version supports Q2_0 + Hadamard; run checksum verification and a known-good deterministic text response. Keep the current default service/weights unaffected. Do not change kernel/BIOS/TTM/GTT automatically.

**Phase 1 — apples-to-apples execution.** On K11, test the existing Bonsai 2.5 Q2_0 on latest upstream llama.cpp Vulkan only: one GPU request (`-np 1`), one slot, `-ngl 99` if GTT allows, Flash Attention, 8 CPU threads, Q8 KV, microbatch 128 then 256, context 2048/8192/16384. Record prompt processing, generation, TTFT, total task time, RSS, GTT, thermals. Keep the same model file, prompt, generation cap and sampling across runs; do ≥3 warm trials plus a cold-load run. Abort on GPU reset/OOM.
   
**Phase 2 — quality gates first.** Compare Bonsai 2.5 against the existing K11 choices (Gemma 4 E4B, gpt-oss 20B, Gemma 4 26B-A4B, Qwen3.6 35B-A3B) using actual Hermes/Pi tool calls, structured JSON, two code-edit tasks with tests, Brazilian Portuguese translation, and factual summary with named entities/numbers/dates. Score completed task / wall-clock minute, not just generation tok/s. For the model's thinking-mode default, allocate adequate output or use a documented reasoning-effort setting; do not mistake a cut-off thought trace for failure.

**Phase 3 — experimental runtimes only if the baseline is a bottleneck.** Compare Kindi (with separated containers and opt-in ROCm setup) or PrismML fork only after each runtime explicitly confirms compatible model format, GPU device and kernel. Benchmark same prompts and quant where possible; distinguish different Bonsai generations. Do not add jcbtc Strix Halo binary, unsupported 780M kernels, kernel boot parameters or a speculative drafter by default.

**Phase 4 — promotion.** Promote an option to default only after repeated meaningful end-to-end gain, same-or-better correctness and safety, no GPU resets, stable cooling and clean rollback. Save exact commands and inputs in `reports/k11/` with model/source hashes. On every runtime update re-run the smoke and JSON/tool-call tests. Record unsupported/untested rather than extrapolated numbers.

Do **not** automatically fetch extra multi-GB weights or modify the USB manifest solely because a paper claims a fast model. Current K11 USB includes Bonsai 2.5 Q2_0 and other user-chosen adapted models. Any extra draft or alternate runtime requires a new opt-in pack plus provenance and checksum checks.
