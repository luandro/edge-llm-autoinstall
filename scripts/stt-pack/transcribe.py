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


def fail(message):
    raise SystemExit(f"[stt-transcribe] ERROR: {message}")


def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def verify_pack():
    sums = PACK / "SHA256SUMS"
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
    for rel, digest in recorded.items():
        path = PACK / rel
        # Refuse to read through a symlink that leaves the pack.
        if not path.is_file():
            fail(f"missing pack file: {rel}")
        resolved = path.resolve()
        if not resolved.is_relative_to(PACK):
            fail(f"pack file escapes the pack: {rel}")
        if sha256_file(path) != digest:
            fail(f"checksum mismatch: {rel}")
    # Reject any file on disk that the manifest does not record. SHA256SUMS
    # itself is the only expected unlisted file: wheels are unzipped into a
    # TemporaryDirectory outside the pack, so no .site dir is ever created here.
    for path in sorted(PACK.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(PACK).as_posix()
        if rel == "SHA256SUMS":
            continue
        if rel not in recorded:
            fail(f"extra file not in SHA256SUMS: {rel}")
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