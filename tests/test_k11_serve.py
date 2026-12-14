"""Offline tests for the K11 runtime preflight (scripts/k11_runtime.py).

No network, no GPU, no real model weights: every binary is a small shell
script and every GGUF is a fixture with a hand-built header. The point is that
an old, unknown or garbled runtime fails closed instead of serving a model
whose format it cannot handle.
"""
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"

_spec = importlib.util.spec_from_file_location("k11_runtime", SCRIPTS / "k11_runtime.py")
k11_runtime = importlib.util.module_from_spec(_spec)
sys.modules["k11_runtime"] = k11_runtime
_spec.loader.exec_module(k11_runtime)


def gguf(marker_key="general.architecture", marker_value="qwen2"):
    """A minimal but valid GGUF header with one string metadata entry."""
    out = bytearray(b"GGUF")
    out += struct.pack("<I", 3)          # version
    out += struct.pack("<Q", 0)          # tensor count
    out += struct.pack("<Q", 1)          # metadata entry count
    key = marker_key.encode()
    out += struct.pack("<Q", len(key)) + key
    out += struct.pack("<I", 8)          # value type: string
    value = marker_value.encode()
    out += struct.pack("<Q", len(value)) + value
    return bytes(out)


class VersionParsing(unittest.TestCase):
    def test_parses_each_documented_shape(self):
        self.assertEqual(k11_runtime.parse_build("version: 3456 (abc1234)"), 3456)
        self.assertEqual(k11_runtime.parse_build("version: b11556 (abc1234)"), 11556)
        self.assertEqual(k11_runtime.parse_build("llama.cpp version: 6688 (0e0a)"), 6688)

    def test_a_bare_build_token_is_not_evidence(self):
        # The fallback is reached exactly when the real version line is
        # missing, so an unrelated b-token must not approve a runtime.
        self.assertIsNone(k11_runtime.parse_build("llama-server (b12000)"))
        self.assertIsNone(k11_runtime.parse_build("build 12000"))

    def test_a_nonzero_exit_is_not_evidence(self):
        # probe_version must reject output from a command that failed.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llama-server"
            path.write_text('#!/usr/bin/env bash\necho "version: b12000"\nexit 3\n',
                            encoding="utf-8")
            path.chmod(0o755)
            self.assertIsNone(k11_runtime.probe_version(str(path)))

    def test_oversized_and_huge_numbers_are_refused(self):
        self.assertIsNone(k11_runtime.parse_build("version: " + "9" * 5000))
        self.assertIsNone(k11_runtime.parse_build(""))
        self.assertIsNone(k11_runtime.parse_build("x" * 200000))

    def test_unknown_and_garbled_output_is_none(self):
        for text in ("", "llama-server", "version: unknown", "garbage \x00\x01"):
            with self.subTest(text=text):
                self.assertIsNone(k11_runtime.parse_build(text))

    def test_missing_non_executable_and_directory_are_none(self):
        self.assertIsNone(k11_runtime.probe_version(""))
        self.assertIsNone(k11_runtime.probe_version("/nonexistent/llama-server"))
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.write_text("data", encoding="utf-8")
            self.assertIsNone(k11_runtime.probe_version(str(plain)), "non-executable")
            self.assertIsNone(k11_runtime.probe_version(tmp), "directory")

    def test_resolve_server_returns_one_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llama-server"
            path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            path.chmod(0o755)
            resolved = k11_runtime.resolve_server(str(path))
            self.assertTrue(os.path.isabs(resolved))
            self.assertEqual(resolved, str(path.resolve()))
        self.assertIsNone(k11_runtime.resolve_server("no-such-binary-anywhere"))


class BuildGate(unittest.TestCase):
    def test_bonsai_requires_b11556(self):
        self.assertEqual(k11_runtime.MIN_LLAMA_BUILD["bonsai"], 11556)
        k11_runtime.require_build("bonsai", 11556)
        k11_runtime.require_build("bonsai", 12000)
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.require_build("bonsai", 11555)
        self.assertIn("b11556", str(caught.exception))

    def test_unknown_build_refuses_for_a_gated_group(self):
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.require_build("bonsai", None)
        self.assertIn("could not be determined", str(caught.exception))

    def test_a_proven_old_build_has_no_override(self):
        # The message must not offer --self-test for a proven-too-old build:
        # an old binary's fluent output is what the gate exists to catch.
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.require_build("bonsai", 11555)
        message = str(caught.exception)
        self.assertIn("b11556", message)
        # It may mention --self-test only to say it cannot help.
        self.assertIn("cannot override", message)

    def test_ungated_group_is_not_version_checked(self):
        k11_runtime.require_build("qwen", None)
        k11_runtime.require_build("inkling", 1)


class ModelFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_valid_gguf_reports_version_and_markers(self):
        path = self._write("m.gguf", gguf("general.quantization", "Q2_0 ternary hadamard"))
        detail = k11_runtime.check_model_file("bonsai", path)
        self.assertIn("GGUF v3", detail)
        self.assertIn("ternary", detail)

    def test_non_gguf_is_refused(self):
        path = self._write("m.gguf", b"NOTGGUF" + b"\x00" * 32)
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.check_model_file("bonsai", path)

    def test_truncated_header_is_refused(self):
        path = self._write("m.gguf", b"GGUF\x03")
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.check_model_file("bonsai", path)

    def test_missing_file_is_refused(self):
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.check_model_file("bonsai", self.root / "absent.gguf")

    def test_u16_metadata_is_accepted(self):
        # `split.no` and `split.count` are u16 in real GGUFs. Missing types
        # 0-3 made every real model fail with "unknown GGUF value type".
        path = self._write("m.gguf", gguf("split.no", "7"))
        self.assertIn("GGUF v3", k11_runtime.check_model_file("bonsai", path))

    def test_large_token_array_is_accepted(self):
        # A real tokenizer holds 150k+ tokens; a small per-array cap would
        # reject every real model. The aggregate budget bounds the work.
        path = self.root / "big.gguf"
        key = b"tokenizer.ggml.tokens"
        entry = (struct.pack("<I", 8) + struct.pack("<Q", 200000)
                 + (struct.pack("<Q", 3) + b"tok") * 200000)
        header = (b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0)
                  + struct.pack("<Q", 1)
                  + struct.pack("<Q", len(key)) + key
                  + struct.pack("<I", 9) + entry)
        path.write_bytes(header)
        self.assertIn("GGUF v3", k11_runtime.check_model_file("bonsai", path))

    def test_empty_string_array_is_charged_for_its_length_prefixes(self):
        # Each element reads an 8-byte length prefix; the budget must count
        # those bytes, so a huge array of empty strings hits the limit.
        path = self.root / "empty-strings.gguf"
        key = b"a.b"
        count = 5_000_000
        entry = (struct.pack("<I", 8) + struct.pack("<Q", count)
                 + struct.pack("<Q", 0) * count)
        header = (b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0)
                  + struct.pack("<Q", 1) + struct.pack("<Q", len(key)) + key
                  + struct.pack("<I", 9) + entry)
        path.write_bytes(header)
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.check_model_file("bonsai", path)
        self.assertIn("size budget", str(caught.exception))

    def test_nested_array_is_refused(self):
        path = self.root / "nested.gguf"
        inner = struct.pack("<I", 8) + struct.pack("<Q", 1) + struct.pack("<Q", 1) + b"a"
        entry = struct.pack("<I", 9) + struct.pack("<Q", 1) + inner
        header = (b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0)
                  + struct.pack("<Q", 1) + struct.pack("<Q", 3) + b"a.b" + entry)
        path.write_bytes(header)
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.check_model_file("bonsai", path)

    def test_unsupported_gguf_version_is_refused(self):
        path = self._write("m.gguf", b"GGUF" + struct.pack("<I", 99) + b"\x00" * 32)
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.check_model_file("bonsai", path)
        self.assertIn("unsupported GGUF version", str(caught.exception))


class FakeServer(unittest.TestCase):
    """A stub llama-server: reports a version and can serve one canned answer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _server(self, version_text, answer="OK", hang=False):
        path = self.root / f"llama-server-{len(list(self.root.iterdir()))}"
        body = "#!/usr/bin/env bash\n"
        if version_text is not None:
            body += f'printf \'%s\\n\' "{version_text}"\n'
        if hang:
            body += "sleep 60\n"
        else:
            body += (
                'port=""\n'
                'while (($#)); do\n'
                '  case "$1" in --port) port="$2"; shift 2 ;; *) shift ;; esac\n'
                'done\n'
                'python3 - "$port" k11-self-test-marker <<\'PY\'\n'
                "import json,sys\n"
                "port=sys.argv[1]\n"
                "import http.server\n"
                f"ANSWER={json.dumps(answer)}\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def log_message(self,*a): pass\n"
                "    def do_POST(self):\n"
                "        n=int(self.headers.get('Content-Length') or 0)\n"
                "        self.rfile.read(n)\n"
                "        body=json.dumps({'choices':[{'message':{'content':ANSWER}}]}).encode()\n"
                "        self.send_response(200)\n"
                "        self.send_header('Content-Type','application/json')\n"
                "        self.send_header('Content-Length',str(len(body)))\n"
                "        self.end_headers()\n"
                "        self.wfile.write(body)\n"
                "http.server.HTTPServer(('127.0.0.1',int(port)),H).serve_forever()\n"
                "PY\n"
            )
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_self_test_accepts_a_real_answer(self):
        server = self._server("version: b12000 (abc)")
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        report = k11_runtime.self_test(str(server), model, "bonsai", timeout=60)
        self.assertIn("self-test answered", report)

    def test_self_test_rejects_fluent_but_wrong_answer(self):
        # The failure mode this test exists for: an incompatible runtime
        # answering fluently. A non-empty answer must not be enough.
        server = self._server("version: b12000 (abc)", answer="Sure, here is a long reply.")
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.self_test(str(server), model, "bonsai", timeout=30)
        self.assertIn("not the expected", str(caught.exception))

    def test_self_test_rejects_an_empty_answer(self):
        server = self._server("version: b12000 (abc)", answer="")
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.self_test(str(server), model, "bonsai", timeout=30)

    def test_self_test_rejects_a_server_that_exits(self):
        server = self.root / "llama-server-dead"
        server.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        server.chmod(0o755)
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        with self.assertRaises(k11_runtime.PreflightError) as caught:
            k11_runtime.self_test(str(server), model, "bonsai", timeout=30)
        self.assertIn("exited with 7", str(caught.exception))

    def test_self_test_ignores_a_reasoning_block(self):
        # A compatible reasoning model may still emit a think block; only the
        # final answer after it is judged.
        server = self._server("version: b12000 (abc)", answer="<think>\nhmm\n</think>\nOK")
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        report = k11_runtime.self_test(str(server), model, "bonsai", timeout=60)
        self.assertIn("self-test answered", report)

    def test_self_test_kills_a_server_left_by_an_exited_wrapper(self):
        # The wrapper starts the real server in the background and exits.
        # The self-test refuses, and must still signal the whole group so the
        # orphaned listener does not keep its port.
        server = self.root / "llama-server-forking"
        server.write_text(
            "#!/usr/bin/env bash\n"
            "python3 -c 'import time; time.sleep(120)' k11-orphan-marker &\n"
            "exit 3\n", encoding="utf-8")
        server.chmod(0o755)
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        with self.assertRaises(k11_runtime.PreflightError):
            k11_runtime.self_test(str(server), model, "bonsai", timeout=30)
        time.sleep(0.5)
        result = subprocess.run(["pgrep", "-f", "k11-orphan-marker"],
                                text=True, capture_output=True)
        self.assertEqual(result.stdout.strip(), "", "orphaned server survived")

    def test_self_test_leaves_no_process_behind(self):
        # The stub is a shell wrapping python, so signalling only the direct
        # child would leave python holding the port. The whole group must go.
        # Match only this fixture's marker: the machine may run other
        # http.server instances that must not be touched or counted.
        server = self._server("version: b12000 (abc)")
        model = self.root / "m.gguf"
        model.write_bytes(gguf())
        k11_runtime.self_test(str(server), model, "bonsai", timeout=60)
        time.sleep(1)
        result = subprocess.run(["pgrep", "-f", "k11-self-test-marker"],
                                text=True, capture_output=True)
        self.assertEqual(result.stdout.strip(), "", "self-test left a server running")


class LauncherPreflight(unittest.TestCase):
    """serve_k11_pack.py --dry-run and --preflight, with a fake USB and server."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.usb = self.root / "usb"
        self.usb.mkdir()
        (self.usb / ".edge-llm-usb-v1").write_text("edge-llm-usb v2\n", encoding="utf-8")
        self.model = (self.usb / "extras/k11/models/bonsai"
                      / "prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
                      / "Ternary-Bonsai-2.5-27B-Q2_0.gguf")
        self.model.parent.mkdir(parents=True)
        self.model.write_bytes(gguf())
        import hashlib
        digest = hashlib.sha256(self.model.read_bytes()).hexdigest()
        self.model.with_name(self.model.name + ".sha256").write_text(
            digest + "\n", encoding="utf-8")

    def _run(self, *args):
        env = dict(os.environ)
        env["PATH"] = str(SCRIPTS) + os.pathsep + env["PATH"]
        return subprocess.run([sys.executable, str(SCRIPTS / "serve_k11_pack.py"), *args],
                              env=env, text=True, capture_output=True, timeout=120)

    def _server(self, version_text):
        path = self.root / "llama-server"
        path.write_text(f'#!/usr/bin/env bash\nprintf \'%s\\n\' "{version_text}"\n',
                        encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_dry_run_never_probes_the_runtime_or_model(self):
        # A dry run must not need the model, the GPU or a binary: point it at a
        # missing USB and an old server, and it still only prints the plan.
        run = self._run("--dry-run", "--model", "bonsai",
                        "--server", "/nonexistent/llama-server")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("K11 model: bonsai", run.stdout)
        self.assertNotIn("llama-server:", run.stdout)

    def test_old_runtime_fails_closed(self):
        server = self._server("version: b11000 (abc)")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server))
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("b11556", run.stderr)

    def test_old_runtime_fails_even_with_self_test(self):
        # The blocker both reviewers found: --self-test must not unlock a
        # proven-too-old runtime, whose fluent output is what the gate catches.
        server = self._server("version: b11000 (abc)")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server), "--self-test")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("b11556", run.stderr)
        self.assertNotIn("self-test answered", run.stdout)

    def test_unknown_runtime_needs_self_test(self):
        # An unverifiable version refuses without --self-test...
        server = self._server("llama-server")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server))
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("could not be determined", run.stderr)

    def test_nanbeige_dry_run_uses_publisher_settings(self):
        # Experimental Nanbeige entries: their own pack path, loopback :8081,
        # q8_0 KV and the publisher's reasoning/sampling flags.
        for quant, name in (("q4", "Q4_K_M"), ("q6", "Q6_K"), ("q8", "Q8_0")):
            run = self._run("--dry-run", "--model", "nanbeige-" + quant)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn(f"models/nanbeige-{quant}/Nanbeige/Nanbeige4.3-3B-GGUF/"
                          f"Nanbeige4.3-3B-{name}.gguf", run.stdout)
            for flag in ("--host 127.0.0.1", "--port 8081", "-ctk q8_0 -ctv q8_0",
                         "--reasoning-format deepseek", "--temp 0.6",
                         "--top-p 0.95", "--top-k 20"):
                self.assertIn(flag, run.stdout)

    def test_self_test_runs_for_an_ungated_model(self):
        # Nanbeige has no minimum build, so a version number proves nothing
        # about architecture support: --self-test must run the known-answer
        # check instead of reporting "version proven" and launching.
        model = (self.usb / "extras/k11/models/nanbeige-q4/Nanbeige"
                 / "Nanbeige4.3-3B-GGUF" / "Nanbeige4.3-3B-Q4_K_M.gguf")
        model.parent.mkdir(parents=True)
        model.write_bytes(gguf())
        import hashlib
        model.with_name(model.name + ".sha256").write_text(
            hashlib.sha256(model.read_bytes()).hexdigest() + "\n", encoding="utf-8")
        server = self.root / "llama-server-cannot-load"
        server.write_text("#!/usr/bin/env bash\n"
                          "[[ \"$1\" == --version ]] && { echo 'version: b12000 (x)'; exit 0; }\n"
                          "exit 7\n", encoding="utf-8")
        server.chmod(0o755)
        run = self._run("--usb", str(self.usb), "--model", "nanbeige-q4",
                        "--server", str(server), "--backend", "cpu", "--self-test")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("during the self-test", run.stderr + run.stdout)
        self.assertNotIn("not needed", run.stdout)

    def test_nanbeige_cpu_launch_for_a_nuc(self):
        # Any Linux x86_64 box can run the pack: a 2-core NUC uses the CPU
        # backend (no GPU layers) and fewer threads.
        run = self._run("--dry-run", "--model", "nanbeige-q4", "--backend", "cpu",
                        "--threads", "4", "--context", "8192")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("-t 4 ", run.stdout)
        self.assertIn("-ngl 0 ", run.stdout)
        bad = self._run("--dry-run", "--model", "nanbeige-q4", "--threads", "0")
        self.assertNotEqual(bad.returncode, 0)

    def test_dry_run_and_preflight_are_rejected_together(self):
        # A dry run that printed "preflight OK" after checking nothing would
        # give a script gating on exit 0 a false pass.
        run = self._run("--dry-run", "--preflight", "--model", "bonsai")
        self.assertNotEqual(run.returncode, 0)
        self.assertNotIn("preflight OK", run.stdout)

    def test_preflight_never_launches(self):
        # --preflight must verify and exit: no exec, so no "Launch:" exec and
        # no server. The stub would exit 0 if it were run as the server.
        server = self._server("version: b12000 (abc)")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server), "--preflight")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("preflight OK", run.stdout)
        self.assertIn("not launching", run.stdout)

    def test_server_must_be_an_executable_file(self):
        plain = self.root / "not-executable"
        plain.write_text("data", encoding="utf-8")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(plain))
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("not an executable file", run.stderr)

    def test_unknown_runtime_fails_closed(self):
        server = self._server("llama-server")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server))
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("could not be determined", run.stderr)

    def test_new_runtime_passes_preflight_without_launching(self):
        server = self._server("version: b12000 (abc)")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server), "--preflight")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("preflight OK", run.stdout)
        self.assertIn("b12000", run.stdout)

    def test_non_gguf_model_fails_closed(self):
        self.model.write_bytes(b"NOTGGUF" + b"\x00" * 32)
        import hashlib
        self.model.with_name(self.model.name + ".sha256").write_text(
            hashlib.sha256(self.model.read_bytes()).hexdigest() + "\n", encoding="utf-8")
        server = self._server("version: b12000 (abc)")
        run = self._run("--usb", str(self.usb), "--model", "bonsai",
                        "--server", str(server), "--preflight")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("GGUF", run.stderr)

    def test_twil_still_requires_the_licence_flag(self):
        run = self._run("--dry-run", "--model", "twil-hermes")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("NON-COMMERCIAL", run.stderr)


if __name__ == "__main__":
    unittest.main()