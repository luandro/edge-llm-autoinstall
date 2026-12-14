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
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
MANIFEST = SCRIPTS / "usb-build" / "artifacts.json"

_spec = importlib.util.spec_from_file_location("usb_manifest", SCRIPTS / "usb_manifest.py")
usb_manifest = importlib.util.module_from_spec(_spec)
# Register before exec so rehearse.py's `from usb_manifest import ...` reuses
# this exact module object (its selection is then the one under test).
sys.modules["usb_manifest"] = usb_manifest
_spec.loader.exec_module(usb_manifest)

# Import the rehearsal as a module so the tests exercise its real per-arch
# selection (required_models/stt_model) instead of re-deriving the rule.
_rehearse_spec = importlib.util.spec_from_file_location(
    "rehearse", SCRIPTS / "usb-build" / "rehearse.py")
rehearse = importlib.util.module_from_spec(_rehearse_spec)
_rehearse_spec.loader.exec_module(rehearse)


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


def catalog_rows(manifest_path=None, tsv_path=None):
    """The v2 catalog rows, read through the module under test."""
    return usb_manifest.load_v2_rows(manifest_path, tsv_path)


def expected_models(arch, rows=None):
    """The LLM bundle filenames rehearse.py must find for one architecture.

    rehearse.py now derives its expected set from the catalog rows instead of a
    hardcoded literal, so the test reads the same rows and applies the same
    rule: every non-STT row whose architectures include arch.
    """
    rows = catalog_rows() if rows is None else rows
    return {filename for _profile, _repo, filename, arch_csv in rows
            if _profile != "stt" and arch in arch_csv.split(",")}


def stt_model(arch, rows=None):
    """The STT filename rehearse.py must find for one architecture."""
    rows = catalog_rows() if rows is None else rows
    return next(filename for _profile, _repo, filename, arch_csv in rows
                if _profile == "stt" and arch in arch_csv.split(","))


class TestSyncWithLegacyLists(unittest.TestCase):
    def test_tsv_matches_models_tsv(self):
        expected = (SCRIPTS / "usb-build" / "models.tsv").read_text(encoding="utf-8").rstrip("\n")
        code, out, err = run_cli("tsv", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        self.assertEqual(out.rstrip("\n"), expected)

    def test_profiles_match_aarch64_catalog(self):
        # build-arm64-cross.sh now derives its aarch64 LLM list from the
        # catalog (every non-STT row whose architectures include aarch64),
        # deduplicated by filename. Prove the script's selection matches the
        # manifest's aarch64 LLM set exactly.
        script = (SCRIPTS / "build-arm64-cross.sh").read_text(encoding="utf-8")
        self.assertIn("usb_manifest.py", script)
        self.assertIn("v2-rows", script)
        data = load()
        aarch64_gguf = {a["filename"] for a in data["artifacts"]
                        if "aarch64" in a["architectures"] and a["filename"].endswith(".gguf")}
        self.assertEqual(aarch64_gguf, expected_models("aarch64"))
        # The two Qwen 4B profiles share one aarch64 bundle.
        four_b = [a for a in data["artifacts"] if a["filename"] == "Qwen3.5-4B-Q4_K_M.gguf"]
        self.assertEqual(len(four_b), 1)
        self.assertEqual(four_b[0]["profiles"], ["pi16", "nuc16"])

    def test_rehearse_expected_set_matches_catalog(self):
        # rehearse.py derives its expected LLM set and STT filename from the
        # catalog rows for the requested architecture. Prove the derived sets
        # are exactly the per-architecture bundle sets: aarch64 has 5 LLM
        # bundles, x86_64 has 6 (the extra one is the x86_64-only Gemma).
        aarch64 = expected_models("aarch64")
        x86_64 = expected_models("x86_64")
        self.assertEqual(len(aarch64), 5)
        self.assertEqual(len(x86_64), 6)
        self.assertEqual(x86_64 - aarch64, {"gemma-4-E4B-it-Q4_K_M.gguf"})
        self.assertEqual(stt_model("aarch64"), "ggml-base.bin")
        self.assertEqual(stt_model("x86_64"), "ggml-base.bin")
        # Every derived name is a real manifest filename.
        manifest_files = {a["filename"] for a in load()["artifacts"]}
        self.assertTrue(aarch64 <= manifest_files)
        self.assertTrue(x86_64 <= manifest_files)

    def test_rehearse_required_models_exact_per_architecture(self):
        # Exercise the rehearsal's actual selection for both architectures
        # instead of re-deriving its rule or matching source strings. A wrong
        # architecture filter or an extra required model would fail here.
        rows = catalog_rows()
        x86_64 = rehearse.required_models("x86_64", rows)
        aarch64 = rehearse.required_models("aarch64", rows)
        self.assertEqual(x86_64, {
            "Qwen3.5-0.8B-Q4_K_M.gguf",
            "Qwen3.5-2B-Q4_K_M.gguf",
            "Qwen3.5-4B-Q4_K_M.gguf",
            "gemma-4-E4B-it-Q4_K_M.gguf",
            "LFM3-1.7B-Q4_K_M.gguf",
            "LFM3-1.7B-harbor-hermes-lora-F16.gguf",
        })  # 6 LLM bundles on x86_64
        self.assertEqual(aarch64, x86_64 - {"gemma-4-E4B-it-Q4_K_M.gguf"})  # 5 on aarch64
        self.assertEqual(len(x86_64), 6)
        self.assertEqual(len(aarch64), 5)
        # The LoRA adapter and its base ship together on both architectures.
        for arch_models in (x86_64, aarch64):
            self.assertIn("LFM3-1.7B-Q4_K_M.gguf", arch_models)
            self.assertIn("LFM3-1.7B-harbor-hermes-lora-F16.gguf", arch_models)
        # One Qwen 4B bundle serves both pi16 and nuc16 (deduped by filename).
        self.assertEqual(sum("Qwen3.5-4B" in m for m in x86_64), 1)
        self.assertEqual(sum("Qwen3.5-4B" in m for m in aarch64), 1)
        # Whisper is the STT bundle on both architectures.
        self.assertEqual(rehearse.stt_model("x86_64", rows), "ggml-base.bin")
        self.assertEqual(rehearse.stt_model("aarch64", rows), "ggml-base.bin")
        # The rehearsal imports the shared loader, not a private copy.
        self.assertIs(rehearse.load_v2_rows, usb_manifest.load_v2_rows)


class TestV2Rows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _tsv(self, text):
        path = Path(self.tmp.name) / "models.tsv"
        path.write_text(text, encoding="utf-8")
        return path

    def test_ordered_row_parity_manifest_and_absent_manifest(self):
        # With the manifest present and with it absent (TSV fallback), the
        # ordered rows must be identical: same profiles, repos, filenames and
        # architecture membership, in the same order.
        from_manifest = catalog_rows()
        from_tsv = catalog_rows(manifest_path=Path(self.tmp.name) / "absent.json")
        self.assertEqual(from_manifest, from_tsv)
        self.assertEqual(len(from_manifest), 8)

    def test_v2_rows_cli_matches_loader(self):
        code, out, err = run_cli("v2-rows", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        lines = out.rstrip("\n").split("\n")
        expected = [f"{p}|{r}|{f}|{a}" for p, r, f, a in catalog_rows()]
        self.assertEqual(lines, expected)

    def test_exact_per_architecture_bundle_sets(self):
        rows = catalog_rows()
        aarch64_llm = {f for p, _r, f, a in rows if p != "stt" and "aarch64" in a.split(",")}
        x86_64_llm = {f for p, _r, f, a in rows if p != "stt" and "x86_64" in a.split(",")}
        self.assertEqual(len(aarch64_llm), 5)   # 5 LLM + Whisper on aarch64
        self.assertEqual(len(x86_64_llm), 6)    # 6 LLM + Whisper on x86_64
        # One bundle for the two Qwen 4B profiles (pi16 and nuc16 share a file).
        four_b = [r for r in rows if r[2] == "Qwen3.5-4B-Q4_K_M.gguf"]
        self.assertEqual(len(four_b), 2)  # one row per profile, same filename
        self.assertEqual({r[0] for r in four_b}, {"pi16", "nuc16"})
        self.assertEqual(len({r[2] for r in four_b}), 1)

    def test_manifest_membership_follows_the_field(self):
        # A valid fixture that changes one artifact's architecture membership
        # must change the derived rows: manifest mode follows the field, it does
        # not fall back to the TSV rule.
        data = load()
        gemma = next(a for a in data["artifacts"] if a["id"] == "gemma-4-e4b-q4")
        gemma["architectures"] = ["aarch64", "x86_64"]
        path = write_manifest(self.tmp.name, data)
        rows = catalog_rows(manifest_path=path)
        gemma_rows = [r for r in rows if r[2] == "gemma-4-E4B-it-Q4_K_M.gguf"]
        self.assertEqual(gemma_rows[0][3], "aarch64,x86_64")
        # The TSV fallback would still say x86_64 only; the manifest wins.
        tsv_only = catalog_rows(manifest_path=Path(self.tmp.name) / "absent.json")
        tsv_gemma = next(r for r in tsv_only if r[2] == "gemma-4-E4B-it-Q4_K_M.gguf")
        self.assertEqual(tsv_gemma[3], "x86_64")

    def test_malformed_json_fails_closed(self):
        path = Path(self.tmp.name) / "artifacts.json"
        path.write_text("{not json", encoding="utf-8")
        code, out, err = run_cli("v2-rows", "--manifest", str(path))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        # A usable TSV beside it must not rescue a broken manifest.
        self._tsv("pi4|o/r|m.gguf\n")
        code, out, err = run_cli("v2-rows", "--manifest", str(path),
                                 "--tsv", str(Path(self.tmp.name) / "models.tsv"))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")

    def test_schema_error_fails_closed(self):
        data = load()
        data["schema"] = "edge-llm-artifacts/2"
        path = write_manifest(self.tmp.name, data)
        code, out, err = run_cli("v2-rows", "--manifest", str(path))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")

    def test_directory_at_manifest_path_fails_closed(self):
        d = Path(self.tmp.name) / "artifacts.json"
        d.mkdir()
        code, out, err = run_cli("v2-rows", "--manifest", str(d))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")

    def test_dangling_symlink_at_manifest_path_fails_closed(self):
        link = Path(self.tmp.name) / "artifacts.json"
        link.symlink_to(Path(self.tmp.name) / "missing-target.json")
        code, out, err = run_cli("v2-rows", "--manifest", str(link))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")

    def test_read_failure_with_usable_tsv_fails_closed(self):
        # A manifest path that exists but cannot be read (a directory) must not
        # fall back to a perfectly usable TSV: fail closed, empty stdout.
        d = Path(self.tmp.name) / "artifacts.json"
        d.mkdir()
        tsv = self._tsv("pi4|o/r|m.gguf\n")
        code, out, err = run_cli("v2-rows", "--manifest", str(d), "--tsv", str(tsv))
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")

    def test_absent_manifest_uses_tsv(self):
        tsv = self._tsv("# c\npi4|o/r|m.gguf\nk11|o/g|g.gguf\n")
        rows = catalog_rows(manifest_path=Path(self.tmp.name) / "absent.json",
                            tsv_path=tsv)
        self.assertEqual(rows, [("pi4", "o/r", "m.gguf", "aarch64,x86_64"),
                                ("k11", "o/g", "g.gguf", "x86_64")])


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

    def test_trailing_newline_in_revision_or_sha256_rejected(self):
        # '$' also matches in front of a final newline, so a hex value with one
        # appended passed validate. verify-kit then compared the whole string
        # with the SHA256SUMS record and reported a mismatch of its own making.
        for field in ("revision", "sha256"):
            with self.subTest(field=field):
                value = self.base["artifacts"][0][field] + "\n"
                self._reject(self._set(field, value), f"artifacts[0].{field}")
        # An explicit null stays valid for an unlocked artifact.
        data = json.loads(json.dumps(self.base))
        art = next(a for a in data["artifacts"] if a["id"] == "lfm3-17b-q4")
        art["revision"], art["sha256"] = None, None
        path = write_manifest(self.tmp.name, data)
        code, out, err = run_cli("validate", "--manifest", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("OK ", out)

    def test_invalid_utf8_manifest_is_an_input_error(self):
        # read_text() raised UnicodeDecodeError before there was any JSON to
        # parse. Neither load_manifest() nor main() catches it, so the user
        # got a traceback and exit code 1 instead of an input error.
        path = Path(self.tmp.name) / "invalid.json"
        path.write_bytes(b'\xff\xfe{"schema": "edge-llm-artifacts/1"}')
        for command in ("validate", "tsv", "plan", "verify-kit"):
            with self.subTest(command=command):
                # verify-kit reads the manifest before it looks at any kit.
                kit = [self.tmp.name] if command == "verify-kit" else []
                code, out, err = run_cli(command, "--manifest", str(path), *kit)
                self.assertEqual(code, 2, out + err)
                self.assertEqual(out, "")
                self.assertIn("ERROR: manifest is not valid UTF-8", err)

    def test_shared_bundle_directory_rejected(self):
        # validate accepted two artifacts with different models in one
        # directory. Each then compared the same SHA256SUMS with its own file
        # set, so no checksum file could satisfy both.
        def mutate(d):
            first, second = d["artifacts"][0], d["artifacts"][1]
            second["kit_path"] = first["kit_path"].rsplit("/", 1)[0] + "/" + second["filename"]

        data = json.loads(json.dumps(self.base))
        mutate(data)
        path = write_manifest(self.tmp.name, data)
        for command in ("validate", "tsv", "plan", "verify-kit"):
            with self.subTest(command=command):
                kit = [self.tmp.name] if command == "verify-kit" else []
                code, out, err = run_cli(command, "--manifest", str(path), *kit)
                self.assertEqual(code, 2, out + err)
                self.assertEqual(out, "")
                self.assertIn("duplicate bundle directory", err)
                self.assertIn("'qwen35-08b-q4' and 'qwen35-2b-q4'", err)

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
                self._write_sums(art, arch)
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

    def _write_sums(self, art, arch, binary=False):
        """Rewrite one bundle's SHA256SUMS from the files on disk.

        Each line is as sha256sum writes it: the digest, a space, a mode
        marker and the filename.
        """
        bundle = self._bundle(art, arch)
        lines = [f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()} "
                 f"{'*' if binary else ' '}{name}" for name in art["bundle_files"]]
        (bundle / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _rename_model(self, art, new):
        """Rename art's model in the manifest and on disk, the other artifacts
        that fall back to it included. A bundle directory is named after its
        model, so it is renamed as well."""
        old = art["filename"]
        bundles = [self._bundle(art, arch) for arch in art["architectures"]]
        for other in self.data["artifacts"]:
            for field in ("filename", "kit_path", "fallback"):
                if other.get(field) is not None:
                    other[field] = other[field].replace(old, new)
            other["bundle_files"] = [new if b == old else b for b in other["bundle_files"]]
        for bundle in bundles:
            (bundle / old).rename(bundle / new)
            bundle.rename(bundle.with_name(new))
        for arch in art["architectures"]:
            self._write_sums(art, arch)
        self._save()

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
        # A line sha256sum cannot parse used to be dropped silently.
        art = self.data["artifacts"][0]
        sums = self._bundle(art, "x86_64") / "SHA256SUMS"
        text = sums.read_text(encoding="utf-8")
        digest, helper = text.splitlines()[0].split()
        for bad in ("garbage\n", f"{digest} {helper}\n", f"SHA256 ({helper}) = {digest}\n"):
            with self.subTest(line=bad.strip()):
                sums.write_text(text + bad, encoding="utf-8")
                code, out, err = self._verify()
                self.assertEqual(code, 1, out + err)
                self.assertIn("malformed", out)
        # What follows the marker is the filename, spaces included. The same
        # record with one more word is well formed and names a file that no
        # bundle declares, which is a mismatch of its own.
        sums.write_text(text + f"{digest}  {helper} extra-field\n", encoding="utf-8")
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("malformed", out)
        self.assertIn(f"MISMATCH {art['id']}[x86_64]: SHA256SUMS entries "
                      f"['{art['filename']}', '{helper}', '{helper} extra-field'] "
                      f"!= bundle_files ['{art['filename']}', '{helper}']", out)
        # Blank lines are the only thing a reader may skip.
        sums.write_text(text + "\n\n", encoding="utf-8")
        code, out, err = self._verify()
        self.assertEqual(code, 0, out + err)

    def test_spaces_in_a_checksum_filename_are_preserved(self):
        # validate accepts a bundle file named 'server helper', but its valid
        # record split into three tokens and was reported as malformed.
        art = self.data["artifacts"][0]
        helper = next(b for b in art["bundle_files"] if b != art["filename"])
        spaced = "server helper"
        art["bundle_files"] = [spaced if b == helper else b for b in art["bundle_files"]]
        for arch in art["architectures"]:
            bundle = self._bundle(art, arch)
            (bundle / helper).rename(bundle / spaced)
            # Both markers sha256sum writes: text on aarch64, binary on x86_64.
            self._write_sums(art, arch, binary=(arch == "x86_64"))
        self._save()
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 0, out + err)
        for arch in art["architectures"]:
            self.assertIn(f"OK {art['id']}[{arch}]: ", out)
        # The duplicate and unexpected-name checks act on the parsed name.
        sums = self._bundle(art, "x86_64") / "SHA256SUMS"
        text = sums.read_text(encoding="utf-8")
        record = next(line for line in text.splitlines() if line.endswith((" " + spaced, "*" + spaced)))
        for extra, needle in ((record, "duplicate"),
                              (record.replace(spaced, "other helper"), "!=")):
            with self.subTest(extra=extra):
                sums.write_text(text + extra + "\n", encoding="utf-8")
                code, out, err = self._verify()
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"MISMATCH {art['id']}[x86_64]", out)
                self.assertIn(needle, out)

    def test_undecodable_sums_byte_cannot_stand_in_for_a_replacement_char_name(self):
        # A manifest filename may contain U+FFFD. Read with errors="replace",
        # a byte that is not UTF-8 at that position in SHA256SUMS became that
        # same character, and the record passed even under --full-hash.
        art = self.data["artifacts"][0]
        # How a manifest may spell a byte that is not UTF-8.
        replacement = chr(0xFFFD)
        self._rename_model(art, "Qwen3.5-0.8B-Q4_K_M" + replacement + ".gguf")
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 0, out + err)  # correctly encoded, it passes
        for arch in art["architectures"]:
            self.assertIn(f"OK {art['id']}[{arch}]: ", out)
        sums = self._bundle(art, "x86_64") / "SHA256SUMS"
        sums.write_bytes(sums.read_bytes().replace(replacement.encode(), b"\xff"))
        code, out, err = self._verify("--full-hash")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"MISMATCH {art['id']}[x86_64]: SHA256SUMS is not valid UTF-8", out)
        self.assertNotIn(f"OK {art['id']}[x86_64]", out)
        self.assertIn(f"OK {art['id']}[aarch64]: ", out)

    def test_present_files_are_hashed_when_the_bundle_is_incomplete(self):
        # With one file missing, the MISSING report ended the artifact, so
        # --full-hash never reached a helper that was still present and its
        # corruption went unreported.
        art = self.data["artifacts"][0]
        arch = art["architectures"][0]
        bundle = self._bundle(art, arch)
        helper = next(b for b in art["bundle_files"] if b != art["filename"])
        original = {name: (bundle / name).read_bytes() for name in art["bundle_files"]}
        for gone, kept in ((art["filename"], helper), (helper, art["filename"])):
            with self.subTest(missing=gone):
                (bundle / gone).unlink()
                # Nothing else is wrong: the missing file is the only problem.
                code, out, err = self._verify("--full-hash")
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"MISSING {art['id']}[{arch}]: ", out)
                self.assertNotIn(f"MISMATCH {art['id']}[{arch}]", out)
                # The file that is still there is checked against its record.
                (bundle / kept).write_bytes(b"tampered")
                code, out, err = self._verify("--full-hash")
                self.assertEqual(code, 1, out + err)
                self.assertIn(f"MISSING {art['id']}[{arch}]: ", out)
                self.assertIn(f"MISMATCH {art['id']}[{arch}]: {kept} hash", out)
                self.assertNotIn(f"OK {art['id']}[{arch}]", out)
                for name, content in original.items():
                    (bundle / name).write_bytes(content)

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

    def test_escaping_symlink_on_an_undeclared_arch_bundle_is_reported(self):
        # Gemma is x86_64-only, so the declared-artifact loop skips its
        # aarch64 path. The extra scan saw the symlink leave the kit and
        # continued without a word, so verification exited 0.
        art = next(a for a in self.data["artifacts"] if a["id"] == "gemma-4-e4b-q4")
        self.assertEqual(art["architectures"], ["x86_64"])
        outside = Path(self.tmp.name) / "outside-tree"
        outside.mkdir()
        bundle = self._bundle(art, "aarch64")
        bundle.symlink_to(outside)
        before = self._snapshot()
        code, out, err = self._verify()
        self.assertEqual(code, 1, out + err)
        # verify-kit prints the kit path it resolved.
        shown = self.kit.resolve() / bundle.relative_to(self.kit)
        self.assertIn(f"ESCAPE {art['id']}[aarch64]: symlink leaves the kit or "
                      f"cannot be resolved: {shown}\n", out)
        # The link is named by its own path, never by what it points to.
        self.assertNotIn("outside-tree", out + err)
        self.assertIn(f"OK {art['id']}[x86_64]: ", out)
        self.assertEqual(before, self._snapshot(), "verify-kit mutated the fixture")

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

    def test_directory_added_after_the_extra_scan_is_detected(self):
        # The final snapshot visited an empty directory that had appeared in a
        # declared bundle, but recorded nothing for it. Both snapshots then
        # matched and verify-kit exited 0, although the directory is EXTRA.
        art = self.data["artifacts"][0]
        bundle = self._bundle(art, "x86_64")
        real_snapshot = usb_manifest._snapshot
        taken = []

        def snapshot_with_a_late_directory(root):
            if taken:  # the second call: the extra scan is over
                (bundle / "late").mkdir()
            taken.append(root)
            return real_snapshot(root)

        with unittest.mock.patch.object(usb_manifest, "_snapshot",
                                        side_effect=snapshot_with_a_late_directory):
            code, out, err = self._verify()
        self.assertEqual(len(taken), 2)
        self.assertEqual(code, 1, out + err)
        self.assertIn("ERROR: kit tree changed during verification", out)

    def test_snapshot_counts_directories_and_never_a_link_target(self):
        # An ordinary directory is an entry of the fingerprint, an empty one
        # too. A symlinked one is the link alone: what it points to is not
        # visited.
        art = self.data["artifacts"][0]
        bundle = self._bundle(art, "x86_64")
        (bundle / "empty").mkdir()
        target = self.kit / "portable" / "x86_64" / "stt"
        (bundle / "to-stt").symlink_to(target)
        entries = usb_manifest._snapshot(self.kit)
        rel = bundle.relative_to(self.kit)
        self.assertIn((str(rel / "empty"), "dir"), entries)
        self.assertEqual([entry for entry in entries
                          if entry[0].startswith(str(rel / "to-stt"))],
                         [(str(rel / "to-stt"), "link", str(target))])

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


class TestRehearseAdapterGating(unittest.TestCase):
    """The rehearsal must not verify or load the LFM adapter where the catalog
    does not ship it for the requested architecture.

    A catalog that restricts the adapter to x86_64 while keeping its base on
    both architectures used to pass validation, yet the ``full`` rehearsal
    still verified and loaded the adapter on aarch64 and failed on a kit that
    contains exactly the declared artifacts. The adapter is now derived from
    the catalog rows per architecture and gated on membership in ``expected``.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "portable"
        # A catalog whose LFM adapter is x86_64-only, base on both arches.
        self.rows = [
            ("lfm3", "LiquidAI/LFM3-1.7B-GGUF",
             "LFM3-1.7B-Q4_K_M.gguf", "aarch64,x86_64"),
            ("lfm3-lora", "harness-hub/LFM3-1.7B-hermes-GGUF",
             "LFM3-1.7B-harbor-hermes-lora-F16.gguf", "x86_64"),
            ("stt", "ggerganov/whisper.cpp", "ggml-base.bin", "aarch64,x86_64"),
        ]

    def _kit(self, arch):
        """A kit tree with an llm bundle dir per expected model and an stt dir."""
        base = self.root / arch
        for model in rehearse.required_models(arch, self.rows):
            (base / "llm" / model).mkdir(parents=True, exist_ok=True)
        (base / "stt").mkdir(parents=True, exist_ok=True)
        return base

    def _run(self, arch):
        """Drive the real rehearsal loop with mocked side effects.

        Returns (verify_calls, infer_calls) restricted to the LLM bundles: the
        (bundle, names) verify was called with and the (binary, model, work[,
        adapter]) infer was called with. No real binary, checksum or sample
        file is touched, and the STT bundle verify is excluded.
        """
        root = self._kit(arch)
        verify_calls, infer_calls = [], []
        with unittest.mock.patch.object(rehearse, "verify",
                                        side_effect=lambda b, n: verify_calls.append((b, n))), \
                unittest.mock.patch.object(rehearse, "infer",
                                           side_effect=lambda *a, **k: infer_calls.append(a)), \
                unittest.mock.patch.object(rehearse, "copied",
                                           side_effect=lambda src, dst: str(dst)), \
                unittest.mock.patch.object(rehearse, "run",
                                           side_effect=lambda *a, **k: "stub"), \
                contextlib.redirect_stdout(io.StringIO()):
            rehearse.main([arch, "full"], root=root, rows=self.rows)
        llm_verifies = [(b, n) for b, n in verify_calls if b.parent.name == "llm"]
        return llm_verifies, infer_calls

    def test_aarch64_does_not_verify_or_load_the_adapter(self):
        verify_calls, infer_calls = self._run("aarch64")
        adapter = "LFM3-1.7B-harbor-hermes-lora-F16.gguf"
        base = "LFM3-1.7B-Q4_K_M.gguf"
        # The adapter is never verified on aarch64.
        self.assertNotIn(adapter, [n for _b, names in verify_calls for n in names])
        # The base is verified and inferred, but never paired with an adapter.
        verified = {n for _b, names in verify_calls for n in names}
        self.assertEqual(verified, {"llama-server", base})
        self.assertEqual(len(infer_calls), 1)
        self.assertEqual(len(infer_calls[0]), 3)  # (binary, model, work), no adapter

    def test_x86_64_still_performs_paired_base_and_adapter_inference(self):
        verify_calls, infer_calls = self._run("x86_64")
        adapter = "LFM3-1.7B-harbor-hermes-lora-F16.gguf"
        base = "LFM3-1.7B-Q4_K_M.gguf"
        # The adapter is verified on x86_64.
        verified = {n for _b, names in verify_calls for n in names}
        self.assertIn(adapter, verified)
        self.assertIn(base, verified)
        # Exactly one inference is paired with the adapter (4 args), and it is
        # the base model that carries it.
        paired = [c for c in infer_calls if len(c) == 4]
        self.assertEqual(len(paired), 1)
        _binary, model, _work, adapter_path = paired[0]
        self.assertEqual(Path(model).name, base)
        self.assertEqual(Path(adapter_path).name, adapter)


class TestInventoryFixture(unittest.TestCase):
    """The Markdown inventory over a fixture kit whose path contains a space."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "kit with space"
        self.kit = self.root / "edge-llm-usb"
        self.kit.mkdir(parents=True)
        # The revision the report must quote verbatim.
        (self.kit / ".portable-complete").write_text(
            "0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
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
                lines = [f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()} "
                         f" {name}" for name in art["bundle_files"]]
                (bundle / "SHA256SUMS").write_text("\n".join(lines) + "\n",
                                                   encoding="utf-8")
        self.manifest = write_manifest(self.tmp.name, self.data)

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

    def _inventory(self, *extra):
        return run_cli("inventory", str(self.kit), "--manifest", str(self.manifest),
                       "--date", "2026-11-29", *extra)

    def test_report_matches_the_fixture_and_writes_nothing(self):
        before = self._snapshot()
        code, out, err = self._inventory()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(before, self._snapshot(), "inventory mutated the fixture")

        # Exact bundle count: every artifact on every architecture it declares.
        expected = sum(len(a["architectures"]) for a in self.data["artifacts"])
        self.assertIn(f"- Manifest artifacts: {len(self.data['artifacts'])}", out)
        for arch in usb_manifest.ARCHES:
            selected = [a for a in self.data["artifacts"] if arch in a["architectures"]]
            section = out.split(f"## {arch}\n", 1)[1].split("\n## ", 1)[0]
            self.assertEqual(sum(1 for line in section.splitlines()
                                 if line.startswith("| ") and "---" not in line),
                             len(selected) + 1,  # header row
                             f"{arch} row count")

        # Per-architecture deduped declared byte total.
        for arch in usb_manifest.ARCHES:
            selected = [a for a in self.data["artifacts"] if arch in a["architectures"]]
            deduped = {a["filename"]: a["bytes"] for a in selected}
            self.assertIn(f"| {arch} | {len(selected)} | {sum(deduped.values())} |", out)

        # The declared sha256 and the on-disk size of one bundle, both read
        # from the kit rather than invented.
        art = self.data["artifacts"][0]
        bundle = self.kit / art["kit_path"].replace("{arch}", "aarch64")
        model = bundle.parent / art["filename"]
        aarch64_section = out.split("## x86_64")[0]
        row = next(line for line in aarch64_section.splitlines()
                   if line.startswith(f"| {art['id']} |"))
        self.assertIn(f"| {art['sha256']} | {model.stat().st_size} |", row)
        self.assertIn("| OK |", row)
        self.assertIn("`0123456789abcdef0123456789abcdef01234567`", out)
        self.assertIn("declared artifacts are verified (OK)", out)

    def test_missing_bundle_is_reported_clearly(self):
        art = self.data["artifacts"][0]
        model = self.kit / art["kit_path"].replace("{arch}", "x86_64")
        model.unlink()
        before = self._snapshot()
        code, out, err = self._inventory()
        self.assertEqual(code, 0, out + err)
        self.assertIn("- Missing items: 1", out)
        self.assertIn(f"  - MISSING {art['id']}[x86_64]", out)
        self.assertIn(f"| {art['id']} |", out)
        self.assertIn("| MISSING |", out)
        self.assertEqual(before, self._snapshot(), "inventory mutated the fixture")

    def test_corrupt_kit_fails_closed(self):
        (self.kit / ".portable-complete").write_text("not-a-revision\n",
                                                     encoding="utf-8")
        code, out, err = self._inventory()
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("not a hex revision", err)

    def test_symlink_escape_fails_closed(self):
        art = next(a for a in self.data["artifacts"] if a["id"] == "gemma-4-e4b-q4")
        outside = Path(self.tmp.name) / "outside-tree"
        outside.mkdir()
        # Gemma is x86_64-only, so its aarch64 bundle directory does not exist
        # in the fixture; build the parent first, as a real kit would not.
        bundle = self.kit / art["kit_path"].replace("{arch}", "aarch64")
        bundle.parent.mkdir(parents=True, exist_ok=True)
        bundle.symlink_to(outside)
        code, out, err = self._inventory()
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("path escape", err)
        self.assertNotIn("outside-tree", err)

    def test_carriage_return_in_cell_does_not_split_the_row(self):
        # A license id may carry a bare '\r' (validate only requires a
        # non-empty string). It must be replaced like '\n' so the row stays
        # on one line; the pipe and backslash escaping is unchanged.
        for art in self.data["artifacts"]:
            art["license"]["id"] = "mit\rBROKEN"
        self.manifest = write_manifest(self.tmp.name, self.data)
        code, out, err = self._inventory()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("\r", out)
        for line in out.splitlines():
            if line.startswith("| ") and "mit" in line:
                # A well-formed row has a fixed cell count and no stray CR.
                self.assertEqual(line.count("|"), 11, line)
        # Pipe and backslash escaping is preserved.
        for art in self.data["artifacts"]:
            art["license"]["id"] = "a|b\\c"
        self.manifest = write_manifest(self.tmp.name, self.data)
        code, out, err = self._inventory()
        self.assertEqual(code, 0, out + err)
        self.assertIn("a\\|b\\\\c", out)

    def test_oversized_marker_is_rejected_not_truncated(self):
        # 40 hex chars + 216 spaces + 'invalid' is 263 bytes: the first 256
        # bytes strip() to a valid revision, so reading only KIT_MARKER_MAX
        # would pass. The oversized marker must fail closed.
        marker = self.kit / ".portable-complete"
        marker.write_text("0" * 40 + " " * 216 + "invalid", encoding="utf-8")
        code, out, err = self._inventory()
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("exceeds", err)

    def test_omitted_fallback_behaves_like_null(self):
        # validate_manifest reads fallback with .get(); an omitted key must
        # not raise KeyError in the inventory row builder.
        for art in self.data["artifacts"]:
            art.pop("fallback", None)
        self.manifest = write_manifest(self.tmp.name, self.data)
        code, out, err = self._inventory()
        self.assertEqual(code, 0, out + err)
        self.assertIn("| OK |", out)

    def test_marker_replacement_between_snapshots_is_caught(self):
        # The first snapshot must precede the marker read: a marker swapped
        # after the snapshot but before the final comparison changes the tree
        # and must fail closed rather than report the old revision.
        real_revision = usb_manifest._kit_revision
        marker = self.kit / ".portable-complete"

        def swapping_revision(kit):
            rev = real_revision(kit)
            marker.write_text("fffffff\n", encoding="utf-8")
            return rev

        with unittest.mock.patch.object(usb_manifest, "_kit_revision",
                                        swapping_revision):
            code, out, err = self._inventory()
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("kit tree changed during inventory", err)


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


class TestConsumerEntryPoints(unittest.TestCase):
    """Exercise prepare-usb.sh with temporary catalog fixtures.

    The dry-run preview must be identical whether it reads the manifest or
    falls back to an absent-manifest TSV, and an existing-but-invalid manifest
    must stop the script before any Docker/publication step (stubbed commands
    record that they were never reached).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _stage(self, name, manifest, tsv):
        """A temp tree prepare-usb.sh can run in, with the scripts it sources.

        usb_manifest.py resolves the manifest and the TSV beside itself, so a
        staged copy reads exactly the catalog files staged here: the manifest
        when present, models.tsv only when the manifest is absent.
        """
        stage = self.root / name
        (stage / "scripts" / "usb-build").mkdir(parents=True)
        shutil.copy2(REPO / "prepare-usb.sh", stage / "prepare-usb.sh")
        shutil.copy2(SCRIPTS / "usb-common.sh", stage / "scripts" / "usb-common.sh")
        shutil.copy2(SCRIPTS / "usb_manifest.py", stage / "scripts" / "usb_manifest.py")
        if manifest is not None:
            shutil.copy2(manifest, stage / "scripts" / "usb-build" / "artifacts.json")
        if tsv is not None:
            shutil.copy2(tsv, stage / "scripts" / "usb-build" / "models.tsv")
        return stage

    def _run_prepare(self, stage, stub_dir):
        env = dict(os.environ)
        env["PATH"] = f"{stub_dir}:{env['PATH']}"
        return subprocess.run(
            ["bash", str(stage / "prepare-usb.sh"), "--dry-run"],
            cwd=str(stage), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _stub_commands(self):
        stub = self.root / "stub"
        stub.mkdir()
        # Each stub records its name and fails loudly if ever invoked; the
        # preview must not reach Docker, mount, curl or a write.
        for name in ("docker", "git", "curl", "sha256sum", "findmnt",
                     "mountpoint", "df", "lsblk", "realpath", "mktemp", "sync"):
            (stub / name).write_text(
                f'#!/usr/bin/env bash\necho "{name}" >> "{self.root}/called"\nexit 97\n')
            (stub / name).chmod(0o755)
        return stub

    def test_preview_parity_manifest_and_fallback(self):
        # Manifest mode (a staged manifest beside the module) and fallback mode
        # (a staged tree with models.tsv and NO artifacts.json) print the same
        # preview. The fallback tree has no manifest, so the TSV is the only
        # source: an identical preview proves the entry point's TSV fallback
        # works, not that both runs read the checked-in manifest.
        stub = self._stub_commands()
        manifest_stage = self._stage("manifest", MANIFEST, None)
        manifest_run = self._run_prepare(manifest_stage, stub)
        self.assertEqual(manifest_run.returncode, 0, manifest_run.stderr)
        fallback_stage = self._stage("fallback", None,
                                     SCRIPTS / "usb-build" / "models.tsv")
        # The fallback tree must have no manifest at all.
        self.assertFalse(
            (fallback_stage / "scripts" / "usb-build" / "artifacts.json").exists())
        fallback_run = self._run_prepare(fallback_stage, stub)
        self.assertEqual(fallback_run.returncode, 0, fallback_run.stderr)
        self.assertEqual(manifest_run.stdout, fallback_run.stdout)
        # The preview carries the header and every profile row.
        self.assertIn("# profile|repo|filename", manifest_run.stdout)
        self.assertIn("pi4|unsloth/Qwen3.5-0.8B-GGUF|Qwen3.5-0.8B-Q4_K_M.gguf",
                      manifest_run.stdout)
        self.assertIn("stt|ggerganov/whisper.cpp|ggml-base.bin", manifest_run.stdout)
        # Prove the fallback read the staged TSV, not the checked-in manifest:
        # a sentinel row added to the staged models.tsv must reach the preview.
        tsv = fallback_stage / "scripts" / "usb-build" / "models.tsv"
        tsv.write_text(tsv.read_text(encoding="utf-8")
                       + "sentinel|owner/sentinel|sentinel.gguf\n", encoding="utf-8")
        sentinel_run = self._run_prepare(fallback_stage, stub)
        self.assertEqual(sentinel_run.returncode, 0, sentinel_run.stderr)
        self.assertIn("sentinel|owner/sentinel|sentinel.gguf", sentinel_run.stdout)
        self.assertNotIn("sentinel", manifest_run.stdout)
        # A dry run reaches no stubbed command.
        self.assertFalse((self.root / "called").exists())

    def test_invalid_manifest_stops_before_docker(self):
        # An existing-but-invalid manifest must exit nonzero with empty stdout
        # and never reach Docker or any publication step. prepare-usb.sh reads
        # the manifest beside its own module, so stage a copy of the scripts
        # with a corrupt artifacts.json in a temporary tree.
        stage = self.root / "repo"
        (stage / "scripts").mkdir(parents=True)
        shutil.copy2(REPO / "prepare-usb.sh", stage / "prepare-usb.sh")
        shutil.copytree(SCRIPTS, stage / "scripts",
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        (stage / "scripts" / "usb-build" / "artifacts.json").write_text(
            "{not json", encoding="utf-8")
        stub = self._stub_commands()
        env = dict(os.environ)
        env["PATH"] = f"{stub}:{env['PATH']}"
        # Drop --dry-run so the script would proceed into Docker if it could;
        # the catalog read must fail closed first.
        result = subprocess.run(
            ["bash", str(stage / "prepare-usb.sh"), "--yes",
             "--usb", str(self.root)],
            cwd=str(stage), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertFalse((self.root / "called").exists(),
                         "a stubbed command ran despite the invalid manifest")


class TestCandidates(unittest.TestCase):
    """The optional top-level candidates array.

    Proves the calneymgp entry matches the verified metadata, that candidates
    change nothing on the kit side (tsv, v2-rows, inventory byte-identical; plan
    prefix unchanged; verify-kit exits 0 with no candidate MISSING), that every
    malformed candidate is rejected, and that a manifest without candidates
    still validates.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "kit with space"
        self.kit = self.root / "edge-llm-usb"
        self.data = load()
        # A clean fixture kit so verify-kit exits 0 and inventory runs. Built
        # from the artifacts only; candidates have no kit_path and are ignored.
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
                lines = [f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()} "
                         f" {name}" for name in art["bundle_files"]]
                (bundle / "SHA256SUMS").write_text("\n".join(lines) + "\n",
                                                   encoding="utf-8")
        (self.kit / ".portable-complete").write_text(
            "0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
        self.dir_with = Path(self.tmp.name) / "with"
        self.dir_without = Path(self.tmp.name) / "without"
        self.dir_with.mkdir()
        self.dir_without.mkdir()
        self.with_c = write_manifest(self.dir_with, self.data)
        without = json.loads(json.dumps(self.data))
        without.pop("candidates", None)
        self.without_c = write_manifest(self.dir_without, without)

    def _reject(self, mutate, needle):
        data = json.loads(json.dumps(self.data))
        mutate(data)
        path = write_manifest(self.tmp.name, data)
        code, out, err = run_cli("validate", "--manifest", str(path))
        self.assertNotEqual(code, 0, f"expected rejection for {needle}")
        self.assertEqual(out, "")
        self.assertIn(needle.lower(), err.lower())

    def _cand(self, data, idx=0):
        return data["candidates"][idx]

    def test_calneymgp_entry_is_exact(self):
        cands = usb_manifest.candidates(self.data)
        self.assertEqual(len(cands), 12)
        cal = next(c for c in cands
                   if c["id"] == "parakeet-tdt-ptbr-tagarela-int8-calneymgp")
        self.assertEqual(
            cal["repo"], "calneymgp/parakeet-tdt-0.6b-v3-ptBR-TAGARELA-onnx-int8")
        self.assertEqual(cal["role"], "stt")
        self.assertEqual(cal["host"], "huggingface")
        self.assertEqual(cal["targets"], ["pi5-4gb", "nuc-n95", "k11"])
        self.assertEqual(cal["status"], "research-only")
        self.assertEqual(cal["proposed_pack"], "optional")
        self.assertEqual(cal["license"], {"id": "cc-by-4.0", "review": "pending",
                                          "attribution_required": True})
        self.assertEqual(cal["files"], ["config.json", "encoder-model.int8.onnx",
                                        "decoder_joint-model.int8.onnx", "nemo128.onnx",
                                        "vocab.txt", "README.md"])
        self.assertIsNone(cal["revision"])
        self.assertIsNone(cal["sha256"])
        self.assertIsNone(cal["bytes"])
        self.assertEqual(cal["fallback_artifact"], "whisper-base")
        self.assertEqual(cal["complements"], "parakeet-tdt-ptbr-30s-int8")
        self.assertEqual(cal["upstream_snapshot"], {
            "revision": "7d84392553633a8e5bdca7eccb5ae25467e9572f",
            "observed": "2026-11-30", "lastModified": "2026-05-04",
            "used_storage_bytes": 933479028})
        self.assertEqual(cal["model_type"], "nemo-conformer-tdt")
        url = "https://huggingface.co/calneymgp/parakeet-tdt-0.6b-v3-ptBR-TAGARELA-onnx-int8"
        self.assertEqual([e["kind"] for e in cal["evidence"]],
                         ["upstream-metadata", "publisher-claim"])
        for ev in cal["evidence"]:
            self.assertEqual(ev["ref"], url)
        # Every candidate records the full required key set.
        required = ("id", "repo", "role", "host", "targets", "status",
                    "proposed_pack", "license", "files", "revision", "sha256",
                    "bytes", "evidence", "fallback_artifact", "complements")
        for cand in cands:
            for key in required:
                self.assertIn(key, cand, f"{cand['id']} missing {key}")

    def test_thirty_s_entry_is_exact(self):
        cands = usb_manifest.candidates(self.data)
        self.assertEqual(len(cands), 12)
        thirty = next(c for c in cands
                      if c["id"] == "parakeet-tdt-ptbr-30s-int8")
        self.assertEqual(
            thirty["repo"], "alefiury/parakeet-tdt-v3-ptBR-30s-onnx")
        self.assertEqual(
            thirty["base_repo"], "alexandreacff/parakeet-tdt-v3-ptBR-30s")
        self.assertEqual(thirty["role"], "stt")
        self.assertEqual(thirty["host"], "huggingface")
        self.assertEqual(thirty["targets"], ["pi5-4gb", "nuc-n95", "k11"])
        self.assertEqual(thirty["status"], "candidate")
        self.assertEqual(thirty["proposed_pack"], "core")
        self.assertEqual(thirty["license"], {"id": "cc-by-4.0", "review": "pending",
                                            "attribution_required": True})
        self.assertEqual(thirty["files"], ["config.json", "encoder-model.int8.onnx",
                                           "decoder_joint-model.int8.onnx", "nemo128.onnx",
                                           "vocab.txt", "README.md"])
        self.assertIsNone(thirty["revision"])
        self.assertIsNone(thirty["sha256"])
        self.assertIsNone(thirty["bytes"])
        self.assertEqual(thirty["fallback_artifact"], "whisper-base")
        self.assertEqual(thirty["complements"],
                         "parakeet-tdt-ptbr-tagarela-int8-calneymgp")
        self.assertEqual(thirty["upstream_snapshot"], {
            "revision": "467eab0884532adfb9d532c074efa1230962ce34",
            "observed": "2026-11-30", "lastModified": "2026-11-12T15:14:17Z",
            "used_storage_bytes": 3222548801})
        self.assertEqual(thirty["model_type"], "nemo-conformer-tdt")
        api = "https://huggingface.co/api/models/alefiury/parakeet-tdt-v3-ptBR-30s-onnx"
        tree = api + "/tree/main?recursive=true&expand=true"
        card = "https://huggingface.co/alefiury/parakeet-tdt-v3-ptBR-30s-onnx/raw/main/README.md"
        self.assertEqual([e["kind"] for e in thirty["evidence"]],
                         ["upstream-metadata", "upstream-metadata", "publisher-claim"])
        self.assertEqual([e["ref"] for e in thirty["evidence"]],
                         [api, tree, card])

    def test_tsv_v2rows_inventory_byte_identical(self):
        for cmd in ("tsv", "v2-rows"):
            with self.subTest(cmd=cmd):
                code_a, out_a, err_a = run_cli(cmd, "--manifest", str(self.with_c))
                code_b, out_b, err_b = run_cli(cmd, "--manifest", str(self.without_c))
                self.assertEqual(code_a, 0, err_a)
                self.assertEqual(code_b, 0, err_b)
                self.assertEqual(out_a, out_b)
                # No candidate id and no candidate-only repo leaks into the
                # catalog (whisper.cpp is shared with the whisper-base artifact,
                # so only the unique calneymgp repo is asserted absent).
                for cand in usb_manifest.candidates(self.data):
                    self.assertNotIn(cand["id"], out_a)
                self.assertNotIn(
                    "calneymgp/parakeet-tdt-0.6b-v3-ptBR-TAGARELA-onnx-int8", out_a)
                self.assertNotIn(
                    "alefiury/parakeet-tdt-v3-ptBR-30s-onnx", out_a)
        code_a, out_a, err_a = run_cli("inventory", str(self.kit), "--manifest",
                                       str(self.with_c), "--date", "2026-11-29")
        code_b, out_b, err_b = run_cli("inventory", str(self.kit), "--manifest",
                                       str(self.without_c), "--date", "2026-11-29")
        self.assertEqual(code_a, 0, err_a)
        self.assertEqual(code_b, 0, err_b)
        self.assertEqual(out_a, out_b)

    def test_plan_prefix_unchanged(self):
        code_a, out_a, err_a = run_cli("plan", "--manifest", str(self.with_c))
        code_b, out_b, err_b = run_cli("plan", "--manifest", str(self.without_c))
        self.assertEqual(code_a, 0, err_a)
        self.assertEqual(code_b, 0, err_b)
        lines_a = out_a.splitlines()
        lines_b = out_b.splitlines()
        header = "research candidates (not on kit, excluded from all totals)"
        self.assertIn(header, lines_a)
        self.assertIn(header, lines_b)
        idx_a = lines_a.index(header)
        idx_b = lines_b.index(header)
        # Everything before the new section (the schema line and every total)
        # is byte-identical with and without candidates; only the trailing
        # section differs (9 candidates vs 0).
        self.assertEqual(lines_a[:idx_a], lines_b[:idx_b])
        self.assertEqual(lines_a[idx_a + 1], "  12 candidates")
        self.assertEqual(lines_b[idx_b + 1], "  0 candidates")
        self.assertEqual(len(lines_a), idx_a + 2 + 12)

    def test_verify_kit_exit_zero_with_no_candidate_missing(self):
        code, out, err = run_cli("verify-kit", str(self.kit), "--manifest",
                                 str(self.with_c))
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("MISSING", out)
        for cand in usb_manifest.candidates(self.data):
            self.assertNotIn(cand["id"], out)

    def test_non_null_lock_field_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("sha256", "a" * 64),
                     "must be null")

    def test_missing_lock_field_rejected(self):
        self._reject(lambda d: self._cand(d).pop("bytes"), "must be present and null")

    def test_forbidden_key_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("kit_path", "x/y"),
                     "forbidden key")

    def test_duplicate_id_with_artifact_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("id", "whisper-base"),
                     "duplicate id")

    def test_duplicate_id_within_candidates_rejected(self):
        def mutate(d):
            d["candidates"][1]["id"] = d["candidates"][0]["id"]
        self._reject(mutate, "duplicate candidate id")

    def test_bad_enums_rejected(self):
        for field, value, needle in (
                ("status", "bogus", "status"),
                ("role", "bogus", "role"),
                ("host", "bogus", "host"),
                ("targets", ["bogus"], "targets"),
                ("proposed_pack", "bogus", "proposed_pack")):
            with self.subTest(field=field):
                self._reject(lambda d, f=field, v=value: self._cand(d).__setitem__(f, v),
                             needle)

    def test_bad_evidence_kind_rejected(self):
        self._reject(
            lambda d: d["candidates"][0]["evidence"][0].__setitem__("kind", "bogus"),
            "kind")

    def test_file_with_separator_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("files", ["a/b"]), "separators")

    def test_file_dotdot_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("files", [".."]), "filename")

    def test_file_with_brace_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("files", ["a{b}"]), "braces")

    def test_duplicate_file_rejected(self):
        self._reject(
            lambda d: self._cand(d).__setitem__("files", ["config.json", "config.json"]),
            "duplicate filename")

    def test_unknown_fallback_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("fallback_artifact", "nope"),
                     "fallback_artifact")

    def test_unknown_complements_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("complements", "nope"),
                     "complements")

    def test_self_complement_rejected(self):
        self._reject(
            lambda d: self._cand(d).__setitem__("complements", d["candidates"][0]["id"]),
            "complement itself")

    def test_artifact_dependency_naming_a_candidate_rejected(self):
        def mutate(d):
            adapter = next(a for a in d["artifacts"]
                           if a["id"] == "lfm3-hermes-lora-f16")
            adapter["dependencies"] = ["whisper-small-q5"]
        self._reject(mutate, "not a known artifact")

    def test_candidates_not_a_list_rejected(self):
        self._reject(lambda d: d.__setitem__("candidates", {}), "must be a list")

    def test_secret_like_key_rejected(self):
        self._reject(lambda d: self._cand(d).__setitem__("tokenizer_files", []),
                     "secret")

    def test_non_hex_snapshot_revision_rejected(self):
        self._reject(
            lambda d: d["candidates"][0]["upstream_snapshot"].__setitem__("revision", "xyz"),
            "hex revision")

    def test_absolute_evidence_ref_rejected(self):
        self._reject(
            lambda d: d["candidates"][0]["evidence"][0].__setitem__("ref", "/etc/passwd"),
            "absolute")

    def test_bad_observed_date_rejected(self):
        self._reject(
            lambda d: d["candidates"][0]["upstream_snapshot"].__setitem__("observed", "2026-13-40"),
            "invalid date")
        self._reject(
            lambda d: d["candidates"][0]["upstream_snapshot"].__setitem__("observed", "not-a-date"),
            "YYYY-MM-DD")

    def test_backward_compatible_without_candidates(self):
        without = json.loads(json.dumps(self.data))
        without.pop("candidates", None)
        path = write_manifest(self.tmp.name, without)
        code, out, err = run_cli("validate", "--manifest", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("candidates: 0 research entries", out)

    def test_evidence_refs_exist(self):
        # A non-URL evidence ref is a repo path and must resolve in the tree.
        for cand in usb_manifest.candidates(self.data):
            for ev in cand["evidence"]:
                ref = ev["ref"]
                if ref.startswith("http://") or ref.startswith("https://"):
                    continue
                self.assertTrue((REPO / ref).exists(),
                                f"{cand['id']}: missing evidence path {ref!r}")

    def test_evidence_url_without_host_rejected(self):
        # "https://" has no host: there is nothing to resolve, so it is not an
        # evidence reference. It used to be accepted verbatim.
        for ref in ("https://", "http://"):
            with self.subTest(ref=ref):
                self._reject(
                    lambda d, r=ref: d["candidates"][0]["evidence"][0].__setitem__("ref", r),
                    "host")

    def test_license_id_with_control_char_rejected(self):
        # plan prints the candidate license id in a trailing row; a newline in
        # it forged an extra output line. Control characters are rejected now.
        self._reject(
            lambda d: self._cand(d)["license"].__setitem__("id", "mit\n  forged candidate"),
            "control characters")

    def test_promotion_with_stale_complements_rejected_then_updated_validates(self):
        # Promoting the calneymgp candidate into artifacts leaves the 30s
        # candidate's `complements` naming an id that is no longer a candidate.
        # Validation must reject that stale reference; retargeting it to a
        # remaining candidate must validate. Validation itself is not weakened.
        promoted_id = "parakeet-tdt-ptbr-tagarela-int8-calneymgp"

        def promoted_data():
            data = json.loads(json.dumps(self.data))
            cal = next(c for c in data["candidates"] if c["id"] == promoted_id)
            data["candidates"] = [c for c in data["candidates"] if c["id"] != promoted_id]
            data["artifacts"].append({
                "id": promoted_id,
                "repo": cal["repo"],
                "filename": "nemo128.onnx",
                "revision": cal["upstream_snapshot"]["revision"],
                "sha256": "a" * 64,
                "bytes": 933479028,
                "architectures": ["aarch64", "x86_64"],
                "profiles": ["calneymgp"],
                "kit_path": "portable/{arch}/stt/nemo128.onnx/nemo128.onnx",
                "bundle_files": ["nemo128.onnx"],
                "pack": "optional",
                "status": "locked",
                "fallback": None,
                "license": {"id": "cc-by-4.0", "review": "pending"},
                "evidence": [{"kind": "upstream-metadata",
                              "ref": "docs/PT_BR_RESEARCH_CANDIDATES.md"}],
                "dependencies": [],
                "standalone_load": True,
            })
            data["profiles"].append("calneymgp")
            return data

        # Stale: the 30s candidate still complements the promoted id.
        stale = promoted_data()
        path = write_manifest(self.tmp.name, stale)
        code, out, err = run_cli("validate", "--manifest", str(path))
        self.assertNotEqual(code, 0, out + err)
        self.assertEqual(out, "")
        self.assertIn("complements", err.lower())
        self.assertIn("not a known candidate", err.lower())
        # The same stale manifest also fails v2-rows closed (no fallback).
        code, out, err = run_cli("v2-rows", "--manifest", str(path))
        self.assertNotEqual(code, 0, out + err)
        self.assertEqual(out, "")

        # Updated: retarget the 30s candidate's complements at a remaining one.
        updated = promoted_data()
        thirty = next(c for c in updated["candidates"]
                      if c["id"] == "parakeet-tdt-ptbr-30s-int8")
        thirty["complements"] = "whisper-small-q5"
        path = write_manifest(self.tmp.name, updated)
        code, out, err = run_cli("validate", "--manifest", str(path))
        self.assertEqual(code, 0, out + err)
        self.assertIn("OK ", out)


if __name__ == "__main__":
    unittest.main()