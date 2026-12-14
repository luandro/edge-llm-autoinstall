# Agent handoff: K11 / Bonsai compatibility, offline USB and repository audit

**Date:** 2026-11-29  
**Repository:** https://github.com/luandro/edge-llm-autoinstall  
**Tracking issue:** https://github.com/luandro/edge-llm-autoinstall/issues/6  
**Target hardware:** GMKtec K11, Ryzen 9 8945HS, Radeon 780M `gfx1103`, 32 GB dual-channel DDR5-4800, 1 TB NVMe, Linux. Preserve Raspberry Pi 5 (4/8/16 GB) and Intel N95/N97 (16 GB) paths.

## Your assignment

You are a senior Linux/AMD inference engineer and release-quality maintainer. Review the **current** repository before editing anything. Turn recent research into a stable, reproducible, safety-conscious K11 deployment and benchmark workflow; also reconcile repository-wide inconsistencies you find. Do **not** blindly swap runtimes, claim untested model speeds, enable kernel tuning, or rewrite the existing working workshop flow.

The repository already contains an optional K11 research pack and detailed research. **Improve and test what exists, rather than creating a third model catalog/downloader or a separate installation framework.** Work in small, reviewable branches/PRs, do not merge automatically, and keep #6 up to date with phase dependencies and results. If repository permissions do not allow writes, deliver a complete diff/patch and validation commands instead. Protect ongoing work and preserve the current safe defaults.

### Read first (reinspect GitHub; do not rely on this handoff as the only source)

- `README.md`, `SKILL.md` and `references/{models,installation,verification,troubleshooting}.md`.
- `install.sh`, `prepare-usb.sh`, `workshop-install.sh`, `install-stt.sh`, `benchmark.sh`, `colab-benchmark.sh`.
- `scripts/k11-models.tsv`, `scripts/k11_usb_pack.py`, `scripts/serve_k11_pack.py`, `scripts/usb-common.sh`, `scripts/usb_manifest.py`, `scripts/usb-build/{models.tsv,artifacts.json}`, `scripts/rehearse-usb.sh`, `scripts/benchmark_suite.py`.
- `tests/smoke.sh`, `tests/test_usb_manifest.py`, and `.github/workflows/ci.yml`. Find all other current tests and inspect their coverage.
- `docs/{K11.md,K11_ADAPTED_MODELS.md,K11_TERNARY_780M.md,K11_REUSE_BENCHMARK_REPOS.md,WORKSHOP_USB.md,BENCHMARKING.md,AGENT_MODELS.md}`.
- Issue #6 and relevant open PRs/Actions runs. Recheck current SHA and branch state before patching.

## Verified research basis, with hard compatibility distinctions

1. **Bonsai 2.5 is not earlier Bonsai 27B.** The optional USB catalog already selects `prism-ml/Ternary-Bonsai-2.5-27B-GGUF` / `Ternary-Bonsai-2.5-27B-Q2_0.gguf`. The official card says this `Q2_0` needs stock `llama.cpp b11556+` with Hadamard/FWHT support. `PTQ1_0` and `PQ2_0` need the compatible PrismML fork. Check both model metadata and inference runtime before launching; old binaries may emit plausible-looking garbage. Do not rename file formats or assume support from the GGUF magic bytes alone.
2. **Strix Halo ≠ Radeon 780M.** `jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo` packages the older model, a matched DSpark sidecar, `gfx1151` ROCm builds and exact-output regression evidence. The published ~2.06× speedup applies to that setup only. Do not ship its binaries, drafter or claims as compatible with `gfx1103`. Reuse its provenance, reproducible build and output-parity gates as engineering patterns.
3. **Kindi results are for Bonsai 2 27B**, not 2.5. `Pendia/Kindi-Local-AI-Engine` measured Radeon 780M and provides an alternative inference-engine comparison. It is an **optional, isolated** runtime evaluation, not a replacement for our upstream Mesa RADV/Vulkan baseline.
4. **Bonsai model-specific MTP/DSpark:** never attach a draft head trained for another Bonsai checkpoint. The current default USB `Q2_0` is a plain model without a validated matching draft artifact.
5. **Harness adapter != standalone model.** Inkling Pi, Qwen3.8 Hermes/Pi/OpenCode/super and TwIL models need matching base GGUFs and, where required, exact chat templates. Results from BF16 adapters are *not* automatically valid for quantized Radeon Vulkan. TwIL/webAI carries **non-commercial restrictions**: retain explicit acknowledgement and never add it to the ordinary safe pack.
6. **Evidence labels matter.** Radeon 780M measurements from other 7840U/7940HS/128 GB machines are proxies, not direct GMKtec K11 DDR5-4800 benchmarks. Record model/quant/build/context before comparing `tok/s`; measure quality and *successful agent tasks per minute*, not decode alone.

Primary external references:
- https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF
- https://github.com/PrismML-Eng/Bonsai-demo/blob/main/MODEL-FORMATS.md
- https://github.com/PrismML-Eng/Bonsai-demo/blob/main/BACKEND-SUPPORT.md
- https://huggingface.co/jcbtc/Ternary-Bonsai-27B-AMD-Strix-Halo
- https://github.com/cyberpuffin-digital/amd-ryzen-inference-testing
- https://github.com/Pendia/Kindi-Local-AI-Engine
- https://github.com/tomasastary/llama-amd-alpine
- https://github.com/ggml-org/llama.cpp/discussions/32165
- https://github.com/Strix-Halo/strix-llama.cpp

## Audit findings to address, in priority order

The following are observations of the repository on 2026-11-29, not claims that the feature is completely absent elsewhere. Recheck before edits.

### P0 — Runtime correctness gate (first code PR)

**Observed:** `scripts/serve_k11_pack.py` verifies USB files' local SHA256 and checks for RADV, but does **not** check the minimum supported `llama-server` build/feature set before serving Bonsai 2.5. The catalog gives model repo/filename/license, not a runtime minimum. Current smoke tests dry-run the launcher but do not run a real Bonsai completion or test a too-old mocked runtime.

- Implement a fail-closed **compatibility preflight** for each K11 model, especially Bonsai `Q2_0` `b11556+`. Query the installed binary version/capabilities; robustly handle different CLI versions and unknown/garbled output. If version parsing cannot prove compatibility, require a safely isolated actual-model capability test before serving, or reject with a clear remediation. Never infer version support solely from weights' names. Validate GGUF metadata including ternary/Hadamard markers where feasible.
- Keep checks lightweight and safe: `--dry-run` must not download, mutate a service, access a GPU, or require the model file. A separate `--preflight`/`--check` may verify binaries, GTT, revisions/checksums and launch flags without replacing systemd.
- Add clear error messages for mixed Bonsai generations, unsupported quant formats, mismatched adapters/template files, missing draft metadata, too-old binaries and unsupported `gfx1151` paths. Do **not** import jcbtc Strix Halo binaries or automatic kernel/driver changes.
- Create deterministic mocked old/new/unknown-version unit tests and one opt-in real-completion test (known text response / exact-output or quality sanity) to catch incorrect outputs. A successful `/health` or GGUF header check alone is insufficient.

### P0 — Baseline safety and evidence capture

**Observed:** `serve_k11_pack.py` accepts Linux x86_64, but its runtime assumptions are K11-specific. It checks GTT for some large model groups, not the Bonsai group, and only at full `-ngl 99`. It launches on port 8081 without changing the :8080 service—preserve this.

- Inspect actual CPU, RAM (including single/dual channel), RAM speed, Vulkan device vendor/`gfx1103` + RADV driver, kernel, Mesa, GTT free/total, `llama-server` build revision and system memory before selecting offload. Other AMD devices must be explicitly identified as unvalidated, not automatically treated as this K11.
- Estimate conservative weights + context KV + compute buffers + OS headroom **per model**, including Bonsai Q2_0. Acknowledge that estimate ≠ measured peak. If insufficient for full GPU offload, advise/allow bounded partial layers or CPU fallback; never promise the proxy speed with partial offload.
- Document safe defaults: Vulkan RADV, `-t 8`, `-np 1`, 8K initial context (try 2K/16K only for tested models), `-ub 256` (and 128 as A/B), Q8_0 K/V, Flash Attention; **validate flag compatibility** with the actual binary. Do not globally force MTP, ROCm or speculative decoding.
- Keep listening on `127.0.0.1`, one request/model at a time, no surprise privilege escalation, no BIOS/swap/GRUB/TTM/GTT edits. Record a known-good baseline and a clean way to stop the foreground process if health/quality checks fail.

### P1 — USB catalog, provenance and offline-completeness reconciliation

**Observed:** `scripts/k11-models.tsv` lists 15 K11 GGUF/LoRA/template files; `scripts/serve_k11_pack.py` separately hardcodes which base/adapters/templates belong to each serving choice. Core USB uses `scripts/usb-build/artifacts.json`, while K11 extras use a different catalog and `extras/k11/provenance/index.tsv`. The base portable USB ships generic CPU binaries; the K11 extras **do not include a validated Vulkan runtime**. `install.sh --offline --model bonsai` is not implemented.

- Reuse the existing architecture, **do not introduce yet another catalog**. Build one consistent source of truth or a deliberately linked core + extras manifest. Express dependencies (GGUF base→LoRA→template), exact Hugging Face repo/revision, file SHA256+bytes, license/acknowledgement, compatible runtime/build/quant, K11 target requirements, and `standalone_load`. Retain backward compatibility with older portable USB v1/v2 and current `scripts/usb_manifest.py` commands. Include a format/schema version and migration tests.
- Prevent drift between `k11-models.tsv`, the server's `MODELS` map, the downloader and the displayed README model choices; avoid duplicate base downloads. Keep default Pi/NUC/portable media lightweight; extras remain **explicit opt-in** and TwIL additionally requires an acknowledgement.
- Improve downloader integrity and repeatability: locked revisions, upstream LFS hash/size where available, fully verified resumed HTTP ranges (`Content-Range`), interrupted/retried downloads, corrupted sidecars, read-only verify, unexpected missing files, template handling, no disk writes in `--dry-run`, accurate bundle size/free-space planning, exFAT/ext4 compatibility, no symlink traversal outside the USB root and no secret leakage. Preserve already cached verified files.
- Decide and document a **real offline K11 pathway**: (A) ship a **reproducibly built, verified, runtime-tested optional x86_64 RADV Vulkan binary and its compatible libraries**, OR (B) ship pinned source/toolchain/package dependencies for a tested offline target build; always have CPU-only fallback. No claims of universal portability without validation on the target OS/glibc/Mesa. Keep the existing base portable CPU-only kit functioning. Do not invent `--offline --model bonsai` support before implementing/tests.
- Add an offline-rehearsal mode that exercises K11 catalog, dependency graph, incompatible runtime, checksums, adapter-template matching and actual CPU fallback without GPU or network access. Explicitly mark real gfx1103 GPU tests as deferred.

### P1 — A repeatable K11 benchmark/evaluation suite

**Observed:** repository already has `scripts/benchmark.py`, `benchmark.sh`, `scripts/benchmark_suite.py`, Google Colab tooling, and `scripts/rehearse-usb.sh`. None of these establish a physical K11/Bonsai `gfx1103` result; don't create a conflicting general-purpose benchmark project.

- Extend the current benchmark framework with `--device k11`/`--models k11` or a small companion under `scripts/`, reusing test cases and output formats.
- Baseline models: Gemma 4 E4B, gpt-oss 20B, Bonsai 2.5 Q2_0; then optionally Inkling-pi, Qwen3.8-Hermes/Pi, Gemma 4 26B, Qwen3.6 35B. TwIL only after non-commercial acknowledgement. Don't automatically download multi-gigabyte models for a benchmark.
- Measure *prompt ingestion* (pp512, pp4096, pp8192), generation (tg128), TTFT, cold and warm load, end-to-end task duration, peak RSS/GTT, GPU resets/OOM, thermal throttling, swap, context stability, tool-call JSON validity, actual Hermes/Pi harness completion rates, retries and total tokens/tool calls. Benchmark Portuguese writing, factual interview summaries (preserve names/dates/numbers), EN→PT-BR translation and coding/tool tasks with tests. Never execute model-generated shell/code commands except in a controlled sandbox expressly authorized by the operator.
- Controlled A/B: 2K/8K/16K context, `-ub 128/256`, 6/8 CPU threads, Q8/F16 KV where supported, Flash Attention on/off, offload layers and power/thermals; **one variable at a time**. Run ≥3 warm repeats and one cold run per supported configuration. Measure **successful tasks per minute**, not just tok/s. Save machine specs, exact runtime/model commit hashes, quantization, flags, error codes and evidence level as structured JSON/CSV/MD under `reports/k11/` (respect privacy).
- Two safety baselines: existing :8080 service must remain unchanged and a known-good K11 model must still work at :8081. Never promote a default based solely on third-party, Colab/CUDA or non-matching DDR benchmarks.
- Define staged acceptance thresholds as *targets*, not unsupported performance promises. Record `PASS / FAIL / NOT RUN (no physical K11)`.

### P1 — CI and regression coverage

**Observed:** `tests/smoke.sh` currently checks K11 catalog counts, dry-run, TwIL license gate and corruption rejection with fixture files. `.github/workflows/ci.yml` invokes those smoke tests and general USB/benchmark suites. There are **no separately named dedicated K11 downloader/launcher unit suites** at `tests/test_k11_usb_pack.py` or `tests/test_k11_serve.py` at audit time. Existing smoke coverage is useful; don't delete it.

- Add local/offline fixture tests for old/unsupported Bonsai runtime and correct b11556+ gating; wrong GPU, full/partial GTT, adapter without base, wrong base revision, missing template, truncated/resumed HTTP, mismatch SHA, missing license acknowledgement, model-specific CLI flags, read-only verification and noninteractive failures. Prefer mocked subprocess/network with **no real internet or sudo** in CI.
- Ensure base Pi 4/8/16 GB, N95/N97 16 GB, K11 safe and LFM3 agent smoke tests remain unchanged and green. Keep portable USB + Colab CLI tests. Add one bounded job for K11 static/fixture tests, with timeouts and small test data. No real large-model downloads on GitHub Actions.
- Check CI currently passes on the working branch, not merely old CI badges. Capture test names/counts and point out tests only possible on the physical K11.

### P2 — Documentation, Hermes skill, maintenance and scope truthfulness

- Reconcile `docs/K11_TERNARY_780M.md` and `docs/K11_REUSE_BENCHMARK_REPOS.md`: they're **overlapping**. Consolidate a single authoritative K11 tuning/benchmark guide with a short redirect/index from the other document, preserving source links, distinctions and issue #6. Keep `docs/K11_ADAPTED_MODELS.md` as the user-level USB model guide and `docs/K11.md` as safe deployment baseline.
- Update README's very large model-performance table to explicitly label `measured` / `proxy` / `estimated` / `not tested`, stock K11 GTT constraints and alternate runtime caveats. Don't invent Bonsai 2.5 tok/s or transfer Strix Halo 2.06×. Include a compact comparison of K11 models for **Hermes/Pi coding, agent orchestration, PT-BR writing, translation and summarization**, and clearly distinguish *already installed* vs *USB opt-in* vs *future research*. Existing workshop defaults remain visible.
- Update `SKILL.md` (currently a modular Hermes skill using `references/*.md`), `references/models.md`, `references/installation.md`, `references/verification.md`, `docs/WORKSHOP_USB.md` and `docs/BENCHMARKING.md` to point to the single canonical K11 workflow and preflight. Don't break `hermes skills install <raw SKILL.md>`.
- Consider adding concise `AGENTS.md` with repository invariants, test commands, architecture boundaries, license/approval gates and docs entry points (it was absent when audited). Do not copy huge reports into it.
- **Separate milestone, not a silent extension of this PR:** PT-BR STT, dedicated CTranslate2 EN→PT-BR translation, optimized small-agent router and full audio→summary pipeline remain only partially implemented/researched. Review their existing issues/docs and list outstanding work, but do not claim complete offline audio APIs or add untested services incidentally.
- Review outdated/duplicated Markdown, broken links, stale references, dead code and workflow drift; **do not delete files without confirming no inbound references, active issue or release evidence**.

### P3 — Advanced runtimes and speculative optimization (research PR only)

- Once upstream Vulkan + Bonsai Q2_0 is **stable and measured on our K11**, examine PrismML fork with compatible PTQ1_0/PQ2_0, Kindi on gfx1103, Radeon 780M TheRock/ROCm, graph capture, Paged/Flash Attention, recurrent-state caching, MTP/draft and kernel optimizations. Maintain exact checkpoint/format/driver compatibility. Review actual latest upstream status; do not blindly apply old Strix patches already merged upstream.
- Separate fork/driver builds from default packages, preserve rollback, and document kernel ABI and device compatibility. One experimental runtime at a time, opt-in only. Do not enable HSA override, `amdgpu.cwsr_enable=0`, `ttm.pages_limit`, `amdgpu.gttsize`, BIOS UMA, power/thermal tweaks or swapping automatically.
- Promote only if reproducible, stability/correctness gates pass and net wall-clock task completion meaningfully improves at the real K11's DDR5-4800 bandwidth.

## Proposed implementation/PR order

1. **PR 1, critical safety/correctness:** runtime min-version + ternary metadata/preflight; preserve :8080 and existing launcher behavior; add mocked tests.
2. **PR 2, USB reliability:** K11 catalog/launcher deduplication, manifest dependency checks, license/provenance/size checks, portable/offline runtime decision and tests.
3. **PR 3, benchmarks:** reusable K11 comparison suite, metrics schema, failure classifications, cold/warm tests, task-quality fixtures.
4. **PR 4, docs + Hermes skill:** documentation consolidation, README matrix and SKILL reference updates, short `AGENTS.md`, issue links and truthful statuses.
5. **PR 5 (optional):** advanced runtime *research only* after physical benchmark results, no production defaults changed.

Small reviewable PRs are preferable to a monolithic rewrite. If a dependency requires a change in order, document why in issue #6. Do not merge any PR automatically.

## Definition of done and report format

- Before every PR: `bash -n install.sh prepare-usb.sh workshop-install.sh`, `bash tests/smoke.sh`, applicable `python3 -m unittest` suites, K11-specific fixture tests, README/SKILL link checks, no accidental model weights or secrets in git.
- CI passes; compare results with the base branch; list new/modified/deleted files; show exact commands for USB `--dry-run`, `--verify-only`, K11 launcher `--dry-run` and preflight, plus a rollback sequence.
- No default model change, no silent K11 USB enlargement, no TwIL auto-download, no kernel changes, no externally reachable unprotected API, no unsupported Strix Halo assets.
- Document what can be tested on laptop CI *versus what requires the K11*. Mark missing hardware validation `NOT RUN` and never claim performance is verified.
- Keep issue #6 as the canonical sequenced checklist, link every PR and remaining blocker. If issue needs additional subtasks, update it rather than opening duplicate tickets.
- Final report: `Finding → evidence link → changed path → test command/result → hardware-needed blocker → PR link`. Include priority, risk and rollback for each item.

**Do the work, run available tests, open the reviewable PR(s), and report results. Do not stop after writing a speculative plan; if blocked by unavailable physical hardware, implement laptop-testable preflights/fixtures and clearly isolate target-only acceptance gates.**

## December 14 research delta — supersedes conflicting priorities above

- P0: review existing PR #8 (do not duplicate its Bonsai b11556 gate); verify current CI and retain real-model correctness gate. Add Bonsai GTT admission and independent mmap/no-host diagnostic profiles, only if runtime help supports flags. Evidence for allocation workaround is Radeon 680M, not K11. No automatic BIOS/GTT/kernel changes.
- P1: benchmark upstream Vulkan b12845 vs b12966 and a pinned build containing https://github.com/ggml-org/llama.cpp/pull/33651 . Reported 780M pp throughput 962.8 vs 794.5 t/s; 963.2 after original revert, not proof of PR performance. Resolve tags to immutable SHAs; preserve existing production binary.
- P1: optional USB ROCm candidate: https://github.com/lemonade-sdk/llamacpp-rocm/releases/ build b1404, ROCm 10.4.0a20261210, upstream commit b03a763b5bb0d967ca55f371fc2e671c30615855, Linux gfx110X. These are research-reported identifiers, not verified artifact locks. Verify release asset name, published SHA256, size, qualification and gfx1103 support before adding to existing manifest; fail closed if unavailable. Package build number is not upstream build number. Extract in isolated user-owned directory, check dependencies/version/devices, no system ROCm replacement. Rollback by stopping test process and retaining production Vulkan.
- P1: optional Bonsai 2.5 Q2_0-mtp from https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF ; resolve exact filename, revision, checksum, license and runtime support before adding to existing K11 catalog. Compare MTP off/on on same checkpoint, acceptance rate, memory, correctness and long-context stability. No default USB enlargement. PQ2_0/PTQ1_0 remain isolated PrismML experiments; detect CPU fallback.
- P2: compare stock HIP with https://github.com/AaronWangTT/llama.cpp/tree/QWen3.6-35B-A3B-Fast (benchmark https://github.com/ggml-org/llama.cpp/discussions/33416). Pin commit before build. Reported 780M results on 64GB DDR5-5600 are proxy only; test memory fit first. Grammar-forced decoding is optional and must preserve tool-call validity.
- Acceptance: same model hash, offload, context, KV and batch settings; three warm repeats plus cold run, pp512/4096/8192, tg128, TTFT, 2K/8K/16K stability, GTT/RSS/swap/thermals and PT-BR/Hermes task accuracy. No promotion without physical 32GB K11 results. Keep Vulkan RADV default, :8080 untouched, experimental loopback :8081. Record exact install/rollback commands and NOT RUN for hardware tests.
