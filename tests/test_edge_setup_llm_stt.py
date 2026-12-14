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
    # Always ship BOTH binaries: a Vulkan profile still needs the CPU llama-server
    # for the Tier-2 router (which always runs on the CPU).
    for bn in ("llama-server", "llama-server-vulkan"):
        p = kit / "portable" / arch / bn
        p.write_text("#!/bin/true\n")
        p.chmod(0o755)
    for role in ("primary_llm", "alt_llm_a", "alt_llm_b", "tier2_llm"):
        for aid in prof["roles"].get(role, []):
            rel = arts[aid]["kit_path"].replace("{arch}", arch)
            dst = kit / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(f"FAKE GGUF {aid}\n")
    # STT pack: a real zip wheel so the stdlib unzip works + model + runner.
    # Build wheels for the supported pythons AND a range around the host so the
    # fixture is portable across CI images (e.g. cp314) and dev hosts.
    host_py = "cp%d%d" % sys.version_info[:2]
    pys = {"cp310", "cp311", "cp312", "cp313", "cp314", "cp315", host_py}
    for py in sorted(pys):
        whl_dir = kit / "packs" / "stt-parakeet" / "wheels" / arch / py
        whl_dir.mkdir(parents=True, exist_ok=True)
        whl = whl_dir / "onnx_asr-0.0.0-py3-none-any.whl"
        with zipfile.ZipFile(whl, "w") as zf:
            # Functional fake: load_model().recognize() returns FAKE_STT_TEXT
            # (default a nonempty transcript). The installed runner prints ONLY
            # this value, so a "Verified ..." FAKE_STT_TEXT must be filtered by
            # the wrapper and still fail closed on empty.
            zf.writestr("onnx_asr/__init__.py",
                        "import os\n"
                        "class _M:\n"
                        "    def recognize(self, wav):\n"
                        "        bad = os.environ.get('FAKE_STT_FAIL_MATCH')\n"
                        "        if bad and bad in os.path.basename(wav):\n"
                        "            raise RuntimeError('inference failed')\n"
                        "        log = os.environ.get('FAKE_STT_CHUNKLOG')\n"
                        "        if log:\n"
                        "            import wave\n"
                        "            with wave.open(wav, 'rb') as w:\n"
                        "                dur = w.getnframes() / float(w.getframerate())\n"
                        "            with open(log, 'a') as fh:\n"
                        "                fh.write('%f\\n' % dur)\n"
                        "        return os.environ.get('FAKE_STT_TEXT', 'fake transcript')\n"
                        "def load_model(*a, **k):\n"
                        "    return _M()\n")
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

    def env(self, profile, plan, accel="cpu", extra_bin=None, health_nctx=65536,
            health_after=None, props_nctx=0):
        make_sysroot(self.sysroot, "x86_64",
                     16384 if profile != "gmktec-32gb" else 32768)
        make_kit(self.kit, profile, accel)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        # Stateful curl stub: the FIRST /v1/models call returns health_nctx (the
        # server still loading / primary), later calls return health_after (the
        # restarted fallback). /props returns props_nctx. The models body nests
        # the live value under data[0].meta.n_ctx (llama-server's real shape).
        if health_after is None:
            health_after = health_nctx
        cnt_file = self.tmp / "curl_count"
        stubs = {
            "systemctl": "exit 0\n",
            "curl": (
                "#!/usr/bin/env bash\n"
                f'cnt="{cnt_file}"\n'
                'c="$(cat "$cnt" 2>/dev/null || printf 0)"\n'
                'c=$((c + 1)); printf "%s" "$c" > "$cnt"\n'
                'if [[ "$*" == *"/props"* ]]; then\n'
                f'  printf \'%s\' \'{{"default_generation_settings":{{"n_ctx":{props_nctx}}}}}\'\n'
                '  exit 0\n'
                'fi\n'
                f'if [[ "$c" -le 1 ]]; then val={health_nctx}; else val={health_after}; fi\n'
                'printf \'%s\' "{\\"data\\":[{\\"meta\\":{\\"n_ctx\\":$val}}]}"\n'
            ),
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
        # The unit ExecStart runs a launcher (.sh), NOT a literal @file (systemd
        # does not expand @file and llama-server does not read argfiles).
        unit = (units / "edge-llm.service").read_text()
        exec_line = next(l for l in unit.splitlines() if l.startswith("ExecStart="))
        self.assertNotIn("@", exec_line)
        self.assertTrue(exec_line.strip().endswith(".sh"))
        self.assertTrue((dest / "lfm3-hermes-lora-f16.sh").is_file())
        # The launcher actually passes the parsed .args tokens to the binary:
        # replace the copied binary with one that records its argv, run the
        # primary launcher, and check the merged base + --lora args arrive.
        rec = self.tmp / "argv.txt"
        fake_bin = dest / "llama-server"
        fake_bin.write_text('#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > "%s"\n' % (rec,))
        fake_bin.chmod(0o755)
        subprocess.run([str(dest / "lfm3-hermes-lora-f16.sh")], check=True)
        argv = rec.read_text().split()
        self.assertIn("--lora", argv)
        self.assertIn("-c", argv)
        self.assertIn("65536", argv)
        self.assertTrue(any(t.endswith("LFM3-1.7B-Q4_K_M.gguf") for t in argv))
        self.assertTrue(any(t.endswith("LFM3-1.7B-harbor-hermes-lora-F16.gguf") for t in argv))
        self.assertTrue((self.state / "08-llm.done").is_file())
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
        # The Tier-2 router ALWAYS runs CPU-only (no -ngl/-fa/q8_0) even on a
        # Vulkan profile: the main LLM owns the iGPU.
        self.assertNotIn("q8_0", router)
        self.assertNotIn("-ngl", router)
        self.assertNotIn("-fa", router)
        # The router launcher execs the CPU binary, and that binary was copied.
        self.assertTrue((dest / "llama-server").is_file())
        router_sh = (dest / "qwen35-08b-q4.router.sh").read_text()
        self.assertIn("/llama-server\"", router_sh)
        self.assertNotIn("llama-server-vulkan", router_sh)

    def test_cpu_server_from_published_model_bundle(self):
        # prepare-usb.sh / build-arm64-cross.sh publish the CPU llama-server
        # inside each model bundle, not at portable/<arch>/llama-server.
        env = self.env("nuc-16gb", plan=0)
        arch = subprocess.run(["uname", "-m"], capture_output=True,
                              text=True).stdout.strip()
        flat = self.kit / "portable" / arch / "llama-server"
        bundle = self.kit / "portable" / arch / "llm" / "LFM3-1.7B-Q4_K_M.gguf"
        (bundle / "llama-server").write_bytes(flat.read_bytes())
        (bundle / "llama-server").chmod(0o755)
        flat.unlink()
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.opt / "edge" / "llm" / "llama-server").is_file())

    def test_enable_failure_fails_the_phase(self):
        env = self.env("nuc-16gb", plan=0, extra_bin={
            "systemctl": '[[ "$1" == enable ]] && exit 1\nexit 0\n'})
        res = self.run_phase(LLM, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("enable edge-llm.service failed", self.failed.read_text())
        self.assertFalse((self.state / "08-llm.done").is_file())

    def test_g1_fallback_d1(self):
        # D1 with n_ctx below 64000 -> fallback to qwen35-08b-q4, recorded. The
        # restarted fallback comes up healthy (health_after), so the re-check
        # passes and the phase records done.
        env = self.env("pi5-4gb", plan=0, health_nctx=4096, health_after=65536)
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("D1 fallback", combined)
        done = (self.state / "08-llm.done").read_text()
        self.assertIn("g1_fallback=qwen35-08b-q4", done)
        dest = self.opt / "edge" / "llm"
        self.assertTrue((dest / "qwen35-08b-q4.args").is_file())
        self.assertTrue((dest / "qwen35-08b-q4.sh").is_file())

    def test_g1_fallback_d1_also_low_fails(self):
        # D1 fallback that is ALSO below 64000 must fail closed (no done state).
        env = self.env("pi5-4gb", plan=0, health_nctx=4096, health_after=4096)
        res = self.run_phase(LLM, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self.failed.is_file())
        self.assertIn("fallback also below 64000", self.failed.read_text())
        self.assertFalse((self.state / "08-llm.done").is_file())

    def test_g1_nctx_from_props(self):
        # /v1/models has no n_ctx (0) but /props default_generation_settings.n_ctx
        # reports a healthy value -> the phase reads it and succeeds.
        env = self.env("nuc-16gb", plan=0, health_nctx=0, props_nctx=65536)
        res = self.run_phase(LLM, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        done = (self.state / "08-llm.done").read_text()
        self.assertIn("n_ctx=65536", done)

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
        self.assertTrue((dest / "transcribe_installed.py").is_file())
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
        # The installed runner prints a "Verified N pack files." line and an
        # EMPTY transcript. The wrapper must filter the Verified line and still
        # fail closed (the kit is gone after install, so the old kit-runner
        # override no longer applies).
        env = self.env("nuc-16gb", plan=0)
        env["FAKE_STT_TEXT"] = "Verified 3 pack files."
        res = self.run_phase(STT, env)
        self.assertNotEqual(res.returncode, 0)
        combined = (res.stdout + res.stderr).lower()
        self.assertIn("empty transcript", combined)
        self.assertTrue(self.failed.is_file())
        # The installed runner exists and loads from $dest (not the kit).
        dest = self.opt / "edge" / "stt"
        runner = (dest / "transcribe_installed.py").read_text()
        self.assertIn("venv", runner)
        self.assertIn("model", runner)
        self.assertNotIn("run/transcribe.py", runner)

    def test_chunks_are_at_most_28s(self):
        # A recording longer than the 28 s cap must be split into several chunks,
        # each <= 28 s (blocker 6 regression: `frame` was bytes/second, so the
        # whole 60 s recording landed in one chunk and the rest were empty).
        env = self.env("nuc-16gb", plan=0)
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "stt"
        long_wav = self.tmp / "long.wav"
        _write_wav(long_wav, seconds=60)
        chunklog = self.tmp / "chunks.log"
        run_env = dict(env)
        run_env["FAKE_STT_CHUNKLOG"] = str(chunklog)
        out = self.tmp / "out"
        r = subprocess.run([str(dest / "hermes-stt"), str(long_wav), str(out)],
                           capture_output=True, text=True, env=run_env)
        self.assertEqual(r.returncode, 0, r.stderr)
        durs = [float(x) for x in chunklog.read_text().split()]
        self.assertGreaterEqual(len(durs), 2, durs)
        self.assertLessEqual(max(durs), 28.0, durs)
        self.assertAlmostEqual(sum(durs), 60.0, delta=1.0)
        self.assertTrue((out / "transcript.txt").read_text().strip())

    def test_failed_middle_chunk_fails_the_run(self):
        # A failed chunk must fail the wrapper; neighbouring chunks' text must
        # not be published as a successful (incomplete) transcript.
        env = self.env("nuc-16gb", plan=0)
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        dest = self.opt / "edge" / "stt"
        long_wav = self.tmp / "long.wav"
        _write_wav(long_wav, seconds=60)
        run_env = dict(env)
        run_env["FAKE_STT_FAIL_MATCH"] = "c0001"
        out = self.tmp / "out"
        r = subprocess.run([str(dest / "hermes-stt"), str(long_wav), str(out)],
                           capture_output=True, text=True, env=run_env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("failed on c0001", r.stderr)
        self.assertFalse((out / "transcript.txt").exists())

    def test_missing_sample_fails_closed(self):
        env = self.env("nuc-16gb", plan=0)
        (self.kit / "samples" / "sample-pt.wav").unlink()
        res = self.run_phase(STT, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("missing STT smoke sample", self.failed.read_text())
        self.assertFalse((self.state / "09-stt.done").is_file())

    def test_whisper_from_published_stt_bundle(self):
        # prepare-usb.sh publishes whisper-cli under portable/<arch>/stt/.
        env = self.env("nuc-16gb", plan=0)
        arch = subprocess.run(["uname", "-m"], capture_output=True,
                              text=True).stdout.strip()
        flat = self.kit / "portable" / arch / "whisper-cli"
        (self.kit / "portable" / arch / "stt" / "whisper-cli").write_bytes(flat.read_bytes())
        (self.kit / "portable" / arch / "stt" / "whisper-cli").chmod(0o755)
        flat.unlink()
        env["EDGE_STT_ENGINE"] = "whisper"
        res = self.run_phase(STT, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((self.opt / "edge" / "stt" / "whisper-cli").is_file())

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