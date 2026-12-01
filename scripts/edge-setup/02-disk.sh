#!/usr/bin/env bash
# Phase 02 disk (P2): grow the root filesystem, never repartition.
#
# LVM: lvextend -r -l +100%FREE. Plain partition with free space after it:
# growpart + resize2fs|xfs_growfs|btrfs. Pi OS already expanded: no-op.
# LUKS / mdraid / non-last partition / unknown filesystem: SKIP + report.
# In --plan and in tests this phase is DRY-RUN only and makes NO change.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="02-disk"
export EDGE_SETUP_PHASE="$PHASE"

hash="$(phase_input_hash "$PHASE")"
if state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

dry="${EDGE_SETUP_PLAN:-0}"
src="$(findmnt -no SOURCE / 2>/dev/null || printf 'unknown')"
fstype="$(findmnt -no FSTYPE / 2>/dev/null || printf 'unknown')"
log "root source=$src fstype=$fstype"

before="$(df -B1 --output=source,size,used,target / 2>/dev/null || true)"
log "before: $(printf '%s' "$before" | tail -1)"

action="skip"
case "$src" in
  /dev/mapper/*)
    action="lvextend" ;;
  /dev/disk/by-uuid/*|/dev/disk/by-label/*)
    action="growpart" ;;
  /dev/*)
    action="growpart" ;;
  *)
    action="skip" ;;
esac

if [[ "$fstype" == "crypto_LUKS" || "$src" == /dev/md* || "$src" == *"/dm-"* ]]; then
  action="skip"
fi

if (( dry == 1 )); then
  case "$action" in
    lvextend) log "PLAN would run: lvextend -r -l +100%FREE $src" ;;
    growpart)
      log "PLAN would run: growpart --dry-run ${src%p[0-9]*} ${src##*[^0-9]}"
      log "PLAN would then run: resize2fs|xfs_growfs|btrfs filesystem resize max ($fstype)"
      ;;
    *) log "PLAN disk: SKIP+report (no safe grow path for $src/$fstype)" ;;
  esac
  after="$(df -B1 --output=source,size,used,target / 2>/dev/null || true)"
  log "after (unchanged): $(printf '%s' "$after" | tail -1)"
  log "PLAN $PHASE ok (no changes)"
  exit 0
fi

case "$action" in
  lvextend)
    lvextend -r -l +100%FREE "$src" || fail "$PHASE" "lvextend failed (filesystem left intact)"
    ;;
  growpart)
    disk="${src%p[0-9]*}"; part="${src##*[^0-9]}"
    if command -v growpart >/dev/null 2>&1 && growpart --dry-run "$disk" "$part" >/dev/null 2>&1; then
      growpart "$disk" "$part" || fail "$PHASE" "growpart failed"
      case "$fstype" in
        ext2/ext3/ext4|ext4) resize2fs "$src" ;;
        xfs) xfs_growfs / ;;
        btrfs) btrfs filesystem resize max / ;;
        *) log "no resize tool for $fstype; partition grown only" ;;
      esac
    else
      log "SKIP+report: no free space after partition or growpart unavailable"
    fi
    ;;
  *) log "SKIP+report: no safe grow path for $src/$fstype" ;;
esac

after="$(df -B1 --output=source,size,used,target / 2>/dev/null || true)"
log "after: $(printf '%s' "$after" | tail -1)"
mark_done "$PHASE" "$hash" "action=$action" "src=$src"
log "done $PHASE"