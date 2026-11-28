# Target evidence sheet — x86-64 and Pi 5

Companion to `WORKSHOP_READINESS.md` and `docs/GLM_ACTION_PLAN.md`. Nothing here can be satisfied by a laptop, container fixture, directory stand-in or QEMU. Fill one copy per physical device and archive it outside the USB.

## 0. Bind the session before any install

| Field | Required value | Evidence |
|---|---|---|
| Device identity | exact board/CPU, RAM tier (`pi4`/`pi8`/`pi16`/`nuc16`/`k11`) | `uname -m`, `/proc/cpuinfo`, `/proc/device-tree/model`, `MemTotal` |
| OS / libc / systemd | Debian 12+ or Ubuntu 24.04+, 64-bit, glibc ≥ 2.36, systemd active | `grep -E '^(ID|VERSION_ID)=' /etc/os-release`, `getconf GNU_LIBC_VERSION`, `systemctl --version` |
| Media | mounted device and filesystem (ext4/exFAT, never FAT32) | `findmnt -T "$USB"`, `lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS` |
| Kit identity | `.portable-complete` revision **and** hash of `provenance/*.lock` | recorded in `freeze-kit.sh` identity file |
| Installer revision | hash of `hermes/install.sh` and the checked-out `repo-<rev>` | `sha256sum --strict -c` |
| Free space | on the **local** LLM/STT destinations, not just USB | `df -h ~/.local/share/edge-llm` and STT destination |
| Pre-existing state | existing `edge-llm.service` unit and **all** 8080 listeners | `systemctl status edge-llm`, `ss -ltnp | grep 8080` |
| Approval | operator name, date, and the exact preview output that was approved | signed/dated line in the log |
| WAN state | disconnected **before** preview and install | link-state output retained |

Do not proceed if any field is blank. A `workshop-install.sh` wrapper can skip the port check when `ss` is absent or `edge-llm` is already active — the independent checks above are mandatory.

## 1. Sequence (no blind retries)

1. Verify the frozen kit on the target: every `SHA256SUMS` from its parent directory, marker and lock hashes.
2. Real detection preview without fixture env: `bash workshop-install.sh --usb "$USB" --dry-run` → exit 0, `Hardware:` matches the real board, `Mode: safe`.
3. Human approves that exact preview. Only then: `bash workshop-install.sh --usb "$USB"` (interactive `sudo -v` by the human).
4. Service: `systemctl is-active edge-llm` → `active`; `curl --fail --silent http://127.0.0.1:8080/v1/models`; model id recorded; `ss -ltn` shows loopback only. Save `journalctl -u edge-llm -n 120 --no-pager`.
5. Bounded inference with WAN still off:
   - `python3 scripts/edge-task.py pt 'The meeting is on Friday at nine.'` → score the **whole** sentence against the reference `A reunião é na sexta-feira às nove.`; substring matches like `sexta-feira` + `nove` are not sufficient.
   - `python3 scripts/edge-task.py en 'A reunião será sexta-feira.'` → score whole sentence against a fixed English reference.
   - `python3 scripts/edge-task.py summary --file news.txt` → `news.txt` is staged on **local storage**, with a fixed set of facts to preserve; check every fact, not just non-empty output.
   - Record wall time and finish reason for each.
6. STT: stage fixed PT and EN samples locally; `edge-transcribe -l pt` / `-l en`; check that the specified facts survive in the transcript, not merely that it is non-empty. Record audio duration, elapsed seconds and real-time factor.
7. Remove USB, keep WAN off, repeat step 5. Reboot, then recheck step 4 and one bounded inference.
8. Copy logs off the device **after** steps 7; archive under a device-specific directory.

On failure, record the failed phase, unit state, listeners and logs before deciding recovery. Never repeat a side-effectful install blindly.

## 2. Pi 5 additions (ARM64)

- Native detection must read `/proc/device-tree/model` and select `pi4`/`pi8`/`pi16`; record the selected tier and why.
- Run `--version` and `file` on the **installed, selected** LLM binary and installed Whisper binary — not a hard-coded 0.8B path — with no `qemu-aarch64-static` involved.
- Record real STT elapsed time for both languages; this replaces every QEMU number as the only citable performance datum.
- On 4 GB, sequence LLM and STT explicitly; capture `free -h` before/after and `vcgencmd measure_temp` during. Stop/restart of the LLM service for STT only with explicit human approval.
- Watch for `noexec` USB mounts: stage and execute from local storage if needed.

## 3. Decision rule

- **x86-64 GO** only when steps 0–8 pass on that CPU/RAM/OS/kit combination; scope the GO to that combination.
- **ARM64 GO for Pi 5** only when section 2 and the full x86-style sequence pass natively.
- A QEMU, fixture-container or directory-stand-in result can never produce GO. If any required field or check fails, the status stays CONDITIONAL GO / NO-GO and the evidence defines the defect.
- Cloudflare/OpenRouter remain disabled; fallback is manual only. No secret values in any archived log.
