#!/usr/bin/env python3
"""Read-only checker for the edge-llm offline artifact manifest.

Schema: edge-llm-artifacts/1 (scripts/usb-build/artifacts.json).

Subcommands:
  validate            Check schema, allowed values and path safety, including
                      the optional top-level `candidates` research array (which
                      is never on the kit and never enters a total). A bundle
                      directory belongs to one artifact: two artifacts must
                      not place their file in the same directory, because its
                      single SHA256SUMS would have to match two
                      bundle_files lists.
  tsv                 Print the legacy models.tsv rows from the manifest.
  v2-rows             Print profile|repo|filename|arch_csv rows for the v2
                      consumers. Reads the manifest when it is present; falls
                      back to models.tsv only when the manifest path is absent.
                      An existing but unreadable or invalid manifest fails
                      closed (nonzero, empty stdout) and never falls back.
  plan                Deduped byte totals per architecture and per pack, plus
                      null/unlocked items and license-review-pending items, and
                      a trailing list of research candidates (not on kit,
                      excluded from all totals).
  verify-kit <kit>    Read-only verification of a prepared kit tree.
                      --full-hash also hashes each present file.
  inventory <kit>     Print a Markdown inventory of the kit to stdout: kit
                      revision, manifest schema, one table per architecture
                      with the declared and the on-disk values, deduped byte
                      totals, missing/mismatched/unlocked counts and a delta
                      note. Writes nothing, inside the kit or elsewhere.
  device-profiles     Validate scripts/usb-build/device-profiles.json against
    validate          the manifest: every referenced id exists, every artifact
                      is locked (non-null revision/sha256/bytes) regardless of
                      role, the five required roles are non-empty, no unknown
                      keys/duplicate ids/cross-role kind mismatches, and each
                      non-standalone adapter lists its dependencies in the same
                      role. Each device's arch matches its artifacts' arches,
                      context>=64000. Fails closed with clear messages.
  device-plan         Print the deduplicated byte total and resolved id list
    --device <id>     for one device profile. No network.

Offline only: no network, no credential, no writes. verify-kit refuses to
write anything inside the kit and never follows a symlink out of the tree.
inventory prints to stdout only; the caller redirects it to a file.
"""
import argparse
import datetime
import errno
import hashlib
import json
import os
import pathlib
import re
import stat
import sys
import urllib.parse

SCHEMA = "edge-llm-artifacts/1"
PACKS = ("core", "optional", "research")
ARCHES = ("aarch64", "x86_64")
# Used with fullmatch() only. With match() or search(), '$' also matches in
# front of a trailing newline, and verify-kit then compared the whole string.
HEX64 = re.compile(r"[0-9a-f]{64}")
# Keys whose name looks like a credential are rejected anywhere in the tree.
SECRET_KEY = re.compile(r"(?i)(api[_-]?key|secret|password|passwd|token|credential|private[_-]?key)")
# Files whose name alone would look like a secret.
SECRET_FILE = re.compile(r"(?i)(\.env$|\.pem$|id_rsa|secret|credential|\.key$)")
# Everything a reader of the legacy tsv rows can take for the end of a column
# or a row: the C0 and C1 control characters and the Unicode line separators.
CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029|]")
# Research candidates: the optional top-level "candidates" array. They are not
# on the kit and never enter any total. These enums and the forbidden-key list
# keep a candidate from looking like a present artifact.
CANDIDATE_ROLES = ("llm", "stt", "vad", "translation", "summarization")
CANDIDATE_HOSTS = ("huggingface", "github")
CANDIDATE_TARGETS = ("pi5-4gb", "nuc-n95", "k11")
CANDIDATE_STATUSES = ("candidate", "research-only")
EVIDENCE_KINDS = ("upstream-metadata", "publisher-claim", "independent-measurement",
                  "laptop-measurement", "target-measurement", "estimate")
# Keys that would make a candidate look present on the kit or in a pack.
CANDIDATE_FORBIDDEN_KEYS = ("kit_path", "bundle_files", "pack", "profiles",
                            "standalone_load", "dependencies", "fallback")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

# Device profiles (scripts/usb-build/device-profiles.json), schema
# edge-device-profiles/1. A profile refers to artifact ids by role. The LLM
# roles must resolve to locked artifacts (non-null revision/sha256/bytes) or
# to an explicitly research-only candidate; the STT and decision roles may
# also name a candidate. These enums keep a profile schema-simple and
# validate-able.
PROFILES_SCHEMA = "edge-device-profiles/1"
DEVICE_ROLES = ("primary_llm", "alt_llm_a", "alt_llm_b", "stt_primary",
                "stt_alt", "decision_tier0_1", "tier2_llm")
LLM_ROLES = ("primary_llm", "alt_llm_a", "alt_llm_b", "tier2_llm")
STT_ROLES = ("stt_primary", "stt_alt")
# The five roles that must name at least one id; decision_tier0_1 and tier2_llm
# may be empty (no resident router on D1, Tier 2 off until an eval shows a gain).
DEVICE_REQUIRED_ROLES = ("primary_llm", "alt_llm_a", "alt_llm_b",
                         "stt_primary", "stt_alt")
# Unknown keys are rejected, never silently ignored, on these three objects.
PROFILE_ROOT_KEYS = ("schema", "generated", "note", "devices")
DEVICE_KEYS = ("arch", "ram_min_gb", "accel", "context", "swap",
               "stt_chunk_seconds_max", "tts", "telegram_toolset", "roles",
               "notes", "target_unverified")
DEVICE_ARCHES = ("aarch64", "x86_64")
DEVICE_ACCELS = ("cpu", "vulkan")
DEVICE_MIN_CONTEXT = 64000
DEVICE_MAX_STT_CHUNK_S = 28


class ManifestError(Exception):
    """A real failure that must make the command exit non-zero."""


def _fail(msg):
    raise ManifestError(msg)


def load_manifest(path):
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        _fail(f"cannot read manifest {path}: {exc}")
    except UnicodeDecodeError as exc:
        # Raised by read_text() before there is any JSON to parse. It is a
        # ValueError, which main() does not catch either.
        _fail(f"manifest is not valid UTF-8: {exc}")
    except json.JSONDecodeError as exc:
        _fail(f"manifest is not valid JSON: {exc}")
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        _fail(f"manifest schema must be {SCHEMA!r}")
    return data


def _walk_secret_keys(node, where="$"):
    """Yield (path, key) for every mapping key that looks like a secret."""
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and SECRET_KEY.search(key):
                yield where, key
            yield from _walk_secret_keys(value, f"{where}.{key}")
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            yield from _walk_secret_keys(value, f"{where}[{idx}]")


def _check_encodable(value, where):
    # JSON accepts a lone surrogate such as "\ud800". It passes every other
    # check, then os.stat() or print() raises UnicodeEncodeError, which
    # main() does not catch.
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        _fail(f"{where}: lone surrogates are not allowed: {value!r}")


def _walk_strings(node, where="$"):
    """Yield (path, string) for every string in the tree, object keys included."""
    if isinstance(node, str):
        yield where, node
    elif isinstance(node, dict):
        for key, value in node.items():
            # Yielded before the paths that would embed it unchecked.
            yield f"{where} key", key
            yield from _walk_strings(value, f"{where}.{key}")
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            yield from _walk_strings(value, f"{where}[{idx}]")


def _check_no_control(value, where):
    # tsv prints the value inside a row, where a tab adds a column and a
    # newline a row. NUL is checked first by the callers and keeps its message.
    if CONTROL_CHAR.search(value):
        _fail(f"{where}: control characters are not allowed: {value!r}")


def _check_relpath(value, where):
    if not isinstance(value, str) or not value:
        _fail(f"{where}: expected a non-empty string path")
    if value.startswith("/") or value.startswith("~") or (len(value) > 1 and value[1] == ":"):
        _fail(f"{where}: absolute paths are not allowed: {value!r}")
    if "\\" in value:
        _fail(f"{where}: backslashes are not allowed: {value!r}")
    if "\x00" in value:
        _fail(f"{where}: NUL bytes are not allowed: {value!r}")
    _check_no_control(value, where)
    _check_encodable(value, where)
    # Split on the raw separator so '.' and '..' segments are caught before
    # PurePosixPath normalises them away.
    for part in value.split("/"):
        if part == "":
            _fail(f"{where}: empty path segment: {value!r}")
        if part in (".", ".."):
            _fail(f"{where}: {part!r} segment is not allowed: {value!r}")
    if SECRET_FILE.search(value):
        _fail(f"{where}: secret-like path is not allowed: {value!r}")
    return value


def _check_bare_filename(value, where):
    """A single path component: no separators, no '.'/'..', no braces, not secret-like."""
    if not isinstance(value, str) or not value:
        _fail(f"{where}: expected a non-empty bare filename")
    if value in (".", ".."):
        _fail(f"{where}: {value!r} is not a valid filename")
    if "/" in value or "\\" in value:
        _fail(f"{where}: separators are not allowed in a bare filename: {value!r}")
    if value.startswith("~") or (len(value) > 1 and value[1] == ":"):
        _fail(f"{where}: absolute paths are not allowed: {value!r}")
    if "\x00" in value:
        _fail(f"{where}: NUL bytes are not allowed: {value!r}")
    _check_no_control(value, where)
    _check_encodable(value, where)
    # verify-kit expands {arch} in kit_path only. A filename or bundle file
    # holding it is looked for under one name and stat'ed under another.
    if "{" in value or "}" in value:
        _fail(f"{where}: braces are not allowed in a bare filename: {value!r}")
    if SECRET_FILE.search(value):
        _fail(f"{where}: secret-like filename is not allowed: {value!r}")
    return value


def _uncovered_arches(art, target):
    """Architectures art needs that a dependency or fallback does not provide."""
    return ",".join(a for a in ARCHES
                    if a in art["architectures"] and a not in target["architectures"])


def _require(cond, where):
    if not cond:
        _fail(f"{where}: invalid value")


def _check_candidate_evidence_ref(value, where):
    """A candidate evidence ref: an http(s) URL or a safe repo-relative path.

    A URL is kept as written (control characters are already rejected); any
    other value is a repo path and must be relative and safe, exactly like an
    artifact evidence ref.
    """
    if not isinstance(value, str) or not value:
        _fail(f"{where}: expected a non-empty evidence ref")
    _check_no_control(value, where)
    _check_encodable(value, where)
    if value.startswith("http://") or value.startswith("https://"):
        if any(ch.isspace() for ch in value):
            _fail(f"{where}: whitespace is not allowed in an evidence URL: {value!r}")
        # A URL with no host ("https://") is not an evidence reference: there is
        # nothing to resolve. Parse it and require a non-empty valid host.
        try:
            host = urllib.parse.urlparse(value).hostname
        except ValueError:
            _fail(f"{where}: invalid evidence URL: {value!r}")
        if not host:
            _fail(f"{where}: evidence URL must have a non-empty host: {value!r}")
        return value
    return _check_relpath(value, where)


def validate_candidates(data, artifacts):
    """Validate the optional top-level candidates array. Raises ManifestError.

    Candidates are research entries that are not on the kit and never enter a
    total. They must never look present: the kit/pack fields are forbidden, the
    lock fields must be present and null, and an id may not collide with an
    artifact or another candidate. A candidate's fallback_artifact names an
    artifact and its complements names another candidate.
    """
    cand_list = data.get("candidates")
    if cand_list is None:
        return
    _require(isinstance(cand_list, list), "candidates: must be a list when present")
    artifact_ids = {art["id"] for art in artifacts}
    seen_ids = set()
    by_id = {}
    for idx, cand in enumerate(cand_list):
        where = f"candidates[{idx}]"
        _require(isinstance(cand, dict), f"{where}: must be an object")
        cid = cand.get("id")
        _require(isinstance(cid, str) and re.match(r"^[a-z0-9][a-z0-9-]*$", cid or ""),
                 f"{where}.id: invalid id {cid!r}")
        _check_no_control(cid, f"{where}.id")
        _require(cid not in artifact_ids,
                 f"{where}.id: duplicate id {cid!r} already used by an artifact")
        _require(cid not in seen_ids, f"{where}.id: duplicate candidate id {cid!r}")
        seen_ids.add(cid)
        by_id[cid] = cand
        _require(isinstance(cand.get("repo"), str) and cand.get("repo"),
                 f"{where}.repo: must be a non-empty string")
        _check_relpath(cand["repo"], f"{where}.repo")
        # base_repo is an optional pointer at the upstream project this entry
        # was derived from; it is a repo path, never a kit location.
        if cand.get("base_repo") is not None:
            _require(isinstance(cand["base_repo"], str) and cand["base_repo"],
                     f"{where}.base_repo: must be a non-empty string")
            _check_relpath(cand["base_repo"], f"{where}.base_repo")
        _require(cand.get("role") in CANDIDATE_ROLES,
                 f"{where}.role: must be one of {CANDIDATE_ROLES}")
        _require(cand.get("host") in CANDIDATE_HOSTS,
                 f"{where}.host: must be one of {CANDIDATE_HOSTS}")
        targets = cand.get("targets")
        _require(isinstance(targets, list) and targets
                 and all(t in CANDIDATE_TARGETS for t in targets),
                 f"{where}.targets: must be a non-empty subset of {CANDIDATE_TARGETS}")
        _require(cand.get("status") in CANDIDATE_STATUSES,
                 f"{where}.status: must be one of {CANDIDATE_STATUSES}")
        _require(cand.get("proposed_pack") in PACKS,
                 f"{where}.proposed_pack: must be one of {PACKS}")
        for key in CANDIDATE_FORBIDDEN_KEYS:
            _require(key not in cand,
                     f"{where}: forbidden key {key!r} is not allowed on a candidate")
        # The lock fields stay unrecorded until a fetch: present and null.
        for field in ("revision", "sha256", "bytes"):
            _require(field in cand, f"{where}.{field}: must be present and null")
            _require(cand[field] is None, f"{where}.{field}: must be null on a candidate")
        license_ = cand.get("license")
        _require(isinstance(license_, dict), f"{where}.license: must be an object")
        _require(isinstance(license_.get("id"), str) and license_["id"],
                 f"{where}.license.id: must be a non-empty string")
        # plan prints the license id in a trailing row; a newline in it would
        # forge an extra output line. Reject control characters up front.
        _check_no_control(license_["id"], f"{where}.license.id")
        _check_encodable(license_["id"], f"{where}.license.id")
        _require(license_.get("review") in ("verified", "pending"),
                 f"{where}.license.review: must be 'verified' or 'pending'")
        _require(isinstance(license_.get("attribution_required"), bool),
                 f"{where}.license.attribution_required: must be a JSON true or false")
        files = cand.get("files")
        _require(isinstance(files, list), f"{where}.files: must be a list")
        seen_files = set()
        for f_idx, fname in enumerate(files):
            _check_bare_filename(fname, f"{where}.files[{f_idx}]")
            _require(fname not in seen_files,
                     f"{where}.files: duplicate filename {fname!r}")
            seen_files.add(fname)
        evidence = cand.get("evidence")
        _require(isinstance(evidence, list), f"{where}.evidence: must be a list")
        for e_idx, ev in enumerate(evidence):
            _require(isinstance(ev, dict) and isinstance(ev.get("kind"), str)
                     and isinstance(ev.get("ref"), str),
                     f"{where}.evidence[{e_idx}]: needs string kind and ref")
            _require(ev["kind"] in EVIDENCE_KINDS,
                     f"{where}.evidence[{e_idx}].kind: must be one of {EVIDENCE_KINDS}")
            _check_candidate_evidence_ref(ev["ref"], f"{where}.evidence[{e_idx}].ref")
        fb = cand.get("fallback_artifact")
        _require(isinstance(fb, str) and fb,
                 f"{where}.fallback_artifact: must be a non-empty artifact id")
        _require(fb in artifact_ids,
                 f"{where}.fallback_artifact: {fb!r} is not a known artifact id")
        comp = cand.get("complements")
        _require(isinstance(comp, str) and comp,
                 f"{where}.complements: must be a non-empty candidate id")
        # upstream_snapshot records what was seen upstream; it is not a lock.
        if cand.get("upstream_snapshot") is not None:
            snap = cand["upstream_snapshot"]
            _require(isinstance(snap, dict), f"{where}.upstream_snapshot: must be an object")
            rev = snap.get("revision")
            _require(isinstance(rev, str) and re.fullmatch(r"[0-9a-f]{7,64}", rev),
                     f"{where}.upstream_snapshot.revision: must be a hex revision")
            observed = snap.get("observed")
            _require(isinstance(observed, str) and DATE_RE.fullmatch(observed),
                     f"{where}.upstream_snapshot.observed: must be YYYY-MM-DD")
            try:
                datetime.datetime.strptime(observed, "%Y-%m-%d")
            except ValueError:
                _fail(f"{where}.upstream_snapshot.observed: invalid date {observed!r}")
            # Optional per-file pin seen upstream (single-file candidates).
            if "file_sha256" in snap:
                _require(isinstance(snap["file_sha256"], str)
                         and HEX64.fullmatch(snap["file_sha256"]),
                         f"{where}.upstream_snapshot.file_sha256: must be 64 hex chars")
            if "file_bytes" in snap:
                fb_ = snap["file_bytes"]
                _require(isinstance(fb_, int) and not isinstance(fb_, bool) and fb_ > 0,
                         f"{where}.upstream_snapshot.file_bytes: must be a positive integer")
            size = snap.get("used_storage_bytes")
            _require(isinstance(size, int) and not isinstance(size, bool) and size >= 0,
                     f"{where}.upstream_snapshot.used_storage_bytes: "
                     f"must be a non-negative integer")

    # complements must name another candidate, never the candidate itself.
    for cid, cand in by_id.items():
        comp = cand["complements"]
        _require(comp != cid, f"{cid}: a candidate cannot complement itself")
        _require(comp in by_id,
                 f"{cid}: complements {comp!r} is not a known candidate id")


def candidates(data):
    """The optional top-level candidates list, or [] when it is absent."""
    result = data.get("candidates")
    return result if isinstance(result, list) else []


def validate_manifest(data):
    """Validate structure and return the artifact list. Raises ManifestError."""
    # A lone surrogate is valid JSON at any site, and every string here can
    # reach stdout or an error message. Only the path-like fields have a
    # check of their own, so one elsewhere was printed and raised
    # UnicodeEncodeError.
    for where, text in _walk_strings(data):
        _check_encodable(text, where)
    if data.get("generated_from") is not None:
        _check_relpath(data["generated_from"], "generated_from")
    artifacts = data.get("artifacts")
    _require(isinstance(artifacts, list) and artifacts, "artifacts: must be a non-empty list")
    ids = set()
    by_id = {}
    by_name = {}
    for idx, art in enumerate(artifacts):
        where = f"artifacts[{idx}]"
        _require(isinstance(art, dict), f"{where}: must be an object")
        aid = art.get("id")
        _require(isinstance(aid, str) and re.match(r"^[a-z0-9][a-z0-9-]*$", aid or ""),
                 f"{where}.id: invalid id {aid!r}")
        # '$' also matches in front of a trailing newline, and plan and
        # verify-kit start their rows with the id.
        _check_no_control(aid, f"{where}.id")
        _require(aid not in ids, f"{where}.id: duplicate id {aid!r}")
        ids.add(aid)
        by_id[aid] = art
        for field in ("repo", "filename"):
            _require(isinstance(art.get(field), str) and art.get(field),
                     f"{where}.{field}: must be a non-empty string")
        # A repo is a relative path such as owner/name, with or without a
        # slash: no absolute path, backslash, '.'/'..' or empty segment, and
        # nothing secret-like.
        _check_relpath(art["repo"], f"{where}.repo")
        _check_bare_filename(art.get("filename"), f"{where}.filename")
        by_name.setdefault(art["filename"], art)
        # revision, sha256 and bytes may be null, and the checks below read an
        # omitted key as one. plan and verify-kit read them by subscript, so
        # such a manifest passed validate and then raised an uncaught KeyError.
        # The keys are required: not recorded is an explicit null.
        for field in ("revision", "sha256", "bytes"):
            _require(field in art, f"{where}.{field}: must be recorded as a value or null")
        rev = art.get("revision")
        # fullmatch(): '$' also matches in front of a trailing newline, and
        # verify-kit then compared the whole string against SHA256SUMS.
        _require(rev is None or (isinstance(rev, str)
                                 and re.fullmatch(r"[0-9a-f]{7,64}", rev)),
                 f"{where}.revision: must be null or a hex revision")
        sha = art.get("sha256")
        _require(sha is None or (isinstance(sha, str) and HEX64.fullmatch(sha)),
                 f"{where}.sha256: must be null or 64 hex chars")
        size = art.get("bytes")
        _require(size is None or (isinstance(size, int) and not isinstance(size, bool) and size >= 0),
                 f"{where}.bytes: must be null or a non-negative integer")
        arches = art.get("architectures")
        _require(isinstance(arches, list) and arches
                 and all(a in ARCHES for a in arches),
                 f"{where}.architectures: must be a non-empty subset of {ARCHES}")
        profiles = art.get("profiles")
        _require(isinstance(profiles, list) and profiles
                 and all(isinstance(p, str) and p for p in profiles),
                 f"{where}.profiles: must be a non-empty list of strings")
        # tsv prints each profile as the first field of a row.
        for p_idx, profile in enumerate(profiles):
            _check_no_control(profile, f"{where}.profiles[{p_idx}]")
        _check_relpath(art.get("kit_path"), f"{where}.kit_path")
        if "{arch}" not in art["kit_path"]:
            _fail(f"{where}.kit_path: must contain the '{{arch}}' placeholder: {art['kit_path']!r}")
        # {arch} is the only placeholder. Any other brace would name a
        # literal path that no kit build produces and fail later as MISSING.
        stray = art["kit_path"].replace("{arch}", "")
        if "{" in stray or "}" in stray:
            _fail(f"{where}.kit_path: braces are only allowed for the '{{arch}} "
                  f"placeholder: {art['kit_path']!r}")
        parts = pathlib.PurePosixPath(art["kit_path"]).parts
        # The file must sit in a bundle directory below the kit root and the
        # last segment must be the model, so the presence check, stat and
        # hash all name the same file.
        _require(len(parts) >= 2,
                 f"{where}.kit_path: must place the file in a bundle directory "
                 f"below the kit root: {art['kit_path']!r}")
        _require(parts[-1] == art["filename"],
                 f"{where}.kit_path: must end with the artifact filename "
                 f"{art['filename']!r}: {art['kit_path']!r}")
        bundle = art.get("bundle_files")
        _require(isinstance(bundle, list) and bundle
                 and all(isinstance(b, str) for b in bundle),
                 f"{where}.bundle_files: must be a non-empty list of bare filenames")
        for b_idx, b in enumerate(bundle):
            _check_bare_filename(b, f"{where}.bundle_files[{b_idx}]")
        _require(art["filename"] in bundle,
                 f"{where}.bundle_files: must include the model filename")
        _require(art.get("pack") in PACKS, f"{where}.pack: must be one of {PACKS}")
        _require(art.get("status") in ("locked", "unlocked"),
                 f"{where}.status: must be 'locked' or 'unlocked'")
        if art["status"] == "locked":
            # verify-kit treats a null sha256 as UNLOCKED, so a locked
            # artifact must carry everything the lock is based on.
            _require(sha is not None and size is not None and rev is not None,
                     f"{where}.status: a locked artifact must record "
                     f"sha256, bytes and revision")
        fallback = art.get("fallback")
        if fallback is not None:
            _require(isinstance(fallback, str), f"{where}.fallback: must be null or a string")
        license_ = art.get("license")
        _require(isinstance(license_, dict), f"{where}.license: must be an object")
        _require(isinstance(license_.get("id"), str) and license_["id"],
                 f"{where}.license.id: must be a non-empty string")
        _require(license_.get("review") in ("verified", "pending"),
                 f"{where}.license.review: must be 'verified' or 'pending'")
        evidence = art.get("evidence")
        _require(isinstance(evidence, list), f"{where}.evidence: must be a list")
        for e_idx, ev in enumerate(evidence):
            _require(isinstance(ev, dict) and isinstance(ev.get("kind"), str)
                     and isinstance(ev.get("ref"), str),
                     f"{where}.evidence[{e_idx}]: needs string kind and ref")
            _check_relpath(ev["ref"], f"{where}.evidence[{e_idx}].ref")
        deps = art.get("dependencies")
        _require(isinstance(deps, list) and all(isinstance(d, str) for d in deps),
                 f"{where}.dependencies: must be a list of ids")
        _require(isinstance(art.get("standalone_load"), bool),
                 f"{where}.standalone_load: must be a JSON true or false")

    # Dependencies must resolve, must not cycle, and adapters must not be standalone.
    for aid, art in by_id.items():
        for dep in art["dependencies"]:
            _require(dep in by_id, f"{aid}: dependency {dep!r} is not a known artifact")
            _require(dep != aid, f"{aid}: cannot depend on itself")
            _require(by_id[dep]["standalone_load"],
                     f"{aid}: dependency {dep!r} must itself be standalone_load")
            # A base built for fewer architectures cannot carry this artifact.
            gap = _uncovered_arches(art, by_id[dep])
            _require(not gap,
                     f"{aid}: dependency {dep!r} does not provide architecture {gap}")
        if not art["standalone_load"]:
            _require(art["dependencies"],
                     f"{aid}: non-standalone artifact must declare a base dependency")
        # A standalone artifact must not depend on anything, and a LoRA/adapter
        # (by id or filename) can never be loaded on its own.
        is_adapter = ("lora" in aid.lower() or "lora" in art["filename"].lower()
                      or "adapter" in aid.lower() or "adapter" in art["filename"].lower())
        if art["standalone_load"]:
            _require(not art["dependencies"],
                     f"{aid}: standalone artifact must not declare dependencies")
        if is_adapter:
            _require(not art["standalone_load"],
                     f"{aid}: LoRA/adapter artifact must not be standalone_load")
        # A non-null fallback must name a standalone artifact by filename.
        fb = art.get("fallback")
        if fb is not None:
            _require(fb != art["filename"],
                     f"{aid}: fallback {fb!r} must not be the artifact's own filename")
            _require(fb in by_name,
                     f"{aid}: fallback {fb!r} is not a known artifact filename")
            _require(by_name[fb]["standalone_load"],
                     f"{aid}: fallback {fb!r} must be a standalone_load artifact")
            gap = _uncovered_arches(art, by_name[fb])
            _require(not gap, f"{aid}: fallback {fb!r} does not provide architecture {gap}")
        # Cycle detection (iterative DFS).
    for start in by_id:
        stack = [(start, iter(by_id[start]["dependencies"]))]
        seen = set()
        while stack:
            node, it = stack[-1]
            try:
                nxt = next(it)
            except StopIteration:
                stack.pop()
                seen.discard(node)
                continue
            if nxt == start:
                _fail(f"dependency cycle through {start!r}")
            if nxt not in seen:
                seen.add(nxt)
                stack.append((nxt, iter(by_id[nxt]["dependencies"])))

    # Secret-like keys anywhere are rejected.
    for where, key in _walk_secret_keys(data):
        _fail(f"{where}: secret-like key {key!r} is not allowed")

    # Filename collision guard.
    seen_names = {}
    for art in artifacts:
        name = art["filename"]
        if name in seen_names:
            _fail(f"duplicate filename {name!r} in {seen_names[name]!r} and {art['id']!r}")
        seen_names[name] = art["id"]

    # Shared bundle directory guard. Two artifacts in one directory would read
    # the same SHA256SUMS against two different bundle_files lists, so no
    # checksum file could pass both. The layout is rejected here instead of
    # being verified against a union of the two lists.
    seen_dirs = {}
    for art in artifacts:
        bundle_dir = pathlib.PurePosixPath(art["kit_path"]).parent
        if bundle_dir in seen_dirs:
            _fail(f"duplicate bundle directory {str(bundle_dir)!r} in "
                  f"{seen_dirs[bundle_dir]!r} and {art['id']!r}: a bundle "
                  f"directory belongs to one artifact")
        seen_dirs[bundle_dir] = art["id"]

    # Manifest profiles must line up with the artifact profile lists exactly.
    declared = []
    for art in artifacts:
        for profile in art["profiles"]:
            if profile in declared:
                _fail(f"profiles: artifact {art['id']!r} repeats profile {profile!r}")
            declared.append(profile)
    top = data.get("profiles")
    if top is not None:
        _require(isinstance(top, list) and all(isinstance(p, str) and p for p in top),
                 "profiles: top-level list must be a list of non-empty strings")
        if sorted(top) != sorted(declared):
            _fail("profiles: top-level profile list disagrees with artifact profiles")
    # A broken candidate fails every command, exactly like a broken artifact.
    validate_candidates(data, artifacts)
    return artifacts


def legacy_tsv(artifacts):
    lines = ["# profile|repo|filename"]
    for art in artifacts:
        for profile in art["profiles"]:
            lines.append(f"{profile}|{art['repo']}|{art['filename']}")
    return "\n".join(lines)


# The v2 consumers (prepare-usb.sh, build-arm64-cross.sh, rehearse.py) read
# their catalog through load_v2_rows(). The manifest is authoritative when it
# is present; models.tsv is a fallback for a tree that predates the manifest.
# A manifest that exists but cannot be read or fails validation is an error,
# never a reason to fall back: a half-written or corrupt manifest must stop the
# build, not silently publish the wrong set.
DEFAULT_MANIFEST = pathlib.Path(__file__).resolve().parent / "usb-build" / "artifacts.json"
DEFAULT_TSV = pathlib.Path(__file__).resolve().parent / "usb-build" / "models.tsv"
DEFAULT_PROFILES = pathlib.Path(__file__).resolve().parent / "usb-build" / "device-profiles.json"


def _tsv_rows(tsv_path):
    """Legacy models.tsv rows as (profile, repo, filename, arch_csv).

    The architecture rule that used to live in each consumer is centralised
    here: k11 (the x86_64-only Gemma profile) applies to x86_64 alone; every
    other current row applies to both architectures.
    """
    try:
        text = pathlib.Path(tsv_path).read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"cannot read models.tsv {tsv_path}: {exc}")
    except UnicodeDecodeError as exc:
        _fail(f"models.tsv is not valid UTF-8: {exc}")
    rows = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        if len(parts) != 3:
            _fail(f"models.tsv: malformed row {line!r}")
        profile, repo, filename = parts
        arch_csv = "x86_64" if profile == "k11" else "aarch64,x86_64"
        rows.append((profile, repo, filename, arch_csv))
    return rows


def load_v2_rows(manifest_path=None, tsv_path=None):
    """Ordered catalog rows for the v2 consumers.

    Returns a list of (profile, repo, filename, arch_csv). The manifest is used
    when its path exists (lstat succeeds); models.tsv is read only when the
    manifest path is absent. A manifest path that exists but is a dangling
    symlink, a directory, unreadable, or invalid JSON/schema raises
    ManifestError, so the caller exits nonzero with empty stdout.
    """
    manifest_path = DEFAULT_MANIFEST if manifest_path is None else pathlib.Path(manifest_path)
    tsv_path = DEFAULT_TSV if tsv_path is None else pathlib.Path(tsv_path)
    try:
        st = os.lstat(manifest_path)
    except FileNotFoundError:
        return _tsv_rows(tsv_path)
    except OSError as exc:
        _fail(f"cannot inspect manifest {manifest_path}: {exc}")
    # lstat() follows no link: a dangling symlink, a directory or any other
    # non-regular file is present but unusable, and must fail closed.
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode):
        _fail(f"manifest path is not a regular file: {manifest_path}")
    data = load_manifest(manifest_path)
    artifacts = validate_manifest(data)
    rows = []
    for art in artifacts:
        arch_csv = ",".join(art["architectures"])
        for profile in art["profiles"]:
            rows.append((profile, art["repo"], art["filename"], arch_csv))
    return rows


def cmd_validate(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    print(f"OK {SCHEMA}: {len(artifacts)} artifacts")
    print(f"candidates: {len(candidates(data))} research entries (not on kit)")
    return 0


def cmd_tsv(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    print(legacy_tsv(artifacts))
    return 0


def cmd_v2_rows(args):
    rows = load_v2_rows(args.manifest, args.tsv)
    for profile, repo, filename, arch_csv in rows:
        print(f"{profile}|{repo}|{filename}|{arch_csv}")
    return 0


def _dedup_total(artifacts, key):
    """Sum bytes per unique (filename, key) so shared artifacts count once."""
    seen = {}
    for art in artifacts:
        if art["bytes"] is None:
            continue
        marker = (art["filename"], key(art))
        seen[marker] = art["bytes"]
    return sum(seen.values())


def cmd_plan(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    print(f"schema {SCHEMA}: {len(artifacts)} artifacts")
    print("per-architecture deduped bytes:")
    for arch in ARCHES:
        selected = [a for a in artifacts if arch in a["architectures"]]
        total = _dedup_total(selected, lambda a, arch=arch: arch)
        print(f"  {arch}: {len(selected)} artifacts, {total} bytes")
    print("per-pack deduped bytes:")
    for pack in PACKS:
        selected = [a for a in artifacts if a["pack"] == pack]
        total = _dedup_total(selected, lambda a, pack=pack: pack)
        print(f"  {pack}: {len(selected)} artifacts, {total} bytes")
    nulls = [a["id"] for a in artifacts
             if a["sha256"] is None or a["bytes"] is None or a["revision"] is None
             or a["status"] != "locked"]
    print(f"null/unlocked items: {len(nulls)}")
    for aid in nulls:
        print(f"  {aid}: null field(s) or unlocked")
    pending = [a["id"] for a in artifacts if a["license"]["review"] != "verified"]
    print(f"license review pending: {len(pending)}")
    for aid in pending:
        art = next(a for a in artifacts if a["id"] == aid)
        print(f"  {aid}: {art['license']['id']} review={art['license']['review']}")
    # Research candidates are listed last and never enter any total above.
    cands = candidates(data)
    print("research candidates (not on kit, excluded from all totals)")
    print(f"  {len(cands)} candidates")
    for cand in cands:
        print(f"  {cand['id']}: {cand['role']}/{cand['host']} "
              f"targets={','.join(cand['targets'])} pack={cand['proposed_pack']} "
              f"status={cand['status']} license={cand['license']['id']} "
              f"review={cand['license']['review']}")
    return 0


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_within(root, candidate):
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _printable(text):
    """Text that UTF-8 can encode, so print() cannot raise on it.

    A kit path or an on-disk name holding bytes that are not valid UTF-8
    arrives from the filesystem as a lone surrogate. It is shown as a
    backslash escape (\\udcXX) instead.
    """
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


def _snapshot(root):
    """Fingerprint of the tree (path, type, size, mtime) without reading contents.

    Every entry below root counts, an ordinary directory included: an empty
    one has no other entry that could record it. A symlink is recorded as the
    link alone and its target is never visited.
    """
    entries = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            full = pathlib.Path(dirpath) / name
            rel = str(full.relative_to(root))
            if full.is_symlink():
                entries.append((rel, "link", os.readlink(full)))
                continue
            st = full.lstat()
            entries.append((rel, "file", st.st_size, st.st_mtime_ns))
        for name in sorted(dirnames):
            full = pathlib.Path(dirpath) / name
            rel = str(full.relative_to(root))
            if full.is_symlink():
                entries.append((rel, "link", os.readlink(full)))
            else:
                entries.append((rel, "dir"))
    return entries


def _kit_paths(kit, kit_path):
    """Yield (arch, bundle_dir, model_path, sums) for an {arch} kit_path."""
    for arch in ARCHES:
        expanded = kit_path.replace("{arch}", arch)
        rel = pathlib.PurePosixPath(expanded)
        bundle_dir = kit.joinpath(*rel.parts[:-1])
        model_path = kit.joinpath(*rel.parts)
        yield arch, bundle_dir, model_path, bundle_dir / "SHA256SUMS"


def _within_or_none(kit, path):
    """Return None when the path is proven to resolve inside the kit.

    Anything else, including a symlink loop or a path that cannot be
    resolved, is returned as an escape. This fails closed and never raises.
    """
    try:
        os.stat(path)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return path
    except ValueError:
        # Not an OSError: os.stat() raises UnicodeEncodeError for a path it
        # cannot encode and ValueError for one with a NUL byte.
        return path
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return path
    return None if _is_within(kit, resolved) else path


def _symlinks_under(root):
    """List every symlink below root, following none of them."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            full = pathlib.Path(dirpath) / name
            if full.is_symlink():
                found.append(full)
    return found


def _read_sums(sums):
    """Parse a SHA256SUMS file into ({name: digest}, problems).

    A line is what sha256sum writes: "<digest>", one space, a mode marker (a
    space, or '*' for binary), then the filename up to the end of the line.
    Spaces inside the filename are part of it. A non-blank line of another
    shape, or one that repeats a filename, is returned as a problem instead
    of being ignored. The first entry for a repeated filename is the one kept.
    """
    recorded = {}
    problems = []
    try:
        # Strict. errors="replace" turns a byte that is not UTF-8 into U+FFFD,
        # which a manifest filename may legitimately contain, and the record
        # then passed for a file of that name.
        text = sums.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        return {}, [f"SHA256SUMS is not valid UTF-8 (byte {exc.start})"]
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        digest, space, rest = line.partition(" ")
        if not space or rest[:1] not in (" ", "*") or len(rest) < 2:
            problems.append(f"malformed SHA256SUMS line {number}")
            continue
        name = rest[1:]
        if name in recorded:
            problems.append(f"duplicate SHA256SUMS entry for {name!r} on line {number}")
            continue
        recorded[name] = digest
    return recorded, problems


def _hash_mismatch(label, path, digest, report):
    """Hash path and report it when its SHA256SUMS digest disagrees.

    Returns True when a problem was reported. The caller has already made
    sure the path resolves inside the kit.
    """
    actual = _sha256_file(path)
    if actual != digest:
        report(f"MISMATCH {label}: {path.name} hash {actual} != SHA256SUMS {digest}")
        return True
    return False


def cmd_verify_kit(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    kit = pathlib.Path(args.kit)
    if not kit.is_absolute():
        kit = pathlib.Path.cwd() / kit
    try:
        kit = kit.resolve()
    except (OSError, RuntimeError) as exc:
        _fail(f"cannot resolve kit path {kit}: {exc}")
    if not kit.is_dir():
        _fail(f"kit is not a directory: {kit}")

    before = _snapshot(kit)
    problems = 0

    def report(msg):
        nonlocal problems
        # A problem line can carry an on-disk name or the kit path.
        print(_printable(msg))
        problems += 1

    # Every location the manifest names, for both architectures, whether or
    # not the artifact declares that architecture. A declared location is
    # expected on disk and is never reported as extra.
    locations = []
    declared_dirs = set()
    expected_paths = set()
    for art in artifacts:
        for arch, bundle_dir, model_path, sums in _kit_paths(kit, art["kit_path"]):
            locations.append((art, arch, bundle_dir, model_path, sums))
            if arch in art["architectures"]:
                declared_dirs.add(bundle_dir)
                expected_paths.update(bundle_dir / extra for extra in art["bundle_files"])
                expected_paths.add(sums)

    for art, arch, bundle_dir, model_path, sums in locations:
        # Verify every architecture the artifact declares, not just one path.
        if arch not in art["architectures"]:
            continue
        label = f"{art['id']}[{arch}]"
        # Refuse to read through any symlink that escapes the kit. Check the
        # bundle dir, the checksum record, the model and every bundle file
        # unconditionally (an ancestor dir may be the symlink).
        escape = None
        for candidate in [bundle_dir, sums, model_path] + \
                [bundle_dir / extra for extra in art["bundle_files"]]:
            escape = _within_or_none(kit, candidate)
            if escape is not None:
                break
        if escape is not None:
            report(f"ESCAPE {label}: symlink leaves the kit or cannot be "
                   f"resolved: {escape}")
            continue
        missing = [extra for extra in art["bundle_files"]
                   if not (bundle_dir / extra).is_file()]
        if missing or not sums.is_file():
            detail = "" if not missing else " missing=" + ",".join(missing)
            if not sums.is_file():
                detail += " (no SHA256SUMS)"
            report(f"MISSING {label}: {art['kit_path']}{detail}")
            if args.full_hash and sums.is_file():
                # The bundle is incomplete, not empty. A file that is present
                # and has a record is still hashed, so a corrupted helper is
                # reported beside the missing model instead of once the model
                # is restored. Only a check with no input is skipped: a missing
                # file, or one without a record.
                recorded, sum_problems = _read_sums(sums)
                for problem in sum_problems:
                    report(f"MISMATCH {label}: {problem}")
                for extra in art["bundle_files"]:
                    if extra not in missing and extra in recorded:
                        _hash_mismatch(label, bundle_dir / extra, recorded[extra], report)
            continue

        recorded, sum_problems = _read_sums(sums)
        mismatch = bool(sum_problems)
        for problem in sum_problems:
            report(f"MISMATCH {label}: {problem}")
        if set(recorded) != set(art["bundle_files"]):
            report(f"MISMATCH {label}: SHA256SUMS entries {sorted(recorded)} "
                   f"!= bundle_files {sorted(art['bundle_files'])}")
            mismatch = True
        for name, digest in recorded.items():
            if not HEX64.fullmatch(digest):
                report(f"MISMATCH {label}: SHA256SUMS entry for {name!r} "
                       f"is not 64 hex chars: {digest!r}")
                mismatch = True

        # The recorded model hash is compared with the manifest whenever the
        # manifest has one. The size check does not depend on the hash.
        if art["sha256"] is not None and recorded.get(art["filename"]) != art["sha256"]:
            report(f"MISMATCH {label}: SHA256SUMS {art['filename']} "
                   f"{recorded.get(art['filename'])} != manifest {art['sha256']}")
            mismatch = True
        if art["bytes"] is not None:
            size = model_path.stat().st_size
            if size != art["bytes"]:
                report(f"MISMATCH {label}: {art['filename']} size "
                       f"{size} != manifest {art['bytes']}")
                mismatch = True

        if args.full_hash:
            # Hash every bundle file, the model included, against its
            # SHA256SUMS entry. Where the manifest hash equals that entry,
            # the same digest settles both comparisons.
            for extra in art["bundle_files"]:
                if _hash_mismatch(label, bundle_dir / extra, recorded.get(extra), report):
                    mismatch = True

        if art["sha256"] is None:
            print(f"UNLOCKED {label}: no sha256 recorded in manifest")
        if not mismatch:
            print(f"OK {label}: {art['kit_path']}")

    # Report what the kit holds that the manifest does not declare: any entry
    # of any type inside a declared bundle dir, and a bundle dir built for an
    # architecture the artifact does not declare.
    scanned = set()
    for art, arch, bundle_dir, _model, _sums in locations:
        if bundle_dir in scanned:
            continue
        scanned.add(bundle_dir)
        label = f"{art['id']}[{arch}]"
        # Never list a directory that leaves the kit or cannot be resolved: it
        # is reported as an escape instead, by its own path and never by what
        # the link points to. A declared one was already reported as ESCAPE
        # above. One built for an architecture the artifact does not declare
        # was skipped by that loop, so it is reported here; absent, it is fine.
        escape = _within_or_none(kit, bundle_dir)
        if escape is not None:
            if bundle_dir not in declared_dirs:
                report(f"ESCAPE {label}: symlink leaves the kit or cannot be "
                       f"resolved: {escape}")
            continue
        if not bundle_dir.is_dir():
            continue
        links = []
        if bundle_dir not in declared_dirs:
            report(f"EXTRA {bundle_dir.relative_to(kit)}/ "
                   f"(not declared for {arch} by {art['id']})")
            links = _symlinks_under(bundle_dir)
        else:
            for child in sorted(bundle_dir.iterdir()):
                if child in expected_paths:
                    continue
                if _within_or_none(kit, child) is not None:
                    report(f"ESCAPE {label}: symlink leaves the kit or cannot "
                           f"be resolved: {child}")
                    continue
                report(f"EXTRA {child.relative_to(kit)} (not in any bundle_files)")
                if child.is_dir():
                    links.extend(_symlinks_under(child))
        for link in links:
            if _within_or_none(kit, link) is not None:
                report(f"ESCAPE {label}: symlink leaves the kit or cannot be "
                       f"resolved: {link}")

    after = _snapshot(kit)
    if after != before:
        report("ERROR: kit tree changed during verification")
    print(f"verify-kit: {problems} problem(s)")
    return 1 if problems else 0


def _md_cell(value):
    """A table cell that cannot break the row or the table.

    The manifest already rejects '|' and the control characters in every path
    and id, but a license id or a kit filename is not checked for them, so the
    cell is escaped here instead of trusted.
    """
    text = _printable(value)
    # Both CR and LF would split the table row; a bare '\r' (as in
    # license.id="mit\rBROKEN") is otherwise left in the cell.
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _md(value):
    """A cell for a value that may be null: 'null' is spelled out."""
    return "null" if value is None else _md_cell(value)


# A quantization token in a filename: Q4_K_M, UD-Q4_K_M, F16, BF16, MXFP4.
# The token is split on '-' and '.' only: '_' is part of the quantization
# (Q4_K_M), so splitting on it would report a bare 'Q4'.
QUANT_RE = re.compile(r"(?:ud-)?q\d+(?:_[a-z0-9]+)*")
QUANT_WORDS = {"f16", "f32", "bf16", "fp16", "mxfp4", "int4", "int8"}


def _quantization(filename):
    """The quantization named in a filename, or 'n/a' when it names none.

    The filename is split on '-' and '.', so the 'Qwen3.5' and '0.8B' parts
    of a model name cannot be mistaken for a quantization.
    """
    for token in re.split(r"[-.]", filename):
        low = token.lower()
        if low in QUANT_WORDS or QUANT_RE.fullmatch(low):
            return token
    return "n/a"


KIT_MARKER = ".portable-complete"
KIT_REVISION_RE = re.compile(r"[0-9a-f]{7,40}")
# The marker is a single short hex line. Read only this many bytes so a
# special file (a FIFO, a device) can never block or flood the run.
KIT_MARKER_MAX = 256


def _kit_revision(kit):
    """The exact kit revision from .portable-complete, or fail closed.

    A missing, empty or non-hex marker is a corrupt kit: the inventory must
    not be published against an unidentified tree.

    The marker is proven to resolve inside the kit and to be a regular file
    before it is read, so a symlink pointing out of the tree (for example at
    a private key) is never followed and a FIFO or device is never opened.
    Only a bounded prefix is read and its contents are never echoed: a
    non-hex marker is reported by name alone.
    """
    marker = kit / KIT_MARKER
    # Fail closed on a symlink that leaves the kit, a loop, or a path that
    # cannot be resolved, exactly as the bundle paths are checked.
    escape = _within_or_none(kit, marker)
    if escape is not None:
        _fail(f"kit marker {KIT_MARKER} leaves the kit or cannot be resolved")
    # lstat() does not follow a link: refuse anything that is not a plain
    # regular file (a symlink, FIFO, device or directory) before reading.
    try:
        st = os.lstat(marker)
    except OSError as exc:
        _fail(f"cannot inspect kit marker {KIT_MARKER}: {exc}")
    if not stat.S_ISREG(st.st_mode):
        _fail(f"kit marker {KIT_MARKER} is not a regular file")
    try:
        with open(marker, "rb") as handle:
            # Read one byte past the limit so an oversized marker is detected
            # instead of being silently truncated to a valid revision prefix.
            raw = handle.read(KIT_MARKER_MAX + 1)
    except OSError as exc:
        _fail(f"cannot read kit marker {KIT_MARKER}: {exc}")
    if len(raw) > KIT_MARKER_MAX:
        _fail(f"kit marker {KIT_MARKER} exceeds {KIT_MARKER_MAX} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        _fail(f"kit marker {KIT_MARKER} is not valid UTF-8")
    revision = text.strip()
    if not KIT_REVISION_RE.fullmatch(revision):
        # The contents are never echoed: a corrupt marker could hold anything.
        _fail(f"kit marker {KIT_MARKER} is not a hex revision")
    return revision


def _generation_date(override):
    """The generation date, from --date, SOURCE_DATE_EPOCH or today (UTC)."""
    if override is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", override):
            _fail(f"--date must be YYYY-MM-DD: {override!r}")
        return override
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch is not None:
        try:
            seconds = int(epoch)
        except ValueError:
            _fail(f"SOURCE_DATE_EPOCH is not an integer: {epoch!r}")
        # A huge value raises OverflowError/OSError/ValueError from
        # fromtimestamp(); fail closed instead of crashing with a traceback.
        try:
            moment = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            _fail(f"SOURCE_DATE_EPOCH is out of range: {epoch!r}")
        return moment.date().isoformat()
    # Today, in UTC, to match the --date help text.
    return datetime.datetime.now(datetime.timezone.utc).date().isoformat()


def _inventory_row(kit, art, arch):
    """One table row's facts for an artifact on one architecture.

    Returns (cells, problems) where cells maps the column name to its text and
    problems lists the reasons the row is not OK. A path that leaves the kit
    raises: the inventory fails closed instead of publishing a row for a file
    it cannot prove is inside the kit.
    """
    _arch, bundle_dir, model_path, sums = next(
        entry for entry in _kit_paths(kit, art["kit_path"]) if entry[0] == arch)
    for candidate in [bundle_dir, sums, model_path] + \
            [bundle_dir / extra for extra in art["bundle_files"]]:
        escape = _within_or_none(kit, candidate)
        if escape is not None:
            _fail(f"path escape in kit, refusing to inventory: {escape}")

    problems = []
    missing = [extra for extra in art["bundle_files"]
               if not (bundle_dir / extra).is_file()]
    actual_bytes = None
    if missing or not sums.is_file():
        problems.append("missing")
    else:
        recorded, sum_problems = _read_sums(sums)
        problems.extend(sum_problems)
        if set(recorded) != set(art["bundle_files"]):
            problems.append("sums-entries")
        for name, digest in recorded.items():
            if not HEX64.fullmatch(digest):
                problems.append("sums-digest")
        if art["sha256"] is not None and recorded.get(art["filename"]) != art["sha256"]:
            problems.append("sha256")
        actual_bytes = model_path.stat().st_size
        if art["bytes"] is not None and actual_bytes != art["bytes"]:
            problems.append("bytes")
        # A row is only OK when the model file's own bytes hash to the
        # declared digest. Comparing the manifest digest with the SHA256SUMS
        # record alone would accept a same-size replacement whose contents
        # were swapped, so the file itself is hashed here. This makes OK mean
        # verified, not merely "the two records agree".
        if not problems and art["sha256"] is not None:
            if _sha256_file(model_path) != art["sha256"]:
                problems.append("content")

    if "missing" in problems:
        status = "MISSING"
    elif problems:
        status = "MISMATCH(" + ",".join(problems) + ")"
    elif art["sha256"] is None:
        status = "UNLOCKED"
    else:
        status = "OK"

    deps = art["dependencies"]
    fallback = art.get("fallback")
    relation = []
    if deps:
        relation.append("deps=" + ",".join(deps))
    if fallback is not None:
        relation.append("fallback=" + fallback)
    cells = {
        "id": art["id"],
        "pack": f"{art['pack']} / {','.join(art['profiles'])}",
        "repo": art["repo"],
        "filename": art["filename"],
        "quant": _quantization(art["filename"]),
        "sha256": art["sha256"],
        "bytes": actual_bytes,
        "license": f"{art['license']['id']} ({art['license']['review']})",
        "relation": ", ".join(relation) if relation else "none",
        "status": status,
    }
    return cells, problems


def _inventory_totals(artifacts):
    """Deduped declared byte totals per architecture and per pack."""
    lines = []
    for arch in ARCHES:
        selected = [a for a in artifacts if arch in a["architectures"]]
        total = _dedup_total(selected, lambda a, arch=arch: arch)
        lines.append(f"| {arch} | {len(selected)} | {total} |")
    for pack in PACKS:
        selected = [a for a in artifacts if a["pack"] == pack]
        total = _dedup_total(selected, lambda a, pack=pack: pack)
        lines.append(f"| pack {pack} | {len(selected)} | {total} |")
    return lines


def cmd_inventory(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    kit = pathlib.Path(args.kit)
    if not kit.is_absolute():
        kit = pathlib.Path.cwd() / kit
    try:
        kit = kit.resolve()
    except (OSError, RuntimeError) as exc:
        _fail(f"cannot resolve kit path {kit}: {exc}")
    if not kit.is_dir():
        _fail(f"kit is not a directory: {kit}")
    # Take the first snapshot before reading the marker so a replacement
    # between the two is caught by the final comparison instead of appearing
    # in both snapshots.
    before = _snapshot(kit)
    revision = _kit_revision(kit)
    generated = _generation_date(args.date)
    # Any location the manifest names, for both architectures, is checked for
    # an escape before a single row is built: an undeclared architecture's
    # bundle directory is not tabulated, but a symlink leaving the kit there
    # still fails the inventory closed.
    for art in artifacts:
        for _arch, bundle_dir, model_path, sums in _kit_paths(kit, art["kit_path"]):
            for candidate in [bundle_dir, sums, model_path] + \
                    [bundle_dir / extra for extra in art["bundle_files"]]:
                escape = _within_or_none(kit, candidate)
                if escape is not None:
                    _fail(f"path escape in kit, refusing to inventory: {escape}")

    rows = {}
    problems = []
    for art in artifacts:
        for arch in art["architectures"]:
            cells, row_problems = _inventory_row(kit, art, arch)
            rows[(art["id"], arch)] = cells
            if row_problems:
                problems.append((art["id"], arch, row_problems))

    missing = [(aid, arch) for aid, arch, why in problems if "missing" in why]
    mismatched = [(aid, arch) for aid, arch, why in problems if "missing" not in why]
    unlocked = [a["id"] for a in artifacts if a["sha256"] is None]

    # The delta is derived from the inventory inputs alone: which declared
    # artifacts are verified (OK) on every architecture they declare, and
    # which are not. No PR history is inferred; the manifest and the kit are
    # the only sources, so a custom manifest yields its own delta.
    fully_ok = [a["id"] for a in artifacts
                if all(rows.get((a["id"], arch), {}).get("status") == "OK"
                       for arch in a["architectures"])]
    not_fully_ok = [a["id"] for a in artifacts if a["id"] not in fully_ok]
    delta = (f"{len(fully_ok)} of {len(artifacts)} declared artifacts are "
             f"verified (OK) on every architecture they declare")
    if fully_ok:
        delta += ": " + ", ".join(fully_ok)
    if not_fully_ok:
        delta += f"; not fully verified: {', '.join(not_fully_ok)}"

    out = []
    out.append("# USB artifact inventory")
    out.append("")
    out.append(f"Generated: {generated}")
    out.append("")
    out.append(f"- Kit revision (`.portable-complete`): `{revision}`")
    out.append(f"- Manifest schema: `{data['schema']}`")
    out.append(f"- Manifest source (`generated_from`): `{_md(data.get('generated_from'))}`")
    out.append(f"- Manifest artifacts: {len(artifacts)}")
    out.append("- Read-only: generated from the manifest and the kit files; "
               "no value is inferred. A status of OK means the model file was "
               "hashed and matches the declared sha256, not merely that the "
               "checksum record and size agree.")
    out.append("")
    for arch in ARCHES:
        out.append(f"## {arch}")
        out.append("")
        out.append("| id | pack / profiles | repo | filename | quant | sha256 | "
                   "bytes | license | dependencies / fallback | status |")
        out.append("|---|---|---|---|---|---|---|---|---|---|")
        for art in artifacts:
            if arch not in art["architectures"]:
                continue
            cells = rows[(art["id"], arch)]
            out.append("| " + " | ".join([
                _md_cell(cells["id"]), _md_cell(cells["pack"]),
                _md_cell(cells["repo"]), _md_cell(cells["filename"]),
                _md_cell(cells["quant"]), _md(cells["sha256"]),
                _md(cells["bytes"]), _md_cell(cells["license"]),
                _md_cell(cells["relation"]), _md_cell(cells["status"]),
            ]) + " |")
        out.append("")
    out.append("## Deduped byte totals")
    out.append("")
    out.append("| scope | artifacts | declared bytes |")
    out.append("|---|---|---|")
    out.extend(_inventory_totals(artifacts))
    out.append("")
    out.append("## Counts")
    out.append("")
    out.append(f"- Missing items: {len(missing)}")
    for aid, arch in missing:
        out.append(f"  - MISSING {aid}[{arch}]")
    out.append(f"- Mismatched items: {len(mismatched)}")
    for aid, arch in mismatched:
        out.append(f"  - MISMATCH {aid}[{arch}]")
    out.append(f"- Unlocked items (no declared sha256): {len(unlocked)}")
    for aid in unlocked:
        out.append(f"  - {aid}")
    out.append("")
    out.append("## Delta")
    out.append("")
    out.append(f"- {delta}")
    out.append("")

    after = _snapshot(kit)
    if after != before:
        _fail("kit tree changed during inventory")
    sys.stdout.write("\n".join(out))
    return 0


def _load_profiles(path):
    """Load and JSON-parse the device profiles file. Raises ManifestError."""
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        _fail(f"cannot read device profiles {path}: {exc}")
    except UnicodeDecodeError as exc:
        _fail(f"device profiles are not valid UTF-8: {exc}")
    except json.JSONDecodeError as exc:
        _fail(f"device profiles are not valid JSON: {exc}")
    if not isinstance(data, dict) or data.get("schema") != PROFILES_SCHEMA:
        _fail(f"device profiles schema must be {PROFILES_SCHEMA!r}")
    return data


def _artifact_index(artifacts, cand_list):
    """Map every artifact and candidate id to (kind, entry).

    kind is "artifact" or "candidate". A candidate is research-only and never
    on the kit; an artifact may be locked or unlocked.
    """
    index = {}
    for art in artifacts:
        index[art["id"]] = ("artifact", art)
    for cand in cand_list:
        index[cand["id"]] = ("candidate", cand)
    return index


def _is_locked(entry):
    """True when an artifact entry carries a full lock (revision/sha256/bytes)."""
    return (entry.get("revision") is not None
            and entry.get("sha256") is not None
            and entry.get("bytes") is not None)


def _artifact_kind(entry):
    """'stt' for an STT artifact (tagged with the 'stt' profile), else 'llm'.

    Artifacts carry no role field; the 'stt' profile is the repo's STT marker
    (whisper-base is the only current one). Candidates carry an explicit role.
    """
    return "stt" if "stt" in entry.get("profiles", []) else "llm"


def _validate_device_roles(where, roles, index):
    """Validate one device's role map. Raises ManifestError.

    Every role in DEVICE_ROLES must be present and be a list of ids; the five
    DEVICE_REQUIRED_ROLES must be non-empty. Unknown role keys, duplicate ids
    within a role, and cross-role kind mismatches are rejected. Every artifact
    (not only LLM roles) must carry a full lock, so device-plan can never crash
    on a null byte count. A non-standalone artifact must list all of its
    dependencies in the same role. LLM roles take locked LLM artifacts or
    research-only llm candidates; STT roles take locked STT artifacts or stt
    candidates.
    """
    _require(isinstance(roles, dict), f"{where}.roles: must be an object")
    for key in roles:
        _require(key in DEVICE_ROLES,
                 f"{where}.roles: unknown role key {key!r}")
    for role in DEVICE_ROLES:
        _require(role in roles, f"{where}.roles: missing role {role!r}")
        ids = roles[role]
        _require(isinstance(ids, list), f"{where}.roles.{role}: must be a list of ids")
        if role in DEVICE_REQUIRED_ROLES:
            _require(ids, f"{where}.roles.{role}: must be a non-empty list of ids")
        seen = set()
        for idx, aid in enumerate(ids):
            rwhere = f"{where}.roles.{role}[{idx}]"
            _require(isinstance(aid, str) and aid, f"{rwhere}: must be a non-empty id")
            _check_no_control(aid, rwhere)
            _require(aid not in seen,
                     f"{rwhere}: duplicate id {aid!r} in role {role}")
            seen.add(aid)
            _require(aid in index, f"{rwhere}: unknown artifact/candidate id {aid!r}")
            kind, entry = index[aid]
            if kind == "candidate":
                if role in LLM_ROLES:
                    _require(entry.get("status") == "research-only",
                             f"{rwhere}: LLM role {role} may only use a "
                             f"research-only candidate, {aid!r} is "
                             f"{entry.get('status')!r}")
                    _require(entry.get("role") == "llm",
                             f"{rwhere}: LLM role {role} may only use an llm "
                             f"candidate, {aid!r} has role {entry.get('role')!r}")
                elif role in STT_ROLES:
                    _require(entry.get("role") == "stt",
                             f"{rwhere}: STT role {role} may only use an stt "
                             f"candidate, {aid!r} has role {entry.get('role')!r}")
            else:
                # Every artifact must be locked, not only the LLM roles: an
                # unlocked artifact (null bytes) passed validate and then
                # crashed device-plan at total += index[aid][1]["bytes"].
                _require(_is_locked(entry),
                         f"{rwhere}: role {role} requires a locked artifact "
                         f"(non-null revision/sha256/bytes), {aid!r} is unlocked")
                if role in LLM_ROLES:
                    _require(_artifact_kind(entry) == "llm",
                             f"{rwhere}: LLM role {role} may only use an LLM "
                             f"artifact, {aid!r} is an STT artifact")
                elif role in STT_ROLES:
                    _require(_artifact_kind(entry) == "stt",
                             f"{rwhere}: STT role {role} may only use an STT "
                             f"artifact, {aid!r} is an LLM artifact")
        # A non-standalone adapter is unusable without its base in the same
        # role's id list (e.g. the LoRA needs lfm3-17b-q4 beside it).
        for aid in ids:
            kind, entry = index[aid]
            if kind != "artifact" or entry.get("standalone_load", True):
                continue
            for dep in entry.get("dependencies", []):
                _require(dep in seen,
                         f"{where}.roles.{role}: non-standalone artifact "
                         f"{aid!r} requires dependency {dep!r} in the same "
                         f"role list")


def validate_profiles(data, artifacts, cand_list):
    """Validate the device profiles document. Returns the devices dict.

    Raises ManifestError. Checks the schema, the per-device fields (arch,
    ram_min_gb, accel, context, swap, stt chunking, tts, telegram toolset),
    that every referenced id exists, that LLM roles are locked or
    research-only, and that each device's arch is supported by every artifact
    it references.
    """
    for where, text in _walk_strings(data):
        _check_encodable(text, where)
    # Secret-like keys anywhere in the profiles are rejected, exactly as the
    # manifest validator does: a profile must never carry a credential.
    for where, key in _walk_secret_keys(data):
        _fail(f"{where}: secret-like key {key!r} is not allowed")
    # Unknown top-level keys are rejected, never silently ignored.
    for key in data:
        _require(key in PROFILE_ROOT_KEYS,
                 f"unknown top-level key {key!r} in device profiles")
    devices = data.get("devices")
    _require(isinstance(devices, dict) and devices,
             "devices: must be a non-empty object")
    index = _artifact_index(artifacts, cand_list)
    for did, dev in devices.items():
        where = f"devices.{did}"
        _require(isinstance(did, str) and re.match(r"^[a-z0-9][a-z0-9-]*$", did or ""),
                 f"{where}: invalid device id {did!r}")
        _check_no_control(did, where)
        _require(isinstance(dev, dict), f"{where}: must be an object")
        for key in dev:
            _require(key in DEVICE_KEYS,
                     f"{where}: unknown device key {key!r}")
        arch = dev.get("arch")
        _require(arch in DEVICE_ARCHES,
                 f"{where}.arch: must be one of {DEVICE_ARCHES}")
        ram = dev.get("ram_min_gb")
        _require(isinstance(ram, int) and not isinstance(ram, bool) and ram > 0,
                 f"{where}.ram_min_gb: must be a positive integer")
        _require(dev.get("accel") in DEVICE_ACCELS,
                 f"{where}.accel: must be one of {DEVICE_ACCELS}")
        ctx = dev.get("context")
        _require(isinstance(ctx, int) and not isinstance(ctx, bool)
                 and ctx >= DEVICE_MIN_CONTEXT,
                 f"{where}.context: must be >= {DEVICE_MIN_CONTEXT}")
        _require(dev.get("swap") in ("zram-only", "zram+swapfile"),
                 f"{where}.swap: must be 'zram-only' or 'zram+swapfile'")
        chunk = dev.get("stt_chunk_seconds_max")
        _require(isinstance(chunk, int) and not isinstance(chunk, bool)
                 and 0 < chunk <= DEVICE_MAX_STT_CHUNK_S,
                 f"{where}.stt_chunk_seconds_max: must be in 1..{DEVICE_MAX_STT_CHUNK_S}")
        _require(dev.get("tts") == "none",
                 f"{where}.tts: must be 'none' (text-only default)")
        toolset = dev.get("telegram_toolset")
        _require(toolset == ["terminal"],
                 f"{where}.telegram_toolset: must be exactly ['terminal']")
        _require(isinstance(dev.get("target_unverified"), bool),
                 f"{where}.target_unverified: must be a JSON true or false")
        _require(isinstance(dev.get("notes"), str) and dev["notes"],
                 f"{where}.notes: must be a non-empty string")
        _validate_device_roles(where, dev.get("roles"), index)
        # Architecture coverage: every referenced artifact must support the
        # device's architecture. Candidates are research-only and not built
        # per-arch, so they are exempt.
        for role in DEVICE_ROLES:
            for aid in dev["roles"][role]:
                kind, entry = index[aid]
                if kind != "artifact":
                    continue
                _require(arch in entry["architectures"],
                         f"{where}.roles.{role}: artifact {aid!r} does not "
                         f"support arch {arch!r} (has {entry['architectures']})")
    return devices


def _device_unique_artifacts(dev, index):
    """Ordered unique artifact ids referenced by a device (candidates excluded)."""
    seen = []
    for role in DEVICE_ROLES:
        for aid in dev["roles"][role]:
            kind = index[aid][0]
            if kind == "artifact" and aid not in seen:
                seen.append(aid)
    return seen


def cmd_device_profiles(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    prof = _load_profiles(args.profiles)
    devices = validate_profiles(prof, artifacts, candidates(data))
    print(f"OK {PROFILES_SCHEMA}: {len(devices)} device profiles")
    for did, dev in devices.items():
        print(f"  {did}: arch={dev['arch']} ram_min_gb={dev['ram_min_gb']} "
              f"accel={dev['accel']} context={dev['context']} swap={dev['swap']}")
    return 0


def cmd_device_plan(args):
    data = load_manifest(args.manifest)
    artifacts = validate_manifest(data)
    prof = _load_profiles(args.profiles)
    devices = validate_profiles(prof, artifacts, candidates(data))
    _require(args.device in devices,
             f"unknown device id {args.device!r}; known: {sorted(devices)}")
    dev = devices[args.device]
    index = _artifact_index(artifacts, candidates(data))
    unique = _device_unique_artifacts(dev, index)
    total = 0
    for aid in unique:
        total += index[aid][1]["bytes"]
    print(f"device {args.device}: {len(unique)} unique artifacts, {total} known artifact bytes")
    for aid in unique:
        print(f"  {aid}: {index[aid][1]['bytes']} bytes")
    # Referenced research-only candidates are never on the kit and have no known
    # size; list them separately so the total above is not mistaken for the full
    # install footprint (the primary STT model is such a candidate).
    cand_ids = []
    for role in DEVICE_ROLES:
        for aid in dev["roles"][role]:
            if index[aid][0] == "candidate" and aid not in cand_ids:
                cand_ids.append(aid)
    if cand_ids:
        print("referenced research candidates (not on kit, unknown size, excluded from total):")
        for aid in cand_ids:
            print(f"  {aid}: unknown bytes")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="usb_manifest.py",
        description="Read-only, offline checker for the edge-llm artifact manifest.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_manifest(p):
        p.add_argument("--manifest", default=str(pathlib.Path(__file__).resolve().parent
                                                / "usb-build" / "artifacts.json"),
                       help="path to artifacts.json")

    add_manifest(sub.add_parser("validate", help="validate schema and path safety"))
    add_manifest(sub.add_parser("tsv", help="print legacy models.tsv rows"))
    v2 = sub.add_parser("v2-rows",
                        help="print profile|repo|filename|arch_csv rows for v2 consumers")
    add_manifest(v2)
    v2.add_argument("--tsv", default=str(DEFAULT_TSV),
                    help="path to models.tsv fallback (used only when the manifest is absent)")
    add_manifest(sub.add_parser("plan", help="deduped byte totals and review items"))

    verify = sub.add_parser("verify-kit", help="read-only verification of a kit tree")
    add_manifest(verify)
    verify.add_argument("kit", help="path to the prepared kit root")
    verify.add_argument("--full-hash", action="store_true",
                        help="hash each present file and check it against its SHA256SUMS entry")

    inventory = sub.add_parser(
        "inventory", help="print a Markdown inventory of a kit to stdout")
    add_manifest(inventory)
    inventory.add_argument("kit", help="path to the prepared kit root")
    inventory.add_argument("--date", metavar="YYYY-MM-DD", default=None,
                           help="generation date to print (default: today, UTC, "
                                "or SOURCE_DATE_EPOCH when set)")

    profiles = sub.add_parser(
        "device-profiles",
        help="device profile subcommands")
    profiles_sub = profiles.add_subparsers(dest="profiles_command", required=True)
    dp_validate = profiles_sub.add_parser(
        "validate", help="validate device-profiles.json against the manifest")
    add_manifest(dp_validate)
    dp_validate.add_argument("--profiles", default=str(DEFAULT_PROFILES),
                             help="path to device-profiles.json")

    dplan = sub.add_parser(
        "device-plan",
        help="deduplicated byte total and resolved id list for one device")
    add_manifest(dplan)
    dplan.add_argument("--profiles", default=str(DEFAULT_PROFILES),
                       help="path to device-profiles.json")
    dplan.add_argument("--device", required=True,
                       help="device id to plan (e.g. pi5-4gb)")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "validate": cmd_validate,
        "tsv": cmd_tsv,
        "v2-rows": cmd_v2_rows,
        "plan": cmd_plan,
        "verify-kit": cmd_verify_kit,
        "inventory": cmd_inventory,
        "device-plan": cmd_device_plan,
    }
    try:
        if args.command == "device-profiles":
            if args.profiles_command != "validate":
                _fail(f"unknown device-profiles subcommand {args.profiles_command!r}")
            return cmd_device_profiles(args)
        return handlers[args.command](args)
    except ManifestError as exc:
        print(f"ERROR: {_printable(exc)}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"ERROR: {_printable(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())