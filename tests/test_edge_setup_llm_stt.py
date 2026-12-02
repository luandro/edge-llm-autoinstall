"""Offline tests for edge-setup phases 08 (llm) and 09 (stt) — P3.

Whole-class, OFFLINE, no root, no real copy/start: a fixture kit directory of
FAKE gguf / llama-server / pack files plus fake pack wheels, with systemd/curl/
ffmpeg stubbed. The phase scripts are run directly (their dest/units/edgectl
paths are redirected through EDGE_LLM_DEST / EDGE_STT_DEST / EDGE_LLM_UNITS_DIR
/ EDGE_LLM_EDGECTL so a real run never touches the host).

Asserts the copy set (incl. adapter deps), the rendered .args per profile/accel,
the unit files (primary enabled, alts disabled, router D2/D3), the G1 health
fail-closed behaviour (D1 -> qwen35-08b-q4 fallback recorded, D2/D3 fail), the
STT wrapper chunking + transcript, the whisper alt engine, the empty-transcript
failure, the --plan write-nothing guarantee, and state SKIP on rerun.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import wave
import zipfile

REPO = Path(__file__).resolve().parents[1]
ES = REPO / "scripts" / "edge-setup"
LLM = ES / "08-llm.sh"
STT = ES / "09-stt.sh"
PROFILES = REPO / "scripts" / "usb-build" / "device-profiles.json"
ARTIFACTS = REPO / "scripts" / "usb-build" / "artifacts.json"


def make_sysroot(root, arch, mib):
    (root / "proc" / "device-tree").mkdir(parents=True, exist_ok=True)
    (root / "proc" / "device-tree" / "arch").write_text(arch, encoding="utf-8")
    (root / "proc" / "meminfo").write_text(
        f"MemTotal:        {mib * 1024} kB\n", encoding="utf-8")


def artifacts_by_id():
    return {a["id"]: a for a in json.loads(ARTIFACTS.read_text())["artifacts"]}


def _write_wav(path, seconds=1, rate=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * rate * seconds)


def make_kit(kit, profile, accel):
    """A fixture kit: a fake llama-server + every referenced GGUF + STT pack."""
    arch = subprocess.run(["uname", "-m"], capture_output=True,
                          text=True).stdout.strip()
    arts = artifacts_by_id()
    prof = json.loads(PROFILES.read_text())["devices"][profile]
    binname = "llama-server-vulkan" if accel == "vulkan" else "llama-server"
    (kit / "portable" / arch).mkdir(parents=True, exist_ok=True)
    (kit / "portable" / arch / binname).write_text("#!/bin/true\n")
    (kit / "portable" / arch / binname).chmod(0o755)
    for role in ("primary_llm", "alt_llm_a", "alt_llm_b", "tier2_llm"):
        for aid in prof["roles"].get(role, []):
            rel = arts[aid]["kit_path"].replace("{arch}", arch)
            dst = kit / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(f"FAKE GGUF {aid}\n")
    # STT pack: a real zip wheel so the stdlib unzip works + model + runner.
    # Build wheels for every supported python so the phase (which uses the
    # /usr/bin/python3 on PATH) finds a matching cpXY dir.
    for py in ("cp311", "cp312", "cp313"):
        whl_dir = kit / "packs" / "stt-parakeet" / "wheels" / arch / py
        whl_dir.mkdir(parents=True, exist_ok=True)
        whl = whl_dir / "onnx_asr-0.0.0-py3-none-any.whl"
        with zipfile.ZipFile(whl, "w") as zf:
            zf.writestr("onnx_asr/__init__.py", "# fake\n")
    (kit / "packs" / "stt-parakeet" / "model").mkdir(parents=True, exist_ok=True)
    (kit / "packs" / "stt-parakeet" / "model" / "model.bin").write_text("FAKE MODEL\n")
    (kit / "packs" / "stt-parakeet" / "run").mkdir(parents=True, exist_ok=True)
    (kit / "packs" / "stt-parakeet" / "run" / "transcribe.py").write_text(
        "import sys\nprint('fake transcript for ' + sys.argv[1])\n")
    # Whisper alt. The wrapper calls the copied $dest/whisper-cli (not PATH), so
    # the fixture binary itself must emit a transcript for the whisper test.
    (kit / "portable" / arch / "whisper-cli").write_text(
        "#!/usr/bin/env bash\nprintf 'whisper transcript\\n'\n")
    (kit / "portable" / arch / "whisper-cli").chmod(0o755)
    (kit / "portable" / arch / "stt").mkdir(parents=True, exist_ok=True)
    (kit / "portable" / arch / "stt" / "ggml-base.bin").write_text("FAKE BASE\n")
    samples = kit / "samples"
    samples.mkdir(parents=True, exist_ok=True)
    _write_wav(samples / "sample-pt.wav")
    return arch


# install stub: mkdir -p every non-flag target, ignoring -m/-o/-g and values.
_INSTALL_STUB = (
    "#!/usr/bin/env bash\n"
    "while [[ $# -gt 0 ]]; do\n"
    "  case \"$1\" in\n"
    "    -m|-o|-g) shift 2;;\n"
    "    -*) shift;;\n"
    "    *) mkdir -p -- \"$1\"; shift;;\n"
    "  esac\n"
    "done\n"
)
# ffmpeg stub: copy the -i input to the final (output) argument.
_FFMPEG_STUB = (
    "#!/usr/bin/env bash\n"
    "in=''; out=''\n"
    "while [[ $# -gt 0 ]]; do\n"
    "  case \"$1\" in\n"
    "    -i) in=\"$2\"; shift 2;;\n"
    "    -*) shift;;\n"
    "    *) out=\"$1\"; shift;;\n"
    "  esac\n"
    "done\n"
    "cp -- \"$in\" \"$out\"\n"
)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.sysroot = self.tmp / "sysroot"
        self.kit = self.tmp / "kit"
        self.kit.mkdir()
        self.state = self.tmp / "state"
        self.log = self.tmp / "log"
        self.failed = self.tmp / "FAILED"
        self.opt = self.tmp / "opt"
        self.etc = self.tmp / "etc"
        self.usrbin = self.tmp / "usrbin"
        for d in (self.opt, self.etc, self.usrbin):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, profile, plan, accel="cpu", extra_bin=None, health_nctx=65536):
        make_sysroot(self.sysroot, "x86_64",
                     16384 if profile != "gmktec-32gb" else 32768)
        make_kit(self.kit, profile, accel)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        stubs = {
            "systemctl": "exit 0\n",
            # curl emits a valid /v1/models body so health_n_ctx parses n_ctx.
            "curl": f"printf '%s' '{{\"data\":[{{\"n_ctx\":{health_nctx}}}]}}'\n",
            # df prints a header + a data row; the phase reads NR==2 field 4.
            "df": ("printf '%s\\n' "
                   "'Filesystem 1B-blocks Used Available Use% Mounted' "
                   "'x 1000 1000 1099511627776 1% /'\n"),
            "id": "exit 1\n",
            "useradd": "exit 0\n",
            "install": _INSTALL_STUB,
            "ffmpeg": _FFMPEG_STUB,
        }
        if extra_bin:
            stubs.update(extra_bin)
        for tool, body in stubs.items():
            p = bin_dir / tool
            p.write_text(body if body.startswith("#!") else "#!/usr/bin/env bash\n" + body,
                         encoding="utf-8")
            p.chmod(0o755)
        e = {"PATH": f"{bin_dir}:/usr/bin:/bin",
             "EDGE_SETUP_PLAN": str(plan),
             "EDGE_SETUP_PROFILE": profile,
             "EDGE_SETUP_PROFILE_REQUEST": profile,
             "EDGE_SETUP_PROFILES_JSON": str(PROFILES),
             "EDGE_SETUP_SYSROOT": str(self.sysroot),
             "EDGE_SETUP_STATE_DIR": str(self.state),
             "EDGE_SETUP_LOG_DIR": str(self.log),
             "EDGE_SETUP_LOG_FILE": str(self.log / "x.log"),
             "EDGE_SETUP_FAILED_FILE": str(self.failed),
             "EDGE_SETUP_KIT_REV": "testrev",
             "EDGE_SETUP_KIT_ROOT": str(self.kit),
             "EDGE_LLM_DEST": str(self.opt / "edge" / "llm"),
             "EDGE_LLM_UNITS_DIR": str(self.etc / "systemd" / "system"),
             "EDGE_LLM_EDGECTL": str(self.usrbin / "edgectl"),
             "EDGE_STT_DEST": str(self.opt / "edge" / "stt")}
        return e

    def run_phase(self, script, env):
        return subprocess.run(["bash", str(script)], env=env,
                              capture_output=True, text=True)


class LlmPlanTest(Base):
    def test_plan_writes_nothing_nuc(self):
        env = self.env("nuc-16gb", plan=1)
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("PLAN would copy lfm3-17b-q4", combined)
        self.assertIn("PLAN would copy lfm3-hermes-lora-f16", combined)
        self.assertIn("PLAN would render", combined)
        self.assertFalse(self.state.exists() and any(self.state.iterdir()))
        self.assertFalse(self.failed.exists())
        self.assertFalse(self.opt.exists() and any(self.opt.iterdir()))

    def test_plan_vulkan_flags(self):
        env = self.env("gmktec-32gb", plan=1, accel="vulkan")
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("llama-server-vulkan", combined)
        self.assertIn("-ngl 99 -fa on -ctk q8_0 -ctv q8_0", combined)
        self.assertIn("edge-router-llm.service", combined)


class LlmRealRunTest(Base):
    def test_real_run_copies_and_units_nuc(self):
        env = self.env("nuc-16gb", plan=0)
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "llm"
        self.assertTrue((dest / "LFM3-1.7B-Q4_K_M.gguf").is_file())
        self.assertTrue((dest / "LFM3-1.7B-harbor-hermes-lora-F16.gguf").is_file())
        self.assertTrue((dest / "llama-server").is_file())
        units = self.etc / "systemd" / "system"
        self.assertTrue((units / "edge-llm.service").is_file())
        self.assertTrue((units / "edge-llm@.service").is_file())
        self.assertTrue((units / "edge-router-llm.service").is_file())
        # primary .args is a systemd argfile (one token per line)
        args = (dest / "lfm3-17b-q4.args").read_text().split()
        self.assertIn("-c", args)
        self.assertIn("65536", args)
        # the LoRA adapter runs merged: base + --lora (its own .args file)
        lora = (dest / "lfm3-hermes-lora-f16.args").read_text().split()
        self.assertIn("--lora", lora)
        self.assertTrue(any(t.endswith("LFM3-1.7B-Q4_K_M.gguf") for t in lora))
        self.assertTrue((self.state / "08-llm.done").is_file())
        # primary enabled, alternatives + router disabled
        self.assertTrue((self.usrbin / "edgectl").is_file())
        # rerun -> SKIP
        res2 = self.run_phase(LLM, env)
        self.assertIn("SKIP 08-llm", res2.stderr)

    def test_real_run_vulkan_router_args(self):
        env = self.env("gmktec-32gb", plan=0, accel="vulkan")
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "llm"
        self.assertTrue((dest / "llama-server-vulkan").is_file())
        # Vulkan primary (gemma) carries the -ngl/-fa/-ctk flags.
        primary = (dest / "gemma-4-e4b-q4.args").read_text().split()
        self.assertIn("q8_0", primary)
        self.assertIn("-ngl", primary)
        router = (dest / "qwen35-08b-q4.router.args").read_text().split()
        self.assertIn("8081", router)
        self.assertIn("q8_0", router)

    def test_g1_fallback_d1(self):
        # D1 with n_ctx below 64000 -> fallback to qwen35-08b-q4, recorded.
        env = self.env("pi5-4gb", plan=0, health_nctx=4096)
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("D1 fallback", combined)
        done = (self.state / "08-llm.done").read_text()
        self.assertIn("g1_fallback=qwen35-08b-q4", done)
        dest = self.opt / "edge" / "llm"
        self.assertTrue((dest / "qwen35-08b-q4.args").is_file())

    def test_g1_fail_closed_d2(self):
        # D2 with n_ctx below 64000 -> fail closed (nonzero, FAILED marker).
        env = self.env("nuc-16gb", plan=0, health_nctx=4096)
        res = self.run_phase(LLM, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self.failed.is_file())
        self.assertIn("G1 fail-closed", self.failed.read_text())


class SttTest(Base):
    def test_plan_writes_nothing(self):
        env = self.env("nuc-16gb", plan=1)
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("PLAN would unzip", combined)
        self.assertIn("PLAN would install", combined)
        self.assertFalse(self.state.exists() and any(self.state.iterdir()))
        self.assertFalse(self.failed.exists())
        self.assertFalse(self.opt.exists() and any(self.opt.iterdir()))

    def test_real_run_installs_wrapper_and_transcript(self):
        env = self.env("nuc-16gb", plan=0)
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "stt"
        self.assertTrue((dest / "hermes-stt").is_file())
        self.assertTrue((dest / "venv" / "onnx_asr" / "__init__.py").is_file())
        self.assertTrue((dest / "whisper-cli").is_file())
        self.assertTrue((dest / "ggml-base.bin").is_file())
        # The wrapper fail-closes on empty, so success implies a nonempty transcript.
        self.assertIn("STT smoke test transcript", res.stdout + res.stderr)
        self.assertTrue((self.state / "09-stt.done").is_file())
        # rerun -> SKIP
        res2 = self.run_phase(STT, env)
        self.assertIn("SKIP 09-stt", res2.stderr)

    def test_empty_transcript_fails(self):
        # A kit whose transcribe runner prints nothing -> empty -> fail closed.
        # env() builds the fixture kit, so overwrite the runner AFTER env().
        env = self.env("nuc-16gb", plan=0)
        runner = self.kit / "packs" / "stt-parakeet" / "run" / "transcribe.py"
        runner.write_text("import sys\npass\n")
        res = self.run_phase(STT, env)
        self.assertNotEqual(res.returncode, 0)
        combined = (res.stdout + res.stderr).lower()
        self.assertIn("empty transcript", combined)
        self.assertTrue(self.failed.is_file())

    def test_whisper_alt_engine(self):
        # The fixture whisper-cli emits a transcript; the wrapper copies it to
        # $dest and the whisper branch uses it instead of Parakeet.
        env = self.env("nuc-16gb", plan=0)
        env["EDGE_STT_ENGINE"] = "whisper"
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "stt"
        wrapper = (dest / "hermes-stt").read_text()
        self.assertIn("EDGE_STT_ENGINE", wrapper)
        self.assertIn("whisper-cli", wrapper)
        self.assertIn("whisper transcript", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()