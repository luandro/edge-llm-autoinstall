#!/usr/bin/env bash
# Phase 02 disk (P2): grow the root filesystem, never repartition.
#
# Resolve the root source, strip any [subvol] suffix, canonicalise it, then walk
# the lsblk ancestor chain:
#   crypt / raid* anywhere in the chain -> SKIP+report (never treat the inner
#     ext4/btrfs/xfs as the LUKS container)
#   lvm  -> lvextend -r -l +100%FREE, only when the VG has free extents
#   part -> growpart /dev/<pkname> <partn> + resize2fs|xfs_growfs|btrfs
#   UUID/label sources are canonicalised before the same logic runs.
# In --plan and in tests this phase is DRY-RUN only and makes NO change.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$HERE/lib.sh"
PHASE="02-disk"
export EDGE_SETUP_PHASE="$PHASE"
install_err_trap

hash="$(phase_input_hash "$PHASE")"
if (( ${EDGE_SETUP_PLAN:-0} == 0 )) && state_is_done "$PHASE" "$hash"; then
  log "SKIP $PHASE (state matches)"
  exit 0
fi

dry="${EDGE_SETUP_PLAN:-0}"

# findmnt SOURCE can carry a [subvol] suffix on btrfs; strip it, then resolve
# symlinks (/dev/disk/by-uuid/... -> /dev/sda2) with readlink -f.
src_raw="$(findmnt -no SOURCE / 2>/dev/null || printf 'unknown')"
src="${src_raw%%[*}"
src="$(readlink -f -- "$src" 2>/dev/null || printf '%s' "$src")"
fstype="$(findmnt -no FSTYPE / 2>/dev/null || printf 'unknown')"
log "root source=$src (raw=$src_raw) fstype=$fstype"

before="$(df -B1 --output=source,size,used,target / 2>/dev/null || true)"
log "before: $(printf '%s' "$before" | tail -1)"

# lsblk chain: TYPE:PKNAME:PARTN for the root device, and the full type chain
# (leaf first) so an any-ancestor crypt/raid check is possible. `paste -sd' '`
# joins the multi-row TYPE output into one space-separated line.
types="$(lsblk -no TYPE -s -- "$src" 2>/dev/null | tr -d ' ' | paste -sd' ' - || true)"
row="$(lsblk -ndo TYPE,PKNAME,PARTN -- "$src" 2>/dev/null | head -1 || true)"
type="$(awk '{print $1}' <<<"$row")"
pkname="$(awk '{print $2}' <<<"$row")"
partn="$(awk '{print $3}' <<<"$row")"
log "lsblk: type=${type:-unknown} pkname=${pkname:-none} partn=${partn:-none} chain=${types:-unknown}"

action="skip"
if [[ -z "$src" || "$src" == "unknown" ]]; then
  action="skip"
elif grep -Eq '(^| )(crypt|raid[0-9]+)( |$)' <<<"$types"; then
  # LUKS / mdraid anywhere in the chain: the container is not ours to grow.
  action="skip"
  log "SKIP+report: encrypted/raid ancestor in chain ($types) - not a plain grow target"
elif [[ "$type" == "lvm" ]]; then
  # Defer the lvs query to the real-run branch below: an unprivileged --plan
  # cannot open /dev/mapper/control, so querying here would misreport "no safe
  # grow path". In --plan we only print what would run.
  action="lvextend"
elif [[ "$type" == "part" && -n "$pkname" && -n "$partn" ]]; then
  action="growpart"
else
  action="skip"
fi

if (( dry == 1 )); then
  case "$action" in
    lvextend)
      log "PLAN would run: lvs --noheadings -o lv_path,vg_free_count -- $src [then lvextend -r -l +100%FREE <lv_path> if vg_free_count>0]"
      ;;
    growpart)
      log "PLAN would run: growpart --dry-run /dev/$pkname $partn"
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
    # Query the LV path and the VG free count from LVM directly (real run only:
    # an unprivileged --plan cannot open /dev/mapper/control). lsblk has no VG
    # column, and readlink -f turns /dev/mapper/<vg>-<lv> into /dev/dm-N, which
    # lvextend rejects; lvs gives both the canonical LV path and the free count.
    lv_path=""
    free_count=""
    if command -v lvs >/dev/null 2>&1; then
      lvs_out="$(lvs --noheadings -o lv_path,vg_free_count -- "$src" 2>/dev/null || true)"
      lv_path="$(awk 'NR==1 {print $1}' <<<"$lvs_out")"
      free_count="$(awk 'NR==1 {print $2}' <<<"$lvs_out")"
    fi
    # Never hand lvextend a /dev/dm-N path; require a usable /dev/* LV path.
    if [[ -z "$lv_path" || "$lv_path" != /dev/* || "$lv_path" == /dev/dm-* ]]; then
      log "SKIP+report: could not resolve a usable LV path from lvs for $src"
    elif [[ "$free_count" =~ ^[0-9]+$ ]] && (( free_count > 0 )); then
      # Only extend when the VG actually has free extents.
      log "lvextend: VG has $free_count free extents; growing $lv_path"
      lvextend -r -l +100%FREE "$lv_path" || fail "$PHASE" "lvextend failed (filesystem left intact)"
    else
      log "SKIP+report: VG for $lv_path has no free extents (lvextend not needed)"
    fi
    ;;
  growpart)
    disk="/dev/$pkname"
    if command -v growpart >/dev/null 2>&1 && growpart --dry-run "$disk" "$partn" >/dev/null 2>&1; then
      growpart "$disk" "$partn" || fail "$PHASE" "growpart failed"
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