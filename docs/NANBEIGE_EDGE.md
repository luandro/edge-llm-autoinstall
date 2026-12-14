# Nanbeige4.3-3B: gated experimental profiles (issue #20)

Status: **experimental, opt-in, NOT validated on any target hardware.** No
default, profile, service or USB layout changes. Tracking issue:
https://github.com/luandro/edge-llm-autoinstall/issues/20. The Hermes quality
and latency evaluation lives in https://github.com/luandro/local-hermes/issues/6.

## Pinned upstream files

Official repo `Nanbeige/Nanbeige4.3-3B-GGUF` (Apache-2.0, not gated), revision
`fe50591c889c2beeb957f0bc39a9bec23783846f` (lastModified 2026-12-09), read from
the Hugging Face API on 2026-12-14. Licence review is still `pending`.

| Quant | File | Bytes | SHA256 |
|---|---|---:|---|
| Q4_K_M | `Nanbeige4.3-3B-Q4_K_M.gguf` | 2793675360 | `13e6af49c47760a4f05cb438ca6d0828ff351f937e9f3fd78ae87a54b23c67d8` |
| Q6_K | `Nanbeige4.3-3B-Q6_K.gguf` | 3722832480 | `5d89fb9600b8ffa82a5291f13b5f1f7f6a3ff38d1c6158668621fbbff4bfca1c` |
| Q8_0 | `Nanbeige4.3-3B-Q8_0.gguf` | 4434786912 | `ce7e36fe9782fbe45d960d3dcca0fce46026b7cffdc7c209ddb8b10b75aad097` |

The pins live in `scripts/k11-models.tsv` (8-column rows) and are mirrored as
research candidates in `scripts/usb-build/artifacts.json`
(`nanbeige43-3b-q4|q6|q8`, `upstream_snapshot.file_sha256`); a test keeps the
two in agreement. `k11_usb_pack.py` downloads a pinned row only from that
revision and refuses if upstream metadata, the downloaded bytes, a cached file
or a `--verify-only` check disagree with the pin. Candidate lock fields stay
`null` until a target measurement promotes them.

## Runtime

The model card asks for a llama.cpp with the `nanbeige` architecture and gives
no build number, so no minimum build is invented here. An older build refuses
to load the file (unknown architecture) instead of producing garbage, which is
why it is not build-gated like Bonsai.

`--preflight` checks the file hash, GGUF header, server binary and flags, but
it does **not** load the model, so it cannot prove the server knows the
`nanbeige` architecture. Before any measurement, run the known-answer
self-test on the target with the same backend flags you will measure. For an
ungated group it always runs, whatever version the server reports: it starts
the model on a free loopback port, asks it to reply `OK` with reasoning off,
and refuses anything else, then stops the whole process group.

```bash
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model nanbeige-q6 --self-test
```

A load failure, a crash, an empty answer or a wrong answer stops the launch
with a non-zero exit; only a passing run continues to serve.

Publisher settings used by `serve_k11_pack.py`: `--jinja`,
`--reasoning-format deepseek`, `--temp 0.6 --top-p 0.95 --top-k 20` (reasoning
and chat; the card suggests `--temp 1.0` for agentic/tool use), and q8_0/q8_0
KV, which the card lists as compatible with every quant. The trained KV pairs
(Q4_K_M q5_1/q5_1, Q6_K q8_0/q5_1) are a benchmark variable, not a default.

## Getting it onto a K11 USB (laptop, x86_64)

Never part of `--models all`; name the quant you want:

```bash
python3 scripts/k11_usb_pack.py --dry-run --models nanbeige-q6
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP --models nanbeige-q6,nanbeige-q8
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP --models nanbeige-q6 --verify-only
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model nanbeige-q6 --preflight
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model nanbeige-q6 --context 8192
```

`nanbeige` selects all three quants. The server binds `127.0.0.1:8081` and
never touches `:8080` or systemd.

## NUC (x86_64, 16 GB, CPU only)

The same pack and launcher work on any Linux x86_64 machine, so the NUC uses
them unchanged: pack `nanbeige-q4` (and `nanbeige-q6` for the quality
comparison) on the laptop, then on the NUC run the CPU backend with threads
matched to the CPU (i5-7260U: 2 cores / 4 threads):

```bash
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model nanbeige-q4 \
  --backend cpu --threads 4 --context 8192 --self-test
python3 scripts/serve_k11_pack.py --usb /media/$USER/WORKSHOP --model nanbeige-q4 \
  --backend cpu --threads 4 --context 8192
```

Also measure `--threads 2`. The files sit under `extras/k11/` on the USB only
because that is the existing optional-pack location. Nanbeige is not added to
the NUC's `nuc-16gb` edge-setup profile: that would change its default install,
which #20 rules out until the NUC measurements pass.

## Proposed test matrix (NOT RUN)

| Device | Weights | Context / backend | Role |
|---|---|---|---|
| Pi 5 4 GB | none by default | keep existing LFM/Qwen | Q4 alone is 2.60 GiB before KV/OS/Hermes/STT |
| Pi 5 8 GB | Q4_K_M | 2K/4K CPU | optional compact agent, 1 request |
| Pi 5 16 GB | Q4_K_M, Q6_K | 4K/8K CPU | candidate local agent |
| NUC i5-7260U / N95 / N97 16 GB | Q4_K_M, then Q6_K | 4K/8K CPU, 2/4 threads | small agent candidate |
| K11 8945HS / 780M 32 GB | Q6_K, Q8_0, optional Q4_K_M | 4K/8K/16K CPU vs Vulkan | low-latency agent below the 27B tier |

The candidate schema only knows `pi5-4gb`, `nuc-n95` and `k11` targets, so the
Pi 8/16 GB rows are documented here only. The ARM64 path (Pi) has no download
tool yet: the K11 pack is x86_64-only, and adding Nanbeige to the core
`prepare-usb.sh` catalog would change the default kit, which this issue rules
out until measurements exist.

## Still needed on hardware

Cold/warm load, pp/tg, TTFT, p50/p95 task latency, peak RAM/VRAM/swap and
thermals at concurrency 1 (then 2 if headroom), STT/TTS coexistence, CPU vs
Vulkan correctness parity on K11, and the local-hermes PT-BR, tool-call and
safety evals. Record OOM/timeouts as results. Promote nothing without those.
