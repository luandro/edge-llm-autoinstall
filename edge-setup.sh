#!/usr/bin/env bash
# Repo-root wrapper for edge-setup (P2).
#
# Verifies this checkout's SHA256SUMS (fail closed when missing or mismatched),
# refuses to run from the frozen kit archive, then execs the repo's
# scripts/edge-setup/edge-setup.sh. Idempotent: the phased state makes a rerun
# a no-op, and this wrapper itself writes nothing.
set -Eeuo pipefail

# pwd -P resolves symlinks, so a symlinked checkout is judged by its real path.
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"

case "$ROOT" in
  /home/luandro/edge-workshop-kit-archive|/home/luandro/edge-workshop-kit-archive/*)
    printf 'edge-setup: refusing to run from the frozen kit archive: %s\n' "$ROOT" >&2
    exit 1 ;;
esac

if [[ ! -f "$ROOT/SHA256SUMS" ]]; then
  printf 'edge-setup: SHA256SUMS missing in %s (fail closed)\n' "$ROOT" >&2
  exit 1
fi

if ! (cd "$ROOT" && sha256sum --strict -c SHA256SUMS >/dev/null 2>&1); then
  printf 'edge-setup: SHA256SUMS mismatch in %s (fail closed)\n' "$ROOT" >&2
  exit 1
fi

exec bash "$ROOT/scripts/edge-setup/edge-setup.sh" "$@"