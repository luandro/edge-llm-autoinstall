#!/usr/bin/env python3
"""Offline OPUS-MT EN->pt-BR runner shipped inside the pack as run/translate.py.

Verifies the pack's SHA256SUMS, unzips the pinned wheels with the standard
library (no pip on the target), forces Hugging Face offline, loads the INT8
CTranslate2 model from the local model directory, and translates English text to
pt-BR with the >>pob<< target token.

The verifier mirrors build_translation_pack.verify_pack: it reads ONLY PACK.json's
canonical role inventory (never the external lock). It never reaches the network:
a first-use Hugging Face download is impossible because huggingface_hub is not
shipped and offline mode is forced.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
import zipfile

PACK = Path(__file__).resolve().parent.parent
MODEL_DIR = PACK / "model"
WHEELS = PACK / "wheels"
# Keywords that a correct pt-BR translation of the synthetic sample should contain.
PT_KEYWORDS = ("reunião", "sexta", "nove")
TARGET_TOKEN = ">>pob<<"
# Any Marian target tag anywhere in a segment, e.g. >>por<<, >>pob<<, >>xxx<<.
# The runner refuses a user-supplied tag ANYWHERE before encoding, and rejects
# any tag remaining in the decoded output.
ANY_TAG = re.compile(r">>[^>]+<<")
# Fixed builder outputs that ship inside the pack besides the locked model/wheel
# inventory. Mirrors build_translation_pack.FIXED_OUTPUT_FILES/PREFIXES.
FIXED_OUTPUT_FILES = ("PACK.json", "SHA256SUMS", "run/translate.py",
                      "NOTICES/ATTRIBUTION.txt", "NOTICES/UPSTREAM-README.md")
FIXED_OUTPUT_PREFIXES = ("NOTICES/",)
WHEEL_ARCHES = ("x86_64", "aarch64")
WHEEL_PYTHONS = ("cp311", "cp312", "cp313")
# Fixed filename -> canonical role map. Required explicit role (mirrors builder).
MODEL_ROLE = {
    "model.bin": "model",
    "config.json": "model",
    "shared_vocabulary.json": "model",
    "source.spm": "source_spm",
    "target.spm": "target_spm",
}
# C11: hard SOURCE cap on encoded pieces per segment; SEPARATE model ceiling on
# the FINAL token sequence (target tag + pieces + EOS). Never truncate.
SOURCE_PIECE_CAP = 500
MODEL_TOKEN_CEILING = 512
BATCH_MAX = 32


def fail(message):
    raise SystemExit(f"[translation-translate] ERROR: {message}")


def _pack_path(pack, rel):
    """Resolve a pack-relative entry, rejecting before any content access."""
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
    if data.get("schema") != "edge-llm-translation-pack/1":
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
    """Return the set of wheel filenames listed more than once."""
    seen = set()
    dups = set()
    for w in wheels:
        fn = w.get("filename")
        if fn in seen:
            dups.add(fn)
        seen.add(fn)
    return dups


def model_inventory_problems(rows):
    """Validate the canonical role inventory shape (B5b): five unique names,
    required role, fixed filename->role map. Mirrors the builder."""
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


def verify_pack():
    pack = PACK.resolve()
    pack_json = load_pack_json(pack)
    for fn in sorted(wheel_filename_duplicates(pack_json.get("wheels", []))):
        fail(f"pack.json lists wheel {fn} more than once")
    # B5 parity: role required, five-name set + fixed spm mapping, no dup rows.
    files = pack_json.get("files", [])
    problems = files_row_problems(files) + model_inventory_problems(files)
    if problems:
        fail("; ".join(problems))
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
    #    match its digest.
    for rel, digest in recorded.items():
        path = _pack_path(pack, rel)
        if not path.is_file():
            fail(f"missing pack file: {rel}")
        if sha256_file(path) != digest:
            fail(f"checksum mismatch: {rel}")

    # 2) The complete canonical inventory with pinned size+digest, independent
    #    of SHA256SUMS. The runner trusts PACK.json's role inventory only.
    expected = {}
    for entry in pack_json.get("files", []):
        rel = f"model/{entry['name']}"
        expected[rel] = (entry["bytes"], entry.get("digest_kind", "sha256"), entry["digest"])
    for wheel in pack_json.get("wheels", []):
        for arch, py in wheel_target_dir(wheel):
            rel = f"wheels/{arch}/{py}/{wheel['filename']}"
            expected[rel] = (wheel["bytes"], "sha256", wheel["sha256"])
    for rel, (size, kind, digest) in expected.items():
        if rel not in recorded:
            fail(f"missing SHA256SUMS row: {rel}")
        path = _pack_path(pack, rel)
        if not path.is_file():
            fail(f"missing pack file: {rel}")
        if path.stat().st_size != size:
            fail(f"size mismatch: {rel}")
        actual = sha256_file(path) if kind == "sha256" else git_blob_sha1(path)
        if actual != digest:
            fail(f"checksum mismatch: {rel}")

    # 2b) The fixed runtime outputs must exist AND carry a checksum row.
    for rel in FIXED_OUTPUT_FILES:
        if rel == "SHA256SUMS":
            continue
        if not (pack / rel).is_file():
            fail(f"missing pack file: {rel}")
        if rel not in recorded:
            fail(f"missing SHA256SUMS row: {rel}")

    # 3) Reject any file on disk that is neither locked inventory nor a fixed
    #    builder output.
    for path in sorted(_safe_walk_files(pack)):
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
    for path in sorted(_safe_walk_files(pack)):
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


def unzip_wheels(arch, py, dest, wheels):
    """Extract ONLY the verified-inventory wheels for arch/py (never a glob).

    The pack was verified against PACK.json before this runs, so the wheel set
    is exactly the pinned inventory. A symlinked wheel dir or wheel file is
    refused, never followed, so an unlisted Python target dir cannot slip in.
    """
    src = WHEELS / arch / py
    if src.is_symlink() or not src.is_dir():
        fail(f"no wheels for {arch}/{py}: {src}")
    expected = [w["filename"] for w in wheels
                if (arch, py) in wheel_target_dir(w)]
    for name in sorted(expected):
        wheel = src / name
        if wheel.is_symlink() or not wheel.is_file():
            fail(f"missing or symlinked wheel: {wheel}")
        with zipfile.ZipFile(wheel) as zf:
            for member in zf.namelist():
                pure = Path(member)
                if pure.is_absolute() or ".." in pure.parts:
                    fail(f"unsafe path in wheel {wheel.name}: {member}")
            zf.extractall(dest)


def _assert_vocab_has_target():
    """Fail closed at startup unless shared_vocabulary.json contains >>pob<<."""
    vocab_path = _pack_path(PACK, "model/shared_vocabulary.json")
    try:
        vocab = json.loads(vocab_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        fail(f"cannot parse shared_vocabulary.json: {exc}")
    tokens = vocab if isinstance(vocab, list) else vocab.get("vocab", vocab)
    if isinstance(tokens, dict):
        names = set(tokens)
    else:
        names = {t if isinstance(t, str) else t.get("token", "") for t in tokens}
    if TARGET_TOKEN not in names:
        fail(f"shared_vocabulary.json is missing the target token {TARGET_TOKEN}")


def _encode(segment, sp):
    """Encode a TRIMMED segment, refusing ANY Marian target tag before encoding.

    The tag may appear anywhere in the segment (not only as a prefix): a hidden
    >>por<< mid-sentence must be refused just like a leading one.
    """
    text = segment.strip()
    if ANY_TAG.search(text):
        fail(f"refuse user-supplied target tag in segment: {text!r}")
    pieces = sp.encode(text, out_type=str)
    if len(pieces) > SOURCE_PIECE_CAP:
        fail(f"source segment exceeds the {SOURCE_PIECE_CAP}-piece cap ({len(pieces)})")
    return pieces


def _translate_batch(translator, src_sp, tgt_sp, batch):
    """Encode a batch -> one >>pob<< + pieces + </s> each -> translate_batch once.

    CTranslate2's ``translate_batch`` returns a LIST of ``TranslationResult``
    objects (not dicts); the best beam's target token strings are
    ``result.hypotheses[0]``. Decoding MUST use the TARGET sentencepiece model
    (``tgt_sp``), never the source one. ``max_decoding_length`` is pinned to the
    model ceiling so long outputs are never silently truncated; a result that
    reaches the ceiling is treated as a likely truncation and fails closed.
    """
    finals = []
    for segment in batch:
        pieces = _encode(segment, src_sp)
        final = [TARGET_TOKEN] + pieces + ["</s>"]
        if len(final) > MODEL_TOKEN_CEILING:
            fail(f"final token sequence {len(final)} exceeds the {MODEL_TOKEN_CEILING} ceiling")
        finals.append(final)
    results = translator.translate_batch(
        finals, beam_size=4, max_input_length=0, max_decoding_length=MODEL_TOKEN_CEILING)
    decoded_batch = []
    for result in results:
        target_tokens = result.hypotheses[0]
        decoded = tgt_sp.decode(target_tokens)
        if len(target_tokens) >= MODEL_TOKEN_CEILING:
            fail(f"decoded target reached the {MODEL_TOKEN_CEILING}-token ceiling; "
                 "treating as truncated (fail closed)")
        if ANY_TAG.search(decoded):
            fail(f"refuse output still carrying a target tag: {decoded!r}")
        decoded_batch.append(decoded)
    return decoded_batch


def _translate_segment(translator, src_sp, tgt_sp, segment):
    """Single-segment convenience wrapper around the batched path."""
    return _translate_batch(translator, src_sp, tgt_sp, [segment])[0]


def _split_segments(text):
    """Naive splitter: one non-empty trimmed line per segment (fails loud, no truncate)."""
    return [line for line in (raw.strip() for raw in text.splitlines()) if line]


def _batches(segments, size=BATCH_MAX):
    """Yield consecutive bounded batches of <= size segments (never truncate)."""
    for start in range(0, len(segments), size):
        yield segments[start:start + size]


def translate_text(text, threads):
    _assert_vocab_has_target()
    import ctranslate2  # noqa: E402  (import after sys.path is set)
    import sentencepiece  # noqa: E402

    src_sp = sentencepiece.SentencePieceProcessor()
    src_sp.Load(os.path.join(str(MODEL_DIR), "source.spm"))
    tgt_sp = sentencepiece.SentencePieceProcessor()
    tgt_sp.Load(os.path.join(str(MODEL_DIR), "target.spm"))
    translator = ctranslate2.Translator(
        str(MODEL_DIR), device="cpu", compute_type="int8", intra_threads=threads)

    segments = _split_segments(text)
    outputs = []
    # Bounded batches of <= BATCH_MAX segments translated together; never
    # truncate a segment (C11). Encode with the SOURCE spm, decode with TARGET.
    for batch in _batches(segments):
        outputs.extend(_translate_batch(translator, src_sp, tgt_sp, batch))
    return outputs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--text", help="English text to translate")
    src.add_argument("--text-file", help="file of English segments (one per line)")
    p.add_argument("--threads", type=int, default=max(1, (os.cpu_count() or 2)), help="intra-op threads")
    p.add_argument("--expect-pt", action="store_true", help="exit nonzero unless PT keywords appear")
    p.add_argument("--en-line", action="store_true",
                   help="translate exactly one EN: line from the file (rehearsal)")
    args = p.parse_args()

    count = verify_pack()
    print(f"Verified {count} pack files.")

    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"

    if args.text is not None:
        text = args.text
    else:
        raw = Path(args.text_file).read_text(encoding="utf-8")
        if args.en_line:
            en_lines = [ln for ln in raw.splitlines() if ln.strip().startswith("EN:")]
            if len(en_lines) != 1:
                fail(f"expected exactly one nonempty EN: line, found {len(en_lines)}")
            text = en_lines[0].split("EN:", 1)[1].strip()
        else:
            text = raw

    arch, py = target_dir()
    # Re-load the already-verified PACK.json to drive extraction from the pinned
    # inventory only (never a directory glob).
    wheels = load_pack_json(PACK).get("wheels", [])
    with tempfile.TemporaryDirectory(prefix="translation-site-") as tmp:
        site = Path(tmp)
        unzip_wheels(arch, py, site, wheels)
        sys.path.insert(0, str(site))
        outputs = translate_text(text, args.threads)

    for line in outputs:
        print(line)

    if args.expect_pt:
        joined = " ".join(outputs).lower()
        ok = all(word in joined for word in PT_KEYWORDS)
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())