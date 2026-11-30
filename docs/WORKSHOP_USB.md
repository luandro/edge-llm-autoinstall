# Belém workshop: build everything on one laptop

No Raspberry Pi, NUC or K11 is available beforehand. Use a Linux laptop, Docker/buildx, git, curl, Python 3 and a mounted 128 GB USB SSD (ext4 preferred, exFAT supported, no FAT32). The laptop may have little free space: downloads and output cache live on USB, but Docker build cache is separate. Inspect actual Docker storage and free space; do not automatically prune unrelated images, install privileged binfmt or format media. Use Docker's documented QEMU/binfmt setup with approval if ARM emulation is missing. The build can be slow; both architectures are mandatory.

```bash
git clone https://github.com/luandro/edge-llm-autoinstall.git
cd edge-llm-autoinstall
bash prepare-usb.sh --dry-run
bash prepare-usb.sh --usb /media/$USER/WORKSHOP
bash scripts/rehearse-usb.sh --usb /media/$USER/WORKSHOP
# optional emulated real ARM inference:
bash scripts/rehearse-usb.sh --usb /media/$USER/WORKSHOP --full-arm
```

Builder resolves and locks upstream llama/whisper commits, Debian Bookworm multiarch image digest and model revisions; compiles portable CPU binaries for amd64 and arm64; caches all four safe GGUF files and multilingual Whisper base; copies checksummed per-architecture bundles, committed repo snapshot, synthetic PT/EN WAVs, reference text, licenses for executables, build info and reviewed Hermes installer snapshot (Hermes dependencies still online). It does not require any supported hardware on the preparation host. Re-run to resume; remove a corrupt or obsolete cache deliberately after verifying why. Source versions frozen per kit; apt dependency versions may vary. Do not use untrusted USB; SHA256 detects corruption, not adversarial replacement. No secrets.

Target baseline: Linux 64-bit + systemd, glibc >=2.36 (Debian 12/Bookworm or newer, Raspberry Pi OS 64-bit Bookworm or newer, Ubuntu 24.04+), Bash, coreutils, sudo, curl and Python 3 for benchmarks. No GPU or compiler needed on target; portable build CPU only, laptop-native optimizations deliberately disabled. Pi/NUC/K11 actual OS unknown: confirm with organizers if possible, prepare verified official recovery images separately if needed (do not flash any device automatically). USB is not a bootable OS image or universal Linux runtime. No dedicated NMT, GUI, audio conversion endpoint, or complete offline Hermes bootstrap. If target OS or CPU incompatible, stop; use compatible baseline or another machine. Existing v1 per-hardware media still supported; portable v2 takes precedence only when complete.

## At workshop (Portuguese quick start)

1. Conecte o USB e abra a pasta repo-COMMIT indicada em START-HERE.txt.
2. Rode `bash install.sh --offline --mode safe --dry-run`. Confirme o computador e modelo.
3. Com autorização, rode `bash install.sh --offline --mode safe`. Se necessário indique `--usb /ponto/de/montagem`.
4. Rode `bash install-stt.sh` para Whisper local.
5. Verifique `systemctl is-active edge-llm`, `curl --fail http://127.0.0.1:8080/v1/models` e uma resposta real. Compare tradução/resumo via `bash benchmark.sh --server-url http://127.0.0.1:8080 --suite quick --runs 1`.
6. Transcreva `~/.local/bin/edge-transcribe -l pt -f /caminho/sample-pt.wav`. No Pi 4GB, pare o serviço LLM com autorização antes de usar Whisper, reinicie depois. Teste também inglês. Amostras sintetizadas não avaliam sotaques, línguas indígenas ou entrevistas reais.
7. Desconecte a internet, mantenha LAN, repita testes. O USB pode ser removido após copiar arquivos. Não exponha API sem autenticação; use túnel SSH autorizado.

First exercise Hermes: [lean provider setup, quota mitigation, task cards and fallback](HERMES_WORKSHOP.md). WAN needed while cloud-backed Hermes operates; direct local scripts are the backup. No automatic online fallback after USB selection. For explicit online install use --online.

## Rehearsal and target gate
Laptop rehearsal verifies SHA256, correct binary execution and actual x86 safe-model text completions/Whisper STT under Docker --network none, read-only USB, no host model cache. ARM version/help under QEMU by default, optional small-model and Whisper inference. Logs must be reviewed manually; synthetic tests do not measure actual quality. Use separate VM with systemd for service activation if feasible. Run all repo CI and unit tests, test corrupt/missing bundles, path spaces and recovery; do not claim physical performance. See [laptop agent handoff](WORKSHOP_LAPTOP_REHEARSAL_PROMPT.md). Record pass/fail/not-run and duplicate USB backup. On arrival: confirm RAM/arch/OS/disk/refrigeration, test each physical machine with WAN disabled, real chat/transcription, unplug USB and reboot; measure latency/RAM/thermal and human quality. No claim of target readiness until actual tests pass.

## Independent manual fallback (no Hermes)

The local server exposes its bundled browser UI when supported by the built llama.cpp; verify at http://127.0.0.1:8080 during rehearsal. For a guaranteed dependency-light path, use the repo's Python stdlib CLI:

```bash
python3 scripts/edge-task.py health
python3 scripts/edge-task.py summary --file news.txt
python3 scripts/edge-task.py pt 'The meeting is on Friday at nine.'
python3 scripts/edge-task.py en 'A reunião será sexta-feira.'
```

No cloud routes, proxies or credentials; it only calls loopback. For a separate notebook use an authorized SSH port forward, e.g. ssh -N -L 8080:127.0.0.1:8080 user@server (choose unused local port if needed). Do not expose public or unauthenticated LAN listeners. If target OS is missing, bring separately downloaded official 64-bit Raspberry Pi OS and Debian/Ubuntu images (https://www.raspberrypi.com/software/operating-systems/, https://www.debian.org/distrib/, https://ubuntu.com/download/server), verify vendor checksums and confirm storage/consent before flashing. Do not auto-flash. Bring spare SD/SSD, keyboard, screen, ethernet/router and power supplies. Keep a second verified USB copy. No offline installation of arbitrary OS dependencies is promised.

## One bounded installation command for Hermes

Preferred: `bash workshop-install.sh --usb /actual/mount --dry-run`, then the same without --dry-run after human approval. This wraps the LLM and STT installation, saves logs under ~/.local/state/edge-workshop, checks the port, preserves existing service/launcher copies, waits for the API and makes one actual translation request. It does not benchmark quality, run Whisper concurrently or automatically roll back. Use --llm-only only as an explicit fallback. Sudo approval still belongs to the human. If it fails, inspect the log before retrying. Keep the individual scripts as manual recovery commands.

### Experimental LFM3 Hermes on Pi/NUC (2026-11-28)

New media includes the LFM3 Q4 base and F16 LoRA in separate checksum bundles. Review LFM-1.0 terms before approving preparation. After rebuilding the kit on the laptop, run `bash install.sh --offline --agent-model lfm3-hermes --dry-run`, approve, then repeat without `--dry-run`. Full x86 rehearsal tests base and runtime-adapter text inference, not real tool execution. The existing safe models remain on media, and `--mode safe` restores the prior profile. See [LFM3 profile](LFM3_EDGE_AGENT.md). The full stock Hermes runtime is not made offline by this update.

### Artifact manifest (read-only, offline)

`scripts/usb-build/artifacts.json` is a machine-readable manifest (`edge-llm-artifacts/1`) of the offline artifacts: repo, filename, revision, sha256, bytes, architectures, relative `kit_path`, bundle files, pack, status, fallback, license and dependencies. The `lfm3-hermes-lora-f16` LoRA declares the `lfm3-17b-q4` base as a dependency and is never a standalone model. `scripts/usb_manifest.py` reads it with the Python 3 standard library only; it makes no network calls and writes nothing.

- `python3 scripts/usb_manifest.py validate` checks schema, allowed values and rejects absolute paths, `..` and secret-like keys. It also requires each `kit_path` to end in the artifact's filename inside a bundle directory, a `locked` artifact to record `sha256`, `bytes` and `revision`, and every dependency or fallback to be a standalone artifact that provides all of the artifact's architectures. Every artifact must record `revision`, `sha256` and `bytes` (explicit `null` is allowed), and no two artifacts may share one bundle directory.
- `python3 scripts/usb_manifest.py tsv` prints the legacy `models.tsv` rows from the manifest.
- `python3 scripts/usb_manifest.py plan` prints deduped byte totals per architecture and per pack, plus null/unlocked items and license-review-pending items.
- `python3 scripts/usb_manifest.py verify-kit <kit>` is read-only: it reports present/missing/mismatch/extra per artifact and refuses to write inside the kit or to follow a symlink out of it. A size is checked whenever `bytes` is recorded. `--full-hash` hashes every bundle file, the model included, against `SHA256SUMS`, so an artifact without a manifest `sha256` (`UNLOCKED`) is still checked. Malformed or repeated `SHA256SUMS` lines are mismatches. `EXTRA` covers any undeclared entry in a bundle directory and a bundle directory built for an architecture the artifact does not declare. See `verify-kit --help`.
- The manifest may carry an optional top-level `candidates` array of research entries that are **not** on the kit: no `kit_path`, null lock fields, excluded from every total. `validate` reports `candidates: N research entries (not on kit)` and `plan` lists them last. A broken candidate fails every command. The `parakeet-tdt-ptbr-30s-int8` entry is the first evaluation choice for PT-BR STT, with `whisper-base` as the kit fallback. See [PT-BR research candidates](PT_BR_RESEARCH_CANDIDATES.md).

These commands are read-only and offline; they do not change v2 runtime behavior. The v2 consumers (`prepare-usb.sh`, `build-arm64-cross.sh`, `usb-build/rehearse.py`) read the manifest through `python3 scripts/usb_manifest.py v2-rows`, with a `models.tsv` fallback only when the manifest is absent.

### Optional Parakeet PT-BR STT pack (research, not on the kit)

The `parakeet-tdt-ptbr-30s-int8` candidate is built into a separate, opt-in offline STT pack; it is never part of the base kit and never enters a manifest total. `python3 scripts/stt-pack/build_parakeet_pack.py --staging /tmp/stt --dry-run` shows the plan, `--yes` downloads and checksums the six INT8 files and the pinned `onnx-asr` wheels into `/tmp/stt/parakeet-tdt-ptbr-30s-int8`, and `--verify-only` re-checks it offline. `bash scripts/stt-pack/rehearse-parakeet.sh --pack /tmp/stt/parakeet-tdt-ptbr-30s-int8` runs the transcription under Docker `--network none` with the pack and the frozen kit samples read-only. INT8 accuracy is unmeasured and the CC-BY-4.0 review is pending, so this stays research-only. See [STT Parakeet pack](STT_PARAKEET_PACK.md).


## Optional K11 Radeon 780M research model pack (not required for workshops)

The default USB remains a safe CPU-only Pi/NUC/K11 workshop kit. **Only if explicitly requested**, prepare extra large K11 models from the laptop:

```bash
bash prepare-usb.sh --dry-run --include-k11
bash prepare-usb.sh --usb /media/$USER/WORKSHOP --include-k11
# Include TwIL-8B only with non-commercial license acknowledgement:
bash prepare-usb.sh --usb /media/$USER/WORKSHOP --include-k11 \
  --k11-models all --accept-noncommercial
python3 scripts/k11_usb_pack.py --usb /media/$USER/WORKSHOP \
  --models all --verify-only  # only if all four groups were downloaded
```

The optional model pack needs roughly 70 GB **in addition to** base kit; use a larger 128 GB+ USB/SSD. Files live under `extras/k11/models`, with revision locks, per-file SHA256 and provenance index. Only the base safe kit is covered by the Docker x86/ARM offline rehearsal; use the extra pack's `--verify-only` to verify file integrity, not GPU compatibility. No automatic boot firmware, Vulkan/ROCm installation or K11 GPU binary is included. With an already compatible target-side llama-server, run `python3 scripts/serve_k11_pack.py --usb /mounted/USB --model bonsai`. For variants, licenses, LoRA dependencies and context/GTT checks, see [K11 adapted models](K11_ADAPTED_MODELS.md).
