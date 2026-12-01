#!/usr/bin/env python3
"""Offline Parakeet STT runner shipped inside the pack as run/transcribe.py.

Verifies the pack's SHA256SUMS, unzips the pinned wheels with the standard
library (no pip on the target), forces Hugging Face offline, loads the INT8
model from the local model directory, and transcribes a WAV file.

With --expect-pt it prints PASS/FAIL based on Portuguese keywords found in the
transcript. It never reaches the network: a first-use Hugging Face download is
impossible because huggingface_hub is not shipped and offline mode is forced.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import zipfile

PACK = Path(__file__).resolve().parent.parent
MODEL_DIR = PACK / "model"
WHEELS = PACK / "wheels"
# Keywords that a correct PT-BR transcript of the synthetic sample should contain.
PT_KEYWORDS = ("reunião", "sexta", "nove")
# Fixed builder outputs that ship inside the pack besides the locked model/wheel
# inventory. Mirrors build_parakeet_pack.FIXED_OUTPUT_FILES/PREFIXES so the
# shipped verifier and the builder's --verify-only agree exactly.
FIXED_OUTPUT_FILES = ("PACK.json", "SHA256SUMS", "run/transcribe.py", "NOTICES/ATTRIBUTION.txt")
FIXED_OUTPUT_PREFIXES = ("NOTICES/",)
WHEEL_ARCHES = ("x86_64", "aarch64")
WHEEL_PYTHONS = ("cp311", "cp312", "cp313")


def fail(message):
    raise SystemExit(f"[stt-transcribe] ERROR: {message}")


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


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def git_blob_sha1(path):
    # A non-LFS Hugging Face file is a git blob: sha1("blob <size>\\0" + bytes).
    h = hashlib.sha1()
    h.update(f"blob {path.stat().st_size}\0".encode())
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def wheel_target_dir(wheel):
    arch = wheel["arch"] if wheel["arch"] != "any" else None
    py = wheel["python"] if wheel["python"] != "py3" else None
    arches = [arch] if arch else list(WHEEL_ARCHES)
    pythons = [py] if py else list(WHEEL_PYTHONS)
    return [(a, p) for a in arches for p in pythons]


def load_pack_json(pack):
    path = _pack_path(pack, "PACK.json")
    if not path.is_file():
        fail(f"missing {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"cannot parse {path}: {exc}")
    if data.get("schema") != "edge-llm-stt-pack/1":
        fail(f"unexpected PACK.json schema {data.get('schema')!r}")
    return data


def locked_paths(pack_json):
    """Canonical locked inventory: model files plus every published wheel copy."""
    paths = set()
    for entry in pack_json.get("files", []):
        paths.add(f"model/{entry['name']}")
    for wheel in pack_json.get("wheels", []):
        for arch, py in wheel_target_dir(wheel):
            paths.add(f"wheels/{arch}/{py}/{wheel['filename']}")
    return paths


def is_allowed(rel, allowed):
    return rel in allowed or any(rel.startswith(p) for p in FIXED_OUTPUT_PREFIXES)


def wheel_filename_duplicates(wheels):
    """Return the set of wheel filenames listed more than once.

    Mirrors build_parakeet_pack._wheel_filename_duplicates: a PACK.json that
    lists the same wheel filename twice (even for another target or digest)
    must be rejected before the inventory is normalized, so the shipped runner
    and the builder agree on the same canonical set.
    """
    seen = set()
    dups = set()
    for w in wheels:
        fn = w.get("filename")
        if fn in seen:
            dups.add(fn)
        seen.add(fn)
    return dups


def verify_pack():
    pack = PACK.resolve()
    pack_json = load_pack_json(pack)
    # Reject duplicate wheel filenames before deriving the allowed set: a
    # repeated filename (even for another target) would otherwise collapse in
    # the builder's filename-keyed normalization while the runner expands every
    # row, so the two verifiers must fail closed here in lockstep.
    for fn in sorted(wheel_filename_duplicates(pack_json.get("wheels", []))):
        fail(f"pack.json lists wheel {fn} more than once")
    allowed = locked_paths(pack_json) | set(FIXED_OUTPUT_FILES)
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

    # 1) Every file listed in SHA256SUMS must exist, stay inside the pack, and
    #    match its digest. The path guard rejects absolute/parent-traversal and
    #    off-pack (symlink-escaped) entries before the file is read or hashed.
    for rel, digest in recorded.items():
        path = _pack_path(pack, rel)
        if not path.is_file():
            fail(f"missing pack file: {rel}")
        if sha256_file(path) != digest:
            fail(f"checksum mismatch: {rel}")

    # 2) The complete locked inventory must be present with its pinned size and
    #    digest, independent of SHA256SUMS: LFS files use sha256, non-LFS files
    #    use the git-blob sha1, and every published wheel copy uses its sha256.
    #    This mirrors the builder so a pack that passes one passes the other.
    expected = {}
    for entry in pack_json.get("files", []):
        rel = f"model/{entry['name']}"
        if entry.get("lfs"):
            expected[rel] = (entry["bytes"], "sha256", entry["sha256"])
        else:
            expected[rel] = (entry["bytes"], "gitblob", entry["git_blob_sha1"])
    for wheel in pack_json.get("wheels", []):
        for arch, py in wheel_target_dir(wheel):
            rel = f"wheels/{arch}/{py}/{wheel['filename']}"
            expected[rel] = (wheel["bytes"], "sha256", wheel["sha256"])
    for rel, (size, kind, digest) in expected.items():
        if rel not in recorded:
            # Never stat/hash a locked file that has no checksum row.
            fail(f"missing SHA256SUMS row: {rel}")
        path = _pack_path(pack, rel)
        if not path.is_file():
            fail(f"missing pack file: {rel}")
        if path.stat().st_size != size:
            fail(f"size mismatch: {rel}")
        actual = sha256_file(path) if kind == "sha256" else git_blob_sha1(path)
        if actual != digest:
            fail(f"checksum mismatch: {rel}")

    # 2b) The fixed runtime outputs (PACK.json, run/transcribe.py,
    #     NOTICES/ATTRIBUTION.txt) must exist AND carry a checksum row
    #     independently of what rglob discovers. A symlinked run/ would let
    #     is_file() follow the link (existence passes) while rglob skips the
    #     symlinked dir (the missing row is never caught), so require every
    #     fixed output present AND `rel in recorded` here. Mirrors the builder.
    for rel in FIXED_OUTPUT_FILES:
        if rel == "SHA256SUMS":
            continue
        if not (pack / rel).is_file():
            fail(f"missing pack file: {rel}")
        if rel not in recorded:
            fail(f"missing SHA256SUMS row: {rel}")

    # 3) Reject any file on disk that is neither locked inventory nor a fixed
    #    builder output. The allowed set is derived from PACK.json and the fixed
    #    files, never from SHA256SUMS, so an extra file cannot be smuggled in by
    #    adding its digest to the manifest.
    for path in sorted(pack.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(pack).as_posix()
        if is_allowed(rel, allowed):
            continue
        fail(f"extra file not allowed: {rel}")

    # 4) SHA256SUMS may list only canonical allowed paths.
    for rel in recorded:
        if not is_allowed(rel, allowed):
            fail(f"unlisted allowed path: {rel}")

    # 5) Every present allowed file except SHA256SUMS itself must carry a row.
    #    Dropping the row for a fixed output (PACK.json, run/transcribe.py, a
    #    NOTICES file) fails closed, mirroring the builder exactly.
    for path in sorted(pack.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(pack).as_posix()
        if rel == "SHA256SUMS" or not is_allowed(rel, allowed):
            continue
        if rel not in recorded:
            fail(f"missing SHA256SUMS row: {rel}")
    return len(recorded)


def target_dir():
    machine = platform.machine().lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
    py = f"cp{sys.version_info.major}{sys.version_info.minor}"
    return arch, py


def unzip_wheels(arch, py, dest):
    src = WHEELS / arch / py
    if not src.is_dir():
        fail(f"no wheels for {arch}/{py}: {src}")
    for wheel in sorted(src.glob("*.whl")):
        with zipfile.ZipFile(wheel) as zf:
            for member in zf.namelist():
                # Reject absolute or parent-escaping paths inside a wheel.
                pure = Path(member)
                if pure.is_absolute() or ".." in pure.parts:
                    fail(f"unsafe path in wheel {wheel.name}: {member}")
            zf.extractall(dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("wav", help="path to a 16 kHz mono PCM WAV file")
    p.add_argument("--expect-pt", action="store_true", help="print PASS/FAIL on PT keywords")
    args = p.parse_args()

    count = verify_pack()
    print(f"Verified {count} pack files.")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"

    arch, py = target_dir()
    # Scope extraction AND inference to a TemporaryDirectory so the unzipped
    # wheels are always removed, including on failure (matters on RAM-backed
    # /tmp on a Pi).
    with tempfile.TemporaryDirectory(prefix="stt-site-") as tmp:
        site = Path(tmp)
        unzip_wheels(arch, py, site)
        sys.path.insert(0, str(site))

        import onnx_asr  # noqa: E402  (import after sys.path is set)

        model = onnx_asr.load_model("nemo-conformer-tdt", MODEL_DIR, quantization="int8")
        text = model.recognize(args.wav)
    print(text)

    if args.expect_pt:
        low = text.lower()
        ok = all(word in low for word in PT_KEYWORDS)
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())