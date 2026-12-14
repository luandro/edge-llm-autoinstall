# Edge device kit — P0 decision record

Status: P0 decision record (2026-12-01). This file records the locked operator
decisions and the shape of the v3 "single-USB edge appliance" kit. It is the
source of truth for the P1 data files (`scripts/usb-build/device-profiles.json`)
and the `device-profiles` / `device-plan` subcommands in `scripts/usb_manifest.py`.
No downloads, no target measurement: every RAM / tok-s figure is an INFERRED
budget until the target gates run.

## Goal

One USB stick that turns a freshly installed device into a working local
Hermes-style assistant. It takes pt-BR voice or text over Telegram and answers
in text (speech is opt-in). It uses no cloud model and needs only a Telegram bot
token as human input. Three targets: D1 Pi 5 4 GB, D2 NUC 16 GB, D3 GMKtec
32 GB.

## Device profiles

| id | arch | RAM min | accel | context | swap | STT primary | STT alt |
|---|---|---|---|---|---|---|---|
| `pi5-4gb` | aarch64 | 4 GB | cpu | 65536 | zram-only | parakeet-tdt-ptbr-30s-int8 (candidate) | whisper-base |
| `nuc-16gb` | x86_64 | 16 GB | cpu | 65536 | zram+swapfile | parakeet-tdt-ptbr-30s-int8 (candidate) | whisper-base |
| `gmktec-32gb` | x86_64 | 32 GB | vulkan | 65536 | zram+swapfile | parakeet-tdt-ptbr-30s-int8 (candidate) | whisper-base |

D1 and D2 use the LFM3-1.7B Hermes pair as the primary LLM
(`lfm3-17b-q4` + `lfm3-hermes-lora-f16`); D3 (`gmktec-32gb`, Vulkan) uses
Gemma 4 E4B Q4_K_M (`gemma-4-e4b-q4`) as the primary and the same LFM3 pair as
alt A. The merged GGUF (`lfm3-hermes-merged-q4`) is a PLANNED id, not referenced
as a hard dependency.
Per-device STT chunking is ≤28 s, TTS is `none`, and the Telegram toolset is
`[terminal]` (shell as non-sudo `edge`). Full role maps live in
`scripts/usb-build/device-profiles.json` (schema `edge-device-profiles/1`).

## 14-phase edge-setup flow (summary)

One root entrypoint, `sudo bash …/edge-setup [--plan]`, idempotent via
`/var/lib/edge-setup/state/<phase>.done` (input-hash keyed). Phases:

00 preflight · 01 detect · 02 disk · 03 swap · 04 os-deps · 05 time ·
06 network · 07 users · 08 llm · 09 stt · 10 hermes · 11 telegram ·
12 services · 13 verify.

It detects the profile, grows the disk (LVM / growpart, never repartition),
sets up zram (+ swapfile on D2/D3), installs offline OS deps, syncs time,
creates the `edge` user and units, installs the profile's LLM (primary + A/B),
Parakeet/Whisper STT, the rules/TF-IDF `edge-decision` plugin, and the
lightest offline Hermes. `--plan` is a dry run; a failed phase stops the run
and writes `/var/lib/edge-setup/FAILED`. Secrets are never logged.

## Hermes wiring (summary)

`config/hermes-edge/base.yaml` pins `model.provider: custom` at
`http://127.0.0.1:8080/v1`, `context_length: 65536`, `fallback_providers: []`,
`platform_toolsets.telegram: [terminal]`, `tts.provider: none`,
`stt.provider: local_command` (language pt), and every `auxiliary.*` pinned to
`main` (no `auto` cloud discovery). The `edge-decision` plugin
(`pre_llm_call`) routes T0 rules → T1 TF-IDF/LogReg → optional T2 router LLM
(D2/D3), fail-open to AGENT. A no-cloud verifier fails on any non-loopback
base_url, non-empty fallbacks, `web`/`browser` toolsets, cloud TTS, `auto`
aux, or stray `*_API_KEY`.

## Operator decisions (locked 2026-12-01)

- **D1 — D1 fallback if Gate G1 fails:** Hermes on Qwen3.5-0.8B @64K (NOT a
  non-Hermes bridge).
- **D2 — TTS:** text-only default (`tts.provider none`); Piper pt_BR is a
  D2/D3 opt-in only.
- **D3 — Hardware as assumed:** D2 nuc-16gb = N95/N97-class x86_64; D3
  gmktec-32gb = K11 Ryzen 9 8945HS / Radeon 780M (Vulkan).
- **D4 — Reuse frozen v2 artifacts READ-ONLY when sha256 matches; re-download
  only missing.**
- **D5 — Licenses approved:** LFM-1.0 (base + LoRA + merged) and CC-BY-4.0
  Parakeet (attribution).
- **D6 — Telegram:** one bot per device; owner-claim (first /start + one Y);
  telegram toolset = `[terminal]` (shell as non-sudo `edge`).

## Planned vs existing artifact ids

`device-profiles.json` references only ids that exist in `artifacts.json`
today, plus the candidate `parakeet-tdt-ptbr-30s-int8`. The
following plan ideals are PLANNED ids and are deliberately NOT referenced as
hard dependencies: `lfm3-hermes-merged-q4` (merged GGUF), a portable Vulkan
`llama-server` build, and promotion of the Parakeet candidate to a locked
artifact.
## P2 status (skeleton, 2026-12-01)

The edge-setup framework and skeleton phases are in place, free tier, no
downloads, no VM runs. Real logic: `00-preflight`, `01-detect`, `02-disk`,
`03-swap`, `05-time`, `06-network`, `07-users`. Stubs that record state and
print a TODO: `04-os-deps` (P5) and `12-services` (P4).

`02-disk` resolves the root source (stripping any `[subvol]` suffix and
canonicalising with `readlink -f`), walks the `lsblk` ancestor chain, and skips
+ reports when any ancestor is `crypt`/`raid*`; it grows a `part` with
`growpart` + resize, and an `lvm` root with `lvextend` only when the VG has free
extents. `03-swap` writes the zram config from the profile and caps the swapfile
at `min(RAM, 4 GiB)` = 4096 MiB. Both phases are DRY under `--plan` and in the
test sysroot: they print the plan and change nothing. A real run still requires
root and a verified kit. `EDGE_SETUP_SYSROOT` is honoured only when
`EDGE_SETUP_PLAN=1`; a real run always detects from
`/proc/device-tree/model` + `/proc/meminfo`.

`--plan` prints the detected profile, the disk/swap/deps/model plan and the
`usb_manifest.py device-plan` byte totals, then exits 0 without changes.
Idempotency: `/var/lib/edge-setup/state/<phase>.done` holds the kit rev and the
phase input hash; an unchanged phase is SKIPPED on rerun. A failed phase writes
`/var/lib/edge-setup/FAILED` with the phase name and log path; logs are 0600 and
never contain the token. `scripts/rehearse-edge-vm.sh --dry-run` prints the
planned QEMU invocations and launches nothing.

## P3 status (llm + stt install logic, 2026-12-01)

Phases `08-llm` and `09-stt` now carry real install LOGIC (free tier, no
downloads, no VM, no real copy/start in tests). Both follow the P2 contract:
load `lib.sh`, `state_is_done`, `--plan` prints the plan and changes nothing,
ERR trap writes `FAILED`, logs 0600, idempotent.

`08-llm` reads the profile's `primary_llm`/`alt_llm_a`/`alt_llm_b` artifact ids
plus `accel` (cpu|vulkan) and `context` (65536) from the 01-detect state (or
live detection under `--plan`). It copies each referenced GGUF (pulling in
non-standalone adapter dependencies, e.g. `lfm3-hermes-lora-f16` needs
`lfm3-17b-q4`) and the matching `llama-server` (CPU build, or
`llama-server-vulkan` when `accel==vulkan`; the CPU `llama-server` is copied
too on a Vulkan profile so the Tier-2 router can run on it) from
`EDGE_SETUP_KIT_ROOT` into `/opt/edge/llm/` via the P2 `usb_copy` helper, after
a free-space check that also counts the `tier2_llm` router GGUF (D2/D3). The
binary is looked up at `portable/<arch>/<name>`, then the kit root, then (CPU
build only) inside the selected artifacts' model bundles
(`portable/<arch>/llm/<gguf>/llama-server`), which is where `prepare-usb.sh` and
`build-arm64-cross.sh` publish it. A failed `systemctl enable` of the primary
fails the phase rather than recording it done.

It renders one `<id>.args` per primary+alt (context 65536, 4 threads, ubatch
128; Vulkan adds `-ngl 99 -fa on -ctk/-ctv q8_0`; the LFM3 base+LoRA runs
merged) AND a small `<id>.sh` launcher that reads the `.args` and execs the
binary with them: systemd does NOT expand `@file` for a non-executable argument
and llama-server does NOT read `@file` argfiles, so the unit `ExecStart` runs
the launcher, never a literal `@file`. Units: `edge-llm.service` runs the
PRIMARY (the merged Hermes adapter when the role carries one, else the first id)
on `127.0.0.1:8080`; `edge-llm@.service` is the disabled alternatives template
(`edgectl ab <id>` swaps the launcher); an optional `edge-router-llm.service`
on `127.0.0.1:8081` (D2/D3 Tier-2) is disabled by default and ALWAYS runs the
CPU binary with CPU args (no `-ngl`/`-fa`/`q8_0`) regardless of accel, so the
router never competes with the main LLM for the iGPU.

The G1 health check reads REAL `n_ctx` from `GET /v1/models`
(`data[0].n_ctx`, else `data[0].meta.n_ctx` where llama-server nests the live
value, else `/props` `default_generation_settings.n_ctx`; `n_ctx_train` is
never used) and POLLS up to 300 s of wall-clock time (`EDGE_LLM_HEALTH_TIMEOUT`,
HTTP time included) until the server
is ready instead of a single curl that would be refused while the model loads.
Below 64000 it falls back to the D1 decision (primary becomes `qwen35-08b-q4`,
the fallback is recorded in state) on `pi5-4gb` and RE-CHECKS the fallback,
failing closed if it is also below 64000; on D2/D3 it fails closed.

`09-stt` unzips the Parakeet pack wheels into `/opt/edge/stt/venv` WITHOUT pip
(stdlib `zipfile`, the `scripts/stt-pack/transcribe.py` pattern) plus the model,
installs a RUNNER `/opt/edge/stt/transcribe_installed.py` that loads from
`$dest/venv` + `$dest/model` (never the kit, never re-verifies/re-unzips) and
prints ONLY the transcript, and the `/opt/edge/stt/hermes-stt` wrapper
(ffmpeg -> 16 kHz mono WAV -> <=28 s energy-based chunks -> installed runner
per chunk -> `<output_dir>/transcript.txt`, fail-closed on empty and on ANY
failed chunk, publishing the transcript only after every chunk succeeds; any stray
"Verified N pack files." line is filtered so the empty check still fires). The
chunker uses the stdlib `wave` module + manual RMS framing (NOT `audioop`, which
was removed in Python 3.13 while the kit ships cp313 wheels). The `whisper-cli`
+ `ggml-base.bin` alt (`EDGE_STT_ENGINE=whisper`) is installed too, from the
published STT bundle (`portable/<arch>/stt/whisper-cli`). A smoke test on the
kit's `samples/sample-pt.wav` must produce a nonempty transcript; a missing
sample fails the phase.

Deferred to P5/physical (target-only): the real portable Vulkan `llama-server`
build, the real operator-provided Parakeet pack + model, and the actual G1 64K
fit on a Pi 5 4 GB. Tests drive both phases with a fixture kit of FAKE
gguf/llama-server/pack files + fake pack wheels and stubbed systemd/curl/ffmpeg
(`tests/test_edge_setup_llm_stt.py`, 12 cases).
