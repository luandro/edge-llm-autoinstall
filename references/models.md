# Models and capability boundaries

## What is actually implemented

- One GGUF LLM via `llama.cpp` (experimental `ik_llama.cpp` on Pi 8 GB best), installed as `edge-llm.service`, OpenAI-compatible chat at `http://127.0.0.1:8080/v1`, model ID `edge-llm`, localhost only.
- Optional USB-only Whisper CLI (hardware validation pending).
- **Not implemented:** transcription endpoint, dedicated neural translation engine, unified multi-model pipeline, automated model unloading or benchmark-driven tuning. Do not claim they work or invent `--task`/`--tasks` flags. Request an implementation task before modifying the repository to add them.

See `references/installation.md` for the safe/best model table. Treat benchmark estimates as **unverified on the target** until measured.

## Optional tool-use models (explicit request only)

`bash install.sh --agent-model botpsy` and `--agent-model mini-agent` work on all supported machines as experimental alternatives. BotPsy 0.8B is an English-first thinking-enabled tool router; mini-agent-v2 1.5B is optimized for Bash, Python and small tool calls. On Pi 4 GB the installer uses Q4; on larger devices BotPsy Q8 and mini-agent Q5. They **replace**, rather than augment, the one local LLM service. No task router, simultaneous model loading or automatic delegation exists.

Before testing, read `docs/AGENT_MODELS.md` for quantified evidence, limits, licenses, safe test plan and rollback:

```bash
bash install.sh --agent-model botpsy --dry-run
bash install.sh --agent-model mini-agent --dry-run
# After approval, select exactly one:
bash install.sh --agent-model mini-agent
# Run read-only/sandboxed tool-call tests, including no-tool decisions and PT-BR prompts.
bash install.sh --mode safe   # restore the general-purpose baseline
```

The **LFM3-1.7B Hermes RL LoRA** is now an **experimental installed option** and the preferred agent candidate for Pi/NUC (`--agent-model lfm3-hermes`, including updated portable USB). See `docs/LFM3_EDGE_AGENT.md`. Authors evaluated a 64K+ context workflow and did not re-evaluate the GGUF adapter. An 8K Pi run is not equivalent; do not promote a specialist as the default PT-BR summarizer/translator. See `references/troubleshooting.md`.

## K11 optional `--model` choices

`gemma4-e4b`, `gemma4`, `qwen36` (larger agent/coding MoE, ~24 GiB GTT), `inkling` (English-focused, unverified on this K11), `qwen38` (dense, likely slow), `gptoss20b`, `qwen35-9b`. Model/GPU override flags work **only** on K11. Do not apply NVIDIA CUDA/NInfer-all instructions to the AMD 780M.

## K11 USB research extras — NOT new default installer profiles

Read [K11 adapted-models + Vulkan tuning](../docs/K11_ADAPTED_MODELS.md) in the full repo checkout. The optional catalog includes Bonsai 2.5 Q2_0 (stock upstream llama.cpp), Inkling 2 Mini IQ4_NL + GGUF pi LoRA, Qwen3.8 27B Q4_K_M with Hermes/pi/OpenCode/super LoRAs, and TwIL-8B Q8_0 with three adapters and their chat templates. TwIL is **non-commercial**: require explicit `--accept-noncommercial`.

On laptop: `bash prepare-usb.sh --usb /mount/USB --include-k11`; include TwIL only with `--k11-models all --accept-noncommercial`. No additional default downloads. Check exact `.revision` and SHA256 sidecars with `python3 scripts/k11_usb_pack.py --usb /mount/USB --models all --verify-only`.

On K11: use `python3 scripts/serve_k11_pack.py --usb /mount/USB --model bonsai` or `--model qwen-hermes` to run an already downloaded, checksummed GGUF + LoRA **with an existing compatible llama-server**. This is a foreground localhost-only experiment on port **8081**, not the main `install.sh` systemd service. No portable Vulkan binary, ROCm support, automatic GTT tuning, or real K11 performance measurement is promised. Include adapter chat-template settings as per model cards.

AMD baseline: Mesa RADV Vulkan, updated upstream llama.cpp, confirm dual-channel RAM and GTT, start with 8 physical threads, `-fa on -ub 256 -ctk q8_0 -ctv q8_0 -c 8192 -np 1`; test MTP, KV and kernel options only in an isolated and reversible benchmark. Keep the normal Gemma 4 E4B safe default and an approved rollback path. Vendor BF16 adapter results are **not** quantized Vulkan benchmarks.

## Lab transfer and hardware readiness

Read `docs/LOCAL_HERMES_TRANSFER.md` in a full checkout before experimenting with LFM3, Laya or ARM backends. The separate [local-hermes](https://github.com/luandro/local-hermes) repo is the active ThinkPad test lab. Transfer findings with their evidence status; do not promote defaults based on ThinkPad or third-party Pi measurements. The Q4 LFM3 base/adapter pair is benchmarkable and selectable with `--agent-model lfm3-hermes` (adapter), and a trusted locally merged GGUF is preferred if present. Keep Pi 4 GB context cap and safe defaults; a 2K–4K standalone model test is not a full Hermes test. Collect memory PSI, RSS, major faults, swap deltas and thermal metrics where available. Never automatically adjust kernel/swap settings or load multiple neural models at once on 4 GB. Laya and multi-model scheduling remain unimplemented.
