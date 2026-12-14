"""Offline tests for the K11 USB pack downloader (scripts/k11_usb_pack.py).

No network and no real weights: urlopen is patched, and every model file is a
small fixture. The guarantees under test are the ones that protect a USB:
locked revisions, upstream size/hash checks, resumed downloads that verify,
read-only verification, licence gating and no writes during --dry-run.
"""
import hashlib
import importlib.util
import io
import shutil
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import unittest.mock
from urllib.error import HTTPError

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"

_spec = importlib.util.spec_from_file_location("k11_usb_pack", SCRIPTS / "k11_usb_pack.py")
k11_usb_pack = importlib.util.module_from_spec(_spec)
sys.modules["k11_usb_pack"] = k11_usb_pack
_spec.loader.exec_module(k11_usb_pack)

REVISION = "a" * 40
# The downloader refuses a file under 100 bytes as truncated, so the fixture
# carries a realistic minimum size.
GGUF = b"GGUF" + b"\x03\x00\x00\x00" + b"\x00" * 256


class _Response(io.BytesIO):
    """A urlopen-like response: BytesIO plus the status attribute."""

    def __init__(self, payload, status=200):
        super().__init__(payload)
        self.status = status


class Catalog(unittest.TestCase):
    def test_catalog_parses_and_has_the_expected_counts(self):
        rows = k11_usb_pack.manifest()
        self.assertEqual(len(rows), 18)
        groups = {row[0] for row in rows}
        self.assertEqual(groups, {"bonsai", "inkling", "qwen", "twil",
                                  "nanbeige-q4", "nanbeige-q6", "nanbeige-q8"})

    def test_nanbeige_rows_are_pinned_and_match_the_manifest(self):
        # Every experimental row carries a pin, and it agrees with the
        # research candidate recorded in scripts/usb-build/artifacts.json.
        rows = k11_usb_pack.manifest()
        cands = {c["files"][0]: c for c in json.loads(
            (REPO / "scripts/usb-build/artifacts.json").read_text())["candidates"]
            if c["id"].startswith("nanbeige43-3b-")}
        nan_rows = [r for r in rows if r[0].startswith("nanbeige-")]
        self.assertEqual(len(nan_rows), 3)
        for group, repo, filename, kind, lic in nan_rows:
            revision, sha, size = k11_usb_pack.PINS[(repo, filename)]
            snap = cands[filename]["upstream_snapshot"]
            self.assertEqual((revision, sha, size),
                             (snap["revision"], snap["file_sha256"], snap["file_bytes"]))
            self.assertEqual(lic, "apache-2.0")

    def test_invalid_pin_is_rejected(self):
        bad = Path(tempfile.mkdtemp()) / "k11.tsv"
        self.addCleanup(shutil.rmtree, bad.parent)
        bad.write_text("nanbeige-q6|Nanbeige/Nanbeige4.3-3B-GGUF|x.gguf|gguf|apache-2.0"
                       "|notahash|" + "0" * 64 + "|12\n", encoding="utf-8")
        with unittest.mock.patch.object(k11_usb_pack, "CATALOG", bad):
            with self.assertRaises(SystemExit) as caught:
                k11_usb_pack.manifest()
        self.assertIn("Invalid pin", str(caught.exception))

    def test_experimental_groups_are_never_in_all(self):
        self.assertEqual(k11_usb_pack.selection("all"),
                         {"bonsai", "inkling", "qwen", "twil"})
        self.assertEqual(k11_usb_pack.selection("nanbeige"), k11_usb_pack.EXPERIMENTAL)
        self.assertEqual(k11_usb_pack.selection("nanbeige-q6"), {"nanbeige-q6"})

    def test_selection_rejects_unknown_groups(self):
        self.assertEqual(k11_usb_pack.selection("bonsai,qwen"), {"bonsai", "qwen"})
        with self.assertRaises(SystemExit):
            k11_usb_pack.selection("nope")
        with self.assertRaises(SystemExit):
            k11_usb_pack.selection("bonsai,")


class Downloader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.usb = self.root / "usb"
        self.usb.mkdir()
        (self.usb / ".edge-llm-usb-v1").write_text("edge-llm-usb v2\n", encoding="utf-8")
        self.dest = (self.usb / "extras/k11/models/bonsai"
                     / "prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
                     / "Ternary-Bonsai-2.5-27B-Q2_0.gguf")
        self.digest = hashlib.sha256(GGUF).hexdigest()

    def _meta(self, size=None, sha=None, filename="Ternary-Bonsai-2.5-27B-Q2_0.gguf"):
        return {"siblings": [{"rfilename": filename,
                              "size": len(GGUF) if size is None else size,
                              "lfs": {"sha256": self.digest if sha is None else sha}}]}

    @staticmethod
    def _filename(url):
        """The upstream filename a resolve URL points at."""
        return url.rsplit("/", 1)[-1]

    def _run(self, argv, meta=None, payload=GGUF, status=200):
        """Run main() with urlopen patched; return (exit_code, stdout)."""
        def fake_urlopen(request, timeout=None):
            url = request.full_url
            if "/api/models/" in url and "blobs" not in url:
                return _Response(json.dumps({"sha": REVISION}).encode())
            if "blobs=true" in url:
                return _Response(json.dumps(meta or self._meta()).encode())
            return _Response(payload, status=status)

        return self._main(argv, fake_urlopen)

    def _main(self, argv, fake_urlopen, capture=True):
        """Run main(). With capture=False, SystemExit propagates to the caller."""
        out = io.StringIO()
        err = io.StringIO()
        self.last_stderr = err
        code = 0
        self.last_exit = ""
        with unittest.mock.patch.object(k11_usb_pack, "urlopen", fake_urlopen), \
                unittest.mock.patch("builtins.input", return_value="y"), \
                unittest.mock.patch.object(k11_usb_pack.os, "geteuid", return_value=1000), \
                unittest.mock.patch.object(k11_usb_pack.os, "access", return_value=True), \
                unittest.mock.patch.object(
                    k11_usb_pack.shutil, "disk_usage",
                    return_value=shutil._ntuple_diskusage(1 << 50, 0, 1 << 50)), \
                unittest.mock.patch.object(sys, "argv", ["k11_usb_pack.py", *argv]), \
                unittest.mock.patch("sys.stdout", out), \
                unittest.mock.patch("sys.stderr", err):
            if not capture:
                k11_usb_pack.main()
            try:
                k11_usb_pack.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
                if not isinstance(exc.code, int) and exc.code is not None:
                    self.last_exit = str(exc.code)
        return code, out.getvalue()

    def _argv(self, *extra):
        return ["--usb", str(self.usb), "--models", "bonsai", "--yes", *extra]

    def test_download_verifies_size_and_hash_then_caches(self):
        code, out = self._run(self._argv())
        self.assertEqual(code, 0, out)
        self.assertTrue(self.dest.is_file())
        self.assertEqual(self.dest.read_bytes(), GGUF)
        self.assertEqual(self.dest.with_name(self.dest.name + ".sha256")
                         .read_text().strip(), self.digest)
        self.assertEqual(self.dest.with_name(self.dest.name + ".revision")
                         .read_text().strip(), REVISION)

    def test_second_run_is_cached_without_redownloading(self):
        self._run(self._argv())
        code, out = self._run(self._argv())
        self.assertEqual(code, 0, out)
        self.assertIn("Cached and verified", out)

    def test_size_mismatch_is_refused(self):
        meta = self._meta(size=len(GGUF) + 4096)
        code, out = self._run(self._argv(), meta=meta)
        self.assertNotEqual(code, 0, out)
        self.assertFalse(self.dest.exists())

    def test_hash_mismatch_is_refused(self):
        meta = self._meta(sha="0" * 64)
        code, out = self._run(self._argv(), meta=meta)
        self.assertNotEqual(code, 0, out)
        self.assertFalse(self.dest.exists())

    def test_non_gguf_payload_is_refused(self):
        code, out = self._run(self._argv(), payload=b"JUNK" + b"\x00" * 64)
        self.assertNotEqual(code, 0, out)
        self.assertFalse(self.dest.exists())

    def test_corrupt_existing_file_is_refused_not_overwritten(self):
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        self.dest.write_bytes(b"partial garbage")
        code, out = self._run(self._argv())
        self.assertNotEqual(code, 0, out)
        self.assertEqual(self.dest.read_bytes(), b"partial garbage")

    def test_dry_run_writes_nothing_and_makes_no_network_call(self):
        before = sorted(str(p.relative_to(self.usb)) for p in self.usb.rglob("*"))

        def no_network(request, timeout=None):
            raise AssertionError(f"dry run made a network call: {request.full_url}")

        code, out = self._main(["--models", "bonsai", "--dry-run"], no_network)
        self.assertEqual(code, 0, out)
        after = sorted(str(p.relative_to(self.usb)) for p in self.usb.rglob("*"))
        self.assertEqual(before, after)
        self.assertIn("Plan only", out)

    def test_verify_only_checks_without_network(self):
        self._run(self._argv())

        def no_network(request, timeout=None):
            raise AssertionError(f"verify-only made a network call: {request.full_url}")

        code, out = self._main(["--usb", str(self.usb), "--models", "bonsai",
                                "--verify-only"], no_network)
        self.assertEqual(code, 0, out)
        self.assertIn("Verified 1 files offline", out)

    def test_verify_only_detects_corruption(self):
        self._run(self._argv())
        with self.dest.open("ab") as handle:
            handle.write(b"corruption")
        code, out = self._run(["--usb", str(self.usb), "--models", "bonsai",
                               "--verify-only"])
        self.assertNotEqual(code, 0, out)

    def _pin(self, sha=None, size=None, revision=REVISION):
        key = ("prism-ml/Ternary-Bonsai-2.5-27B-GGUF", "Ternary-Bonsai-2.5-27B-Q2_0.gguf")
        return unittest.mock.patch.dict(k11_usb_pack.PINS, {key: (
            revision, sha or self.digest, len(GGUF) if size is None else size)})

    def test_pinned_download_succeeds_when_upstream_matches(self):
        with self._pin():
            code, out = self._run(self._argv())
        self.assertEqual(code, 0, out)
        self.assertEqual(self.dest.read_bytes(), GGUF)

    def test_pinned_download_fails_closed_when_upstream_differs(self):
        with self._pin(sha="b" * 64):
            code, out = self._run(self._argv())
        self.assertNotEqual(code, 0)
        self.assertIn("differs from the pin", self.last_exit)
        self.assertFalse(self.dest.exists())

    def test_verify_only_fails_when_file_differs_from_pin(self):
        code, out = self._run(self._argv())
        self.assertEqual(code, 0, out)
        with self._pin(sha="b" * 64):
            code, out = self._run(["--usb", str(self.usb), "--models", "bonsai",
                                   "--verify-only"])
        self.assertNotEqual(code, 0)
        self.assertIn("pinned", self.last_exit)

    def test_twil_requires_acknowledgement(self):
        # Without --accept-noncommercial the run must stop before any download,
        # whatever the operator would answer. fail() raises SystemExit with the
        # message, so assert on the message itself: losing it would let a
        # regression through as a generic non-zero exit.
        with self.assertRaises(SystemExit) as caught:
            self._main(["--usb", str(self.usb), "--models", "twil"],
                       lambda request, timeout=None: self.fail("no network expected"),
                       capture=False)
        self.assertIn("NON-COMMERCIAL", str(caught.exception))
        self.assertFalse(self.dest.exists())

    def test_twil_with_acknowledgement_downloads(self):
        # The licence gate is what is under test: with acknowledgement the run
        # proceeds past it and only then fails on the fixture payload, never
        # with the NON-COMMERCIAL refusal.
        code, out = self._run(["--usb", str(self.usb), "--models", "twil",
                               "--yes", "--accept-noncommercial"])
        # The fixture payload is not the real 8 GB model, so the run may stop
        # later; what matters is that the licence gate was passed. The exit
        # message is captured so a licence refusal cannot hide as code 1.
        self.assertNotIn("NON-COMMERCIAL", out + self.last_exit
                         + self.last_stderr.getvalue())

    def test_resume_uses_a_range_and_verifies_the_whole_file(self):
        # A resumed download must send a Range header and still end with the
        # exact upstream bytes, never a concatenation of two different files.
        self.dest.parent.mkdir(parents=True, exist_ok=True)
        partial = self.dest.with_name(self.dest.name + ".part")
        partial.write_bytes(GGUF[:16])
        seen = {}

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            if "/api/models/" in url and "blobs" not in url:
                return _Response(json.dumps({"sha": REVISION}).encode())
            if "blobs=true" in url:
                return _Response(json.dumps(self._meta()).encode())
            seen["range"] = request.headers.get("Range")
            # A real resume answers 206 Partial Content.
            return _Response(GGUF[16:], status=206)

        code, out = self._main(self._argv(), fake_urlopen)
        self.assertEqual(code, 0, out)
        self.assertEqual(seen.get("range"), "bytes=16-")
        self.assertEqual(self.dest.read_bytes(), GGUF)


if __name__ == "__main__":
    unittest.main()