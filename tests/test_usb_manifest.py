"""Sync, rejection and read-only fixture tests for scripts/usb_manifest.py.

Proves the manifest stays in sync with the hand-maintained lists and that the
checker rejects unsafe manifests and never mutates a kit. No network access.
"""
import ast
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


def rehearse_required_models(source):
    """The model names rehearse.py requires, read from its source as data.

    rehearse.py keeps no importable list. It builds one set, then asserts that
    the kit's bundle directories are a superset of it. This follows that set
    through the module's syntax tree; nothing is executed. A name used for a
    model must be bound to a string constant earlier in the file. The set may
    only be assigned a literal, by a top-level statement, gain members
    through `|=`, .add() or .update(), be handed to sorted() and sit on the
    right of that one assertion. Any other use raises, so a model named in a
    new way fails the test instead of being left out of it.

    What comes back is the set as it stands at that assertion. The file is
    read in source order, and a change to the set written at or after the
    assertion raises the same way: the rehearsal would go on to use a set
    that was never checked.

    Source order is execution order only at top level. A member gained inside
    a branch or a loop is read as gained. An assignment there raises instead:
    read as if it ran on every path, it dropped such a member on the paths
    that skip it, and which paths run is not read here.
    """
    def unreadable(node, target):
        return AssertionError(f"rehearse.py line {node.lineno}: cannot read how "
                              f"{target!r} is used; extend rehearse_required_models()")

    tree = ast.parse(source)
    comparisons = [cmp for cmp in ast.walk(tree)
                   if isinstance(cmp, ast.Compare) and len(cmp.ops) == 1
                   and isinstance(cmp.ops[0], ast.GtE)
                   and isinstance(cmp.comparators[0], ast.Name)]
    if len(comparisons) != 1:
        raise AssertionError(f"rehearse.py: expected one '<dirs> >= <set>' "
                             f"assertion, found {len(comparisons)}")
    asserted = comparisons[0]
    target = asserted.comparators[0].id
    strings = {}
    required = []
    # required as the assertion sees it, taken when the walk reaches it.
    at_assertion = None
    # id() of every Name node that was understood; the sweep at the end
    # rejects each one that was not.
    understood = {id(asserted.comparators[0])}

    def starts(node):
        # A node with no position of its own is never one handled below.
        return getattr(node, "lineno", 0), getattr(node, "col_offset", 0)

    def only_before_assertion(node):
        """Raise unless node is written before the assertion, the only place
        the set may change."""
        if starts(node) >= starts(asserted):
            raise unreadable(node, target)

    def text(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id in strings:
            return strings[node.id]
        raise unreadable(node, target)

    def items(node):
        if not isinstance(node, (ast.Set, ast.List, ast.Tuple)):
            raise unreadable(node, target)
        return [text(item) for item in node.elts]

    # In source order. ast.walk() alone is breadth-first: inside one compound
    # statement it reaches the assertion before a change written above it.
    for stmt in tree.body:
        for node in sorted(ast.walk(stmt), key=starts):
            if node is asserted:
                at_assertion = set(required)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                # Any other target is left to the sweep, which rejects it if
                # it names the set.
                if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                    continue
                name = targets[0].id
                if name == target:
                    # Only as a top-level statement, where source order is
                    # execution order. Whether one inside a branch, a loop or
                    # a function body runs is not read here, and reading it as
                    # if it always ran dropped a member gained on a path that
                    # skips it.
                    if node is not stmt:
                        raise unreadable(node, target)
                    only_before_assertion(node)
                    required[:] = items(node.value)
                    understood.add(id(targets[0]))
                elif isinstance(node.value, ast.Constant) \
                        and isinstance(node.value.value, str):
                    strings[name] = node.value.value
            elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) \
                    and node.target.id == target:
                only_before_assertion(node)
                if not isinstance(node.op, ast.BitOr):
                    raise unreadable(node, target)
                required.extend(items(node.value))
                understood.add(id(node.target))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name) \
                    and node.func.value.id == target:
                only_before_assertion(node)
                method, args = node.func.attr, node.args
                if method == "add" and len(args) == 1 and not node.keywords:
                    required.append(text(args[0]))
                elif method == "update" and args and not node.keywords:
                    for arg in args:
                        required.extend(items(arg))
                else:
                    raise unreadable(node, target)
                understood.add(id(node.func.value))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == "sorted":
                understood.update(id(arg) for arg in node.args
                                  if isinstance(arg, ast.Name) and arg.id == target)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == target and id(node) not in understood:
            raise unreadable(node, target)
    return at_assertion


def rehearsal_source(*before_assertion, after_assertion=()):
    """rehearse.py as source, with statements inserted at top level around
    its '<dirs> >= expected' assertion: before_assertion right above it,
    then after_assertion right below it."""
    lines = (SCRIPTS / "usb-build" / "rehearse.py").read_text(
        encoding="utf-8").splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines)
              if line.startswith("assert ") and ">= expected" in line)

    def block(statements):
        return [statement + "\n" for statement in statements]
    return "".join(lines[:at] + block(before_assertion) + lines[at:at + 1]
                   + block(after_assertion) + lines[at + 1:])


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

    def assert_manifest_covers(self, source):
        """Fail unless the manifest holds every model the reader finds in
        this rehearsal source."""
        expected = rehearse_required_models(source)
        self.assertTrue(expected, "failed to read rehearse expected set")
        manifest_files = {a["filename"] for a in load()["artifacts"]}
        self.assertTrue(expected <= manifest_files,
                        f"rehearse expects {expected - manifest_files} missing from manifest")

    def test_rehearse_expected_set_is_subset(self):
        # rehearse.py's expected set is the x86_64 superset (base + lfm + gemma).
        # Read as data. Scanning the lines for three known name fragments let
        # a requirement for any other model pass unnoticed.
        source = (SCRIPTS / "usb-build" / "rehearse.py").read_text(encoding="utf-8")
        self.assert_manifest_covers(source)

    def test_rehearse_set_is_read_as_the_assertion_sees_it(self):
        # The reader returned the set's last value. A model required at the
        # assertion and dropped by `expected = {...}` further down was never
        # held against the manifest: this check passed on the known models
        # alone.
        unlisted = "unlisted-model.gguf"
        known = rehearse_required_models(rehearsal_source())
        required = rehearsal_source(f'expected.add("{unlisted}")')
        reassigned = rehearsal_source(f'expected.add("{unlisted}")',
                                      after_assertion=[f"expected = {known!r}"])
        self.assertEqual(rehearse_required_models(required), known | {unlisted})
        # Required at the assertion, it fails the check.
        with self.assertRaises(AssertionError):
            self.assert_manifest_covers(required)
        # Dropped again right after the assertion, it still fails, and the
        # reader's refusal is why. The reader used to return `known` here.
        with self.assertRaises(AssertionError) as refused:
            self.assert_manifest_covers(reassigned)
        self.assertIn("cannot read how 'expected' is used", str(refused.exception))

    def test_rehearse_set_cannot_change_after_its_assertion(self):
        # Past the assertion a changed set is one the rehearsal uses without
        # its having been checked. Each way to change it is refused, at top
        # level or nested. The check accepts every one of these statements
        # written above the assertion: they name models the manifest has.
        for line in ('expected = {"Qwen3.5-0.8B-Q4_K_M.gguf"}',
                     'expected: set = {"Qwen3.5-0.8B-Q4_K_M.gguf"}',
                     'expected |= {lfm_base}',
                     'expected.add(lfm_base)',
                     'expected.update({lfm_base})',
                     'if mode == "full":\n    expected.add(lfm_base)',
                     'def later():\n    expected.add(lfm_base)'):
            with self.subTest(line=line):
                self.assert_manifest_covers(rehearsal_source(line))
                with self.assertRaises(AssertionError):
                    self.assert_manifest_covers(rehearsal_source(after_assertion=[line]))

    def test_rehearse_reader_orders_changes_as_written_not_as_walked(self):
        # ast.walk() is breadth-first. Read in that order, this one compound
        # statement has the assertion reached before the change written above
        # it, which is then left out, and the change written below it read
        # before the assertion.
        source = "\n".join(['expected = {"Qwen3.5-0.8B-Q4_K_M.gguf"}',
                            'if arch == "x86_64":',
                            '    if mode == "full":',
                            '        expected.add("new-model.gguf")',
                            '    assert {"Qwen3.5-0.8B-Q4_K_M.gguf"} >= expected'])
        self.assertEqual(rehearse_required_models(source),
                         {"Qwen3.5-0.8B-Q4_K_M.gguf", "new-model.gguf"})
        with self.assertRaises(AssertionError):
            rehearse_required_models(
                source + '\n    expected = {"Qwen3.5-0.8B-Q4_K_M.gguf"}\n')

    def test_rehearse_reader_refuses_a_nested_reset(self):
        # Branches of one `if` never both run, but the reader read them one
        # after the other. In source order the reset in the `else` came after
        # the model the nested `if` gained, so the reader dropped that model
        # and returned the known ones: the check passed, although on the path
        # that adds the model the assertion requires it. Whether an assignment
        # inside a branch, a loop, a try, a with or a function runs is not
        # read, so each of them raises instead.
        add = 'expected.add("unlisted-model.gguf")'
        reset = 'expected = {"Qwen3.5-0.8B-Q4_K_M.gguf"}'
        for scope, statement in (
                ("if/else", f'if mode == "full":\n    if arch == "x86_64":\n        {add}\n'
                            f'else:\n    {reset}'),
                ("for", f'if mode == "full":\n    {add}\nfor model in missing:\n    {reset}'),
                ("try/except", f'if mode == "full":\n    {add}\ntry:\n    work()\n'
                               f'except OSError:\n    {reset}'),
                ("with", f'if mode == "full":\n    {add}\n'
                         f'with open("models.txt") as f:\n    {reset}'),
                ("def", f'if mode == "full":\n    {add}\ndef later():\n    {reset}')):
            with self.subTest(scope=scope):
                with self.assertRaises(AssertionError) as refused:
                    rehearse_required_models(rehearsal_source(statement))
                self.assertIn("cannot read how 'expected' is used", str(refused.exception))
        # At top level the reset runs on every path, so it is still read, and
        # the model the branch gained is dropped, as it is in the rehearsal.
        top_level = rehearsal_source(f'if mode == "full":\n    {add}\n{reset}')
        self.assertEqual(rehearse_required_models(top_level), {"Qwen3.5-0.8B-Q4_K_M.gguf"})
        self.assert_manifest_covers(top_level)

    def test_rehearse_reader_sees_every_way_of_requiring_a_model(self):
        source = (SCRIPTS / "usb-build" / "rehearse.py").read_text(encoding="utf-8")
        known = rehearse_required_models(source)
        # A model with none of the known name fragments, required any way the
        # set can gain a member, is read.
        for line, model in (('expected.add("new-model.gguf")', "new-model.gguf"),
                            ('expected.update({"other.gguf", lfm_base})', "other.gguf"),
                            ('expected |= {"third.gguf"}', "third.gguf")):
            with self.subTest(line=line):
                self.assertEqual(rehearse_required_models(rehearsal_source(line)),
                                 known | {model})
        # A use the reader cannot read fails the test. It never drops the
        # models that use brings in.
        for line in ('expected.update(more)', 'expected.discard("Qwen3.5-0.8B-Q4_K_M.gguf")',
                     'alias = expected', 'expected -= {"Qwen3.5-0.8B-Q4_K_M.gguf"}',
                     'expected = expected | {"new-model.gguf"}'):
            with self.subTest(line=line):
                with self.assertRaises(AssertionError):
                    rehearse_required_models(rehearsal_source(line))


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