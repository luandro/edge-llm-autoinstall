"""Sync, rejection and read-only fixture tests for scripts/usb_manifest.py.

Proves the manifest stays in sync with the hand-maintained lists and that the
checker rejects unsafe manifests and never mutates a kit. No network access.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
import unittest.mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
MANIFEST = SCRIPTS / "usb-build" / "artifacts.json"

_spec = importlib.util.spec_from_file_location("usb_manifest", SCRIPTS / "usb_manifest.py")
usb_manifest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(usb_manifest)


def load():
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


class Utf8StringIO(io.StringIO):
    """A StringIO that encodes as strict UTF-8 on write, like a real stdout.

    A lone surrogate in anything printed raises UnicodeEncodeError inside
    main(); io.StringIO itself would have accepted it.
    """

    def write(self, text):
        text.encode("utf-8")
        return super().write(text)


def run_cli(*args):
    """Run the checker in-process, returning (code, stdout, stderr)."""
    out, err = Utf8StringIO(), Utf8StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = usb_manifest.main(list(args))
    return code, out.getvalue(), err.getvalue()


def write_manifest(root, data):
    path = Path(root) / "artifacts.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def surrogate_variants(node, where="$"):
    """Yield (site, variant) for every string in a JSON document, keys included.

    variant is node with only that string replaced by a lone surrogate, which
    JSON accepts and UTF-8 cannot encode.
    """
    if isinstance(node, str):
        yield where, "\ud800"
    elif isinstance(node, dict):
        for key, value in node.items():
            renamed = dict(node)
            del renamed[key]
            renamed[key + "\ud800"] = value
            yield f"{where} key {key!r}", renamed
            for site, variant in surrogate_variants(value, f"{where}.{key}"):
                yield site, {**node, key: variant}
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            for site, variant in surrogate_variants(value, f"{where}[{idx}]"):
                items = list(node)
                items[idx] = variant
                yield site, items


class TestSyncWithLegacyLists(unittest.TestCase):
    def test_tsv_matches_models_tsv(self):
        expected = (SCRIPTS / "usb-build" / "models.tsv").read_text(encoding="utf-8").rstrip("\n")
        code, out, err = run_cli("tsv", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        self.assertEqual(out.rstrip("\n"), expected)

    def test_profiles_match_arm64_cross_model_list(self):
        script = (SCRIPTS / "build-arm64-cross.sh").read_text(encoding="utf-8")
        # The explicit aarch64 LLM model list in the for-loop pairs; Whisper
        # (ggml-base.bin) is published separately below the loop, so filter to
        # the .gguf entries the loop actually names.
        expected = set()
        for chunk in script.replace("\\\n", " ").split("for pair in ")[1].split("; do")[0].split():
            chunk = chunk.strip("'")
            if ":" in chunk and chunk.endswith(".gguf"):
                expected.add(chunk.split(":", 1)[1])
        self.assertTrue(expected, "failed to parse aarch64 model list")
        data = load()
        aarch64_gguf = {a["filename"] for a in data["artifacts"]
                        if "aarch64" in a["architectures"] and a["filename"].endswith(".gguf")}
        self.assertEqual(aarch64_gguf, expected)

    def test_rehearse_expected_set_is_subset(self):
        source = (SCRIPTS / "usb-build" / "rehearse.py").read_text(encoding="utf-8")
        # rehearse.py's expected set is the x86_64 superset (base + lfm + gemma).
        expected = set()
        for line in source.splitlines():
            if ".gguf\"" in line and ("Qwen3.5" in line or "LFM3" in line or "gemma" in line):
                for token in line.replace("{", " ").replace("}", " ").replace(",", " ").split():
                    if token.endswith(".gguf\"") or token.endswith(".gguf"):
                        expected.add(token.strip('",'))
        self.assertTrue(expected, "failed to parse rehearse expected set")
        data = load()
        manifest_files = {a["filename"] for a in data["artifacts"]}
        self.assertTrue(expected <= manifest_files,
                        f"rehearse expects {expected - manifest_files} missing from manifest")


class TestRejections(unittest.TestCase):
    def setUp(self):
        self.base = load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _reject(self, mutate, needle):
        data = json.loads(json.dumps(self.base))
        mutate(data)
        path = write_manifest(self.tmp.name, data)
        code, _, err = run_cli("validate", "--manifest", str(path))
        self.assertNotEqual(code, 0, f"expected rejection for {needle}")
        self.assertIn(needle.lower(), err.lower())

    def _set(self, field, value):
        """A mutate() for _reject() that sets one field of the first artifact."""
        return lambda data: data["artifacts"][0].__setitem__(field, value)

    def test_absolute_path_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("kit_path", "/etc/passwd"),
                     "absolute")

    def test_dotdot_path_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("kit_path", "a/../../etc"),
                     "'..'")

    def test_secret_like_key_rejected(self):
        def mutate(d):
            d["artifacts"][0]["api_key"] = "x"
        self._reject(mutate, "secret")

    def test_adapter_without_base_dependency_rejected(self):
        def mutate(d):
            adapter = next(a for a in d["artifacts"] if a["id"] == "lfm3-hermes-lora-f16")
            adapter["dependencies"] = []
        self._reject(mutate, "base dependency")

    def test_adapter_marked_standalone_rejected(self):
        def mutate(d):
            adapter = next(a for a in d["artifacts"] if a["id"] == "lfm3-hermes-lora-f16")
            adapter["standalone_load"] = True
        self._reject(mutate, "standalone")

    def test_standalone_with_dependencies_rejected(self):
        def mutate(d):
            base = next(a for a in d["artifacts"] if a["id"] == "qwen35-08b-q4")
            base["dependencies"] = ["qwen35-2b-q4"]
        self._reject(mutate, "standalone")

    def test_standalone_load_non_bool_rejected(self):
        def mutate(d):
            d["artifacts"][0]["standalone_load"] = 1
        self._reject(mutate, "standalone_load")

    def test_fallback_unknown_filename_rejected(self):
        def mutate(d):
            d["artifacts"][0]["fallback"] = "does-not-exist.gguf"
        self._reject(mutate, "fallback")

    def test_fallback_non_standalone_rejected(self):
        def mutate(d):
            # Point a fallback at the LoRA adapter, which is not standalone.
            d["artifacts"][0]["fallback"] = "LFM3-1.7B-harbor-hermes-lora-F16.gguf"
        self._reject(mutate, "standalone_load")

    def test_bare_dotdot_filename_rejected(self):
        def mutate(d):
            d["artifacts"][0]["filename"] = ".."
        self._reject(mutate, "filename")

    def test_backslash_in_kit_path_rejected(self):
        def mutate(d):
            d["artifacts"][0]["kit_path"] = "portable\\{arch}\\x"
        self._reject(mutate, "backslash")

    def test_dot_segment_in_kit_path_rejected(self):
        def mutate(d):
            d["artifacts"][0]["kit_path"] = "portable/./{arch}/x"
        self._reject(mutate, "'.'")

    def test_kit_path_without_arch_placeholder_rejected(self):
        def mutate(d):
            d["artifacts"][0]["kit_path"] = "portable/x86_64/llm/x"
        self._reject(mutate, "{arch}")

    def test_evidence_ref_unsafe_rejected(self):
        def mutate(d):
            d["artifacts"][0]["evidence"][0]["ref"] = "/etc/passwd"
        self._reject(mutate, "absolute")

    def test_secret_like_filename_rejected(self):
        def mutate(d):
            d["artifacts"][0]["filename"] = "id_rsa"
        self._reject(mutate, "secret")

    def test_nul_byte_in_filename_rejected(self):
        def mutate(d):
            d["artifacts"][0]["filename"] = "model\x00.gguf"
        self._reject(mutate, "NUL")

    def test_tsv_delimiters_in_repo_filename_and_profile_rejected(self):
        # validate used to accept a tab or a newline in repo and filename, so
        # tsv printed them into the legacy rows as an extra column or row.
        # profile is the first field of those rows.
        def renamed(data, new):
            # kit_path must end with the filename, bundle_files must name it
            # and other artifacts name it as their fallback: rename it in all
            # of them, so that only the delimiter in it can reject it.
            old = data["artifacts"][0]["filename"]
            for art in data["artifacts"]:
                for field in ("filename", "kit_path", "fallback"):
                    if art.get(field) is not None:
                        art[field] = art[field].replace(old, new)
                art["bundle_files"] = [new if b == old else b
                                       for b in art["bundle_files"]]

        def repo(data, char):
            data["artifacts"][0]["repo"] = "owner" + char + "name"

        def filename(data, char):
            renamed(data, "model" + char + ".gguf")

        def profile(data, char):
            # The top-level list has to agree, or validate rejects for that.
            name = data["artifacts"][0]["profiles"][0] + char
            data["profiles"][0] = data["artifacts"][0]["profiles"][0] = name

        # Tab, newline and carriage return, then the other control characters
        # and line separators a row reader or a terminal can act on.
        for char in ("\t", "\n", "\r", "\x0b", "\x0c", "\x1c", "\x1e",
                     "\x1b", "\x7f", "\x85", "\u2028", "\u2029", "|"):
            for field, mutate in (("repo", repo), ("filename", filename),
                                  ("profiles[0]", profile)):
                with self.subTest(char=f"U+{ord(char):04X}", field=field):
                    data = json.loads(json.dumps(self.base))
                    mutate(data, char)
                    path = write_manifest(self.tmp.name, data)
                    code, out, err = run_cli("validate", "--manifest", str(path))
                    self.assertEqual(code, 2, out + err)
                    self.assertIn(f"artifacts[0].{field}", err.lower())
                    self.assertIn("control characters", err.lower())
                    self.assertEqual(out, "")
                    # Rejected before a row is printed: no extra column or row
                    # can reach the legacy models.tsv reader.
                    code, out, err = run_cli("tsv", "--manifest", str(path))
                    self.assertEqual(code, 2, out + err)
                    self.assertEqual(out, "")

    def test_id_with_trailing_newline_rejected(self):
        # '$' also matches in front of a trailing newline, so the id pattern
        # let an id that ends in one through. plan and verify-kit start their
        # rows with the id.
        self._reject(self._set("id", "qwen35-08b-q4\n"), "control characters")

    def test_lone_surrogate_in_path_fields_rejected(self):
        # JSON accepts the "\ud800" escape, but neither the filesystem nor a
        # UTF-8 stdout can encode it. It used to pass validate and crash
        # verify-kit and tsv with a traceback.

        def kit_path(d):
            d["artifacts"][0]["kit_path"] = \
                "portable/{arch}/llm/\ud800/" + d["artifacts"][0]["filename"]

        def bundle_file(d):
            d["artifacts"][0]["bundle_files"].append("\ud800.bin")

        for field, mutate in (("filename", self._set("filename", "\ud800.gguf")),
                              ("bundle_files", bundle_file),
                              ("kit_path", kit_path),
                              ("repo", self._set("repo", "owner/\ud800"))):
            with self.subTest(field=field):
                self._reject(mutate, "lone surrogate")

    def test_lone_surrogate_in_non_path_strings_rejected(self):
        # Only the path-like fields had a check of their own. A lone
        # surrogate in a profile name or a pending license id passed
        # validate, then tsv or plan raised UnicodeEncodeError from print().
        def profile(d):
            # The top-level list has to agree, or validate rejects for that.
            d["profiles"][0] = d["artifacts"][0]["profiles"][0] = "\ud800"

        def license_id(d):
            d["artifacts"][0]["license"] = {"id": "\ud800", "review": "pending"}

        for field, command, mutate in (("profiles[]", "tsv", profile),
                                       ("license.id", "plan", license_id)):
            with self.subTest(field=field):
                data = json.loads(json.dumps(self.base))
                mutate(data)
                path = write_manifest(self.tmp.name, data)
                code, out, err = run_cli(command, "--manifest", str(path))
                self.assertEqual(code, 2, out + err)
                self.assertIn("lone surrogate", err.lower())
                self.assertEqual(out, "")

    def test_braces_outside_kit_path_placeholder_rejected(self):
        # verify-kit expands {arch} in kit_path only. A filename or bundle
        # file holding it is looked for under one name and stat'ed under
        # another, so it must fail here with a clear message, not as MISSING.

        def kit_path(d):
            d["artifacts"][0]["kit_path"] = \
                "portable/{arch}/{models}/" + d["artifacts"][0]["filename"]

        def bundle_file(d):
            d["artifacts"][0]["bundle_files"].append("llama-server-{arch}")

        for field, mutate in (("filename", self._set("filename", "model-{arch}.gguf")),
                              ("bundle_files", bundle_file),
                              ("kit_path", kit_path)):
            with self.subTest(field=field):
                self._reject(mutate, "braces")

    def test_kit_path_must_end_with_the_filename(self):
        # Otherwise presence is checked on one path and stat/hash on another.
        def mutate(d):
            d["artifacts"][0]["kit_path"] = \
                "portable/{arch}/llm/Qwen3.5-0.8B-Q4_K_M.gguf/other.gguf"
        self._reject(mutate, "must end with the artifact filename")

    def test_kit_path_cannot_put_the_bundle_in_the_kit_root(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("kit_path", "{arch}"),
                     "kit root")

    def test_repo_dotdot_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", ".."), "'..'")

    def test_repo_dot_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", "owner/."), "'.'")

    def test_repo_backslash_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", "owner\\name"),
                     "backslash")

    def test_repo_tilde_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", "~/models"),
                     "absolute")

    def test_repo_empty_segment_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", "owner//name"),
                     "empty path segment")

    def test_repo_secret_like_rejected(self):
        self._reject(lambda d: d["artifacts"][0].__setitem__("repo", "owner/id_rsa"),
                     "secret")

    def test_generated_from_unsafe_rejected(self):
        def mutate(d):
            d["generated_from"] = "../etc/passwd"
        self._reject(mutate, "generated_from")

    def test_locked_artifact_must_record_hash_size_and_revision(self):
        # verify-kit reads a null sha256 as UNLOCKED, so "locked" cannot
        # stand on a missing hash, size or revision.
        for field in ("sha256", "bytes", "revision"):
            with self.subTest(field=field):
                self._reject(lambda d, f=field: d["artifacts"][0].__setitem__(f, None),
                             "locked")

    def test_self_fallback_rejected(self):
        def mutate(d):
            d["artifacts"][0]["fallback"] = d["artifacts"][0]["filename"]
        self._reject(mutate, "own filename")

    def test_arch_mismatched_dependency_rejected(self):
        def mutate(d):
            # The LoRA ships for both architectures, so its base must too.
            base = next(a for a in d["artifacts"] if a["id"] == "lfm3-17b-q4")
            base["architectures"] = ["x86_64"]
        self._reject(mutate, "aarch64")

    def test_arch_mismatched_fallback_rejected(self):
        def mutate(d):
            # The 0.8B model also runs on aarch64, where the x86_64-only
            # Gemma cannot serve as its fallback.
            d["artifacts"][0]["fallback"] = "gemma-4-E4B-it-Q4_K_M.gguf"
        self._reject(mutate, "aarch64")

    def test_top_level_profiles_must_be_strings(self):
        # Sorting a mixed list used to raise an uncaught TypeError.
        def mutate(d):
            d["profiles"] = [4] + d["profiles"][1:]
        self._reject(mutate, "profiles")

    def test_duplicate_shared_4b_byte_count_is_deduped(self):
        data = load()
        shared = [a for a in data["artifacts"] if a["filename"] == "Qwen3.5-4B-Q4_K_M.gguf"]
        self.assertEqual(len(shared), 1, "4B artifact must be a single shared entry")
        self.assertEqual(shared[0]["profiles"], ["pi16", "nuc16"])
        # A second entry with the same filename must be rejected outright.
        clone = json.loads(json.dumps(shared[0]))
        clone["id"] = "qwen35-4b-clone"
        data["artifacts"].append(clone)
        path = write_manifest(self.tmp.name, data)
        code, _, err = run_cli("validate", "--manifest", str(path))
        self.assertNotEqual(code, 0)
        self.assertIn("duplicate filename", err.lower())

    def test_duplicate_byte_count_deduped_in_plan(self):
        # Two artifacts sharing a filename would double-count; the plan de-dupes
        # by (filename, key). Prove the printed total is that deduped sum.
        code, out, err = run_cli("plan", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        self.assertIn("x86_64: 7 artifacts", out)
        artifacts = load()["artifacts"]
        for arch in usb_manifest.ARCHES:
            selected = [a for a in artifacts if arch in a["architectures"]]
            deduped = {a["filename"]: a["bytes"] for a in selected if a["bytes"] is not None}
            with self.subTest(arch=arch):
                self.assertIn(f"  {arch}: {len(selected)} artifacts, "
                              f"{sum(deduped.values())} bytes", out)
        # The dedupe itself: validate rejects duplicate filenames, so only a
        # crafted list can show a shared file counting once.
        shared = [{"filename": "a.gguf", "bytes": 10}, {"filename": "a.gguf", "bytes": 10},
                  {"filename": "b.gguf", "bytes": 5}, {"filename": "c.gguf", "bytes": None}]
        self.assertEqual(usb_manifest._dedup_total(shared, lambda a: "x86_64"), 15)


class TestVerifyKitFixture(unittest.TestCase):
    """A fixture kit whose path contains a space, with deliberate defects."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "kit with space"
        self.kit = self.root / "edge-llm-usb"
        self.data = load()
        for art in self.data["artifacts"]:
            for arch in art["architectures"]:
                kit_path = art["kit_path"].replace("{arch}", arch)
                bundle = self.kit / Path(kit_path).parent
                bundle.mkdir(parents=True, exist_ok=True)
                model = bundle / art["filename"]
                model.write_bytes(b"fixture-" + art["id"].encode())
                art["sha256"] = hashlib.sha256(model.read_bytes()).hexdigest()
                art["bytes"] = model.stat().st_size
                for extra in art["bundle_files"]:
                    if extra != art["filename"]:
                        (bundle / extra).write_bytes(b"bin")
                lines = []
                for name in art["bundle_files"]:
                    h = hashlib.sha256((bundle / name).read_bytes()).hexdigest()
                    lines.append(f"{h}  {name}")
                (bundle / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.manifest = write_manifest(self.tmp.name, self.data)

    def _first_kit_path(self, art):
        return art["kit_path"].replace("{arch}", art["architectures"][0])

    def _snapshot(self):
        entries = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames.sort()
            for name in sorted(filenames):
                full = Path(dirpath) / name
                entries.append((str(full.relative_to(self.root)),
                                "link" if full.is_symlink() else full.read_bytes()))
            for name in sorted(dirnames):
                full = Path(dirpath) / name
                if full.is_symlink():
                    entries.append((str(full.relative_to(self.root)), "link"))
        return entries

    def _save(self):
        self.manifest = write_manifest(self.tmp.name, self.data)

    def _bundle(self, art, arch):
        return (self.kit / art["kit_path"].replace("{arch}", arch)).parent

    def _verify(self, *extra):
        return run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest), *extra)

    def test_clean_kit_passes_and_is_unchanged(self):
        before = self._snapshot()
        code, out, err = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_missing_file_detected(self):
        art = self.data["artifacts"][0]
        (self.kit / self._first_kit_path(art)).unlink()
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("MISSING", out)

    def test_corrupt_hash_detected(self):
        art = self.data["artifacts"][0]
        bundle = self.kit / Path(self._first_kit_path(art)).parent
        sums = bundle / "SHA256SUMS"
        # Corrupt the recorded hash for the model, not the file, so a
        # non-full-hash run must still notice the mismatch.
        lines = []
        for line in sums.read_text(encoding="utf-8").splitlines():
            h, name = line.split()
            if name == art["filename"]:
                h = "0" * 64
            lines.append(f"{h}  {name}")
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("MISMATCH", out)

    def test_corrupt_file_full_hash_detected(self):
        art = self.data["artifacts"][0]
        (self.kit / self._first_kit_path(art)).write_bytes(b"tampered")
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest",
                               str(self.manifest), "--full-hash")
        self.assertNotEqual(code, 0)
        self.assertIn("MISMATCH", out)

    def test_missing_bundle_binary_detected(self):
        # Deleting a non-model bundle file (llama-server) must fail, not pass.
        art = self.data["artifacts"][0]
        bundle = self.kit / Path(self._first_kit_path(art)).parent
        binary = next(b for b in art["bundle_files"] if b != art["filename"])
        (bundle / binary).unlink()
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("MISSING", out)

    def test_corrupt_bundle_binary_full_hash_detected(self):
        # Corrupting llama-server must fail under --full-hash.
        art = self.data["artifacts"][0]
        bundle = self.kit / Path(self._first_kit_path(art)).parent
        binary = next(b for b in art["bundle_files"] if b != art["filename"])
        (bundle / binary).write_bytes(b"tampered-binary")
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest",
                               str(self.manifest), "--full-hash")
        self.assertNotEqual(code, 0)
        self.assertIn("MISMATCH", out)

    def test_missing_sums_entry_detected(self):
        # Dropping a bundle file's line from SHA256SUMS must fail.
        art = self.data["artifacts"][0]
        bundle = self.kit / Path(self._first_kit_path(art)).parent
        sums = bundle / "SHA256SUMS"
        binary = next(b for b in art["bundle_files"] if b != art["filename"])
        lines = [ln for ln in sums.read_text(encoding="utf-8").splitlines()
                 if ln.split()[1] != binary]
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("MISMATCH", out)

    def test_missing_aarch64_bundle_detected(self):
        # A kit with portable/aarch64 missing must fail even though x86_64 is fine.
        art = next(a for a in self.data["artifacts"] if "aarch64" in a["architectures"])
        arm = self.kit / art["kit_path"].replace("{arch}", "aarch64")
        bundle = arm.parent
        for child in sorted(bundle.iterdir()):
            child.unlink()
        bundle.rmdir()
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("MISSING", out)

    def test_symlink_escape_detected_and_refused(self):
        art = self.data["artifacts"][0]
        model = self.kit / self._first_kit_path(art)
        outside = Path(self.tmp.name) / "outside.gguf"
        outside.write_bytes(b"outside")
        model.unlink()
        model.symlink_to(outside)
        before = self._snapshot()
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("ESCAPE", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_ancestor_symlink_escape_detected(self):
        # A symlinked ancestor dir (portable) pointing outside must be caught.
        art = self.data["artifacts"][0]
        outside = Path(self.tmp.name) / "outside-tree"
        outside.mkdir()
        portable = self.kit / "portable"
        for child in sorted(portable.iterdir()):
            child.rename(outside / child.name)
        portable.rmdir()
        portable.symlink_to(outside)
        code, out, _ = run_cli("verify-kit", str(self.kit), "--manifest", str(self.manifest))
        self.assertNotEqual(code, 0)
        self.assertIn("ESCAPE", out)

    def test_full_hash_mode(self):
        code, out, err = run_cli("verify-kit", str(self.kit), "--manifest",
                                 str(self.manifest), "--full-hash")
        self.assertEqual(code, 0, out + err)

    def test_null_sha256_model_is_hashed_by_full_hash(self):
        # Same size, different bytes: only a hash can tell, and with no
        # manifest hash the kit's SHA256SUMS is the only reference.
        art = self.data["artifacts"][0]
        art["sha256"], art["status"] = None, "unlocked"
        self._save()
        for arch in art["architectures"]:
            model = self.kit / art["kit_path"].replace("{arch}", arch)
            model.write_bytes(b"x" * model.stat().st_size)
        code, out, err = self._verify()
        self.assertEqual(code, 0, out + err)  # without --full-hash SHA256SUMS is trusted
        self.assertIn(f"UNLOCKED {art['id']}[", out)
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 1, out + err)
        for arch in art["architectures"]:
            self.assertIn(f"MISMATCH {art['id']}[{arch}]: {art['filename']} hash", out)
        self.assertNotIn(f"OK {art['id']}[", out)

    def test_null_sha256_size_is_checked_without_full_hash(self):
        art = self.data["artifacts"][0]
        art["sha256"], art["status"] = None, "unlocked"
        self._save()
        model = self.kit / self._first_kit_path(art)
        model.write_bytes(b"truncated")
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        arch = art["architectures"][0]
        self.assertIn(f"MISMATCH {art['id']}[{arch}]: {art['filename']} size", out)

    def test_malformed_sums_line_detected(self):
        # A line sha256sum -c cannot parse used to be dropped silently.
        art = self.data["artifacts"][0]
        sums = self._bundle(art, "x86_64") / "SHA256SUMS"
        text = sums.read_text(encoding="utf-8")
        for bad in ("garbage\n", text.splitlines()[0] + " extra-field\n"):
            with self.subTest(line=bad.strip()):
                sums.write_text(text + bad, encoding="utf-8")
                code, out, err = self._verify()
                self.assertEqual(code, 1, out + err)
                self.assertIn("malformed", out)
        # Blank lines are the only thing a reader may skip.
        sums.write_text(text + "\n\n", encoding="utf-8")
        code, out, err = self._verify()
        self.assertEqual(code, 0, out + err)

    def test_duplicate_sums_entry_detected(self):
        # A repeated filename used to override the earlier digest silently.
        art = self.data["artifacts"][0]
        sums = self._bundle(art, "x86_64") / "SHA256SUMS"
        text = sums.read_text(encoding="utf-8")
        conflicting = f"{'0' * 64}  {art['filename']}\n"
        for extra in (conflicting, text):
            with self.subTest(identical=extra == text):
                sums.write_text(text + extra, encoding="utf-8")
                code, out, err = self._verify()
                self.assertEqual(code, 1, out + err)
                self.assertIn("duplicate", out)

    def test_extra_file_detected_on_both_arches(self):
        art = self.data["artifacts"][0]
        self.assertEqual(art["architectures"], ["aarch64", "x86_64"])
        for arch in art["architectures"]:
            with self.subTest(arch=arch):
                extra = self._bundle(art, arch) / "stray.bin"
                extra.write_bytes(b"stray")
                code, out, err = self._verify()
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"EXTRA {extra.relative_to(self.kit)}", out)
                extra.unlink()

    def test_undeclared_arch_bundle_dir_is_extra(self):
        # Gemma is declared for x86_64 only; a bundle built for aarch64 is
        # not part of the manifest and must not pass unnoticed.
        art = next(a for a in self.data["artifacts"] if a["id"] == "gemma-4-e4b-q4")
        self.assertEqual(art["architectures"], ["x86_64"])
        self._bundle(art, "aarch64").mkdir(parents=True)
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("EXTRA portable/aarch64/llm/gemma-4-E4B-it-Q4_K_M.gguf/", out)

    def test_extra_subdirectory_and_broken_symlink_detected(self):
        art = self.data["artifacts"][0]
        bundle = self._bundle(art, "x86_64")
        (bundle / "scratch").mkdir()
        (bundle / "dangling").symlink_to("missing-target")
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("EXTRA portable/x86_64/llm/Qwen3.5-0.8B-Q4_K_M.gguf/scratch", out)
        self.assertIn("EXTRA portable/x86_64/llm/Qwen3.5-0.8B-Q4_K_M.gguf/dangling", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_escaping_symlink_inside_extra_subdir_detected(self):
        art = self.data["artifacts"][0]
        sub = self._bundle(art, "x86_64") / "scratch"
        sub.mkdir()
        outside = Path(self.tmp.name) / "outside.gguf"
        outside.write_bytes(b"outside")
        (sub / "link").symlink_to(outside)
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("EXTRA", out)
        self.assertIn("ESCAPE", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_declared_files_are_not_extra_when_bundle_is_incomplete(self):
        art = self.data["artifacts"][0]
        (self.kit / self._first_kit_path(art)).unlink()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("MISSING", out)
        self.assertNotIn("EXTRA", out)

    def test_symlink_loop_on_declared_file_is_reported_not_raised(self):
        # Path.resolve() raises RuntimeError on a loop before Python 3.13.
        art = self.data["artifacts"][0]
        model = self.kit / self._first_kit_path(art)
        model.unlink()
        model.symlink_to(model.name)
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("ESCAPE", out)
        self.assertIn("OK ", out)  # the rest of the kit is still verified
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_symlink_loop_as_extra_entry_is_reported_not_raised(self):
        art = self.data["artifacts"][0]
        loop = self._bundle(art, "x86_64") / "loop"
        loop.symlink_to("loop")
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("ESCAPE", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_symlink_loop_on_ancestor_dir_is_reported_not_raised(self):
        art = self.data["artifacts"][0]
        base = self.kit / "portable" / "x86_64"
        base.rename(base.with_name("x86_64-real"))
        base.symlink_to(base.name)
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"ESCAPE {art['id']}[x86_64]", out)
        self.assertIn(f"OK {art['id']}[aarch64]", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_kit_path_not_naming_model_is_rejected_before_verification(self):
        art = self.data["artifacts"][0]
        art["kit_path"] = "portable/{arch}/llm/Qwen3.5-0.8B-Q4_K_M.gguf/other.gguf"
        self._save()
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 2, out + err)
        self.assertIn("must end with the artifact filename", err)
        self.assertEqual(out, "")

    def test_lone_surrogate_is_rejected_before_verification(self):
        # os.stat() used to raise UnicodeEncodeError here, which main() does
        # not catch: a traceback and exit code 1, the "problems found" code.
        art = self.data["artifacts"][0]
        art["filename"] = "\ud800.gguf"
        art["kit_path"] = "portable/{arch}/llm/\ud800.gguf"
        self._save()
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 2, out + err)
        self.assertIn("lone surrogate", err.lower())
        self.assertEqual(out, "")

    def test_undecodable_extra_file_name_is_reported_not_raised(self):
        # A kit file whose name is not valid UTF-8 arrives as a lone
        # surrogate (surrogateescape). The EXTRA line then raised
        # UnicodeEncodeError from print(), which main() does not catch.
        art = self.data["artifacts"][0]
        (self._bundle(art, "x86_64") / "stray-\udcff.bin").write_bytes(b"stray")
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("EXTRA portable/x86_64/llm/Qwen3.5-0.8B-Q4_K_M.gguf/"
                      "stray-\\udcff.bin (not in any bundle_files)", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_undecodable_symlink_and_kit_names_are_reported_not_raised(self):
        # The same for an ESCAPE line, which also carries the kit path: here
        # the kit directory's own name is not valid UTF-8.
        outside = Path(self.tmp.name) / "outside.gguf"
        outside.write_bytes(b"outside")
        renamed = self.kit.with_name("kit-\udcff")
        self.kit.rename(renamed)
        self.kit = renamed
        art = self.data["artifacts"][0]
        (self._bundle(art, "x86_64") / "link-\udcff").symlink_to(outside)
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("ESCAPE qwen35-08b-q4[x86_64]: symlink leaves the kit or "
                      "cannot be resolved: ", out)
        self.assertIn("/kit-\\udcff/portable/x86_64/llm/Qwen3.5-0.8B-Q4_K_M.gguf/"
                      "link-\\udcff\n", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

    def test_undecodable_kit_path_in_an_error_is_printed_not_raised(self):
        missing = self.root / "kit-\udcff"
        code, out, err = run_cli("verify-kit", str(missing),
                                 "--manifest", str(self.manifest))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("ERROR: kit is not a directory: ", err)
        self.assertIn("kit-\\udcff\n", err)

    def test_within_or_none_treats_a_stat_value_error_as_an_escape(self):
        # It promises never to raise but caught only OSError. os.stat()
        # raises UnicodeEncodeError for a path it cannot encode and
        # ValueError for one with a NUL byte; the first is a ValueError too.
        path = self.kit / "model.gguf"
        errors = (ValueError("embedded null byte"),
                  UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"))
        for error in errors:
            with self.subTest(error=type(error).__name__), \
                    unittest.mock.patch.object(usb_manifest.os, "stat", side_effect=error):
                self.assertEqual(usb_manifest._within_or_none(self.kit, path), path)

    def test_every_manifest_string_is_rejected_before_any_command_prints(self):
        # Sweep for the whole class: JSON accepts a lone surrogate at any
        # site, key or value. Each one must be rejected before any
        # subcommand prints, wherever it sits.
        path = Path(self.tmp.name) / "variant.json"
        commands = (("validate",), ("tsv",), ("plan",), ("verify-kit", str(self.kit)))
        sites = 0
        for site, variant in surrogate_variants(self.data):
            sites += 1
            path.write_text(json.dumps(variant), encoding="utf-8")
            for command in commands:
                with self.subTest(site=site, command=command[0]):
                    code, out, err = run_cli(*command, "--manifest", str(path))
                    self.assertEqual(code, 2, out + err)
                    self.assertEqual(out, "")
                    # load_manifest() rejects the schema key and value itself.
                    if site not in ("$ key 'schema'", "$.schema"):
                        self.assertIn("lone surrogate", err.lower())
        self.assertGreater(sites, 100)

    def test_omitted_hash_size_or_revision_is_rejected_not_a_keyerror(self):
        # validate read sha256, bytes and revision with .get(), so an omitted
        # key passed as null: removing sha256 from the unlocked LFM3 entry made
        # validate succeed while plan raised an uncaught KeyError. verify-kit
        # reads the field by subscript too, but only once the bundle is
        # present, which is why this runs against the complete fixture kit.
        pristine = json.loads(json.dumps(self.data))
        commands = (("validate",), ("tsv",), ("plan",), ("verify-kit", str(self.kit)))
        for idx, art in enumerate(pristine["artifacts"]):
            for field in ("sha256", "bytes", "revision"):
                with self.subTest(artifact=art["id"], field=field):
                    self.data = json.loads(json.dumps(pristine))
                    del self.data["artifacts"][idx][field]
                    self._save()
                    for command in commands:
                        code, out, err = run_cli(*command, "--manifest", str(self.manifest))
                        self.assertEqual(code, 2, out + err)
                        self.assertEqual(out, "")
                        self.assertIn(f"ERROR: artifacts[{idx}].{field}: must be recorded "
                                      "as a value or null", err)

    def test_null_hash_size_or_revision_is_usable_by_every_command(self):
        # An explicit null is how an artifact says a value is not recorded. It
        # stays valid, and the commands that read the field by subscript treat
        # it as not recorded instead of raising KeyError.
        pristine = json.loads(json.dumps(self.data))
        for idx, art in enumerate(pristine["artifacts"]):
            for field in ("sha256", "bytes", "revision"):
                with self.subTest(artifact=art["id"], field=field):
                    self.data = json.loads(json.dumps(pristine))
                    # Only an unlocked artifact may leave a field null.
                    self.data["artifacts"][idx].update({field: None, "status": "unlocked"})
                    self._save()
                    for command in ("validate", "tsv", "plan"):
                        code, out, err = run_cli(command, "--manifest", str(self.manifest))
                        self.assertEqual(code, 0, err)
                        if command == "plan":
                            self.assertIn(f"{art['id']}: null field(s) or unlocked", out)
                    code, out, err = self._verify("--full-hash")
                    self.assertEqual(code, 0, out + err)
                    for arch in art["architectures"]:
                        self.assertIn(f"OK {art['id']}[{arch}]: ", out)
                        if field == "sha256":
                            self.assertIn(f"UNLOCKED {art['id']}[{arch}]: no sha256 "
                                          "recorded in manifest", out)


class TestCliHelp(unittest.TestCase):
    def test_full_hash_help_names_the_sha256sums_check(self):
        # --full-hash checks each file against its SHA256SUMS entry; it does
        # not replace that check.
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as stop:
            usb_manifest.main(["verify-kit", "--help"])
        self.assertEqual(stop.exception.code, 0, err.getvalue())
        # argparse re-wraps help to the terminal width; compare words.
        help_text = " ".join(out.getvalue().split())
        self.assertIn("check it against its SHA256SUMS entry", help_text)
        self.assertNotIn("instead of trusting", help_text)


class TestNoNetwork(unittest.TestCase):
    def test_socket_use_fails_closed(self):
        """Prove no code path opens a socket: patch socket to raise."""

        def boom(*args, **kwargs):
            raise AssertionError("network access attempted")

        with unittest.mock.patch.object(socket, "socket", boom), \
                unittest.mock.patch.object(socket, "create_connection", boom):
            code, _, err = run_cli("validate", "--manifest", str(MANIFEST))
            self.assertEqual(code, 0, err)
            code, _, err = run_cli("plan", "--manifest", str(MANIFEST))
            self.assertEqual(code, 0, err)


if __name__ == "__main__":
    unittest.main()