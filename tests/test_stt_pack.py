"""Offline tests for the Parakeet STT pack tooling (scripts/stt-pack).

Proves the builder refuses unsafe staging paths, the runner verifies checksums
and rejects missing/truncated/corrupt/extra files and unsafe wheel members, a
bad git-blob hash is caught, nothing touches the network, and the artifact
manifest output is unchanged by the top-level note. No network access.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
import unittest.mock
import zipfile

REPO = Path(__file__).resolve().parents[1]
STT = REPO / "scripts" / "stt-pack"
MANIFEST = REPO / "scripts" / "usb-build" / "artifacts.json"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_mod = load_module("build_parakeet_pack", STT / "build_parakeet_pack.py")
transcribe_mod = load_module("stt_transcribe", STT / "transcribe.py")

# Reuse the real manifest loader for the parity check.
_mspec = importlib.util.spec_from_file_location("usb_manifest", REPO / "scripts" / "usb_manifest.py")
usb_manifest = importlib.util.module_from_spec(_mspec)
_mspec.loader.exec_module(usb_manifest)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def git_blob_sha1_bytes(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class PackFixture:
    """A tiny on-disk pack with a matching SHA256SUMS and a full lock."""

    def __init__(self, root):
        self.root = Path(root)
        self.pack = self.root / "parakeet-tdt-ptbr-30s-int8"
        (self.pack / "model").mkdir(parents=True)
        (self.pack / "run").mkdir()
        (self.pack / "run" / "transcribe.py").write_text("# runner\n", encoding="utf-8")
        notices = self.pack / "NOTICES"
        notices.mkdir()
        (notices / "ATTRIBUTION.txt").write_text("attribution\n", encoding="utf-8")
        self.model_bytes = b"fake-onnx-model"
        (self.pack / "model" / "encoder-model.int8.onnx").write_bytes(self.model_bytes)
        self.wheel_dir = self.pack / "wheels" / "x86_64" / "cp311"
        self.wheel_dir.mkdir(parents=True)
        self.wheel_bytes = self._make_wheel(self.wheel_dir / "onnx_asr-0.12.0-py3-none-any.whl")
        self.lock = {
            "files": [{
                "name": "encoder-model.int8.onnx",
                "bytes": len(self.model_bytes),
                "lfs": True,
                "sha256": sha256_bytes(self.model_bytes),
                "git_blob_sha1": None,
            }],
            "wheels": [{
                "filename": "onnx_asr-0.12.0-py3-none-any.whl",
                "arch": "x86_64",
                "python": "cp311",
                "bytes": len(self.wheel_bytes),
                "sha256": sha256_bytes(self.wheel_bytes),
            }],
        }
        # PACK.json mirrors the lock's files/wheels so the shipped runner can
        # derive the same canonical allowed set as the builder.
        pack_json = {
            "schema": "edge-llm-stt-pack/1",
            "id": "parakeet-tdt-ptbr-30s-int8",
            "files": self.lock["files"],
            "wheels": self.lock["wheels"],
        }
        (self.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self._write_sums()

    @staticmethod
    def _make_wheel(path):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("onnx_asr/__init__.py", "VERSION='0.12.0'\n")
        data = buf.getvalue()
        path.write_bytes(data)
        return data

    def _write_sums(self):
        lines = []
        for path in sorted(self.pack.rglob("*")):
            if path.is_file() and path.name != "SHA256SUMS":
                rel = path.relative_to(self.pack).as_posix()
                lines.append(f"{sha256_bytes(path.read_bytes())}  {rel}")
        (self.pack / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def sums_path(self, rel):
        return self.pack / rel


class TestStagingRejection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_repo_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO / "scripts")
        self.assertIn("repository", str(ctx.exception))

    def test_repo_root_staging_rejected(self):
        # ROOT is the real repo root, so the repo root itself is refused.
        self.assertEqual(build_mod.ROOT, REPO)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO)
        self.assertIn("repository", str(ctx.exception))

    def test_repo_docs_staging_rejected(self):
        # A staging dir under docs/ (not just scripts/) must be refused.
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO / "docs" / "stt")
        self.assertIn("repository", str(ctx.exception))

    def test_repo_tmp_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO / "tmp" / "stt")
        self.assertIn("repository", str(ctx.exception))

    def test_frozen_kit_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(build_mod.FROZEN_KIT / "out")
        self.assertIn("frozen kit", str(ctx.exception))

    def test_prepared_usb_staging_rejected(self):
        usb = self.root / "USB"
        usb.mkdir()
        (usb / ".edge-llm-usb-v1").write_text("v2\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(usb / "staging")
        self.assertIn("prepared USB", str(ctx.exception))

    def test_clean_staging_accepted(self):
        staging = self.root / "staging"
        staging.mkdir()
        self.assertEqual(build_mod.refuse_unsafe_staging(staging), staging.resolve())

    def test_symlinked_pack_dir_into_repo_refused(self):
        # A staging dir that passes refuse_unsafe_staging but whose pack dir is a
        # symlink into the repository must be refused before any write.
        staging = self.root / "staging"
        staging.mkdir()
        link = staging / build_mod.PACK_NAME
        link.symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(link, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_subdir_into_repo_refused(self):
        # A symlinked output subdirectory (model/) pointing into the repo must be
        # refused even when the pack dir itself is a real directory.
        staging = self.root / "staging"
        pack = staging / build_mod.PACK_NAME
        (pack / "run").mkdir(parents=True)
        (pack / "NOTICES").mkdir()
        (pack / "model").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_subdir_into_frozen_kit_refused(self):
        # A symlinked wheels/ target resolving into the frozen kit must be
        # refused even though the symlink path itself is outside the kit.
        staging = self.root / "staging"
        pack = staging / build_mod.PACK_NAME
        (pack / "model").mkdir(parents=True)
        (pack / "run").mkdir()
        (pack / "NOTICES").mkdir()
        (pack / "wheels").symlink_to(build_mod.FROZEN_KIT, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_clean_pack_outputs_accepted(self):
        # A real (non-symlink) pack tree outside protected locations passes.
        staging = self.root / "staging"
        pack = staging / build_mod.PACK_NAME
        for sub in ("model", "run", "NOTICES", "wheels/x86_64/cp311"):
            (pack / sub).mkdir(parents=True)
        self.assertIsNone(build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock()))

    def _base_pack(self):
        # A real pack tree with every directory the builder writes present.
        staging = self.root / "staging"
        pack = staging / build_mod.PACK_NAME
        for sub in ("model", "run", "NOTICES", "wheels/x86_64/cp311"):
            (pack / sub).mkdir(parents=True)
        return pack

    def test_symlinked_wheels_arch_parent_refused(self):
        # Review (sol): the per-target dir was checked but its wheels/<arch>
        # parent was not. A symlink at wheels/<arch> must be refused.
        pack = self._base_pack()
        (pack / "wheels" / "x86_64" / "cp311").rmdir()
        (pack / "wheels" / "x86_64").rmdir()
        (pack / "wheels" / "x86_64").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_wheels_arch_py_target_refused(self):
        # Review (opus+sol): wheels/<arch>/<py> was added to the write surface
        # for wheel + .part files but not to the validated dirs. A symlink at
        # wheels/<arch>/<py> must be refused before any wheel write escapes.
        pack = self._base_pack()
        (pack / "wheels" / "x86_64" / "cp311").rmdir()
        (pack / "wheels" / "x86_64").rmdir()
        (pack / "wheels" / "x86_64").mkdir()
        (pack / "wheels" / "x86_64" / "cp311").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_model_file_refused(self):
        # Review (opus): file paths inside the dirs were never checked. A
        # symlink at a model file path must be refused before fetch_file writes.
        pack = self._base_pack()
        (pack / "model" / "encoder-model.int8.onnx").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_run_transcribe_refused(self):
        # A symlink at run/transcribe.py would be followed by shutil.copyfile.
        pack = self._base_pack()
        (pack / "run" / "transcribe.py").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_part_path_refused(self):
        # A symlink at a .part path would be followed by download/write_text.
        pack = self._base_pack()
        (pack / "model" / "encoder-model.int8.onnx.part").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_pack_json_refused(self):
        # PACK.json is written via safe_publish_text through a .part file.
        pack = self._base_pack()
        (pack / "PACK.json").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))


class TestSymlinkedRunMissingRow(unittest.TestCase):
    """A symlinked run/ must fail closed in BOTH verifiers when its row is gone.

    is_file() follows the symlinked dir so the existence check passes, while
    rglob('*') skips symlinked dirs so the missing checksum row is never
    discovered. The fixed-output loop must require `rel in recorded` to close
    this gap in the builder and the shipped runner alike.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        # Point run/ at an external dir that still holds a transcribe.py, so the
        # existence check passes while the row is removed.
        self.external = Path(self.tmp.name) / "external-run"
        self.external.mkdir()
        (self.external / "transcribe.py").write_text("# external runner\n", encoding="utf-8")
        (self.fx.pack / "run" / "transcribe.py").unlink()
        (self.fx.pack / "run").rmdir()
        (self.fx.pack / "run").symlink_to(self.external, target_is_directory=True)
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._saved = (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR)
        transcribe_mod.PACK = self.fx.pack
        transcribe_mod.WHEELS = self.fx.pack / "wheels"
        transcribe_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR) = self._saved

    def test_builder_rejects_symlinked_run_missing_row(self):
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            with contextlib.redirect_stdout(buf):
                build_mod.verify_pack(self.fx.pack, self.lock)
        self.assertIn("sha256sums row", (buf.getvalue() + str(ctx.exception)).lower())

    def test_runner_rejects_symlinked_run_missing_row(self):
        with self.assertRaises(SystemExit) as ctx:
            transcribe_mod.verify_pack()
        self.assertIn("sha256sums row", str(ctx.exception).lower())


class TestGitBlob(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.json"
        self.data = b'{"model": "nemo"}\n'
        self.path.write_bytes(self.data)

    def test_git_blob_sha1_matches_manual(self):
        self.assertEqual(build_mod.git_blob_sha1(self.path),
                         git_blob_sha1_bytes(self.data))

    def test_bad_git_blob_hash_is_detected(self):
        # A wrong expected git-blob sha1 must not match the real file.
        wrong = "0" * 40
        self.assertNotEqual(build_mod.git_blob_sha1(self.path), wrong)


class TestCachedGitBlob(unittest.TestCase):
    """A cached non-LFS file must be re-downloaded when its git-blob sha1 differs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = Path(self.tmp.name) / "config.json"
        self.good = b'{"model": "nemo"}\n'
        self.tampered = b'{"model": "evil"}\n'  # same length as good
        self.sha = git_blob_sha1_bytes(self.good)

    def _run(self):
        calls = {"n": 0}

        def fake_download(url, partial):
            calls["n"] += 1
            partial.write_bytes(self.good)

        with unittest.mock.patch.object(build_mod, "download", fake_download):
            with contextlib.redirect_stdout(io.StringIO()):
                build_mod.fetch_file("http://x/config.json", self.dest,
                                     len(self.good), self.sha, "gitblob")
        return calls["n"]

    def test_same_size_tamper_redownloads(self):
        self.assertEqual(len(self.tampered), len(self.good))
        self.dest.write_bytes(self.tampered)
        self.assertEqual(self._run(), 1)
        self.assertEqual(self.dest.read_bytes(), self.good)

    def test_matching_cache_not_redownloaded(self):
        self.dest.write_bytes(self.good)
        self.assertEqual(self._run(), 0)


class TestVerifyPack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR)
        transcribe_mod.PACK = self.fx.pack
        transcribe_mod.WHEELS = self.fx.pack / "wheels"
        transcribe_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR) = self._saved

    def _verify(self):
        return transcribe_mod.verify_pack()

    def test_clean_pack_verifies(self):
        with contextlib.redirect_stdout(io.StringIO()):
            # model + run/transcribe.py + wheel + PACK.json + NOTICES = 5 files.
            self.assertEqual(self._verify(), 5)

    def test_missing_file_detected(self):
        (self.fx.pack / "model" / "encoder-model.int8.onnx").unlink()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", str(ctx.exception).lower())

    def test_truncated_file_detected(self):
        target = self.fx.pack / "model" / "encoder-model.int8.onnx"
        target.write_bytes(target.read_bytes()[:-1])
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", str(ctx.exception).lower())

    def test_corrupt_file_detected(self):
        target = self.fx.pack / "model" / "encoder-model.int8.onnx"
        target.write_bytes(b"tampered")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", str(ctx.exception).lower())

    def test_extra_file_detected(self):
        (self.fx.pack / "model" / "stray.bin").write_bytes(b"stray")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        # An undeclared file is not in SHA256SUMS; verification still passes for
        # listed files, so the runner must reject the unlisted extra explicitly.
        self.assertIn("extra", str(ctx.exception).lower())

    def test_missing_run_transcribe_row_rejected(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", str(ctx.exception).lower())

    def test_missing_notices_row_rejected(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "NOTICES/ATTRIBUTION.txt" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", str(ctx.exception).lower())

    def test_missing_pack_json_row_rejected(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "PACK.json" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", str(ctx.exception).lower())

    def test_unknown_listed_path_rejected(self):
        # A row for a path outside the canonical allowed set fails closed. The
        # runner rejects it as a missing pack file (absent) before the dedicated
        # unknown-path check; either way it must not pass.
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'ghost')}  model/ghost.bin\n")
        with self.assertRaises(SystemExit):
            self._verify()

    def test_extra_file_with_forged_row_rejected(self):
        # Adding an extra file AND its digest to SHA256SUMS must still fail:
        # the allowed set comes from PACK.json + fixed outputs, not the manifest.
        stray = self.fx.pack / "model" / "stray.bin"
        stray.write_bytes(b"stray")
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'stray')}  model/stray.bin\n")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("extra", str(ctx.exception).lower())


class TestBuildVerifyOnly(unittest.TestCase):
    """--verify-only must require the complete locked inventory and fail closed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock

    def _verify(self):
        buf = io.StringIO()
        self.last_out = ""
        try:
            with contextlib.redirect_stdout(buf):
                build_mod.verify_pack(self.fx.pack, self.lock)
        finally:
            self.last_out = buf.getvalue()

    def test_clean_pack_verifies(self):
        self._verify()  # must not raise

    def test_missing_model_file_rejected(self):
        (self.fx.pack / "model" / "encoder-model.int8.onnx").unlink()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", (self.last_out + str(ctx.exception)).lower())

    def test_missing_wheel_and_row_rejected(self):
        # Delete the wheel AND drop its SHA256SUMS row: the locked inventory
        # must still require it, so verification fails closed.
        (self.fx.wheel_dir / "onnx_asr-0.12.0-py3-none-any.whl").unlink()
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "onnx_asr-0.12.0-py3-none-any.whl" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", (self.last_out + str(ctx.exception)).lower())

    def test_changed_model_bytes_with_updated_sums_rejected(self):
        # Rewrite the model bytes and recompute SHA256SUMS to match: the pinned
        # lock digest must still reject the change.
        target = self.fx.pack / "model" / "encoder-model.int8.onnx"
        target.write_bytes(b"tampered-model-bytes")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", (self.last_out + str(ctx.exception)).lower())

    def test_extra_file_rejected(self):
        (self.fx.pack / "model" / "stray.bin").write_bytes(b"stray")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("extra", (self.last_out + str(ctx.exception)).lower())

    def test_missing_model_row_rejected(self):
        # Blocker 1: an intact model file whose SHA256SUMS row was removed must
        # fail closed. A manifest entry is required for every locked path.
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "model/encoder-model.int8.onnx" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", (self.last_out + str(ctx.exception)).lower())

    def test_empty_sums_rejected(self):
        # Blocker 1: an empty SHA256SUMS must fail closed even when the pack
        # contains only the locked files.
        (self.fx.pack / "SHA256SUMS").write_text("", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", (self.last_out + str(ctx.exception)).lower())

    def test_extra_file_with_digest_row_rejected(self):
        # Blocker 2: adding an extra file AND its digest to SHA256SUMS must
        # still fail. The allowed set is derived from the lock + fixed outputs,
        # never from SHA256SUMS.
        stray = self.fx.pack / "model" / "stray.bin"
        stray.write_bytes(b"stray")
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'stray')}  model/stray.bin\n")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("extra", (self.last_out + str(ctx.exception)).lower())

    def test_missing_run_transcribe_row_rejected(self):
        # The shipped runner is a fixed output: dropping its row must fail
        # closed even though the file is intact.
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", (self.last_out + str(ctx.exception)).lower())

    def test_missing_run_transcribe_file_and_row_rejected(self):
        # Review blocker: removing run/transcribe.py AND its checksum row must
        # fail closed. The fixed runtime outputs are required to exist and be
        # listed independently of what is discovered on disk.
        (self.fx.pack / "run" / "transcribe.py").unlink()
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", (self.last_out + str(ctx.exception)).lower())

    def test_missing_pack_json_file_and_row_rejected(self):
        # PACK.json is a fixed runtime output too: removing the file AND its row
        # must fail closed rather than report success.
        (self.fx.pack / "PACK.json").unlink()
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "PACK.json" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", (self.last_out + str(ctx.exception)).lower())

    def test_missing_notices_row_rejected(self):
        # A NOTICES file is a fixed output: dropping its row must fail closed.
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "NOTICES/ATTRIBUTION.txt" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", (self.last_out + str(ctx.exception)).lower())

    def test_missing_pack_json_row_rejected(self):
        # PACK.json is a fixed output: dropping its row must fail closed.
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "PACK.json" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", (self.last_out + str(ctx.exception)).lower())

    def test_unknown_listed_path_rejected(self):
        # A row for a path that is not in the canonical allowed set fails
        # closed, even when the file itself is absent.
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'ghost')}  model/ghost.bin\n")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("unlisted allowed path", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_omitting_model_rejected(self):
        # Review blocker: a stale PACK.json that omits a locked model still on
        # disk must fail closed. Refresh SHA256SUMS so the only divergence is
        # the omitted model; the builder must reject PACK.json != lock.
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["files"] = []
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("pack.json", (self.last_out + str(ctx.exception)).lower())


class TestBuilderRunnerParity(unittest.TestCase):
    """A pack accepted by the builder must be accepted by transcribe.verify_pack
    and vice-versa: the two verifiers enforce the same canonical set and row
    requirement."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR)
        transcribe_mod.PACK = self.fx.pack
        transcribe_mod.WHEELS = self.fx.pack / "wheels"
        transcribe_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR) = self._saved

    def _builder_ok(self):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                build_mod.verify_pack(self.fx.pack, self.lock)
            return True
        except SystemExit:
            return False

    def _runner_ok(self):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                transcribe_mod.verify_pack()
            return True
        except SystemExit:
            return False

    def _assert_parity(self):
        self.assertEqual(self._builder_ok(), self._runner_ok())

    def test_clean_pack_parity(self):
        self.assertTrue(self._builder_ok())
        self.assertTrue(self._runner_ok())

    def test_missing_run_row_parity(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_missing_notices_row_parity(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "NOTICES/ATTRIBUTION.txt" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_missing_pack_json_row_parity(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "PACK.json" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_unknown_listed_path_parity(self):
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'ghost')}  model/ghost.bin\n")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_extra_file_with_forged_row_parity(self):
        stray = self.fx.pack / "model" / "stray.bin"
        stray.write_bytes(b"stray")
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'stray')}  model/stray.bin\n")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_missing_model_row_parity(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "model/encoder-model.int8.onnx" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_changed_model_bytes_with_updated_sums_parity(self):
        # Recompute SHA256SUMS after tampering: the pinned lock digest must
        # reject the change in BOTH verifiers, so they stay in agreement.
        target = self.fx.pack / "model" / "encoder-model.int8.onnx"
        target.write_bytes(b"tampered-model-bytes")
        self.fx._write_sums()
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())

    def test_divergent_pack_json_omitting_model_parity(self):
        # Review blocker: a stale PACK.json that omits a locked model still
        # present on disk. The builder must reject it (PACK.json != lock) and
        # the runner must agree (the omitted model becomes EXTRA). Refresh
        # SHA256SUMS so the ONLY divergence is the omitted model.
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["files"] = []
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())

    def test_duplicate_wheel_filename_parity(self):
        # Review blocker: a conflicting duplicate wheel row (same filename,
        # different target/digest) added to the shipped PACK.json must be
        # rejected by BOTH verifiers before normalizing. The builder trusts the
        # clean external lock and would collapse PACK.json's rows by filename
        # (accepting), while the runner expands both rows and rejects the
        # missing wheel copy. Refresh SHA256SUMS so the only divergence is the
        # duplicated wheel filename in PACK.json.
        dup = dict(self.fx.lock["wheels"][0])
        dup["arch"] = "aarch64"
        dup["sha256"] = sha256_bytes(b"conflicting-wheel-copy")
        dup["bytes"] = len(b"conflicting-wheel-copy")
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["wheels"] = [dup] + pack_json["wheels"]
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())

    def test_both_fixed_outputs_missing_with_rows_parity(self):
        # Review (whole class): removing BOTH fixed runtime outputs
        # (run/transcribe.py and NOTICES/ATTRIBUTION.txt) together with their
        # checksum rows must fail closed in the builder AND the runner, so the
        # two verifiers stay in agreement.
        (self.fx.pack / "run" / "transcribe.py").unlink()
        (self.fx.pack / "NOTICES" / "ATTRIBUTION.txt").unlink()
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/transcribe.py" not in ln and "NOTICES/ATTRIBUTION.txt" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())


class TestUnsafeWheel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pack = self.root / "pack"
        (self.pack / "wheels" / "x86_64" / "cp311").mkdir(parents=True)
        self.bad_wheel = self.pack / "wheels" / "x86_64" / "cp311" / "evil.whl"
        with zipfile.ZipFile(self.bad_wheel, "w") as zf:
            zf.writestr("../../escape.py", "print('pwned')\n")
        transcribe_mod.PACK = self.pack
        transcribe_mod.WHEELS = self.pack / "wheels"
        self.addCleanup(self._restore)

    def _restore(self):
        transcribe_mod.PACK = Path(transcribe_mod.__file__).resolve().parent.parent
        transcribe_mod.WHEELS = transcribe_mod.PACK / "wheels"

    def test_unsafe_member_rejected(self):
        with tempfile.TemporaryDirectory() as dest:
            with self.assertRaises(SystemExit) as ctx:
                transcribe_mod.unzip_wheels("x86_64", "cp311", Path(dest))
        self.assertIn("unsafe path", str(ctx.exception).lower())


class TestNoNetwork(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)

    def test_verify_makes_no_network_calls(self):
        def guard(*a, **k):
            raise AssertionError("network access attempted")

        saved = (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR)
        transcribe_mod.PACK = self.fx.pack
        transcribe_mod.WHEELS = self.fx.pack / "wheels"
        transcribe_mod.MODEL_DIR = self.fx.pack / "model"
        try:
            with unittest.mock.patch.object(socket, "socket", guard):
                with contextlib.redirect_stdout(io.StringIO()):
                    # verify_pack must succeed with sockets disabled.
                    transcribe_mod.verify_pack()
        finally:
            (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR) = saved


class TestManifestOutputUnchanged(unittest.TestCase):
    def test_note_change_does_not_alter_rows(self):
        # The top-level note is inert: v2-rows still project the legacy TSV rows
        # (profile|repo|filename) with the architecture rule appended.
        rows = usb_manifest.load_v2_rows(MANIFEST)
        expected = (REPO / "scripts" / "usb-build" / "models.tsv").read_text(encoding="utf-8")
        legacy = [line.split("|") for line in expected.splitlines()
                  if line and not line.startswith("#")]
        projected = [f"{p}|{r}|{f}|{a}" for p, r, f, a in rows]
        # Each v2 row's first three fields equal a legacy row, in order.
        self.assertEqual([row.rsplit("|", 1)[0] for row in projected],
                         ["|".join(parts) for parts in legacy])
        self.assertEqual(len(rows), 8)

    def test_manifest_still_validates(self):
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
        artifacts = usb_manifest.validate_manifest(data)
        self.assertEqual(len(artifacts), 7)
        self.assertIsInstance(data.get("note"), str)


class TestFinalizePackPublication(unittest.TestCase):
    """A cached build must only print 'Published' for a clean pack.

    _finalize_pack writes SHA256SUMS from the allowed inventory and then runs
    verify_pack before the caller prints 'Published'. A cached stray file or a
    leftover .part (even under the allowed NOTICES/ prefix) must fail the build
    so 'Published' never prints; a clean pack still publishes.
    """

    def _full_lock(self, fx):
        files = [dict(e) for e in fx.lock["files"]]
        wheels = []
        for w in fx.lock["wheels"]:
            w = dict(w)
            w["url"] = "https://example.invalid/" + w["filename"]
            wheels.append(w)
        return {
            "id": "parakeet-tdt-ptbr-30s-int8",
            "repo": "alefiury/parakeet-tdt-v3-ptBR-30s-onnx",
            "revision": "a" * 40,
            "model_type": "nemo-conformer-tdt",
            "quantization": "int8",
            "load_model": "nemo-conformer-tdt",
            "license": {"id": "cc-by-4.0", "review": "pending", "chain": ["cc-by-4.0"]},
            "files": files,
            "wheels": wheels,
        }

    def _build_case(self, mutate):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fx = PackFixture(root)  # supplies the lock + model/wheel bytes
        staging = root / "staging"
        staging.mkdir()
        lock = self._full_lock(fx)
        if mutate is not None:
            mutate(staging / build_mod.PACK_NAME)
        args = build_mod.argparse.Namespace(
            staging=str(staging), dry_run=False, verify_only=False, yes=True)

        def fake_fetch(url, dest, expected_bytes, expected_hash, kind):
            dest.parent.mkdir(parents=True, exist_ok=True)
            if kind == "gitblob":
                dest.write_bytes(fx.model_bytes)
                return sha256_bytes(fx.model_bytes)
            dest.write_bytes(fx.model_bytes if dest.name == "encoder-model.int8.onnx"
                             else fx.wheel_bytes)
            return expected_hash

        buf = io.StringIO()
        err = None
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "load_lock", lambda: lock), \
                    unittest.mock.patch.object(build_mod, "fetch_file", fake_fetch), \
                    unittest.mock.patch.object(
                        build_mod.shutil, "disk_usage",
                        lambda p: type("D", (), {"free": 10 ** 12})()), \
                    unittest.mock.patch.object(build_mod.os, "geteuid", lambda: 1):
                try:
                    build_mod.build(args)
                except SystemExit as exc:
                    err = exc
        return buf.getvalue(), err

    @staticmethod
    def _m_stray(pack):
        (pack / "model").mkdir(parents=True, exist_ok=True)
        (pack / "model" / "stray.bin").write_bytes(b"stray")

    @staticmethod
    def _m_model_part(pack):
        (pack / "model").mkdir(parents=True, exist_ok=True)
        (pack / "model" / "encoder-model.int8.onnx.part").write_bytes(b"partial")

    @staticmethod
    def _m_notices_part(pack):
        # A leftover .part under the allowed NOTICES/ prefix (is_allowed() is
        # True via the prefix) must still fail: it has no checksum row.
        (pack / "NOTICES").mkdir(parents=True, exist_ok=True)
        (pack / "NOTICES" / "leftover.part").write_bytes(b"partial")

    @staticmethod
    def _m_notices_extra(pack):
        # A valid supplemental notice under NOTICES/ must be folded into
        # SHA256SUMS so a cached pack with it rebuilds and verifies cleanly.
        (pack / "NOTICES").mkdir(parents=True, exist_ok=True)
        (pack / "NOTICES" / "SUPPLEMENT.txt").write_text("supplemental\n", encoding="utf-8")

    def test_only_clean_pack_prints_published(self):
        table = [
            ("clean", None, True),
            ("stray", self._m_stray, False),
            ("model_part", self._m_model_part, False),
            ("notices_part", self._m_notices_part, False),
            ("notices_extra", self._m_notices_extra, True),
        ]
        for name, mutate, publishes in table:
            with self.subTest(case=name):
                out, err = self._build_case(mutate)
                self.assertEqual("Published" in out, publishes, out)
                self.assertEqual(err is None, publishes, out + str(err))


class TestVerifierContainment(unittest.TestCase):
    """Both verifiers reject off-pack metadata/listed/locked entries before
    any content access (read/hash), proven with a read/hash spy.

    Each scenario plants an external file whose bytes MATCH the digest the
    verifier would otherwise accept, so only the path guard prevents a read.
    The spy records every path that is read or hashed; the external marker must
    never appear, proving rejection happens before content access.
    """

    def _fresh(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fx = PackFixture(tmp.name)
        saved = (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR)
        transcribe_mod.PACK = fx.pack
        transcribe_mod.WHEELS = fx.pack / "wheels"
        transcribe_mod.MODEL_DIR = fx.pack / "model"

        def restore():
            (transcribe_mod.PACK, transcribe_mod.WHEELS, transcribe_mod.MODEL_DIR) = saved

        self.addCleanup(restore)
        return fx, Path(tmp.name)

    @staticmethod
    def _expect_exit(fn):
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                fn()
        except SystemExit:
            return True
        return False

    def _run_case(self, mutate):
        fx, root = self._fresh()
        marker = mutate(fx, root)
        accessed = []
        orig_rt = Path.read_text
        orig_bh, orig_gh = build_mod.sha256_file, build_mod.git_blob_sha1
        orig_th, orig_tg = transcribe_mod.sha256_file, transcribe_mod.git_blob_sha1

        def spy_rt(path, *a, **k):
            # Record the resolved path actually accessed, not the bare argument:
            # a bare-filename comparison can pass even when the external file's
            # content was read through a symlink or a full path.
            accessed.append(str(Path(path).resolve()))
            return orig_rt(path, *a, **k)

        def wrap(orig):
            def inner(path):
                accessed.append(str(Path(path).resolve()))
                return orig(path)
            return inner

        with unittest.mock.patch.object(Path, "read_text", spy_rt), \
                unittest.mock.patch.object(build_mod, "sha256_file", wrap(orig_bh)), \
                unittest.mock.patch.object(build_mod, "git_blob_sha1", wrap(orig_gh)), \
                unittest.mock.patch.object(transcribe_mod, "sha256_file", wrap(orig_th)), \
                unittest.mock.patch.object(transcribe_mod, "git_blob_sha1", wrap(orig_tg)):
            builder_rejected = self._expect_exit(lambda: build_mod.verify_pack(fx.pack, fx.lock))
            runner_rejected = self._expect_exit(lambda: transcribe_mod.verify_pack())
        # Resolve the external marker to the exact path the verifier would have
        # to read to accept the planted bytes; the spy records resolved paths so
        # this comparison proves rejection happened before any content access.
        marker_resolved = str((root / marker).resolve())
        return builder_rejected, runner_rejected, accessed, marker_resolved

    def _assert_case(self, mutate):
        builder_rejected, runner_rejected, accessed, marker = self._run_case(mutate)
        self.assertTrue(builder_rejected, "builder accepted an off-pack entry")
        self.assertTrue(runner_rejected, "runner accepted an off-pack entry")
        self.assertNotIn(marker, accessed,
                         f"content of {marker} was accessed before rejection: {accessed}")

    def test_offpack_metadata(self):
        # SHA256SUMS itself is a symlink to an external file with valid content.
        def mutate(fx, root):
            ext = root / "external-sums.txt"
            ext.write_text((fx.pack / "SHA256SUMS").read_text(encoding="utf-8"), encoding="utf-8")
            (fx.pack / "SHA256SUMS").unlink()
            (fx.pack / "SHA256SUMS").symlink_to(ext)
            return "external-sums.txt"

        self._assert_case(mutate)

    def test_listed_parent_traversal(self):
        # A listed row with a parent-traversal component and matching bytes.
        def mutate(fx, root):
            ext = root / "external-secret.bin"
            ext.write_bytes(b"secret")
            with (fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
                fh.write(f"{sha256_bytes(b'secret')}  ../external-secret.bin\n")
            return "external-secret.bin"

        self._assert_case(mutate)

    def test_listed_absolute(self):
        # A listed row with an absolute path and matching bytes.
        def mutate(fx, root):
            ext = root / "external-secret.bin"
            ext.write_bytes(b"secret")
            with (fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
                fh.write(f"{sha256_bytes(b'secret')}  {ext}\n")
            return "external-secret.bin"

        self._assert_case(mutate)

    def test_locked_symlink_with_row(self):
        # A locked model file that is a symlink to matching external bytes, row kept.
        def mutate(fx, root):
            ext = root / "external-model.bin"
            ext.write_bytes(fx.model_bytes)
            model = fx.pack / "model" / "encoder-model.int8.onnx"
            model.unlink()
            model.symlink_to(ext)
            return "external-model.bin"

        self._assert_case(mutate)

    def test_locked_symlink_without_row(self):
        # Same symlink, but the row is removed: rejected by the row requirement
        # before any content access.
        def mutate(fx, root):
            ext = root / "external-model.bin"
            ext.write_bytes(fx.model_bytes)
            model = fx.pack / "model" / "encoder-model.int8.onnx"
            model.unlink()
            model.symlink_to(ext)
            kept = [ln for ln in (fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                    if "model/encoder-model.int8.onnx" not in ln]
            (fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
            return "external-model.bin"

        self._assert_case(mutate)


class TestRehearsalPaths(unittest.TestCase):
    """rehearse-parakeet.sh resolves --pack/--kit from the caller's CWD and
    mounts canonical read-only sources with --network none, failing before
    docker when samples are missing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.docker_log = self.root / "docker.log"
        stub = self.bin / "docker"
        stub.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$DOCKER_LOG"\nexit 0\n',
                        encoding="utf-8")
        stub.chmod(0o755)
        self.script = STT / "rehearse-parakeet.sh"
        self.pack = self.root / "pack"
        self.pack.mkdir()
        (self.pack / "SHA256SUMS").write_text("", encoding="utf-8")
        self.kit = self.root / "kit"
        self.samples = self.kit / "samples"
        self.samples.mkdir(parents=True)
        (self.samples / "sample-pt.wav").write_bytes(b"RIFF0000WAVE")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes(b'RIFF0000WAVE')}  sample-pt.wav\n", encoding="utf-8")
        self.caller = self.root / "caller"
        self.caller.mkdir()

    def _env(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env["DOCKER_LOG"] = str(self.docker_log)
        return env

    def _run(self, args):
        return subprocess.run(["bash", str(self.script)] + args, cwd=str(self.caller),
                              env=self._env(), capture_output=True, text=True)

    def _run_line(self):
        if not self.docker_log.exists():
            return None
        for line in self.docker_log.read_text(encoding="utf-8").splitlines():
            if line.startswith("run "):
                return line
        return None

    def _assert_mounts(self, line):
        self.assertIsNotNone(line, "docker run was not invoked")
        self.assertIn("--network none", line)
        self.assertIn(f"source={self.pack.resolve()}", line)
        self.assertIn(f"source={self.samples.resolve()}", line)
        self.assertIn("target=/pack,readonly", line)
        self.assertIn("target=/samples,readonly", line)

    def test_relative_pack_and_kit_from_caller(self):
        res = self._run(["--pack", "../pack", "--kit", "../kit"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_mounts(self._run_line())

    def test_absolute_pack_and_kit(self):
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_mounts(self._run_line())

    def test_symlinked_kit_resolves_canonical(self):
        link = self.root / "kitlink"
        link.symlink_to(self.kit, target_is_directory=True)
        res = self._run(["--pack", str(self.pack), "--kit", str(link)])
        self.assertEqual(res.returncode, 0, res.stderr)
        line = self._run_line()
        self._assert_mounts(line)
        # The mount source is the canonical samples dir, not the symlink path.
        self.assertIn(f"source={self.samples.resolve()}", line)
        self.assertNotIn(f"source={link}", line)

    def test_missing_samples_fails_before_docker(self):
        badkit = self.root / "badkit"
        badkit.mkdir()
        res = self._run(["--pack", str(self.pack), "--kit", str(badkit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)


if __name__ == "__main__":
    unittest.main()