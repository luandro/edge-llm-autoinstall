#!/usr/bin/env python3
"""Opt-in K11 GGUF + LoRA USB research pack. Laptop-only; no pip required."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
CATALOG = ROOT / "scripts/k11-models.tsv"
# Experimental groups are never part of "all": they must be named explicitly
# (issue #20 keeps Nanbeige4.3-3B gated until hardware evidence exists). One
# group per quantization, so only the selected weights are downloaded;
# "nanbeige" is shorthand for all three.
EXPERIMENTAL = {"nanbeige-q4", "nanbeige-q6", "nanbeige-q8"}
ALIASES = {"nanbeige": EXPERIMENTAL}
GROUPS = {"bonsai", "inkling", "qwen", "twil"} | EXPERIMENTAL
BASE = "https://huggingface.co"


def fail(message):
    raise SystemExit(f"[k11-usb] ERROR: {message}")


def get_json(url):
    for attempt in range(3):
        try:
            with urlopen(Request(url, headers={"User-Agent": "edge-llm-k11-usb/1"}), timeout=40) as r:
                return json.load(r)
        except (URLError, TimeoutError, ValueError):
            if attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))


def download(url, partial):
    # Hugging Face serves files through a redirect to content-addressed storage.
    # Keep .part until size, magic bytes and official LFS hash are checked.
    for attempt in range(3):
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": "edge-llm-k11-usb/1"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with urlopen(Request(url, headers=headers), timeout=90) as response:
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


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def manifest():
    rows = []
    for line in CATALOG.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        row = line.split("|")
        # 5 columns, or 8 with a pin: revision|sha256|bytes. A pinned row is
        # downloaded from that exact revision and must match the recorded
        # hash and size, so upstream changes fail closed instead of drifting.
        if len(row) not in (5, 8):
            fail(f"Invalid catalog entry {line}")
        group, repo, filename, kind, license_name = row[:5]
        pin = None
        if len(row) == 8:
            revision, sha, size = row[5:]
            if (not re.fullmatch(r"[0-9a-f]{40}", revision)
                    or not re.fullmatch(r"[0-9a-f]{64}", sha)
                    or not re.fullmatch(r"[1-9][0-9]*", size)):
                fail(f"Invalid pin in catalog entry {line}")
            pin = (revision, sha, int(size))
        if (group not in GROUPS or
                not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or
                not re.fullmatch(r"[A-Za-z0-9_.-]+", filename) or
                kind not in ("gguf", "lora", "template")):
            fail(f"Invalid/untrusted entry {line}")
        rows.append((group, repo, filename, kind, license_name))
        if pin:
            PINS[(repo, filename)] = pin
    return rows


# (repo, filename) -> (revision, sha256, bytes), filled by manifest().
PINS = {}


def usb_root(path):
    p = Path(path).expanduser().resolve(strict=True)
    for candidate in (p, p / "edge-llm-usb"):
        if (candidate / ".edge-llm-usb-v1").is_file():
            return candidate
    fail(f"Not a prepared USB kit: {path}; run prepare-usb.sh first")


def selection(text):
    if text == "all":
        return GROUPS - EXPERIMENTAL
    names = set()
    for name in text.split(","):
        names |= ALIASES.get(name, {name})
    if not names or not names.issubset(GROUPS) or "" in names:
        fail(f"Unknown K11 model selection: {text}")
    return names


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--usb", help="mounted preparation USB directory (existing kit)")
    p.add_argument("--models", default="all", help="all or bonsai,inkling,qwen,twil; experimental, never "
                   "in all: nanbeige-q4,nanbeige-q6,nanbeige-q8 or nanbeige")
    p.add_argument("--accept-noncommercial", action="store_true", help="acknowledge TwIL-8B license")
    p.add_argument("--yes", action="store_true", help="approved unattended download")
    p.add_argument("--dry-run", action="store_true", help="show selections without download")
    p.add_argument("--verify-only", action="store_true", help="offline checksum verification")
    args = p.parse_args()
    groups = selection(args.models)
    chosen = [item for item in manifest() if item[0] in groups]
    if "twil" in groups and not (args.accept_noncommercial or args.verify_only or args.dry_run):
        fail("TwIL-8B is NON-COMMERCIAL: use --accept-noncommercial or --models bonsai,inkling,qwen")
    print(f"Optional K11 models: {args.models}. Files: {len(chosen)}.")
    print("NO kernel/BIOS changes. Requires compatible llama.cpp runtime on target.")
    for group, repo, name, kind, lic in chosen:
        print(f"  {group:7s} {kind:8s} {repo}/{name} [{lic}]")
    if args.dry_run:
        print("Plan only. Full bundle can require ~70 GB additional free USB space.")
        return
    if not args.usb:
        fail("Provide --usb /mounted/prepared-USB")
    root = usb_root(args.usb)
    pack = root / "extras/k11"
    if not args.verify_only:
        if os.geteuid() == 0:
            fail("Run as an unprivileged user")
        if not os.access(root, os.W_OK):
            fail(f"USB is not writable: {root}")
        if not args.yes:
            if not sys.stdin.isatty() or input("Download model pack? [y/N] ").strip().lower() != "y":
                fail("No approval; rerun with --yes only if approved")
        (pack / "provenance").mkdir(parents=True, exist_ok=True)
    recorded = {}
    if (pack / "provenance/index.tsv").exists():
        for line in (pack / "provenance/index.tsv").read_text().splitlines():
            parts = line.split("|")
            if len(parts) == 7:
                recorded[(parts[0], parts[1], parts[3])] = line
    for group, repo, filename, kind, license_name in chosen:
        dest = pack / "models" / group / repo / filename
        lock = dest.with_name(filename + ".revision")
        check = dest.with_name(filename + ".sha256")
        if args.verify_only:
            if not (dest.is_file() and check.is_file() and lock.is_file()):
                fail(f"Missing pack file or lock: {dest}")
            if digest(dest) != check.read_text().strip():
                fail(f"SHA256 mismatch: {dest}")
            pin = PINS.get((repo, filename))
            if pin and (check.read_text().strip() != pin[1]
                        or lock.read_text().strip() != pin[0]):
                fail(f"File does not match the pinned revision/hash: {dest}")
            print(f"Verified: {filename}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        pin = PINS.get((repo, filename))
        if lock.is_file():
            revision = lock.read_text().strip()
            if pin and revision != pin[0]:
                fail(f"Revision lock {revision} differs from the pinned {pin[0]}: {lock}")
        elif pin:
            revision = pin[0]
            lock.write_text(revision + "\n")
        else:
            revision = get_json(f"{BASE}/api/models/{repo}")["sha"]
            if not re.fullmatch("[a-f0-9]{40}", revision):
                fail(f"Invalid Hugging Face revision for {repo}")
            lock.write_text(revision + "\n")
        if not re.fullmatch("[a-f0-9]{40}", revision):
            fail(f"Corrupt revision lock: {lock}")
        if dest.is_file() and check.is_file() and digest(dest) == check.read_text().strip():
            print(f"Cached and verified: {filename}")
        else:
            if dest.exists():
                fail(f"Corrupt file found: {dest}; inspect it before deleting or retrying")
            meta = get_json(f"{BASE}/api/models/{repo}/revision/{revision}?blobs=true")
            files = [s for s in meta["siblings"] if s["rfilename"] == filename]
            if len(files) != 1:
                fail(f"Exact file does not exist at locked revision: {repo}/{filename}")
            fileinfo = files[0]
            expected_bytes = fileinfo.get("size") or fileinfo.get("lfs", {}).get("size") or 0
            expected_hash = fileinfo.get("lfs", {}).get("sha256")
            if pin:
                if expected_hash != pin[1] or (expected_bytes and expected_bytes != pin[2]):
                    fail(f"Upstream metadata for {repo}/{filename} differs from the pin")
                expected_hash, expected_bytes = pin[1], pin[2]
            if expected_bytes and shutil.disk_usage(pack).free < expected_bytes + 5_000_000_000:
                fail(f"USB low on free space for {filename}; keep 5 GB headroom")
            tmp = dest.with_name(filename + ".part")
            print(f"Downloading: {repo}/{filename}")
            download(f"{BASE}/{repo}/resolve/{revision}/{filename}", tmp)
            if tmp.stat().st_size < 100 or (expected_bytes and tmp.stat().st_size != expected_bytes):
                fail(f"Size mismatch for {filename}")
            if kind != "template" and tmp.open("rb").read(4) != b"GGUF":
                fail(f"Invalid GGUF magic: {filename}")
            actual_hash = digest(tmp)
            if expected_hash and actual_hash != expected_hash:
                fail(f"HF LFS checksum mismatch for {filename}")
            tmp.rename(dest)
            check.write_text(actual_hash + "\n")
        sha = check.read_text().strip()
        if pin and sha != pin[1]:
            fail(f"Cached file does not match the pinned SHA256: {dest}")
        recorded[(group, repo, filename)] = "|".join([
            group, repo, revision, filename, sha, str(dest.stat().st_size), license_name
        ])
    if not args.verify_only:
        index = pack / "provenance/index.tsv"
        temp = index.with_name("index.tsv.part")
        temp.write_text("\n".join(recorded[k] for k in sorted(recorded)) + "\n")
        temp.replace(index)
        print(f"Prepared optional K11 research pack at {pack}.")
        print(f"To verify without internet: python3 scripts/k11_usb_pack.py --usb '{args.usb}' --models '{args.models}' --verify-only")
    else:
        print(f"Verified {len(chosen)} files offline.")


if __name__ == "__main__":
    main()
