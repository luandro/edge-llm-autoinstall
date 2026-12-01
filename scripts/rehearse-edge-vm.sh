#!/usr/bin/env bash
# VM rehearsal skeleton for edge-setup (P2).
#
# The operator runs this later with QEMU and cloud images. This skeleton only
# parses --dry-run and prints the planned QEMU invocations; it never launches
# QEMU and never downloads an image.
set -Eeuo pipefail

DRY=0
while (($#)); do
  case "$1" in
    --dry-run) DRY=1 ;;
    -h|--help) sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

cat <<'PLAN'
edge-setup VM rehearsal plan (skeleton; nothing is launched or downloaded)

x86_64 / Ubuntu 24.04 cloud image, -nic none, 20GB disk:
  qemu-system-x86_64 -m 2048 -smp 2 -nic none \
    -drive file=ubuntu-24.04.img,if=virtio,format=qcow2 \
    -drive file=empty-20g.img,if=virtio,format=qcow2
  variant A: plain partition with 6GB root + free space after it (growpart path)
  variant B: LVM with free VG space (lvextend path)
  phases exercised: 00-07 + 12; RAM scaled down and labelled SIMULATED
  mock Telegram: /etc/hosts override inside the VM only (api.telegram.org -> 127.0.0.1)

arm64 / Debian 12 (pi5-4gb code path, functional only, slow):
  qemu-system-aarch64 -m 4096 -smp 4 -nic none -machine virt -cpu cortex-a72 \
    -drive file=debian-12-arm64.img,if=virtio,format=qcow2
  phases exercised: 00-07 + 12; target-only items (device-tree, thermal) not covered
PLAN

if (( DRY == 1 )); then
  printf 'dry-run: plan only, no QEMU launched, no image downloaded\n'
  exit 0
fi

printf 'rehearse-edge-vm: real run not implemented in P2; operator runs QEMU manually\n' >&2
exit 0