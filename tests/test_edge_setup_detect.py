"""Offline tests for scripts/edge-setup (P2).

Covers detect.sh (fixture sysroot honoured only with EDGE_SETUP_PLAN=1, real
detection otherwise), the fail-closed --profile rules, phase state/idempotency,
the ERR trap / FAILED marker, 0600 logs, the --plan write-nothing guarantee,
and the wrapper's SHA256SUMS + frozen-archive refusal.

No network, no root, no block device: only files under a temp directory.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
ES = REPO / "scripts" / "edge-setup"
DETECT = ES / "detect.sh"
DISK = ES / "02-disk.sh"
USERS = ES / "07-users.sh"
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


def run_detect(sysroot, *args, plan=1):
    """Source detect.sh in bash and call detect_profile.

    The fixture sysroot is honoured only when plan=1, mirroring production.
    """
    env = {"PATH": "/usr/bin:/bin",
           "EDGE_SETUP_PROFILES_JSON": str(PROFILES),
           "EDGE_SETUP_PROFILE_REQUEST": args[0] if args else "auto",
           "EDGE_SETUP_PLAN": "1" if plan else "0"}
    if sysroot is not None:
        env["EDGE_SETUP_SYSROOT"] = str(sysroot)
    script = (
        f'set -Eeuo pipefail; source "{ES / "lib.sh"}"; '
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

    def test_unknown_profile_override_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            res = run_detect(root, "no-such-profile")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("unknown-profile", res.stdout + res.stderr)

    def test_valid_override_on_unmatched_host_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "odd"
            make_sysroot(root, "x86_64", 8192)  # 8 GiB matches no auto profile
            # pi5-4gb needs only >= 4 GiB, so the override is accepted even
            # though the auto rules did not match this host.
            res = run_detect(root, "pi5-4gb")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(fields(res.stdout)["EDGE_PROFILE"], "pi5-4gb")
            self.assertEqual(fields(res.stdout)["PROFILE_SOURCE"], "override")

    def test_sysroot_ignored_when_not_plan(self):
        """A real run (plan=0) must ignore the fixture and read the real /proc."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            # A valid request lets the run succeed on any host arch.
            res = run_detect(root, "nuc-16gb", plan=0)
            self.assertEqual(res.returncode, 0, res.stderr)
            # The reported RAM must be the real host's, not the 16 GiB fixture.
            mem = subprocess.run(
                ["awk", "/^MemTotal:/ {print $2}", "/proc/meminfo"],
                capture_output=True, text=True).stdout.strip()
            host_gib = int((int(mem) / 1048576) + 0.5)
            self.assertEqual(fields(res.stdout).get("RAM_GB"), str(host_gib))

    def test_sysroot_ignored_by_drm_when_not_plan(self):
        """A real run (plan=0) must ignore the sysroot DRM fixture.

        Host-independent: call edge_detect_drm_vendor directly with plan=0 and a
        SYSROOT fixture advertising a vendor the detector CAN emit (amd/intel)
        that differs from the real host. With plan=0 the real /sys is read, so
        the result must equal the real host vendor, never the fixture's.
        """
        real = subprocess.run(
            ["bash", "-c",
             'for d in /sys/class/drm/card*/device/vendor; do '
             'v="$(cat "$d" 2>/dev/null)"; '
             'case "$v" in 0x1002|0x8086) printf "%s" "$v"; exit 0;; esac; '
             'done; exit 0'],
            capture_output=True, text=True).stdout.strip()
        # Map the real vendor id to the DETECTOR's name (0x10de/other -> none).
        det_name = {"0x1002": "amd", "0x8086": "intel"}.get(real, "none")
        # Fixture must be a vendor the detector can emit and differ from real.
        fixture_name = next(v for v in ("amd", "intel") if v != det_name)
        fixture_id = {"amd": "0x1002", "intel": "0x8086"}[fixture_name]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            card = root / "sys" / "class" / "drm" / "card0" / "device"
            card.mkdir(parents=True)
            (card / "vendor").write_text(fixture_id + "\n", encoding="utf-8")
            env = {"PATH": "/usr/bin:/bin",
                   "EDGE_SETUP_PROFILES_JSON": str(PROFILES),
                   "EDGE_SETUP_PLAN": "0",
                   "EDGE_SETUP_SYSROOT": str(root)}
            script = (f'set -Eeuo pipefail; source "{ES / "lib.sh"}"; '
                      f'source "{DETECT}"; edge_detect_drm_vendor')
            res = subprocess.run(["bash", "-c", script], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            # plan=0 reads the real /sys, so the fixture vendor must NOT leak.
            self.assertEqual(res.stdout.strip(), det_name)
            self.assertNotEqual(res.stdout.strip(), fixture_name)

    def test_arch_none_host_fallback(self):
        """arch=None fixture falls back to uname; no unbound-variable crash."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "noarch"
            make_sysroot(root, None, 16384)
            res = run_detect(root)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("ARCH=", res.stdout)

    def test_non_pi5_aarch64_4gb_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "arm"
            make_sysroot(root, "aarch64", 4096, "Some Other ARM Board")
            res = run_detect(root)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("EDGE_PROFILE_ERROR=unknown", res.stdout)


class PhaseStateTest(unittest.TestCase):
    """Phase state/idempotency, ERR trap, log perms, --plan writes nothing."""

    def _env(self, tmp, **extra):
        env = {"PATH": "/usr/bin:/bin",
               "EDGE_SETUP_STATE_DIR": str(Path(tmp) / "state"),
               "EDGE_SETUP_LOG_DIR": str(Path(tmp) / "log"),
               "EDGE_SETUP_FAILED_FILE": str(Path(tmp) / "FAILED"),
               "EDGE_SETUP_KIT_REV": "testr1",
               "EDGE_SETUP_PROFILES_JSON": str(PROFILES)}
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def test_state_is_done_skip_and_hash_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            # plan=0 ignores the fixture, so pin a valid request for the host.
            base = self._env(tmp, EDGE_SETUP_SYSROOT=root, EDGE_SETUP_PLAN=0,
                             EDGE_SETUP_PROFILE_REQUEST="nuc-16gb")
            # First real run records 01-detect.done.
            r1 = subprocess.run(["bash", str(ES / "01-detect.sh")],
                                env=base, capture_output=True, text=True)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            done = Path(tmp) / "state" / "01-detect.done"
            self.assertTrue(done.is_file())
            # Second run with the same request is SKIPped.
            r2 = subprocess.run(["bash", str(ES / "01-detect.sh")],
                                env=base, capture_output=True, text=True)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("SKIP 01-detect", r2.stderr)
            # Changing the profile request invalidates the hash -> re-plan.
            changed = dict(base, EDGE_SETUP_PROFILE_REQUEST="gmktec-32gb")
            r3 = subprocess.run(["bash", str(ES / "01-detect.sh")],
                                env=changed, capture_output=True, text=True)
            self.assertNotIn("SKIP 01-detect", r3.stderr)
            # 32 GiB is below this host's RAM -> fail closed.
            self.assertNotEqual(r3.returncode, 0)

    def test_failed_marker_via_err_trap(self):
        with tempfile.TemporaryDirectory() as tmp:
            failed = Path(tmp) / "FAILED"
            script = (
                f'set -Eeuo pipefail; source "{ES / "lib.sh"}"; '
                f'install_err_trap; false'
            )
            env = {"PATH": "/usr/bin:/bin",
                   "EDGE_SETUP_PLAN": "0",
                   "EDGE_SETUP_PHASE": "99-test",
                   "EDGE_SETUP_LOG_DIR": str(Path(tmp) / "log"),
                   "EDGE_SETUP_LOG_FILE": str(Path(tmp) / "log" / "x.log"),
                   "EDGE_SETUP_FAILED_FILE": str(failed)}
            res = subprocess.run(["bash", "-c", script],
                                 env=env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertTrue(failed.is_file())
            self.assertIn("phase=99-test", failed.read_text())

    def test_log_file_is_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            logdir = Path(tmp) / "log"
            logdir.mkdir()
            logf = logdir / "run.log"
            script = (
                f'set -Eeuo pipefail; source "{ES / "lib.sh"}"; '
                f'log hello'
            )
            env = {"PATH": "/usr/bin:/bin",
                   "EDGE_SETUP_PLAN": "0",
                   "EDGE_SETUP_LOG_DIR": str(logdir),
                   "EDGE_SETUP_LOG_FILE": str(logf)}
            res = subprocess.run(["bash", "-c", script],
                                 env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(logf.is_file())
            self.assertEqual(oct(logf.stat().st_mode & 0o777), oct(0o600))

    def test_plan_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nuc"
            make_sysroot(root, "x86_64", 16384)
            env = self._env(tmp, EDGE_SETUP_SYSROOT=root, EDGE_SETUP_PLAN=1)
            res = subprocess.run(
                ["bash", str(REPO / "scripts" / "edge-setup" / "edge-setup.sh"),
                 "--plan"],
                env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            state = Path(tmp) / "state"
            log = Path(tmp) / "log"
            failed = Path(tmp) / "FAILED"
            self.assertFalse(state.exists() and any(state.iterdir()))
            self.assertFalse(log.exists() and any(log.iterdir()))
            self.assertFalse(failed.exists())


class WrapperGuardTest(unittest.TestCase):
    """Repo-root wrapper: SHA256SUMS verification + frozen-archive refusal."""

    def test_missing_sums_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            # A checkout with no SHA256SUMS must fail closed.
            fake = Path(tmp) / "kit"
            (fake / "scripts" / "edge-setup").mkdir(parents=True)
            wrapper = fake / "edge-setup.sh"
            wrapper.write_text((REPO / "edge-setup.sh").read_text(), encoding="utf-8")
            res = subprocess.run(["bash", str(wrapper), "--plan"],
                                 capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("SHA256SUMS missing", res.stderr)

    def test_frozen_archive_refused(self):
        # refuse_frozen_archive must reject the exact archive and a child, and
        # accept an unrelated path.
        script = (
            f'set -Eeuo pipefail; source "{ES / "lib.sh"}"; '
            f'refuse_frozen_archive "$1"'
        )
        for bad in ("/home/luandro/edge-workshop-kit-archive",
                    "/home/luandro/edge-workshop-kit-archive/x"):
            res = subprocess.run(["bash", "-c", script, "_", bad],
                                 capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0, bad)
            self.assertIn("frozen kit archive", res.stderr)
        ok = subprocess.run(["bash", "-c", script, "_", "/tmp/whatever"],
                            capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)


class UsersPlanGateTest(unittest.TestCase):
    """07-users must take the plan branch only when EDGE_SETUP_PLAN=1."""

    def _run(self, tmp, plan):
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        home = Path(tmp) / "home"
        home.mkdir()
        # Stub id/useradd/install so the test can never touch real users or
        # /var/lib/edge, even as root or as user 'edge' on a merged-/usr host.
        # Each stub records its invocation so tests can assert it was/wasn't hit.
        record = Path(tmp) / "called"
        for tool in ("id", "useradd", "install"):
            (bin_dir / tool).write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' '{tool}' >> \"{record}\"\n"
                # id: report 'edge' absent so the real branch would call useradd.
                "if [[ \"" + tool + "\" == id ]]; then exit 1; fi\n"
                "exit 0\n", encoding="utf-8")
            (bin_dir / tool).chmod(0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin",
               "HOME": str(home),
               "EDGE_SETUP_PLAN": str(plan),
               "EDGE_SETUP_SYSROOT": str(Path(tmp) / "sysroot"),
               "EDGE_SETUP_STATE_DIR": str(Path(tmp) / "state"),
               "EDGE_SETUP_LOG_DIR": str(Path(tmp) / "log"),
               "EDGE_SETUP_LOG_FILE": str(Path(tmp) / "log" / "x.log"),
               "EDGE_SETUP_FAILED_FILE": str(Path(tmp) / "FAILED"),
               "EDGE_SETUP_KIT_REV": "testr1"}
        return subprocess.run(["bash", str(USERS)], env=env,
                              capture_output=True, text=True)

    def test_sysroot_alone_does_not_take_plan_branch(self):
        """SYSROOT set but PLAN=0 must NOT print the plan (it tries useradd)."""
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=0)
            combined = res.stdout + res.stderr
            self.assertNotIn("PLAN would run: useradd", combined)
            self.assertNotIn("PLAN 07-users ok", combined)
            # The real (non-plan) branch ran: useradd stub was invoked, so the
            # plan branch was NOT taken.
            called = (Path(tmp) / "called").read_text()
            self.assertIn("useradd", called)

    def test_plan_takes_plan_branch(self):
        """PLAN=1 must print the plan and change nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=1)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("PLAN would run: useradd", res.stdout + res.stderr)


class DiskLvmTest(unittest.TestCase):
    """02-disk lvm branch: parse lv_path+vg_free_count from lvs, extend the
    lv_path (never /dev/dm-N) only when free_count > 0, stay DRY under --plan.
    """

    def _run(self, tmp, plan, free_count, lv_path="/dev/vg0/root"):
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        # Fake lsblk: the root source is an LVM leaf.
        (bin_dir / "lsblk").write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \" $* \" == *' -s '* ]]; then printf 'lvm\\n'; exit 0; fi\n"
            "printf 'lvm  1  1\\n'\n", encoding="utf-8")
        # Fake lvs: emit the LV path and the requested free count, and record
        # that it ran so the --plan test can assert it is NOT called in plan.
        # An empty lv_path yields EMPTY lvs stdout (so awk parses an empty path).
        (bin_dir / "lvs").write_text(
            "#!/usr/bin/env bash\n"
            f"printf 'x\\n' > \"{Path(tmp) / 'lvs.called'}\"\n"
            f"if [[ -z '{lv_path}' ]]; then printf '\\n'; "
            f"else printf '%s %s\\n' '{lv_path}' '{free_count}'; fi\n",
            encoding="utf-8")
        # Fake lvextend: record its argv so the test can assert the target.
        (bin_dir / "lvextend").write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" > \""
            + str(Path(tmp) / "lvextend.args") + "\"\n", encoding="utf-8")
        for tool in ("lsblk", "lvs", "lvextend"):
            (bin_dir / tool).chmod(0o755)
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin",
               "EDGE_SETUP_PLAN": str(plan),
               "EDGE_SETUP_STATE_DIR": str(Path(tmp) / "state"),
               "EDGE_SETUP_LOG_DIR": str(Path(tmp) / "log"),
               "EDGE_SETUP_LOG_FILE": str(Path(tmp) / "log" / "x.log"),
               "EDGE_SETUP_FAILED_FILE": str(Path(tmp) / "FAILED"),
               "EDGE_SETUP_KIT_REV": "testr1"}
        return subprocess.run(["bash", str(DISK)], env=env,
                              capture_output=True, text=True)

    def test_lvm_extends_lv_path_when_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=0, free_count=42)
            self.assertEqual(res.returncode, 0, res.stderr)
            args = (Path(tmp) / "lvextend.args").read_text().strip()
            self.assertIn("/dev/vg0/root", args)
            self.assertNotIn("/dev/dm-", args)

    def test_lvm_skips_when_no_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=0, free_count=0)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((Path(tmp) / "lvextend.args").exists())
            self.assertIn("no free extents", res.stdout + res.stderr)

    def test_lvm_plan_is_dry(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=1, free_count=42)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((Path(tmp) / "lvextend.args").exists())
            combined = res.stdout + res.stderr
            self.assertIn("PLAN would run: lvs", combined)
            self.assertIn("lvextend -r -l +100%FREE", combined)
            # In --plan the lvs query must NOT actually run (no lock, no
            # unprivileged failure): the fake lvs records its invocation.
            self.assertFalse((Path(tmp) / "lvs.called").exists())

    def test_lvm_skips_on_empty_lv_path(self):
        # Empty lvs output -> no usable LV path -> SKIP, never lvextend, no
        # `break`-in-case fall-through.
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=0, free_count=42, lv_path="")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((Path(tmp) / "lvextend.args").exists())
            self.assertIn("could not resolve a usable LV path",
                          res.stdout + res.stderr)
            self.assertNotIn("break: only meaningful", res.stderr)

    def test_lvm_skips_on_dm_path(self):
        # A /dev/dm-N path (readlink -f of /dev/mapper) must be rejected, never
        # handed to lvextend.
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(tmp, plan=0, free_count=42, lv_path="/dev/dm-3")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((Path(tmp) / "lvextend.args").exists())


if __name__ == "__main__":
    unittest.main()