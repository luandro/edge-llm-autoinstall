#!/usr/bin/env python3
"""Build the opt-in OPUS-MT EN->pt-BR INT8 offline translation pack (research-only).

Laptop-only, stdlib only, host Python 3.10-compatible. Converts the first-party
Helsinki-NLP/opus-mt-tc-big-en-pt Marian model to a CTranslate2 int8 model at a
pinned revision inside a digest-pinned Docker image, then publishes a checksummed
pack under a staging directory. It never writes into the frozen kit, any prepared
USB, or this repository, and it never downloads from the research-only comparator.

The download/checksum/publish approach is copied-and-adapted from
scripts/stt-pack/build_parakeet_pack.py; the schema is edge-llm-translation-pack/1.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

# The real repository root (two levels above scripts/translation-pack/), so
# staging paths anywhere inside the repo are refused, not just inside scripts/.
ROOT = Path(__file__).resolve().parents[2]
LOCK = Path(__file__).resolve().parent / "opus-mt-en-ptbr-ct2-int8.lock.json"
PACK_NAME = "opus-mt-en-ptbr-ct2-int8"
SCHEMA = "edge-llm-translation-pack/1"
BASE = "https://huggingface.co"
# The frozen workshop kit is read-only reference material for this pack.
FROZEN_KIT = Path("/home/luandro/edge-workshop-kit-archive/edge-llm-usb")
WHEEL_ARCHES = ("x86_64", "aarch64")
WHEEL_PYTHONS = ("cp311", "cp312", "cp313")
# Files the builder itself publishes besides the locked model/wheel inventory.
# NOTICES/ATTRIBUTION.txt and NOTICES/UPSTREAM-README.md are listed explicitly
# (not only via FIXED_OUTPUT_PREFIXES) because the lock marks attribution
# required, so they must be present AND carry a checksum row.
FIXED_OUTPUT_FILES = ("PACK.json", "SHA256SUMS", "run/translate.py",
                      "NOTICES/ATTRIBUTION.txt", "NOTICES/UPSTREAM-README.md")
FIXED_OUTPUT_PREFIXES = ("NOTICES/",)
# The three generated CTranslate2 outputs whose lock state is TWO-VALID (BOOTSTRAP
# = all bytes+digest null; PINNED = all valid). Any mixed state is rejected.
GENERATED_OUTPUTS = ("model.bin", "config.json", "shared_vocabulary.json")
# Fixed filename -> canonical role map (C4/C10). Required explicit role.
MODEL_ROLE = {
    "model.bin": "model",
    "config.json": "model",
    "shared_vocabulary.json": "model",
    "source.spm": "source_spm",
    "target.spm": "target_spm",
}
# The nine first-party input files, downloaded to <staging>/.opus-mt-cache/source.
SOURCE_INPUTS = ("config.json", "generation_config.json", "model.safetensors",
                 "source.spm", "target.spm", "tokenizer_config.json",
                 "vocab.json", "special_tokens_map.json", "README.md")
TARGET_TOKEN = ">>pob<<"
IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")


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
    """The full allowed path set: locked inventory plus fixed builder outputs."""
    return locked_paths(lock) | set(FIXED_OUTPUT_FILES)


def model_inventory_problems(rows):
    """Validate the canonical role inventory shape (B5b).

    Exactly the five unique model names, each with its REQUIRED explicit role
    matching the fixed filename->role map. Missing/extra/duplicate name or any
    role/mapping mismatch is a problem. Shared by both verifiers.
    """
    problems = []
    names = [r.get("name") if isinstance(r, dict) else None for r in rows]
    if len(names) != len(set(names)):
        problems.append("duplicate model row")
    if set(names) != set(MODEL_ROLE):
        problems.append("model rows must be exactly the five model names")
    for row in rows:
        if not isinstance(row, dict):
            # Non-dict rows are reported by files_row_problems; never crash here.
            continue
        name = row.get("name")
        if name not in MODEL_ROLE:
            problems.append(f"unexpected model row {name}")
            continue
        if not row.get("role"):
            problems.append(f"model row {name} missing role")
        elif row["role"] != MODEL_ROLE[name]:
            problems.append(f"model row {name} role {row['role']!r} != {MODEL_ROLE[name]!r}")
    return problems


def _norm_files(entries):
    """Normalize model entries to a name-keyed map of pinned size/digest/role.

    A duplicate name is a hard failure, never a silent dict merge (B5c).
    """
    out = {}
    for e in entries:
        name = e["name"]
        if name in out:
            fail(f"duplicate files row: {name}")
        out[name] = (e["bytes"], e.get("digest_kind", "sha256"), e.get("digest"), e.get("role"))
    return out


def files_row_problems(entries):
    """Non-fatal shape problems for a files[] list (non-dict row, duplicate name)."""
    problems = []
    seen = set()
    for e in entries:
        if not isinstance(e, dict):
            problems.append(f"files row must be an object: {e!r}")
            continue
        name = e.get("name")
        if name in seen:
            problems.append(f"duplicate files row: {name}")
        seen.add(name)
    return problems


def _norm_wheels(wheels):
    """Normalize wheel entries to a filename-keyed map of pinned target/digest."""
    out = {}
    for w in wheels:
        out[w["filename"]] = (w["arch"], w["python"], w["bytes"], w["sha256"])
    return out


def _wheel_filename_duplicates(wheels):
    """Return the set of wheel filenames listed more than once."""
    seen = set()
    dups = set()
    for w in wheels:
        fn = w.get("filename")
        if fn in seen:
            dups.add(fn)
        seen.add(fn)
    return dups


def canonical_inventory(lock):
    """Resolve the lock's files[] into the canonical {name,role,bytes,kind,digest} rows.

    Generated rows (model.bin/config.json/shared_vocabulary.json) take their
    bytes+digest straight from the lock. The two spm rows take size+digest from
    the matching source_files[] entry named by from_source (C4/C10): an LFS
    source yields sha256, a non-LFS source yields its git_blob_sha1 (B4). The
    row shape (five names, required role, fixed mapping) is validated here so
    both verifiers and the builder agree (B5b).
    """
    source_by_name = {e["name"]: e for e in lock.get("source_files", [])}
    rows = []
    for entry in lock["files"]:
        name = entry["name"]
        role = entry.get("role")  # REQUIRED; no MODEL_ROLE fallback (B5a).
        if role in ("source_spm", "target_spm"):
            from_source = entry.get("from_source", name)
            # C4/C10: an spm row's from_source must be its own fixed filename
            # (source.spm row -> "source.spm", target.spm row -> "target.spm").
            if from_source != name:
                raise ValueError(
                    f"from_source {from_source!r} != fixed filename {name!r}")
            src = source_by_name.get(from_source)
            if src is None:
                raise ValueError(f"missing source_files entry for {name}")
            if src.get("lfs"):
                kind, digest = "sha256", src.get("sha256")
            elif src.get("git_blob_sha1"):
                kind, digest = "git_blob_sha1", src["git_blob_sha1"]
            else:
                raise ValueError(f"source_files entry {name} has no digest")
            rows.append({"name": name, "role": role, "bytes": src["bytes"],
                         "digest_kind": kind, "digest": digest})
        else:
            rows.append({"name": name, "role": role, "bytes": entry["bytes"],
                         "digest_kind": entry.get("digest_kind", "sha256"),
                         "digest": entry.get("digest")})
    problems = model_inventory_problems(rows)
    if problems:
        raise ValueError("; ".join(problems))
    return rows


def pack_json_problems(pack, lock):
    """Assert the pack's PACK.json exactly matches the lock's canonical inventory."""
    path = _pack_path(pack, "PACK.json")
    if not path.is_file():
        return [f"pack.json missing: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        return [f"pack.json cannot parse {path}: {exc}"]
    problems = []
    for fn in sorted(_wheel_filename_duplicates(lock["wheels"])):
        problems.append(f"lock lists wheel {fn} more than once")
    for fn in sorted(_wheel_filename_duplicates(data.get("wheels", []))):
        problems.append(f"pack.json lists wheel {fn} more than once")
    if data.get("schema") != SCHEMA:
        problems.append(f"pack.json schema {data.get('schema')!r} != lock schema")
    for key in ("id", "repo", "revision", "model_type", "quantization", "direction"):
        if key in lock and data.get(key) != lock[key]:
            problems.append(f"pack.json {key} {data.get(key)!r} != lock {lock[key]!r}")
    pack_files = data.get("files", [])
    # Duplicate / non-dict rows are rejected, never silently merged (B5c).
    problems.extend(files_row_problems(pack_files))
    # Exactly five unique names with the fixed role mapping (B5b). If the model
    # rows are malformed, stop here: the metadata comparison below indexes rows
    # by name and would crash or pile on misleading extra problems.
    model_problems = model_inventory_problems(pack_files)
    if model_problems:
        problems.extend(model_problems)
        return problems
    # Canonical role inventory: compare name -> (role, bytes, kind, digest).
    lock_rows = {r["name"]: (r["role"], r["bytes"], r["digest_kind"], r["digest"])
                 for r in canonical_inventory(lock)}
    pack_rows = {}
    for r in pack_files:
        pack_rows[r["name"]] = (r.get("role"), r.get("bytes"), r.get("digest_kind"), r.get("digest"))
    for name in sorted(set(lock_rows) | set(pack_rows)):
        if lock_rows.get(name) != pack_rows.get(name):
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
    raise SystemExit(f"[translation-pack] ERROR: {message}")


def lock_state(lock):
    """Classify the three generated outputs as BOOTSTRAP, PINNED, or reject MIXED."""
    states = set()
    for entry in lock["files"]:
        if entry["name"] not in GENERATED_OUTPUTS:
            continue
        has_bytes = entry.get("bytes") is not None
        has_digest = entry.get("digest") is not None
        if has_bytes and has_digest:
            states.add("pinned")
        elif not has_bytes and not has_digest:
            states.add("bootstrap")
        else:
            fail(f"mixed lock state for generated output {entry['name']}")
    if len(states) > 1:
        fail("mixed lock state across generated outputs")
    return states.pop() if states else "bootstrap"


def load_lock():
    try:
        data = json.loads(LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"cannot read lock {LOCK}: {exc}")
    if data.get("schema") != SCHEMA:
        fail(f"unexpected lock schema {data.get('schema')!r}")
    if not re.fullmatch(r"[0-9a-f]{40}", data.get("revision") or ""):
        fail("lock revision must be a 40-hex commit")
    if (data.get("direction") or {}).get("target_token") != TARGET_TOKEN:
        fail(f"lock direction.target_token must be {TARGET_TOKEN!r}")
    image = (data.get("converter") or {}).get("image")
    state = lock_state(data)
    if image is not None and not IMAGE_RE.search(image):
        fail("converter.image must be pinned as name@sha256:<64hex>")
    # A non-empty source_files list must be EXACTLY the nine first-party inputs:
    # an omitted required name OR an extra/unknown name fails load_lock. This
    # guards both the reference and pinned paths (both call load_lock); an empty
    # list is allowed here because a BOOTSTRAP lock may not pin sources yet.
    source_files = data.get("source_files", [])
    if source_files:
        names = [e.get("name") for e in source_files]
        if len(names) != len(set(names)):
            fail("lock source_files lists a name more than once")
        if set(names) != set(SOURCE_INPUTS):
            missing = sorted(set(SOURCE_INPUTS) - set(names))
            extra = sorted(set(names) - set(SOURCE_INPUTS))
            fail("lock source_files must be exactly the nine inputs "
                 f"(missing={missing}, extra={extra})")
    if state == "pinned":
        if not image:
            fail("pinned lock must record converter.image")
        by_name = {e.get("name"): e for e in data.get("source_files", [])}
        # A PINNED lock must carry the COMPLETE nine-file source inventory
        # (including README.md); a partial inventory cannot reproduce the pack.
        for name in SOURCE_INPUTS:
            if name not in by_name:
                fail(f"pinned lock missing source file {name}")
        for entry in data.get("source_files", []):
            if entry.get("bytes") is None or not entry.get("sha256") and not entry.get("git_blob_sha1"):
                fail(f"pinned lock source file {entry.get('name')} missing bytes+digest")
        for wheel in data.get("wheels", []):
            if wheel.get("bytes") is None or not re.fullmatch(r"[0-9a-f]{64}", wheel.get("sha256") or ""):
                fail(f"pinned lock wheel {wheel.get('filename')} missing bytes+sha256")
    return data


def get_json(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={"User-Agent": SCHEMA}), timeout=40) as r:
                return json.load(r)
        except (URLError, TimeoutError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def download(url, partial):
    for attempt in range(3):
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": SCHEMA}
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
    """Resolve a pack-relative entry, rejecting before any content access."""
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
    for candidate in [resolved] + list(resolved.parents):
        if (candidate / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write into a prepared USB: {candidate}")
        if (candidate / "edge-llm-usb" / ".edge-llm-usb-v1").is_file():
            fail(f"refuse to write into a prepared USB: {candidate / 'edge-llm-usb'}")
    return resolved


def _refuse_protected_destination(label, path):
    """Reject a resolved output destination inside a protected tree."""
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


def _cache_dir(pack):
    """The download cache lives OUTSIDE the pack dir, as its sibling."""
    return pack.parent / ".opus-mt-cache"


def _output_paths(pack, lock):
    """Every directory and file path the builder creates or writes.

    Covers the pack dir, model/ and each model file, the full wheels/ tree,
    run/ and the shipped runner, NOTICES/ and its two files, the top-level
    PACK.json and SHA256SUMS, the OUT-OF-PACK cache (.opus-mt-cache/source and
    build-wheels, every source/build-wheel file + .part, requirements.txt), and
    the per-run <convert-tmp>/{in,out,build-wheels}. Every file path is paired
    with its sibling <name>.part path. Symlinks and protected trees are refused.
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
    for arch in arches:
        dirs.append(pack / "wheels" / arch)
    dirs.extend(targets)
    files.append(pack / "run" / "translate.py")
    files.append(pack / "NOTICES" / "ATTRIBUTION.txt")
    files.append(pack / "NOTICES" / "UPSTREAM-README.md")
    files.append(pack / "PACK.json")
    files.append(pack / "SHA256SUMS")
    # Out-of-pack cache: source inputs and build wheels + requirements.txt.
    cache = _cache_dir(pack)
    cache_source = cache / "source"
    cache_build = cache / "build-wheels"
    dirs.extend([cache, cache_source, cache_build])
    for name in SOURCE_INPUTS:
        files.append(cache_source / name)
    files.append(cache / "requirements.txt")
    for wheel in lock.get("converter", {}).get("build_wheels", []):
        files.append(cache_build / wheel["filename"])
    # Per-run convert scratch: in/, out/, build-wheels/ and the requirements.txt
    # staged into the mounted build-wheels dir (B1/B3). Guarded like pack paths.
    convert_tmp = pack.parent / ".convert-tmp"
    convert_in = convert_tmp / "in"
    convert_out = convert_tmp / "out"
    convert_build = convert_tmp / "build-wheels"
    dirs.extend([convert_tmp, convert_in, convert_out, convert_build])
    for name in SOURCE_INPUTS:
        files.append(convert_in / name)
    files.append(convert_build / "requirements.txt")
    for wheel in lock.get("converter", {}).get("build_wheels", []):
        files.append(convert_build / wheel["filename"])
    partials = [f.with_name(f.name + ".part") for f in files]
    return dirs, files + partials


def refuse_unsafe_outputs(pack, lock):
    """Validate every directory and file path the builder writes before any write."""
    dirs, files = _output_paths(pack, lock)
    for component in dirs + files:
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
    return [(a, p) for a in arches for p in pythons]


def fetch_file(url, dest, expected_bytes, expected_hash, kind):
    """Download url to dest (resumable), verify size and hash, return sha256."""
    if dest.is_file() and dest.stat().st_size == expected_bytes:
        if kind == "sha256" and expected_hash:
            if sha256_file(dest) != expected_hash:
                fail(f"corrupt cached file {dest}; inspect before retrying")
            return expected_hash
        if kind == "gitblob" and expected_hash:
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
            # Discard the rejected .part so a later run cannot mistake it for a
            # resumable partial of the correct file.
            partial.unlink()
            fail(f"sha256 mismatch for {dest.name}")
    elif kind == "gitblob":
        actual = git_blob_sha1(partial)
        if actual != expected_hash:
            partial.unlink()
            fail(f"git-blob sha1 mismatch for {dest.name}")
    else:
        actual = sha256_file(partial)
    partial.rename(dest)
    return actual


def _stage_source_inputs(lock, cache_source):
    """Download the nine first-party inputs into the cache and verify each."""
    cache_source.mkdir(parents=True, exist_ok=True)
    for entry in lock["source_files"]:
        name = entry["name"]
        dest = cache_source / name
        url = f"{BASE}/{lock['repo']}/resolve/{lock['revision']}/{name}"
        if entry.get("lfs"):
            fetch_file(url, dest, entry["bytes"], entry["sha256"], "sha256")
        elif entry.get("git_blob_sha1"):
            fetch_file(url, dest, entry["bytes"], entry["git_blob_sha1"], "gitblob")
        else:
            fetch_file(url, dest, entry["bytes"], entry.get("sha256"), "sha256")
        print(f"Verified input: {name}")


def _build_convert_tmp(lock, convert_tmp, cache_source, cache_build):
    """Build a FRESH /in with EXACTLY the nine inputs; /out a non-ancestor sibling.

    C1/C7: the converter never mounts the cache. /in is an allow-list of exactly
    the nine verified regular files (re-checked bytes+digest, symlinks refused);
    /out is a separate writable sibling, never an ancestor of /in.
    """
    in_dir = convert_tmp / "in"
    out_dir = convert_tmp / "out"
    build_dir = convert_tmp / "build-wheels"
    if in_dir.exists() or out_dir.exists() or build_dir.exists():
        # Recover from a previous failed run instead of dead-ending: only a
        # scratch tree we own (the three subdirs) is removed, fail-closed.
        for stale in (in_dir, out_dir, build_dir):
            if stale.is_symlink():
                fail(f"refuse symlinked convert tmp component: {stale}")
            if stale.exists():
                shutil.rmtree(stale)
    in_dir.mkdir(parents=True)
    out_dir.mkdir()
    build_dir.mkdir()
    # /out must NOT be an ancestor of /in (and vice-versa): they are siblings.
    if is_within(out_dir, in_dir) or is_within(in_dir, out_dir):
        fail("convert /out must be a sibling of /in, never an ancestor")
    staged = set()
    by_name = {e["name"]: e for e in lock["source_files"]}
    for name in SOURCE_INPUTS:
        src = cache_source / name
        if src.is_symlink() or not src.is_file():
            fail(f"missing or symlinked cached input: {src}")
        entry = by_name.get(name)
        if entry is None:
            fail(f"missing source_files entry for staged input: {name}")
        # Re-check bytes+digest for EVERY staged input; an entry lacking a
        # usable digest must fail, never be skipped.
        if src.stat().st_size != entry.get("bytes"):
            fail(f"cached input size mismatch: {name}")
        if entry.get("lfs"):
            if not entry.get("sha256") or sha256_file(src) != entry["sha256"]:
                fail(f"cached input digest mismatch: {name}")
        elif entry.get("git_blob_sha1"):
            if git_blob_sha1(src) != entry["git_blob_sha1"]:
                fail(f"cached input git-blob mismatch: {name}")
        else:
            fail(f"cached input {name} has no pinned digest")
        dest = in_dir / name
        if dest.is_symlink():
            fail(f"refuse symlinked staged input: {dest}")
        shutil.copyfile(src, dest)
        staged.add(name)
    # Assert the staged /in set is EXACTLY the nine names (allow-list, not deny).
    actual = {p.name for p in in_dir.iterdir()}
    if actual != set(SOURCE_INPUTS):
        fail(f"staged /in set {sorted(actual)} != nine inputs")
    # Seed build-wheels from the cache (read-only source of wheels), re-checking
    # size+digest for every staged build wheel.
    for wheel in lock.get("converter", {}).get("build_wheels", []):
        src = cache_build / wheel["filename"]
        if src.is_symlink() or not src.is_file():
            fail(f"missing or symlinked build wheel: {src}")
        if src.stat().st_size != wheel.get("bytes"):
            fail(f"build wheel size mismatch: {wheel['filename']}")
        if not wheel.get("sha256") or sha256_file(src) != wheel["sha256"]:
            fail(f"build wheel digest mismatch: {wheel['filename']}")
        shutil.copyfile(src, build_dir / wheel["filename"])
    return in_dir, out_dir, build_dir


def _convert_argv(lock, in_dir, out_dir, build_dir):
    """The C2 docker argv (list form): offline, hash-checked install + convert.

    Runs as root with --security-opt no-new-privileges --cap-drop=all: under this host's
    Docker userns-remap, container-root maps to the real host uid that owns the
    bind-mounted /out, so an explicit --user <uid>:<gid> cannot write /out. The
    one-shot container is already --network none --read-only with a pinned image,
    so dropping all caps and forbidding privilege escalation keeps it tight. The
    /tmp tmpfs is mounted exec because Docker mounts it noexec by default, which
    breaks importing the installed ctranslate2 _ext...so.
    """
    image = lock["converter"]["image"]
    req = "requirements.txt"
    inner = (
        f"pip install --no-index --find-links /wheels --no-deps --require-hashes "
        f"--target /tmp/site -r /wheels/{req} && "
        f"PYTHONPATH=/tmp/site python -m ctranslate2.converters.transformers "
        f"--model /in --output_dir /out/ct2 --quantization int8 "
        f"--copy_files source.spm target.spm"
    )
    return [
        "docker", "run", "--rm", "--pull", "never", "--network", "none",
        "--platform", "linux/amd64", "--memory", "8g",
        "--read-only", "--tmpfs", "/tmp:rw,exec,nosuid,nodev",
        "--security-opt", "no-new-privileges", "--cap-drop=all",
        "-e", "HF_HUB_OFFLINE=1", "-e", "TRANSFORMERS_OFFLINE=1", "-e", "HOME=/tmp",
        "--mount", f"type=bind,source={in_dir},target=/in,readonly",
        "--mount", f"type=bind,source={build_dir},target=/wheels,readonly",
        "--mount", f"type=bind,source={out_dir},target=/out",
        image, "sh", "-c", inner,
    ]


def _write_requirements(lock, cache_build):
    """Write requirements.txt with file:// lines + --hash=sha256 pins (B1).

    The file must live INSIDE the directory bind-mounted at /wheels, so the
    container's `-r /wheels/requirements.txt` resolves. Callers pass the mounted
    build-wheels dir (<convert-tmp>/build-wheels); the argv references it there.
    """
    lines = []
    for wheel in lock.get("converter", {}).get("build_wheels", []):
        lines.append(f"file:///wheels/{wheel['filename']} --hash=sha256:{wheel['sha256']}")
    safe_publish_text(Path(cache_build) / "requirements.txt", "\n".join(lines) + "\n")


def _collect_outputs(lock, out_dir, in_dir):
    """Verify /out/ct2 is EXACTLY the five files; spm byte-equals the input."""
    ct2 = out_dir / "ct2"
    if not ct2.is_dir():
        fail(f"conversion produced no {ct2}")
    names = {p.name for p in ct2.iterdir()}
    expected = {e["name"] for e in lock["files"]}
    if names != expected:
        fail(f"converted output set {sorted(names)} != expected {sorted(expected)}")
    for spm in ("source.spm", "target.spm"):
        if (ct2 / spm).read_bytes() != (in_dir / spm).read_bytes():
            fail(f"converted {spm} is not byte-identical to the input")
    return ct2


def _run_convert(lock, in_dir, out_dir, build_dir):
    """docker image inspect (no pull), then run the C2 argv via subprocess list form."""
    image = lock["converter"]["image"]
    subprocess.run(["docker", "image", "inspect", image], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    argv = _convert_argv(lock, in_dir, out_dir, build_dir)
    result = subprocess.run(argv)
    if result.returncode != 0:
        fail(f"conversion container exited {result.returncode}")


def _move_into_pack(lock, ct2, model_dir):
    """Move each converted file into pack/model/ via .part + rename (PINNED only)."""
    model_dir.mkdir(parents=True, exist_ok=True)
    for entry in lock["files"]:
        name = entry["name"]
        src = ct2 / name
        dest = model_dir / name
        tmp = dest.with_name(name + ".part")
        shutil.copyfile(src, tmp)
        tmp.replace(dest)


def _stage_build_wheels(lock, cache_build):
    """Fetch converter.build_wheels[] into the cache, hash-checked (B2)."""
    cache_build.mkdir(parents=True, exist_ok=True)
    for wheel in lock.get("converter", {}).get("build_wheels", []):
        dest = cache_build / wheel["filename"]
        fetch_file(wheel["url"], dest, wheel["bytes"], wheel["sha256"], "sha256")
        print(f"Verified build wheel: {wheel['filename']}")


def _publish_runtime_wheels(lock, pack):
    """Fetch lock['wheels'] into pack/wheels/<arch>/<py>/, hash-checked (B2).

    An empty wheel set is valid (a pinned build with no runtime wheels yet must
    still succeed); once pinned, every listed wheel must be present and verify.
    """
    for wheel in lock.get("wheels", []):
        for arch, py in wheel_target_dir(pack, wheel):
            dest = pack / "wheels" / arch / py / wheel["filename"]
            fetch_file(wheel["url"], dest, wheel["bytes"], wheel["sha256"], "sha256")
            print(f"Verified runtime wheel: {dest.relative_to(pack)}")


def _check_reference_preconditions(lock):
    """Fail fast before any download/docker if the lock cannot convert (should-fix).

    --reference-convert needs a pinned converter image and ALL nine source pins;
    otherwise the run would download ~470 MB and only then die on a TypeError.
    """
    image = (lock.get("converter") or {}).get("image")
    if not image or not IMAGE_RE.search(image or ""):
        fail("--reference-convert requires converter.image pinned as name@sha256:<64hex>")
    by_name = {e.get("name"): e for e in lock.get("source_files", [])}
    for name in SOURCE_INPUTS:
        entry = by_name.get(name)
        if entry is None:
            fail(f"--reference-convert requires a source_files pin for {name}")
        if entry.get("bytes") is None:
            fail(f"--reference-convert requires bytes for source file {name}")
        if entry.get("lfs"):
            if not re.fullmatch(r"[0-9a-f]{64}", entry.get("sha256") or ""):
                fail(f"--reference-convert requires sha256 for LFS source file {name}")
        elif not entry.get("git_blob_sha1"):
            fail(f"--reference-convert requires git_blob_sha1 for source file {name}")


def convert(args, lock, pack, staging):
    """PINNED build: convert in Docker, verify vs the external lock, publish model/."""
    state = lock_state(lock)
    if state != "pinned":
        fail("--yes build requires a PINNED lock; use --reference-convert on BOOTSTRAP")
    cache = _cache_dir(pack)
    cache_source = cache / "source"
    cache_build = cache / "build-wheels"
    _stage_source_inputs(lock, cache_source)
    _stage_build_wheels(lock, cache_build)
    _publish_runtime_wheels(lock, pack)
    convert_tmp = staging / ".convert-tmp"
    convert_tmp.mkdir(parents=True, exist_ok=True)
    in_dir, out_dir, build_dir = _build_convert_tmp(lock, convert_tmp, cache_source, cache_build)
    # B1: requirements.txt must sit in the dir mounted at /wheels.
    _write_requirements(lock, build_dir)
    try:
        _run_convert(lock, in_dir, out_dir, build_dir)
        ct2 = _collect_outputs(lock, out_dir, in_dir)
        # PINNED: each generated file must match the lock bytes+digest before moving.
        for entry in lock["files"]:
            if entry["name"] not in GENERATED_OUTPUTS:
                continue
            path = ct2 / entry["name"]
            if path.stat().st_size != entry["bytes"] or sha256_file(path) != entry["digest"]:
                fail(f"converted {entry['name']} does not match the pinned lock")
        _move_into_pack(lock, ct2, pack / "model")
    finally:
        shutil.rmtree(convert_tmp, ignore_errors=True)


def reference_convert(args, lock, pack, staging):
    """BOOTSTRAP reference path: convert, PRINT pins + comparator, never publish."""
    state = lock_state(lock)
    if state != "bootstrap":
        fail("--reference-convert is only allowed on a BOOTSTRAP lock (already pinned)")
    _check_reference_preconditions(lock)
    cache = _cache_dir(pack)
    cache_source = cache / "source"
    cache_build = cache / "build-wheels"
    _stage_source_inputs(lock, cache_source)
    _stage_build_wheels(lock, cache_build)
    convert_tmp = staging / ".convert-tmp"
    convert_tmp.mkdir(parents=True, exist_ok=True)
    in_dir, out_dir, build_dir = _build_convert_tmp(lock, convert_tmp, cache_source, cache_build)
    # B1: requirements.txt must sit in the dir mounted at /wheels.
    _write_requirements(lock, build_dir)
    try:
        _run_convert(lock, in_dir, out_dir, build_dir)
        ct2 = _collect_outputs(lock, out_dir, in_dir)
        print("Reference conversion generated files[] pins:")
        for entry in lock["files"]:
            name = entry["name"]
            if name not in GENERATED_OUTPUTS:
                continue
            path = ct2 / name
            print(f"  {name}: bytes={path.stat().st_size} sha256={sha256_file(path)}")
        comparator = lock.get("comparator") or {}
        model_bin = ct2 / "model.bin"
        verdict = "unknown (comparator model.bin pin not recorded)"
        want = (comparator.get("model_bin") or {}).get("sha256")
        if want:
            verdict = "MATCH" if sha256_file(model_bin) == want else "MISMATCH"
        print(f"Comparator {comparator.get('repo', 'n/a')}: model.bin {verdict}")
        print("Reference only; publication dir untouched (no PACK.json/SHA256SUMS/model).")
    finally:
        shutil.rmtree(convert_tmp, ignore_errors=True)


def _populate_pack(args, lock, pack, staging):
    """Fill a fresh pack dir: convert, ship runner/notices, write PACK.json, verify.

    Writes ONLY into ``pack`` (a temp sibling during a real build); the caller
    swaps it into place only after this returns without raising.
    """
    convert(args, lock, pack, staging)

    # Ship the offline runner and the notices.
    run_dir = pack / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).resolve().parent / "translate.py", run_dir / "translate.py")
    notices = pack / "NOTICES"
    notices.mkdir(parents=True, exist_ok=True)
    safe_publish_text(notices / "ATTRIBUTION.txt", attribution_text(lock))
    safe_publish_text(notices / "UPSTREAM-README.md", (pack.parent / ".opus-mt-cache" / "source" / "README.md").read_text(encoding="utf-8"))

    pack_json = {
        "schema": SCHEMA,
        "id": lock["id"],
        "repo": lock["repo"],
        "revision": lock["revision"],
        "model_type": lock["model_type"],
        "quantization": lock["quantization"],
        "direction": lock["direction"],
        "license": lock["license"],
        "source_files": lock["source_files"],
        "converter": lock["converter"],
        "files": canonical_inventory(lock),
        "wheels": lock["wheels"],
    }
    safe_publish_text(pack / "PACK.json", json.dumps(pack_json, indent=2) + "\n")

    for problem in pack_json_problems(pack, lock):
        fail(f"PACK.json does not match lock: {problem}")

    _finalize_pack(pack, lock)


def _remove_path(path):
    """Remove a file, symlink, or directory tree if it exists."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _leftover_backups(staging):
    """Sibling backup dirs left by a previously interrupted swap."""
    return sorted(p for p in staging.glob(f".{PACK_NAME}.bak-*"))


def _recover_leftover_backup(pack, staging):
    """Roll a leftover swap backup back into pack/ so an interrupted swap heals.

    An interruption between the two adjacent renames in _swap_into_place leaves
    the prior pack under a `.bak-<pid>` sibling with pack/ missing. Restore it so
    the next run self-heals and the prior pack is never stranded. If pack/ already
    exists the swap completed the second rename, so the leftover backup is stale
    and is simply removed (restoring it would clobber the freshly swapped pack).
    """
    for backup in _leftover_backups(staging):
        if pack.exists():
            _remove_path(backup)
            continue
        if backup.is_symlink():
            fail(f"refuse symlinked swap backup: {backup}")
        os.replace(backup, pack)


def _leftover_temp_packs(staging):
    """Sibling temp pack dirs left by a crash between temp-write and swap."""
    return sorted(p for p in staging.glob(f".{PACK_NAME}.tmp-*"))


def _recover_leftover_temp(pack, staging):
    """Reclaim an abandoned temp pack left by a crash before the swap.

    A crash after the temp pack is written but before _swap_into_place leaves a
    `.tmp-<pid>` sibling. That leftover can push free space under the build
    threshold and block every retry, so it is reclaimed at startup BEFORE the
    free-space check (mirroring _recover_leftover_backup). Only a temp pack we
    own is removed; a symlinked component is refused, never followed.
    """
    for tmp in _leftover_temp_packs(staging):
        if tmp.is_symlink():
            fail(f"refuse symlinked temp pack: {tmp}")
        _remove_path(tmp)


def _swap_into_place(pack, tmp_pack, staging):
    """Move tmp_pack into pack, preserving the previous pack on failure.

    A truly atomic directory exchange is not available in the stdlib, so the two
    renames (pack->backup, then temp->pack) are kept adjacent to minimize the
    window where pack/ is missing. The prior pack is moved to a sibling backup
    immediately before the temp is renamed into place, and the backup is removed
    only after the temp->pack rename succeeds; if that final rename fails the
    prior pack is restored. If the process is interrupted between the two renames,
    the next run's startup recovery (_recover_leftover_backup) rolls the backup
    back into pack/, so the prior pack is never stranded. Either way the temp is
    gone; on success only the new pack remains.
    """
    pid = os.getpid()
    backup = staging / f".{PACK_NAME}.bak-{pid}"
    had_prev = pack.exists()
    if had_prev:
        _remove_path(backup)
        os.replace(pack, backup)
        # Adjacent renames: minimize the window where pack/ is absent.
        try:
            os.replace(tmp_pack, pack)
        except OSError:
            if backup.exists() and not pack.exists():
                os.replace(backup, pack)
            raise
        _remove_path(backup)
    else:
        os.replace(tmp_pack, pack)


def build(args):
    lock = load_lock()
    staging = Path(args.staging)
    if not staging.is_absolute():
        staging = (Path.cwd() / staging)
    if args.verify_only:
        pack = staging / PACK_NAME
        if not pack.is_dir():
            fail(f"pack not found: {pack}")
        verify_pack(pack, lock)
        return
    staging = refuse_unsafe_staging(staging)
    # NOTE: this is a single-operator tool. Concurrent builds that share one
    # --staging directory are UNSUPPORTED (no lockfile): the temp/backup/swap
    # sibling scheme assumes one build at a time. Run builds serially.
    pack = staging / PACK_NAME
    refuse_unsafe_outputs(pack, lock)
    if args.dry_run:
        state = lock_state(lock)
        src_total = sum(f["bytes"] or 0 for f in lock["source_files"])
        build_total = sum(w["bytes"] for w in lock.get("converter", {}).get("build_wheels", []))
        runtime_total = sum(w["bytes"] for w in lock["wheels"])
        image = lock.get("converter", {}).get("image") or "<operator: pin image@digest>"
        print(f"Plan for {PACK_NAME} at revision {lock['revision']} (state={state}).")
        print(f"  source inputs: {len(lock['source_files'])}, {src_total} bytes")
        print(f"  build wheels: {len(lock.get('converter', {}).get('build_wheels', []))}, {build_total} bytes")
        print(f"  runtime wheels: {len(lock['wheels'])}, {runtime_total} bytes (published per target)")
        print(f"  converter image: {image}")
        print(f"  staging: {staging}")
        print("Dry run only; nothing downloaded, no docker run.")
        return
    if os.geteuid() == 0:
        fail("run as an unprivileged user")
    if args.reference_convert:
        reference_convert(args, lock, pack, staging)
        return
    if not args.yes:
        if not sys.stdin.isatty() or input("Build OPUS-MT EN->pt-BR translation pack? [y/N] ").strip().lower() != "y":
            fail("no approval; rerun with --yes")
    # Self-heal a swap interrupted on a previous run: restore a leftover backup
    # into pack/ (or drop a stale one) before building, so the prior pack is never
    # stranded under a .bak-<pid> sibling. This MUST run before the free-space
    # check below: an interrupted swap leaves both the backup and the temp pack on
    # disk, which can push free space under the threshold and otherwise fail every
    # retry on low space before the prior pack is ever restored (permanent stranding).
    _recover_leftover_backup(pack, staging)
    # Reclaim an abandoned temp pack (`.tmp-<pid>`) from a crash between the
    # temp-write and the swap BEFORE the free-space check: a leftover temp pack
    # can push free space below the threshold and block every retry.
    _recover_leftover_temp(pack, staging)

    free = shutil.disk_usage(staging if staging.exists() else Path.home()).free
    # Headroom: source inputs + ~1 GB build wheels + output + 5 GB slack.
    build_total = sum(w["bytes"] for w in lock.get("converter", {}).get("build_wheels", []))
    need = (sum(f["bytes"] or 0 for f in lock["source_files"])
            + build_total + 1_000_000_000 + 5_000_000_000)
    if free < need:
        fail(f"low free space: {free} < {need}; keep ~6 GB headroom")

    # Atomic rebuild: build into a temp sibling dir and swap into pack/ only
    # after _populate_pack (which ends in _finalize_pack/verify_pack) succeeds.
    # On any failure the previous pack (or none) is left intact and the temp is
    # cleaned up; a half-written pack is never exposed at pack/.
    tmp_pack = staging / f".{PACK_NAME}.tmp-{os.getpid()}"
    if tmp_pack.is_symlink():
        fail(f"refuse symlinked temp pack component: {tmp_pack}")
    if tmp_pack.exists():
        shutil.rmtree(tmp_pack)
    tmp_pack.mkdir(parents=True)
    refuse_unsafe_outputs(tmp_pack, lock)
    try:
        _populate_pack(args, lock, tmp_pack, staging)
        _swap_into_place(pack, tmp_pack, staging)
    finally:
        shutil.rmtree(tmp_pack, ignore_errors=True)

    print(f"Published {PACK_NAME} at {pack}.")
    print(f"To verify offline: python3 {Path(__file__).name} --staging '{staging}' --verify-only")


def _finalize_pack(pack, lock):
    """Write SHA256SUMS from the allowed inventory, then verify before publishing."""
    lines = []
    rels = set(canonical_allowed(lock))
    notices = pack / "NOTICES"
    if notices.is_dir():
        for path in sorted(notices.rglob("*")):
            if not path.is_file() or path.name.endswith(".part"):
                continue
            rels.add(path.relative_to(pack).as_posix())
    for rel in sorted(rels):
        if rel == "SHA256SUMS":
            continue
        path = _pack_path(pack, rel)
        if path.is_file():
            lines.append(f"{sha256_file(path)}  {rel}")
    safe_publish_text(pack / "SHA256SUMS", "\n".join(lines) + "\n")
    verify_pack(pack, lock)


def _safe_walk_files(root):
    """Yield regular files under root WITHOUT descending directory symlinks.

    A symlinked directory is refused (fail closed), never traversed, so an
    unlisted Python target dir reached through a symlink cannot be scanned.
    """
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames):
            if (Path(dirpath) / name).is_symlink():
                fail(f"refuse symlinked directory: {Path(dirpath) / name}")
        for name in filenames:
            yield Path(dirpath) / name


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

    for problem in pack_json_problems(pack, lock):
        print(f"PACK.JSON MISMATCH {problem}")
        problems += 1

    for rel, digest in recorded.items():
        path = _pack_path(pack, rel)
        if not path.is_file():
            print(f"MISSING {rel}")
            problems += 1
            continue
        if sha256_file(path) != digest:
            print(f"MISMATCH {rel}")
            problems += 1

    # The complete locked inventory with pinned size+digest, independent of sums.
    expected = {}
    for row in canonical_inventory(lock):
        rel = f"model/{row['name']}"
        expected[rel] = (row["bytes"], row["digest_kind"], row["digest"])
    for wheel in lock["wheels"]:
        for arch, py in wheel_target_dir(pack, wheel):
            rel = f"wheels/{arch}/{py}/{wheel['filename']}"
            expected[rel] = (wheel["bytes"], "sha256", wheel["sha256"])

    for rel in expected:
        if rel not in recorded:
            print(f"MISSING SHA256SUMS ROW {rel}")
            problems += 1

    for rel in FIXED_OUTPUT_FILES:
        if rel == "SHA256SUMS":
            continue
        if not (pack / rel).is_file():
            print(f"MISSING {rel}")
            problems += 1
        if rel not in recorded:
            print(f"MISSING SHA256SUMS ROW {rel}")
            problems += 1

    for rel, (size, kind, digest) in expected.items():
        if rel not in recorded:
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

    for path in sorted(_safe_walk_files(pack)):
        if not path.is_file():
            continue
        rel = path.relative_to(pack).as_posix()
        if is_allowed(rel, lock):
            continue
        print(f"EXTRA {rel}")
        problems += 1

    for rel in recorded:
        if not is_allowed(rel, lock):
            print(f"UNLISTED ALLOWED PATH {rel}")
            problems += 1

    for path in sorted(_safe_walk_files(pack)):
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
        f"License: {lock['license']['id']} (review: {lock['license']['review']})\n"
        f"Attribution chain: {chain}\n"
        "Modified: converted to CTranslate2 int8 by edge-llm.\n"
        "Attribution required: yes. The chain is not yet verified; do not\n"
        "promote this pack until the license review is complete.\n"
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--staging", required=True, help="staging directory (never the kit/USB/repo)")
    p.add_argument("--dry-run", action="store_true", help="show the plan without downloading")
    p.add_argument("--yes", action="store_true", help="approved unattended build")
    p.add_argument("--verify-only", action="store_true", help="offline checksum verification")
    p.add_argument("--reference-convert", action="store_true",
                   help="BOOTSTRAP only: convert once, print pins + comparator, never publish")
    args = p.parse_args()
    build(args)


if __name__ == "__main__":
    main()