"""Table-driven, offline tests for the device profiles in scripts/usb_manifest.py.

Proves device-profiles validate accepts the shipped profiles, rejects broken
ones (unknown id, unlocked primary, arch mismatch, context below 64000), and
that device-plan totals are deduplicated. Also proves the v2 rows/totals are
unchanged with the profiles file present. No network access.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
MANIFEST = SCRIPTS / "usb-build" / "artifacts.json"
PROFILES = SCRIPTS / "usb-build" / "device-profiles.json"

_spec = importlib.util.spec_from_file_location("usb_manifest", SCRIPTS / "usb_manifest.py")
usb_manifest = importlib.util.module_from_spec(_spec)
sys.modules["usb_manifest"] = usb_manifest
_spec.loader.exec_module(usb_manifest)


class Utf8StringIO(io.StringIO):
    """A StringIO that encodes as strict UTF-8 on write, like a real stdout."""

    def write(self, text):
        text.encode("utf-8")
        return super().write(text)


def run_cli(*args):
    """Run the checker in-process, returning (code, stdout, stderr)."""
    out, err = Utf8StringIO(), Utf8StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = usb_manifest.main(list(args))
    return code, out.getvalue(), err.getvalue()


def load_profiles():
    return json.loads(PROFILES.read_text(encoding="utf-8"))


def write_profiles(root, data):
    path = Path(root) / "device-profiles.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def first_device_id(data):
    return next(iter(data["devices"]))


class TestDeviceProfilesValid(unittest.TestCase):
    def test_shipped_profiles_validate(self):
        code, out, err = run_cli("device-profiles", "validate",
                                 "--manifest", str(MANIFEST),
                                 "--profiles", str(PROFILES))
        self.assertEqual(code, 0, out + err)
        self.assertIn("OK edge-device-profiles/1: 3 device profiles", out)
        for did in ("pi5-4gb", "nuc-16gb", "gmktec-32gb"):
            self.assertIn(did, out)

    def test_every_shipped_device_plans(self):
        data = load_profiles()
        for did in data["devices"]:
            with self.subTest(device=did):
                code, out, err = run_cli("device-plan", "--device", did,
                                         "--manifest", str(MANIFEST),
                                         "--profiles", str(PROFILES))
                self.assertEqual(code, 0, out + err)
                self.assertIn(f"device {did}:", out)


class TestDeviceProfilesRejections(unittest.TestCase):
    def setUp(self):
        self.base = load_profiles()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _reject(self, mutate, needle):
        data = json.loads(json.dumps(self.base))
        mutate(data)
        path = write_profiles(self.tmp.name, data)
        code, out, err = run_cli("device-profiles", "validate",
                                 "--manifest", str(MANIFEST), "--profiles", str(path))
        self.assertNotEqual(code, 0, f"expected rejection for {needle}")
        self.assertIn(needle.lower(), err.lower())
        self.assertEqual(out, "")

    def test_unknown_artifact_id_rejected(self):
        def mutate(d):
            did = first_device_id(d)
            d["devices"][did]["roles"]["alt_llm_a"] = ["does-not-exist-q4"]
        self._reject(mutate, "unknown artifact/candidate id")

    def test_unlocked_primary_rejected(self):
        # A primary LLM role must resolve to a locked artifact (non-null
        # revision/sha256/bytes). Null out an artifact's lock fields in a
        # manifest copy and reference it as a primary: fail closed.
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        victim = next(a for a in manifest["artifacts"] if a["id"] == "qwen35-4b-q4")
        victim["revision"] = victim["sha256"] = victim["bytes"] = None
        victim["status"] = "unlocked"
        mpath = Path(self.tmp.name) / "artifacts.json"
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        data = json.loads(json.dumps(self.base))
        data["devices"]["nuc-16gb"]["roles"]["primary_llm"] = ["qwen35-4b-q4"]
        ppath = write_profiles(self.tmp.name, data)
        code, out, err = run_cli("device-profiles", "validate",
                                 "--manifest", str(mpath), "--profiles", str(ppath))
        self.assertNotEqual(code, 0)
        self.assertIn("requires a locked artifact", err.lower())
        self.assertEqual(out, "")

    def test_arch_mismatch_rejected(self):
        # Gemma is x86_64-only; a pi5-4gb (aarch64) reference must fail.
        def mutate(d):
            d["devices"]["pi5-4gb"]["roles"]["alt_llm_a"] = ["gemma-4-e4b-q4"]
        self._reject(mutate, "does not support arch")

    def test_context_below_64000_rejected(self):
        def mutate(d):
            d["devices"]["pi5-4gb"]["context"] = 4096
        self._reject(mutate, "context")

    def test_missing_role_rejected(self):
        def mutate(d):
            del d["devices"]["pi5-4gb"]["roles"]["stt_alt"]
        self._reject(mutate, "missing role")

    def test_bad_telegram_toolset_rejected(self):
        def mutate(d):
            d["devices"]["nuc-16gb"]["telegram_toolset"] = ["terminal", "web"]
        self._reject(mutate, "telegram_toolset")

    def test_tts_not_none_rejected(self):
        def mutate(d):
            d["devices"]["gmktec-32gb"]["tts"] = "piper"
        self._reject(mutate, "tts")

    def test_non_research_candidate_in_llm_role_rejected(self):
        # whisper-small-q5 is a plain candidate (not research-only); an LLM
        # role may not use it.
        def mutate(d):
            d["devices"]["nuc-16gb"]["roles"]["alt_llm_a"] = ["whisper-small-q5"]
        self._reject(mutate, "research-only candidate")

    def test_bad_schema_rejected(self):
        def mutate(d):
            d["schema"] = "edge-device-profiles/2"
        self._reject(mutate, "schema")


class TestDevicePlan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = load_profiles()
        self.artifacts = json.loads(MANIFEST.read_text(encoding="utf-8"))["artifacts"]
        self.by_id = {a["id"]: a for a in self.artifacts}

    def _expected_total(self, did):
        """Deduplicated byte total for a device from the real manifest."""
        seen = {}
        for role, ids in self.data["devices"][did]["roles"].items():
            for aid in ids:
                if aid in self.by_id:
                    seen[aid] = self.by_id[aid]["bytes"]
        return sum(seen.values()), list(seen)

    def test_totals_are_deduplicated_and_correct(self):
        for did in self.data["devices"]:
            with self.subTest(device=did):
                expected, unique = self._expected_total(did)
                code, out, err = run_cli("device-plan", "--device", did,
                                         "--manifest", str(MANIFEST),
                                         "--profiles", str(PROFILES))
                self.assertEqual(code, 0, out + err)
                self.assertIn(f"device {did}: {len(unique)} unique artifacts, "
                              f"{expected} bytes", out)
                # The candidate (parakeet) never enters the total.
                self.assertNotIn("parakeet", out)

    def test_shared_artifact_counted_once(self):
        # qwen35-08b-q4 appears as alt_llm_a on pi5 and tier2_llm on nuc; a
        # crafted device that lists it twice must count its bytes once.
        data = load_profiles()
        did = first_device_id(data)
        data["devices"][did]["roles"]["alt_llm_a"] = ["qwen35-08b-q4"]
        data["devices"][did]["roles"]["alt_llm_b"] = ["qwen35-08b-q4"]
        path = write_profiles(self.tmp.name, data)
        code, out, err = run_cli("device-plan", "--device", did,
                                 "--manifest", str(MANIFEST), "--profiles", str(path))
        self.assertEqual(code, 0, out + err)
        once = self.by_id["qwen35-08b-q4"]["bytes"]
        # alt_llm_a and alt_llm_b are the same id: one copy in the total.
        self.assertEqual(out.count("qwen35-08b-q4"), 1)
        self.assertIn(f"{once} bytes", out)

    def test_unknown_device_rejected(self):
        code, out, err = run_cli("device-plan", "--device", "nope",
                                 "--manifest", str(MANIFEST), "--profiles", str(PROFILES))
        self.assertNotEqual(code, 0)
        self.assertIn("unknown device id", err.lower())


class TestV2UnchangedWithProfiles(unittest.TestCase):
    """The new profiles file must not change the v2 rows or plan totals."""

    def test_v2_rows_unchanged(self):
        code, out, err = run_cli("v2-rows", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 8)
        self.assertIn("k11|unsloth/gemma-4-E4B-it-GGUF|"
                      "gemma-4-E4B-it-Q4_K_M.gguf|x86_64", lines)

    def test_plan_totals_unchanged(self):
        code, out, err = run_cli("plan", "--manifest", str(MANIFEST))
        self.assertEqual(code, 0, err)
        artifacts = json.loads(MANIFEST.read_text(encoding="utf-8"))["artifacts"]
        for arch in usb_manifest.ARCHES:
            selected = [a for a in artifacts if arch in a["architectures"]]
            deduped = {a["filename"]: a["bytes"] for a in selected
                       if a["bytes"] is not None}
            self.assertIn(f"  {arch}: {len(selected)} artifacts, "
                          f"{sum(deduped.values())} bytes", out)


if __name__ == "__main__":
    unittest.main()