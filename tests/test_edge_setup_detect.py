"""Offline tests for scripts/edge-setup/detect.sh (P2).

Each test builds a fixture sysroot and runs the detector with
EDGE_SETUP_SYSROOT=<fixture>, exactly the seam the plan specifies. No network,
no root, no block device: only files under a temp directory.
"""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
DETECT = REPO / "scripts" / "edge-setup" / "detect.sh"
PROFILES = REPO / "scripts" / "usb-build" / "device-profiles.json"


def make_sysroot(root, arch, mib, model=None):
    """Write a minimal fixture root: arch, MemTotal and an optional DT model."""
    (root / "proc" / "device-tree").mkdir(parents=True, exist_ok=True)
    if arch is not None:
        (root / "proc" / "device-tree" / "arch").write_text(arch, encoding="utf-8")
    (root / "proc" / "meminfo").write_text(
        f"MemTotal:        {mib * 1024} kB\n", encoding="utf-8")
    if model is not None:
        (root / "proc" / "device-tree" / "model").write_text(model, encoding="utf-8")
    (root / "proc" / "cpuinfo").write_text(
        "model name\t: Fixture CPU\n", encoding="utf-8")


def run_detect(sysroot, *args):
    """Source detect.sh in bash and call detect_profile/resolve_profile."""
    env = {"EDGE_SETUP_SYSROOT": str(sysroot),
           "PATH": "/usr/bin:/bin",
           "EDGE_SETUP_PROFILES_JSON": str(PROFILES),
           "EDGE_SETUP_PROFILE_REQUEST": args[0] if args else "auto"}
    script = (
        f'source "{DETECT.parent / "lib.sh"}"; '
        f'source "{DETECT}"; '
        f'detect_profile'
    )
    return subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True)


def fields(stdout):
    out = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key] = value
    return out


class DetectProfileTest(unittest.TestCase):
    def test_pi5_4gb(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "pi"
            make_sysroot(root, "aarch64", 4096, "Raspberry Pi 5 Model B Rev 1.0")
            res = run_detect(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(fields(res.stdout)["EDGE_PROFILE"], "pi5-4gb")

    def test_nuc_16gb(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            res = run_detect(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(fields(res.stdout)["EDGE_PROFILE"], "nuc-16gb")

    def test_gmktec_32gb(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "gmk"
            make_sysroot(root, "x86_64", 32768)
            res = run_detect(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(fields(res.stdout)["EDGE_PROFILE"], "gmktec-32gb")

    def test_unknown_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "odd"
            make_sysroot(root, "x86_64", 8192)  # 8 GiB matches no profile
            res = run_detect(root)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("EDGE_PROFILE_ERROR=unknown", res.stdout)

    def test_override_below_min_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)  # detected nuc-16gb
            # gmktec-32gb needs >= 32 GiB, so the override is rejected.
            res = run_detect(root, "gmktec-32gb")
            self.assertNotEqual(res.returncode, 0)
            combined = res.stdout + res.stderr
            self.assertIn("override-below-min", combined)

    def test_override_below_min_on_unmatched_host_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "odd"
            make_sysroot(root, "x86_64", 8192)  # 8 GiB matches no profile
            res = run_detect(root, "nuc-16gb")  # needs >= 16 GiB
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("override-below-min", res.stdout + res.stderr)

    def test_override_at_min_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            res = run_detect(root, "nuc-16gb")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(fields(res.stdout)["EDGE_PROFILE"], "nuc-16gb")
            self.assertEqual(fields(res.stdout)["PROFILE_SOURCE"], "override")


if __name__ == "__main__":
    unittest.main()