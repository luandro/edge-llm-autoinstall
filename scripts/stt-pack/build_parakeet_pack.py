#!/usr/bin/env python3
"""Build the opt-in Parakeet TDT v3 PT-BR 30s INT8 offline STT pack.

Laptop-only, stdlib only, host Python 3.10-compatible. Downloads the six INT8
model files of alefiury/parakeet-tdt-v3-ptBR-30s-onnx at a pinned revision and
the pinned onnx-asr wheels, verifies every file, and publishes a checksummed
pack under a staging directory. It never writes into the frozen kit, any
prepared USB, or this repository.

The download and checksum approach is copied from scripts/k11_usb_pack.py; the
safe temp+rename publish mirrors usb_publish in scripts/usb-common.sh.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

# The real repository root (two levels above scripts/stt-pack/), so staging
# paths anywhere inside the repo are refused, not just inside scripts/.
ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).resolve().parent / "parakeet-30s-int8.lock.json"
PACK_NAME = "parakeet-tdt-ptbr-30s-int8"
BASE = "https://huggingface.co"
# The frozen workshop kit is read-only reference material for this pack.
FROZEN_KIT = Path("/home/luandro/edge-workshop-kit-archive/edge-llm-usb")
WHEEL_ARCHES = ("x86_64", "aarch64")
WHEEL_PYTHONS = ("cp311", "cp312", "cp313")
# Files the builder itself publishes besides the locked model/wheel inventory.
# verify-only derives the allowed path set from the lock plus these fixed
# outputs; SHA256SUMS never expands the allowed set. NOTICES/ATTRIBUTION.txt is
# listed explicitly (not only via FIXED_OUTPUT_PREFIXES) because the lock marks
# attribution required, so it must be present AND carry a checksum row.
FIXED_OUTPUT_FILES = ("PACK.json", "SHA256SUMS", "run/transcribe.py", "NOTICES/ATTRIBUTION.txt")
FIXED_OUTPUT_PREFIXES = ("NOTICES/",)


def locked_paths(lock):
    """The canonical locked inventory: model files plus every published wheel copy."""
    paths = set()
    for entry in lock["files"]:
        paths.add(f"model/{entry['name']}")
    for wheel in lock["wheels"]:
        for arch, py in wheel_target_dir(None, wheel):
            paths.add(f"wheels/{arch}/{py}/{wheel['filename']}")
    return paths


def canonical_allowed(lock):
    """The full allowed path set: locked inventory plus fixed builder outputs.

    SHA256SUMS is included so it is never flagged EXTRA, but it is the one
    allowed file that needs no checksum row of its own.
    """
    return locked_paths(lock) | set(FIXED_OUTPUT_FILES)


def _norm_files(entries):
    """Normalize model entries to a name-keyed map of pinned size/digest."""
    out = {}
    for e in entries:
        out[e["name"]] = (e["bytes"], bool(e.get("lfs")), e.get("sha256"), e.get("git_blob_sha1"))
    return out


def _norm_wheels(wheels):
    """Normalize wheel entries to a filename-keyed map of pinned target/digest."""
    out = {}
    for w in wheels:
        out[w["filename"]] = (w["arch"], w["python"], w["bytes"], w["sha256"])
    return out


def _wheel_filename_duplicates(wheels):
    """Return the set of wheel filenames listed more than once.

    A lock or PACK.json that lists the same wheel filename twice (even for a
    different target or digest) is ambiguous: normalizing by filename would
    silently collapse the rows, letting the builder accept a pack the runner
    (which expands every row) rejects. Callers must reject duplicates before
    comparing inventories.
    """
    seen = set()
    dups = set()
    for w in wheels:
        fn = w.get("filename")
        if fn in seen:
            dups.add(fn)
        seen.add(fn)
    return dups


def pack_json_problems(pack, lock):
    """Assert the pack's PACK.json exactly matches the lock's canonical inventory.

    The shipped runner derives its allowed set and pinned digests from PACK.json,
    while the builder derives them from the external lock. A stale or tampered
    PACK.json that omits or changes any locked path would let the builder accept
    a pack the runner rejects (the omitted model becomes EXTRA). Compare the two
    inventories and pinned digests here so a divergent PACK.json fails closed.
    """
    path = _pack_path(pack, "PACK.json")
    if not path.is_file():
        return [f"pack.json missing: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"pack.json cannot parse {path}: {exc}"]
    problems = []
    # Reject duplicate wheel filenames before normalizing: _norm_wheels keys by
    # filename, so a second row with the same filename (even for another target
    # or digest) would silently collapse. The runner expands every row and would
    # then reject the missing copy, so the two verifiers must agree here.
    for fn in sorted(_wheel_filename_duplicates(lock["wheels"])):
        problems.append(f"lock lists wheel {fn} more than once")
    for fn in sorted(_wheel_filename_duplicates(data.get("wheels", []))):
        problems.append(f"pack.json lists wheel {fn} more than once")
    if data.get("schema") != "edge-llm-stt-pack/1":
        problems.append(f"pack.json schema {data.get('schema')!r} != lock schema")
    # Identity fields, compared only when the lock carries them (the test
    # fixture lock is minimal and omits them).
    for key in ("id", "repo", "revision", "model_type", "quantization"):
        if key in lock and data.get(key) != lock[key]:
            problems.append(f"pack.json {key} {data.get(key)!r} != lock {lock[key]!r}")
    lock_files = _norm_files(lock["files"])
    pack_files = _norm_files(data.get("files", []))
    for name in sorted(set(lock_files) | set(pack_files)):
        if lock_files.get(name) != pack_files.get(name):
            problems.append(f"pack.json model {name} != lock")
    lock_wheels = _norm_wheels(lock["wheels"])
    pack_wheels = _norm_wheels(data.get("wheels", []))
    for fn in sorted(set(lock_wheels) | set(pack_wheels)):
        if lock_wheels.get(fn) != pack_wheels.get(fn):
            problems.append(f"pack.json wheel {fn} != lock")
    return problems


def is_allowed(rel, lock):
    return rel in canonical_allowed(lock) or any(rel.startswith(p) for p in FIXED_OUTPUT_PREFIXES)


def fail(message):
    raise SystemExit(f"[stt-pack] ERROR: {message}")


def load_lock():
    try:
        data = json.loads(LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read lock {LOCK}: {exc}")
    if data.get("schema") != "edge-llm-stt-pack/1":
        fail(f"unexpected lock schema {data.get('schema')!r}")
    if not re.fullmatch(r"[0-9a-f]{40}", data.get("revision") or ""):
        fail("lock revision must be a 40-hex commit")
    return data


def get_json(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={"User-Agent": "edge-llm-stt-pack/1"}), timeout=40) as r:
                return json.load(r)
        except (URLError, TimeoutError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def download(url, partial):
    # Hugging Face and PyPI serve files through a redirect to content-addressed
    # storage. Keep .part until size and the pinned hash are checked.
    for attempt in range(3):
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": "edge-llm-stt-pack/1"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with urlopen(Request(url, headers=headers), timeout=120) as response:
                status = response.status
                if offset and status not in (200, 206):
                    fail(f"Unexpected resumed-download HTTP status {status}")
                with partial.open("ab" if offset and status == 206 else "wb") as out:
                    shutil.copyfileobj(response, out, length=4 * 1024 * 1024)
            return
        except (URLError, TimeoutError, OSError):
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def git_blob_sha1(path):
    # A non-LFS Hugging Face file is a git blob: sha1("blob <size>\\0" + bytes).
    h = hashlib.sha1()
    size = path.stat().st_size
    h.update(f"blob {size}\0".encode())
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def is_within(root, candidate):
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _pack_path(pack, rel):
    """Resolve a pack-relative entry, rejecting before any content access.

    Rejects absolute entries and any entry with a parent-traversal component,
    then resolves the path and rejects anything that lands outside the pack
    root (e.g. a symlink that redirects a listed/locked file off-pack). The
    guard runs before the caller reads or hashes the file, so a malicious entry
    can never reach content. `pack` must already be resolved.
    """
    pure = Path(rel)
    if pure.is_absolute() or ".." in pure.parts:
        fail(f"unsafe pack path: {rel}")
    resolved = (pack / rel).resolve()
    if not resolved.is_relative_to(pack):
        fail(f"pack path escapes the pack: {rel}")
    return resolved


def refuse_unsafe_staging(staging):
    """Reject a staging dir that is the frozen kit, a prepared USB, or the repo."""
    resolved = staging.expanduser().resolve()
    if is_within(FROZEN_KIT, resolved) or is_within(resolved, FROZEN_KIT):
        fail(f"refuse to write into the frozen kit: {resolved}")
    if is_within(ROOT, resolved):
        fail(f"refuse to write inside the repository: {resolved}")
    # Walk up looking for a prepared-USB marker at or above the staging dir.
    for candidate in [resolved] + list(resolved.parents):
        if (candidate / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write into a prepared USB: {candidate}")
        if (candidate / "edge-llm-usb" / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write into a prepared USB: {candidate / 'edge-llm-usb'}")
    return resolved


def _refuse_protected_destination(label, path):
    """Reject a resolved output destination inside a protected tree.

    A symlinked pack dir or output component (model/, wheels/**, run/,
    NOTICES/) that points into the frozen kit, a prepared USB, or the repo
    would let subsequent writes follow the link into the protected tree even
    though the staging dir itself passed refuse_unsafe_staging. Resolve every
    destination and re-check it against the protected locations.
    """
    resolved = path.resolve()
    if is_within(FROZEN_KIT, resolved) or is_within(resolved, FROZEN_KIT):
        fail(f"refuse to write {label} into the frozen kit: {resolved}")
    if is_within(ROOT, resolved):
        fail(f"refuse to write {label} inside the repository: {resolved}")
    for candidate in [resolved] + list(resolved.parents):
        if (candidate / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write {label} into a prepared USB: {candidate}")
        if (candidate / "edge-llm-usb" / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write {label} into a prepared USB: {candidate / 'edge-llm-usb'}")
    return resolved


def _output_paths(pack, lock):
    """Every directory and file path the builder creates or writes.

    Covers the whole write surface, not just the top-level dirs: the pack dir,
    model/ and each model file, the full wheels/ tree including each
    intermediate wheels/<arch> parent and each wheels/<arch>/<py> target and
    wheel file, run/ and the shipped runner, NOTICES/ and the attribution file,
    and the top-level PACK.json and SHA256SUMS. Every file path is paired with
    its sibling <name>.part path, because the builder downloads and publishes
    through a .part file before renaming it into place. A symlink at any of
    these (or a .part that resolves into a protected tree) would let a write
    escape the pack, so all of them must be validated before any write.
    """
    dirs = [pack, pack / "model", pack / "wheels", pack / "run", pack / "NOTICES"]
    files = []
    for entry in lock["files"]:
        files.append(pack / "model" / entry["name"])
    arches = []
    targets = []
    for wheel in lock["wheels"]:
        for arch, py in wheel_target_dir(pack, wheel):
            if arch not in arches:
                arches.append(arch)
            target = pack / "wheels" / arch / py
            if target not in targets:
                targets.append(target)
            files.append(target / wheel["filename"])
    # Each intermediate wheels/<arch> parent is its own write component.
    for arch in arches:
        dirs.append(pack / "wheels" / arch)
    # Each wheels/<arch>/<py> per-target dir is also a write component: a
    # symlink here would let the wheel and its .part writes escape the pack.
    dirs.extend(targets)
    files.append(pack / "run" / "transcribe.py")
    files.append(pack / "NOTICES" / "ATTRIBUTION.txt")
    files.append(pack / "PACK.json")
    files.append(pack / "SHA256SUMS")
    # Pair every file with the sibling .part path the builder writes through.
    partials = [f.with_name(f.name + ".part") for f in files]
    return dirs, files + partials


def refuse_unsafe_outputs(pack, lock):
    """Validate every directory and file path the builder writes before any write.

    Resolves the pack dir, each output directory (model/, the full wheels/ tree
    including each intermediate wheels/<arch> parent and per-target dir, run/,
    NOTICES/) and every file within them (each model file, each wheel file,
    run/transcribe.py, NOTICES/ATTRIBUTION.txt, PACK.json, SHA256SUMS) plus each
    matching .part path, and rejects any that is a symlink or resolves into the
    frozen kit, a prepared USB, or the repository. A symlink component is
    refused outright: even one pointing at a safe location today could be
    retargeted, and following it would let writes escape the pack. Checking
    file and .part paths closes the gap where a symlinked file (not dir) would
    otherwise be followed by copyfile/write_text/download.
    """
    dirs, files = _output_paths(pack, lock)
    for component in dirs + files:
        # Refuse a symlinked component outright, before resolving it.
        if component.is_symlink():
            fail(f"refuse symlinked output component: {component}")
        _refuse_protected_destination(str(component), component)


def safe_publish_text(dest, text):
    """Write text to dest via a sibling temp file then atomic rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(dest)


def wheel_target_dir(pack, wheel):
    arch = wheel["arch"] if wheel["arch"] != "any" else None
    py = wheel["python"] if wheel["python"] != "py3" else None
    arches = [arch] if arch else list(WHEEL_ARCHES)
    pythons = [py] if py else list(WHEEL_PYTHONS)
    # A pure (any/py3) wheel is published once per arch/python target so the
    # offline runner can unzip from a single directory. An arch-specific wheel
    # only lands in its own arch; a cp-specific wheel only in its own python.
    return [(a, p) for a in arches for p in pythons]


def fetch_file(url, dest, expected_bytes, expected_hash, kind):
    """Download url to dest (resumable), verify size and hash, return sha256."""
    if dest.is_file() and dest.stat().st_size == expected_bytes:
        if kind == "sha256" and expected_hash:
            if sha256_file(dest) != expected_hash:
                fail(f"corrupt cached file {dest}; inspect before retrying")
            return expected_hash
        if kind == "gitblob" and expected_hash:
            # A same-size edit to a non-LFS file must not survive a rebuild:
            # verify the pinned git-blob sha1 and re-download on mismatch.
            if git_blob_sha1(dest) == expected_hash:
                return sha256_file(dest)
            print(f"Re-downloading cached file (git-blob mismatch): {dest.name}")
        else:
            return sha256_file(dest)
        dest.unlink()
    elif dest.exists():
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    print(f"Downloading: {dest.name}")
    download(url, partial)
    if expected_bytes and partial.stat().st_size != expected_bytes:
        fail(f"size mismatch for {dest.name}: {partial.stat().st_size} != {expected_bytes}")
    if kind == "sha256":
        actual = sha256_file(partial)
        if actual != expected_hash:
            fail(f"sha256 mismatch for {dest.name}")
    elif kind == "gitblob":
        actual = git_blob_sha1(partial)
        if actual != expected_hash:
            fail(f"git-blob sha1 mismatch for {dest.name}")
    else:
        actual = sha256_file(partial)
    partial.rename(dest)
    return actual


def build(args):
    lock = load_lock()
    staging = Path(args.staging)
    if not staging.is_absolute():
        staging = (Path.cwd() / staging)
    if args.verify_only:
        # Verification reads an already-published pack; it never writes.
        pack = staging / PACK_NAME
        if not pack.is_dir():
            fail(f"pack not found: {pack}")
        verify_pack(pack, lock)
        return
    staging = refuse_unsafe_staging(staging)
    pack = staging / PACK_NAME
    # Validate the pack dir and every output component before creating or
    # overwriting anything: a symlinked pack dir or subdir (model/, wheels/**,
    # run/, NOTICES/) pointing into a protected tree must be refused here, not
    # discovered only after writes have followed the link.
    refuse_unsafe_outputs(pack, lock)
    if args.dry_run:
        total = sum(f["bytes"] for f in lock["files"])
        wheels = sum(w["bytes"] for w in lock["wheels"])
        print(f"Plan for {PACK_NAME} at revision {lock['revision']}.")
        print(f"  model files: {len(lock['files'])}, {total} bytes")
        print(f"  wheel downloads: {len(lock['wheels'])}, {wheels} bytes (published per target)")
        print(f"  staging: {staging}")
        print("Dry run only; nothing downloaded.")
        return
    if os.geteuid() == 0:
        fail("run as an unprivileged user")
    if not args.yes:
        if not sys.stdin.isatty() or input("Download Parakeet STT pack? [y/N] ").strip().lower() != "y":
            fail("no approval; rerun with --yes")
    free = shutil.disk_usage(staging if staging.exists() else Path.home()).free
    need = sum(f["bytes"] for f in lock["files"]) + 5_000_000_000
    if free < need:
        fail(f"low free space: {free} < {need}; keep 5 GB headroom")

    model_dir = pack / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    recorded_sums = {}
    for entry in lock["files"]:
        name = entry["name"]
        dest = model_dir / name
        url = f"{BASE}/{lock['repo']}/resolve/{lock['revision']}/{name}"
        if entry["lfs"]:
            sha = fetch_file(url, dest, entry["bytes"], entry["sha256"], "sha256")
        else:
            # Non-LFS: verify the git blob sha1 now, record sha256 after download.
            fetch_file(url, dest, entry["bytes"], entry["git_blob_sha1"], "gitblob")
            sha = sha256_file(dest)
        recorded_sums[f"model/{name}"] = sha
        print(f"Verified: {name}")

    wheel_root = pack / "wheels"
    for wheel in lock["wheels"]:
        for arch, py in wheel_target_dir(pack, wheel):
            dest = wheel_root / arch / py / wheel["filename"]
            sha = fetch_file(wheel["url"], dest, wheel["bytes"], wheel["sha256"], "sha256")
            recorded_sums[str(dest.relative_to(pack))] = sha

    # Ship the offline runner and the notices.
    run_dir = pack / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).resolve().parent / "transcribe.py", run_dir / "transcribe.py")
    notices = pack / "NOTICES"
    notices.mkdir(parents=True, exist_ok=True)
    safe_publish_text(notices / "ATTRIBUTION.txt", attribution_text(lock))

    pack_json = {
        "schema": "edge-llm-stt-pack/1",
        "id": lock["id"],
        "repo": lock["repo"],
        "revision": lock["revision"],
        "model_type": lock["model_type"],
        "quantization": lock["quantization"],
        "load_model": lock["load_model"],
        "license": lock["license"],
        "files": lock["files"],
        "wheels": lock["wheels"],
    }
    safe_publish_text(pack / "PACK.json", json.dumps(pack_json, indent=2) + "\n")

    # The published PACK.json must match the lock exactly: the shipped runner
    # trusts PACK.json, so a divergence here would ship a pack the runner
    # rejects. Fail closed before writing SHA256SUMS.
    for problem in pack_json_problems(pack, lock):
        fail(f"PACK.json does not match lock: {problem}")

    # SHA256SUMS covers every published file (model, wheels, run, notices).
    _finalize_pack(pack, lock)
    print(f"Published {PACK_NAME} at {pack}.")
    print(f"To verify offline: python3 {Path(__file__).name} --staging '{staging}' --verify-only")


def _finalize_pack(pack, lock):
    """Write SHA256SUMS from the allowed inventory, then verify before publishing.

    Rows are generated only for canonical allowed paths plus containment-checked
    supplemental NOTICES/ files (never from a stray file elsewhere discovered on
    disk), and each path is resolved and containment-checked before it is hashed.
    A cached pack with a valid supplemental notice therefore rebuilds cleanly,
    while a leftover .part (even under the allowed NOTICES/ prefix) is still
    rejected: it is never added to the manifest and verify_pack() fails the build
    before "Published" is printed.
    """
    lines = []
    rels = set(canonical_allowed(lock))
    # Supplemental notices ship under the allowed NOTICES/ prefix but are not in
    # the fixed inventory. Include every real (non-.part) file there so a cached
    # pack with a valid supplemental notice verifies; .part files are skipped and
    # later rejected by verify_pack()'s missing-row check.
    notices = pack / "NOTICES"
    if notices.is_dir():
        for path in sorted(notices.rglob("*")):
            if not path.is_file() or path.name.endswith(".part"):
                continue
            rels.add(path.relative_to(pack).as_posix())
    for rel in sorted(rels):
        if rel == "SHA256SUMS":
            # SHA256SUMS is the manifest itself; it needs no row of its own.
            continue
        path = _pack_path(pack, rel)
        if path.is_file():
            lines.append(f"{sha256_file(path)}  {rel}")
    safe_publish_text(pack / "SHA256SUMS", "\n".join(lines) + "\n")
    verify_pack(pack, lock)


def verify_pack(pack, lock):
    pack = Path(pack).resolve()
    sums = _pack_path(pack, "SHA256SUMS")
    if not sums.is_file():
        fail(f"missing {sums}")
    recorded = {}
    for number, line in enumerate(sums.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        digest, sep, rel = line.partition("  ")
        if not sep or len(digest) != 64:
            fail(f"malformed SHA256SUMS line {number}")
        if rel in recorded:
            fail(f"duplicate SHA256SUMS entry {rel}")
        recorded[rel] = digest
    problems = 0

    # 0) PACK.json must exactly match the external lock's canonical inventory and
    #    pinned digests. The shipped runner derives its allowed set from
    #    PACK.json, so a stale/tampered PACK.json that omits or changes a locked
    #    path would let the builder accept a pack the runner rejects. Fail closed
    #    on any divergence before checking the files themselves.
    for problem in pack_json_problems(pack, lock):
        print(f"PACK.JSON MISMATCH {problem}")
        problems += 1

    # 1) Every file listed in SHA256SUMS must exist, stay inside the pack, and
    #    match its digest. The path guard rejects absolute/parent-traversal and
    #    off-pack (symlink-escaped) entries before the file is read or hashed.
    for rel, digest in recorded.items():
        path = _pack_path(pack, rel)
        if not path.is_file():
            print(f"MISSING {rel}")
            problems += 1
            continue
        if sha256_file(path) != digest:
            print(f"MISMATCH {rel}")
            problems += 1

    # 2) The complete locked inventory must be present with its pinned size and
    #    digest, independent of SHA256SUMS: LFS files use sha256, non-LFS files
    #    use the git-blob sha1, and every published wheel copy uses its sha256.
    #    This fails closed when a wheel (and its checksum row) is missing, and
    #    when model bytes change even if SHA256SUMS is rewritten to match.
    expected = {}
    for entry in lock["files"]:
        rel = f"model/{entry['name']}"
        if entry["lfs"]:
            expected[rel] = (entry["bytes"], "sha256", entry["sha256"])
        else:
            expected[rel] = (entry["bytes"], "gitblob", entry["git_blob_sha1"])
    for wheel in lock["wheels"]:
        for arch, py in wheel_target_dir(pack, wheel):
            rel = f"wheels/{arch}/{py}/{wheel['filename']}"
            expected[rel] = (wheel["bytes"], "sha256", wheel["sha256"])

    # 3) SHA256SUMS must carry a row for every locked path. A missing or empty
    #    manifest, or any locked path without a row, fails closed: dropping a
    #    checksum row must not let an intact-but-unlisted file through.
    for rel in expected:
        if rel not in recorded:
            print(f"MISSING SHA256SUMS ROW {rel}")
            problems += 1

    # 3b) The fixed runtime outputs (PACK.json, run/transcribe.py, NOTICES/*)
    #     must exist AND carry a checksum row independently of what is discovered
    #     on disk. Steps 1 and 6 only check fixed outputs that happen to be
    #     present, and step 6's rglob skips symlinked directories: with a
    #     symlinked run/, is_file() follows the link (existence passes) while
    #     rglob never descends into it (the missing row is not caught). Require
    #     every fixed output present AND `rel in recorded` here so a symlinked
    #     run/ cannot pass without its row.
    for rel in FIXED_OUTPUT_FILES:
        if rel == "SHA256SUMS":
            # SHA256SUMS is the manifest itself; it needs no row of its own.
            continue
        if not (pack / rel).is_file():
            print(f"MISSING {rel}")
            problems += 1
        if rel not in recorded:
            print(f"MISSING SHA256SUMS ROW {rel}")
            problems += 1

    for rel, (size, kind, digest) in expected.items():
        if rel not in recorded:
            # The missing row is already reported in step 3; never stat/hash a
            # locked file that has no checksum row.
            continue
        path = _pack_path(pack, rel)
        if not path.is_file():
            print(f"MISSING {rel}")
            problems += 1
            continue
        if path.stat().st_size != size:
            print(f"SIZE MISMATCH {rel}: {path.stat().st_size} != {size}")
            problems += 1
            continue
        actual = sha256_file(path) if kind == "sha256" else git_blob_sha1(path)
        if actual != digest:
            print(f"MISMATCH {rel}")
            problems += 1

    # 4) Reject any file on disk that is neither locked inventory nor a fixed
    #    builder output. The allowed set is derived from the lock and the
    #    builder's fixed files, never from SHA256SUMS, so adding an extra
    #    file's digest to the manifest cannot make it pass.
    for path in sorted(pack.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(pack).as_posix()
        if is_allowed(rel, lock):
            continue
        print(f"EXTRA {rel}")
        problems += 1

    # 5) SHA256SUMS may list only canonical allowed paths. A row for a path
    #    that is neither locked inventory nor a fixed builder output fails
    #    closed, even if the file itself is absent.
    for rel in recorded:
        if not is_allowed(rel, lock):
            print(f"UNLISTED ALLOWED PATH {rel}")
            problems += 1

    # 6) Every present allowed file except SHA256SUMS itself must carry a row.
    #    Dropping the row for a fixed output (PACK.json, run/transcribe.py, a
    #    NOTICES file) must fail closed, exactly like a missing locked row.
    for path in sorted(pack.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(pack).as_posix()
        if rel == "SHA256SUMS" or not is_allowed(rel, lock):
            continue
        if rel not in recorded:
            print(f"MISSING SHA256SUMS ROW {rel}")
            problems += 1

    if problems:
        fail(f"{problems} problem(s) verifying {pack}")
    print(f"Verified {len(recorded)} files offline: {pack}")


def attribution_text(lock):
    chain = " -> ".join(lock["license"]["chain"])
    return (
        f"{lock['id']}\n"
        f"Source: {lock['repo']} @ {lock['revision']}\n"
        f"Base:   {lock.get('base_repo', 'n/a')}\n"
        f"License: {lock['license']['id']} (review: {lock['license']['review']})\n"
        f"Attribution chain: {chain}\n"
        "Attribution required: yes. The chain is not yet verified; do not\n"
        "promote this pack until the license review is complete.\n"
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--staging", required=True, help="staging directory (never the kit/USB/repo)")
    p.add_argument("--dry-run", action="store_true", help="show the plan without downloading")
    p.add_argument("--yes", action="store_true", help="approved unattended download")
    p.add_argument("--verify-only", action="store_true", help="offline checksum verification")
    args = p.parse_args()
    build(args)


if __name__ == "__main__":
    main()