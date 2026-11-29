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
        self.assertEqual(k11_runtime.parse_build("build: b4000 (x)"), 4000)

    def test_unknown_and_garbled_output_is_none(self):
        for text in ("", "llama-server", "version: unknown", "garbage \x00\x01"):
            with self.subTest(text=text):
                self.assertIsNone(k11_runtime.parse_build(text))

    def test_missing_or_non_executable_binary_is_none(self):
        self.assertIsNone(k11_runtime.probe_version(""))
        self.assertIsNone(k11_runtime.probe_version("/nonexistent/llama-server"))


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
                'python3 - "$port" <<\'PY\'\n'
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