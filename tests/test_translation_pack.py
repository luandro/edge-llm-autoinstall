"""Offline tests for the OPUS-MT EN->pt-BR translation pack tooling.

Proves the builder refuses unsafe staging/output paths, enforces the TWO-state
lock (BOOTSTRAP/PINNED, mixed rejected), builds a C1/C7-isolated /in with an
allow-list of exactly the nine inputs and a non-ancestor /out, runs the C2 docker
argv offline and hash-checked, verifies the canonical role inventory against the
external lock (a replacement pack the runner accepts is rejected by the builder),
and that the shipped runner mirrors the builder. The runner refuses any leading
Marian tag before encoding, asserts >>pob<< in the vocab, rejects output tags,
enforces the 500-piece source cap and the separate 512 model ceiling, and bounds
batches. The rehearsal script mounts read-only with --network none, requires one
EN: line, propagates the container exit, and treats arm64 as NOT-RUN. No network.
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
TP = REPO / "scripts" / "translation-pack"
MANIFEST = REPO / "scripts" / "usb-build" / "artifacts.json"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_mod = load_module("build_translation_pack", TP / "build_translation_pack.py")
translate_mod = load_module("translation_translate", TP / "translate.py")

_mspec = importlib.util.spec_from_file_location("usb_manifest", REPO / "scripts" / "usb_manifest.py")
usb_manifest = importlib.util.module_from_spec(_mspec)
_mspec.loader.exec_module(usb_manifest)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def git_blob_sha1_bytes(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


class PackFixture:
    """A tiny on-disk PINNED translation pack with a matching SHA256SUMS and lock."""

    def __init__(self, root):
        self.root = Path(root)
        self.pack = self.root / "opus-mt-en-ptbr-ct2-int8"
        (self.pack / "model").mkdir(parents=True)
        (self.pack / "run").mkdir()
        (self.pack / "run" / "translate.py").write_text("# runner\n", encoding="utf-8")
        notices = self.pack / "NOTICES"
        notices.mkdir()
        (notices / "ATTRIBUTION.txt").write_text("attribution\n", encoding="utf-8")
        (notices / "UPSTREAM-README.md").write_text("upstream readme\n", encoding="utf-8")
        self.model_bytes = {
            "model.bin": b"fake-ct2-model",
            "config.json": b'{"model": "marian"}\n',
            "shared_vocabulary.json": (json.dumps({"vocab": [">>pob<<", "</s>"]}) + "\n").encode(),
        }
        self.spm_bytes = {"source.spm": b"fake-source-spm", "target.spm": b"fake-target-spm"}
        for name, data in self.model_bytes.items():
            (self.pack / "model" / name).write_bytes(data)
        for name, data in self.spm_bytes.items():
            (self.pack / "model" / name).write_bytes(data)
        self.wheel_dir = self.pack / "wheels" / "x86_64" / "cp311"
        self.wheel_dir.mkdir(parents=True)
        self.wheel_bytes = self._make_wheel(self.wheel_dir / "ctranslate2-4.0.0-cp311.whl")
        # source_files: all nine, pinned; spm rows feed the canonical inventory.
        self.source_files = []
        for name in build_mod.SOURCE_INPUTS:
            if name in self.spm_bytes:
                data = self.spm_bytes[name]
            else:
                data = ("input-" + name).encode()
            self.source_files.append({
                "name": name, "bytes": len(data), "lfs": name not in ("config.json",),
                "sha256": sha256_bytes(data) if name not in ("config.json",) else None,
                "git_blob_sha1": git_blob_sha1_bytes(data) if name == "config.json" else None,
            })
        self.lock = {
            "schema": "edge-llm-translation-pack/1",
            "id": "opus-mt-en-ptbr-ct2-int8",
            "repo": "Helsinki-NLP/opus-mt-tc-big-en-pt",
            "revision": "9f2863d807ecf91a374bdbecb8d01e402e90622e",
            "model_type": "marian",
            "quantization": "int8",
            "direction": {"source": "en", "target": "pt-BR", "target_token": ">>pob<<"},
            "license": {"id": "cc-by-4.0", "review": "pending", "chain": ["Helsinki-NLP"]},
            "source_files": self.source_files,
            "converter": {"image": "python:3.12-slim@sha256:" + "a" * 64, "ctranslate2": "4.0.0",
                          "build_wheels": []},
            "files": [
                {"name": "model.bin", "role": "model", "bytes": len(self.model_bytes["model.bin"]),
                 "digest_kind": "sha256", "digest": sha256_bytes(self.model_bytes["model.bin"])},
                {"name": "config.json", "role": "model", "bytes": len(self.model_bytes["config.json"]),
                 "digest_kind": "sha256", "digest": sha256_bytes(self.model_bytes["config.json"])},
                {"name": "shared_vocabulary.json", "role": "model",
                 "bytes": len(self.model_bytes["shared_vocabulary.json"]),
                 "digest_kind": "sha256", "digest": sha256_bytes(self.model_bytes["shared_vocabulary.json"])},
                {"name": "source.spm", "role": "source_spm", "from_source": "source.spm"},
                {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"},
            ],
            "wheels": [{
                "package": "ctranslate2", "version": "4.0.0",
                "filename": "ctranslate2-4.0.0-cp311.whl", "arch": "x86_64", "python": "cp311",
                "url": "https://example.invalid/ctranslate2-4.0.0-cp311.whl",
                "bytes": len(self.wheel_bytes), "sha256": sha256_bytes(self.wheel_bytes),
            }],
            "comparator": {"repo": "gow-solucoes/opus-mt-en-pt-ct2", "status": "research-only",
                           "model_bin": {"bytes": 235625373, "sha256": "5c2b" + "0" * 60},
                           "source_spm_sha256": None, "target_spm_sha256": None},
        }
        pack_json = {
            "schema": "edge-llm-translation-pack/1",
            "id": self.lock["id"], "repo": self.lock["repo"], "revision": self.lock["revision"],
            "model_type": self.lock["model_type"], "quantization": self.lock["quantization"],
            "direction": self.lock["direction"],
            "files": build_mod.canonical_inventory(self.lock),
            "wheels": self.lock["wheels"],
        }
        (self.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self._write_sums()

    @staticmethod
    def _make_wheel(path):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("ctranslate2/__init__.py", "VERSION='4.0.0'\n")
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
        self.assertEqual(build_mod.ROOT, REPO)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO)
        self.assertIn("repository", str(ctx.exception))

    def test_repo_docs_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO / "docs" / "translation")
        self.assertIn("repository", str(ctx.exception))

    def test_repo_tmp_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(REPO / "tmp" / "translation")
        self.assertIn("repository", str(ctx.exception))

    def test_frozen_kit_staging_rejected(self):
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(build_mod.FROZEN_KIT / "out")
        self.assertIn("frozen kit", str(ctx.exception))

    def test_prepared_usb_staging_rejected_both_markers(self):
        usb = self.root / "USB"
        usb.mkdir()
        (usb / ".edge-llm-usb-v1").write_text("v2\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(usb / "staging")
        self.assertIn("prepared USB", str(ctx.exception))
        usb2 = self.root / "USB2"
        (usb2 / "edge-llm-usb").mkdir(parents=True)
        (usb2 / "edge-llm-usb" / ".edge-llm-usb-v1").write_text("v2\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_staging(usb2 / "staging")
        self.assertIn("prepared USB", str(ctx.exception))

    def test_clean_staging_accepted(self):
        staging = self.root / "staging"
        staging.mkdir()
        self.assertEqual(build_mod.refuse_unsafe_staging(staging), staging.resolve())

    def _base_pack(self):
        staging = self.root / "staging"
        pack = staging / build_mod.PACK_NAME
        for sub in ("model", "run", "NOTICES", "wheels/x86_64/cp311"):
            (pack / sub).mkdir(parents=True)
        return pack

    def test_symlinked_pack_dir_refused(self):
        staging = self.root / "staging"
        staging.mkdir()
        link = staging / build_mod.PACK_NAME
        link.symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(link, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_model_dir_refused(self):
        pack = self._base_pack()
        (pack / "model").rmdir()
        (pack / "model").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_wheels_arch_parent_refused(self):
        pack = self._base_pack()
        (pack / "wheels" / "x86_64" / "cp311").rmdir()
        (pack / "wheels" / "x86_64").rmdir()
        (pack / "wheels" / "x86_64").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, self._wheel_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_wheels_py_target_refused(self):
        pack = self._base_pack()
        (pack / "wheels" / "x86_64" / "cp311").rmdir()
        (pack / "wheels" / "x86_64").rmdir()
        (pack / "wheels" / "x86_64").mkdir()
        (pack / "wheels" / "x86_64" / "cp311").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, self._wheel_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def _wheel_lock(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return PackFixture(tmp.name).lock

    def test_symlinked_run_translate_refused(self):
        pack = self._base_pack()
        (pack / "run" / "translate.py").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_part_path_refused(self):
        pack = self._base_pack()
        (pack / "model" / "model.bin.part").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_pack_json_refused(self):
        pack = self._base_pack()
        (pack / "PACK.json").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_cache_source_and_convert_tmp_refused(self):
        pack = self._base_pack()
        cache = pack.parent / ".opus-mt-cache"
        cache.mkdir()
        (cache / "source").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_convert_tmp_refused(self):
        pack = self._base_pack()
        (pack.parent / ".convert-tmp").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_convert_tmp_subdir_refused(self):
        pack = self._base_pack()
        convert_tmp = pack.parent / ".convert-tmp"
        convert_tmp.mkdir()
        (convert_tmp / "in").symlink_to(REPO, target_is_directory=True)
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_symlinked_upstream_readme_and_part_refused(self):
        pack = self._base_pack()
        (pack / "NOTICES" / "UPSTREAM-README.md").symlink_to(REPO / "README.md")
        with self.assertRaises(SystemExit) as ctx:
            build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock())
        self.assertIn("symlinked output component", str(ctx.exception))

    def test_clean_pack_outputs_accepted(self):
        pack = self._base_pack()
        self.assertIsNone(build_mod.refuse_unsafe_outputs(pack, build_mod.load_lock()))


class TestLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lockfile = Path(self.tmp.name) / "lock.json"

    def _load(self, data):
        self.lockfile.write_text(json.dumps(data), encoding="utf-8")
        with unittest.mock.patch.object(build_mod, "LOCK", self.lockfile):
            return build_mod.load_lock()

    def _base(self):
        return {
            "schema": "edge-llm-translation-pack/1",
            "id": "opus-mt-en-ptbr-ct2-int8",
            "revision": "9f2863d807ecf91a374bdbecb8d01e402e90622e",
            "direction": {"source": "en", "target": "pt-BR", "target_token": ">>pob<<"},
            "converter": {"image": "python:3.12-slim@sha256:" + "a" * 64, "build_wheels": []},
            "source_files": [], "wheels": [],
            "files": [
                {"name": "model.bin", "role": "model", "bytes": None, "digest_kind": "sha256", "digest": None},
                {"name": "config.json", "role": "model", "bytes": None, "digest_kind": "sha256", "digest": None},
                {"name": "shared_vocabulary.json", "role": "model", "bytes": None, "digest_kind": "sha256", "digest": None},
                {"name": "source.spm", "role": "source_spm", "from_source": "source.spm"},
                {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"},
            ],
        }

    def test_wrong_schema_rejected(self):
        d = self._base(); d["schema"] = "edge-llm-stt-pack/1"
        with self.assertRaises(SystemExit):
            self._load(d)

    def test_short_revision_rejected(self):
        d = self._base(); d["revision"] = "abc123"
        with self.assertRaises(SystemExit):
            self._load(d)

    def test_image_without_digest_rejected(self):
        d = self._base(); d["converter"]["image"] = "python:3.12-slim"
        with self.assertRaises(SystemExit):
            self._load(d)

    def test_target_token_wrong_rejected(self):
        d = self._base(); d["direction"]["target_token"] = ">>por<<"
        with self.assertRaises(SystemExit):
            self._load(d)

    def test_bootstrap_ok(self):
        # Actually exercise load_lock(): the fixture now carries an id, so the
        # BOOTSTRAP acceptance path runs through the real loader.
        d = self._base()
        self.assertEqual(self._load(d)["id"], "opus-mt-en-ptbr-ct2-int8")

    def test_pinned_missing_readme_rejected(self):
        # A PINNED lock must carry the complete nine-file source inventory.
        d = self._base()
        for e in d["files"]:
            if e["name"] in build_mod.GENERATED_OUTPUTS:
                e["bytes"] = 10; e["digest"] = "b" * 64
        d["source_files"] = [{"name": n, "bytes": 1, "sha256": "c" * 64}
                             for n in build_mod.SOURCE_INPUTS if n != "README.md"]
        with self.assertRaises(SystemExit) as ctx:
            self._load(d)
        self.assertIn("README.md", str(ctx.exception))

    def test_wheel_missing_sha256_pinned_rejected(self):
        d = self._base()
        for e in d["files"]:
            if e["name"] in build_mod.GENERATED_OUTPUTS:
                e["bytes"] = 10; e["digest"] = "b" * 64
        d["source_files"] = [{"name": n, "bytes": 1, "sha256": "c" * 64} for n in
                             ("source.spm", "target.spm")]
        d["wheels"] = [{"filename": "x.whl", "arch": "x86_64", "python": "cp311", "bytes": 1}]
        with self.assertRaises(SystemExit):
            self._load(d)

    def test_pinned_extra_source_name_rejected(self):
        # A source_files list with an EXTRA/unknown name must fail load_lock.
        d = self._base()
        for e in d["files"]:
            if e["name"] in build_mod.GENERATED_OUTPUTS:
                e["bytes"] = 10; e["digest"] = "b" * 64
        d["source_files"] = [{"name": n, "bytes": 1, "sha256": "c" * 64}
                             for n in build_mod.SOURCE_INPUTS]
        d["source_files"].append({"name": "surprise.bin", "bytes": 1, "sha256": "c" * 64})
        with self.assertRaises(SystemExit) as ctx:
            self._load(d)
        self.assertIn("exactly the nine inputs", str(ctx.exception))

    def test_pinned_missing_source_name_rejected(self):
        # A source_files list that OMITS a required name must fail load_lock.
        d = self._base()
        for e in d["files"]:
            if e["name"] in build_mod.GENERATED_OUTPUTS:
                e["bytes"] = 10; e["digest"] = "b" * 64
        d["source_files"] = [{"name": n, "bytes": 1, "sha256": "c" * 64}
                             for n in build_mod.SOURCE_INPUTS if n != "vocab.json"]
        with self.assertRaises(SystemExit) as ctx:
            self._load(d)
        self.assertIn("exactly the nine inputs", str(ctx.exception))

    def test_reference_extra_source_name_rejected(self):
        # The reference (BOOTSTRAP) path must reject an extra source name too.
        d = self._base()  # BOOTSTRAP: generated bytes/digest stay null
        d["source_files"] = [{"name": n, "bytes": 1, "sha256": "c" * 64}
                             for n in build_mod.SOURCE_INPUTS]
        d["source_files"].append({"name": "extra.bin", "bytes": 1, "sha256": "c" * 64})
        with self.assertRaises(SystemExit) as ctx:
            self._load(d)
        self.assertIn("exactly the nine inputs", str(ctx.exception))


class TestLockStates(unittest.TestCase):
    def _files(self, generated):
        out = []
        for name in build_mod.GENERATED_OUTPUTS:
            b, dg = generated
            out.append({"name": name, "role": "model", "bytes": b, "digest_kind": "sha256", "digest": dg})
        out.append({"name": "source.spm", "role": "source_spm", "from_source": "source.spm"})
        out.append({"name": "target.spm", "role": "target_spm", "from_source": "target.spm"})
        return out

    def test_bootstrap_state(self):
        lock = {"files": self._files((None, None))}
        self.assertEqual(build_mod.lock_state(lock), "bootstrap")

    def test_pinned_state(self):
        lock = {"files": self._files((10, "b" * 64))}
        self.assertEqual(build_mod.lock_state(lock), "pinned")

    def test_each_mixed_permutation_rejected(self):
        # bytes set but digest null, and digest set but bytes null, on one output.
        for bad in [(10, None), (None, "b" * 64)]:
            files = self._files((10, "b" * 64))
            files[0]["bytes"], files[0]["digest"] = bad
            with self.assertRaises(SystemExit):
                build_mod.lock_state({"files": files})

    def test_mixed_across_outputs_rejected(self):
        files = self._files((None, None))
        files[0]["bytes"] = 10; files[0]["digest"] = "b" * 64  # one pinned, rest bootstrap
        with self.assertRaises(SystemExit):
            build_mod.lock_state({"files": files})

    def test_null_allowed_only_in_bootstrap(self):
        # A pinned generated output with null digest must be rejected as mixed.
        files = self._files((10, "b" * 64))
        files[1]["digest"] = None
        with self.assertRaises(SystemExit):
            build_mod.lock_state({"files": files})

    def test_reference_on_pinned_refused(self):
        # reference_convert refuses a PINNED lock.
        lock = {"files": self._files((10, "b" * 64))}
        with unittest.mock.patch.object(build_mod, "lock_state", return_value="pinned"):
            with self.assertRaises(SystemExit) as ctx:
                build_mod.reference_convert(None, lock, Path("/x"), Path("/y"))
        self.assertIn("already pinned", str(ctx.exception).lower())


class TestFromSourceRow(unittest.TestCase):
    """C4/C10: an spm row's from_source must equal its own fixed filename."""

    def _lock(self, from_source):
        return {
            "source_files": [
                {"name": n, "bytes": 1, "lfs": True, "sha256": "c" * 64}
                for n in build_mod.SOURCE_INPUTS],
            "files": [
                {"name": "model.bin", "role": "model", "bytes": 1,
                 "digest_kind": "sha256", "digest": "b" * 64},
                {"name": "config.json", "role": "model", "bytes": 1,
                 "digest_kind": "sha256", "digest": "b" * 64},
                {"name": "shared_vocabulary.json", "role": "model", "bytes": 1,
                 "digest_kind": "sha256", "digest": "b" * 64},
                {"name": "source.spm", "role": "source_spm", "from_source": from_source},
                {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"},
            ],
        }

    def test_mismatched_from_source_rejected(self):
        # source.spm row pointing at "target.spm" must be rejected.
        with self.assertRaises(ValueError) as ctx:
            build_mod.canonical_inventory(self._lock("target.spm"))
        self.assertIn("from_source", str(ctx.exception))

    def test_matching_from_source_ok(self):
        rows = build_mod.canonical_inventory(self._lock("source.spm"))
        self.assertEqual(len(rows), 5)


class TestConvertArgv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.in_dir = self.root / "in"; self.in_dir.mkdir()
        self.out_dir = self.root / "out"; self.out_dir.mkdir()
        self.build_dir = self.root / "build-wheels"; self.build_dir.mkdir()
        self.lock = {"converter": {"image": "python:3.12-slim@sha256:" + "a" * 64}}

    def test_argv_flags(self):
        argv = build_mod._convert_argv(self.lock, self.in_dir, self.out_dir, self.build_dir)
        line = " ".join(argv)
        self.assertIn("--network none", line)
        self.assertIn("--pull never", line)
        self.assertIn("--read-only", line)
        self.assertIn("--platform linux/amd64", line)
        self.assertIn("--tmpfs", line)
        # /tmp tmpfs must be exec (Docker mounts it noexec, breaking the .so import).
        self.assertIn("/tmp:rw,exec,nosuid,nodev", line)
        # Root + hardening replaces --user (userns-remap maps root to the /out owner).
        self.assertIn("--security-opt", line)
        self.assertIn("no-new-privileges", line)
        self.assertIn("--cap-drop=all", line)
        self.assertIn(f"source={self.in_dir},target=/in,readonly", line)
        self.assertIn(f"source={self.build_dir},target=/wheels,readonly", line)
        self.assertIn(f"source={self.out_dir},target=/out", line)
        self.assertIn("--require-hashes", line)
        self.assertIn("--no-index", line)
        self.assertIn("--no-deps", line)
        self.assertIn("--find-links", line)
        self.assertIn("--quantization int8", line)
        self.assertIn("--copy_files source.spm target.spm", line)
        self.assertIn("python:3.12-slim@sha256:" + "a" * 64, argv)
        # /out must not be an ancestor of /in.
        self.assertFalse(build_mod.is_within(self.out_dir, self.in_dir))
        # Forbidden.
        self.assertNotIn("--user", line)
        self.assertNotIn("--privileged", line)
        self.assertNotIn("-v /", line)
        self.assertNotIn("pytorch_model.bin", line)

    def test_out_not_ancestor_of_in_enforced(self):
        # _build_convert_tmp refuses an out that is an ancestor of in.
        convert_tmp = self.root / "ct"
        convert_tmp.mkdir()
        cache_source = self.root / "cache-source"; cache_source.mkdir()
        cache_build = self.root / "cache-build"; cache_build.mkdir()
        lock = {"source_files": [{"name": n, "bytes": 1, "lfs": True, "sha256": sha256_bytes(b"x")}
                                 for n in build_mod.SOURCE_INPUTS],
                "converter": {"build_wheels": []}}
        # Seed the cache with the nine verified inputs.
        for n in build_mod.SOURCE_INPUTS:
            (cache_source / n).write_bytes(b"x")
        in_dir, out_dir, build_dir = build_mod._build_convert_tmp(lock, convert_tmp, cache_source, cache_build)
        self.assertFalse(build_mod.is_within(out_dir, in_dir))


class TestConvertInputIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_source = self.root / "cache-source"; self.cache_source.mkdir()
        self.cache_build = self.root / "cache-build"; self.cache_build.mkdir()
        self.convert_tmp = self.root / "ct"
        self.lock = {"source_files": [
            {"name": n, "bytes": len(b"input-" + n.encode()), "lfs": True,
             "sha256": sha256_bytes(b"input-" + n.encode())}
            for n in build_mod.SOURCE_INPUTS],
            "converter": {"build_wheels": []}}
        for n in build_mod.SOURCE_INPUTS:
            (self.cache_source / n).write_bytes(b"input-" + n.encode())

    def test_staged_in_is_exactly_nine_despite_extras(self):
        # Seed the cache with an unlisted extra and a forbidden pytorch_model.bin.
        (self.cache_source / "pytorch_model.bin").write_bytes(b"forbidden")
        (self.cache_source / "extra.bin").write_bytes(b"extra")
        in_dir, out_dir, build_dir = build_mod._build_convert_tmp(
            self.lock, self.convert_tmp, self.cache_source, self.cache_build)
        staged = {p.name for p in in_dir.iterdir()}
        self.assertEqual(staged, set(build_mod.SOURCE_INPUTS))
        self.assertNotIn("pytorch_model.bin", staged)
        self.assertNotIn("extra.bin", staged)

    def test_entry_without_digest_fails(self):
        # An input entry lacking lfs/git_blob_sha1 must fail, not be skipped.
        name = build_mod.SOURCE_INPUTS[0]
        data = b"input-" + name.encode()
        self.lock["source_files"][0] = {"name": name, "bytes": len(data)}
        with self.assertRaises(SystemExit) as ctx:
            build_mod._build_convert_tmp(
                self.lock, self.convert_tmp, self.cache_source, self.cache_build)
        self.assertIn("no pinned digest", str(ctx.exception))

    def test_leftover_convert_tmp_recovers(self):
        # A stale convert-tmp from a failed run is cleaned, not a dead end.
        (self.convert_tmp / "in").mkdir(parents=True)
        (self.convert_tmp / "in" / "stale.bin").write_bytes(b"stale")
        in_dir, out_dir, build_dir = build_mod._build_convert_tmp(
            self.lock, self.convert_tmp, self.cache_source, self.cache_build)
        self.assertEqual({p.name for p in in_dir.iterdir()}, set(build_mod.SOURCE_INPUTS))

    def test_no_writable_mount_aliases_in(self):
        argv = build_mod._convert_argv(
            {"converter": {"image": "x@sha256:" + "a" * 64}},
            self.convert_tmp / "in", self.convert_tmp / "out", self.convert_tmp / "build-wheels")
        # /in and /wheels are readonly; only /out is writable.
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "--mount"]
        in_mount = next(m for m in mounts if "target=/in" in m)
        self.assertIn("readonly", in_mount)


class TestConvertOutputs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.in_dir = self.root / "in"; self.in_dir.mkdir()
        self.out_dir = self.root / "out"; self.out_dir.mkdir()
        self.lock = {"files": [
            {"name": "model.bin"}, {"name": "config.json"}, {"name": "shared_vocabulary.json"},
            {"name": "source.spm"}, {"name": "target.spm"}]}
        (self.in_dir / "source.spm").write_bytes(b"src")
        (self.in_dir / "target.spm").write_bytes(b"tgt")
        self.ct2 = self.out_dir / "ct2"; self.ct2.mkdir()

    def _seed_full(self):
        for n in ("model.bin", "config.json", "shared_vocabulary.json"):
            (self.ct2 / n).write_bytes(b"gen-" + n.encode())
        (self.ct2 / "source.spm").write_bytes(b"src")
        (self.ct2 / "target.spm").write_bytes(b"tgt")

    def test_clean_ok(self):
        self._seed_full()
        self.assertEqual(build_mod._collect_outputs(self.lock, self.out_dir, self.in_dir), self.ct2)

    def test_missing_shared_vocabulary(self):
        self._seed_full()
        (self.ct2 / "shared_vocabulary.json").unlink()
        with self.assertRaises(SystemExit):
            build_mod._collect_outputs(self.lock, self.out_dir, self.in_dir)

    def test_extra_in_out(self):
        self._seed_full()
        (self.ct2 / "surprise.bin").write_bytes(b"x")
        with self.assertRaises(SystemExit):
            build_mod._collect_outputs(self.lock, self.out_dir, self.in_dir)

    def test_spm_differs_from_input(self):
        self._seed_full()
        (self.ct2 / "source.spm").write_bytes(b"different")
        with self.assertRaises(SystemExit):
            build_mod._collect_outputs(self.lock, self.out_dir, self.in_dir)

    def test_missing_ct2_dir(self):
        self.ct2.rmdir()
        with self.assertRaises(SystemExit):
            build_mod._collect_outputs(self.lock, self.out_dir, self.in_dir)


class TestReferenceConvert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.staging = self.root / "staging"; self.staging.mkdir()
        self.pack = self.staging / build_mod.PACK_NAME
        self.lock = {
            "repo": "Helsinki-NLP/opus-mt-tc-big-en-pt", "revision": "a" * 40,
            "converter": {"image": "x@sha256:" + "a" * 64, "build_wheels": []},
            "source_files": [{"name": n, "bytes": 1, "lfs": True, "sha256": "b" * 64}
                             for n in build_mod.SOURCE_INPUTS],
            "files": [{"name": n, "role": "model", "bytes": None, "digest": None}
                      for n in ("model.bin", "config.json", "shared_vocabulary.json")]
                     + [{"name": "source.spm", "role": "source_spm", "from_source": "source.spm"},
                        {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"}],
            "wheels": [],
            "comparator": {"repo": "gow-solucoes/opus-mt-en-pt-ct2",
                           "model_bin": {"sha256": "5c2b" + "0" * 60}}}

    def _run(self, comparator_match):
        # When comparator_match is requested, pin the comparator model.bin digest
        # to the digest of the bytes the fake conversion produces (b"model") so the
        # MATCH branch in reference_convert actually runs; otherwise leave the
        # deliberately-wrong pin so the MISMATCH branch runs.
        if comparator_match:
            self.lock["comparator"]["model_bin"]["sha256"] = sha256_bytes(b"model")
        ct2 = self.staging / "ct2"
        ct2.mkdir()
        (ct2 / "model.bin").write_bytes(b"model")
        (ct2 / "config.json").write_bytes(b"cfg")
        (ct2 / "shared_vocabulary.json").write_bytes(b"vocab")
        (ct2 / "source.spm").write_bytes(b"src")
        (ct2 / "target.spm").write_bytes(b"tgt")

        def fake_stage(lock, cache_source):
            pass

        def fake_build_wheels(lock, cache_build):
            pass

        def fake_req(lock, cache_build):
            pass

        def fake_tmp(lock, convert_tmp, cache_source, cache_build):
            return convert_tmp / "in", convert_tmp / "out", convert_tmp / "build-wheels"

        def fake_run(lock, in_dir, out_dir, build_dir):
            pass

        def fake_collect(lock, out_dir, in_dir):
            return ct2

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "_stage_source_inputs", fake_stage), \
                    unittest.mock.patch.object(build_mod, "_stage_build_wheels", fake_build_wheels), \
                    unittest.mock.patch.object(build_mod, "_write_requirements", fake_req), \
                    unittest.mock.patch.object(build_mod, "_build_convert_tmp", fake_tmp), \
                    unittest.mock.patch.object(build_mod, "_run_convert", fake_run), \
                    unittest.mock.patch.object(build_mod, "_collect_outputs", fake_collect), \
                    unittest.mock.patch.object(build_mod, "lock_state", return_value="bootstrap"):
                build_mod.reference_convert(None, self.lock, self.pack, self.staging)
        return buf.getvalue()

    def test_prints_digests_and_comparator_match(self):
        out = self._run(True)
        self.assertIn("model.bin", out)
        self.assertIn("sha256=", out)
        self.assertIn("Comparator", out)
        self.assertIn("MATCH", out)
        self.assertNotIn("MISMATCH", out)
        self.assertNotIn("Published", out)
        self.assertFalse((self.pack / "PACK.json").exists())
        self.assertFalse((self.pack / "SHA256SUMS").exists())

    def test_comparator_mismatch_recorded(self):
        out = self._run(False)
        self.assertIn("MISMATCH", out)
        self.assertNotIn("MATCH", out.replace("MISMATCH", ""))
        self.assertNotIn("Published", out)


class TestVerifyPack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = self._saved

    def _verify(self):
        return translate_mod.verify_pack()

    def test_clean_pack_verifies(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self._verify(), 10)

    def test_missing_file_detected(self):
        (self.fx.pack / "model" / "model.bin").unlink()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", str(ctx.exception).lower())

    def test_truncated_file_detected(self):
        target = self.fx.pack / "model" / "model.bin"
        target.write_bytes(target.read_bytes()[:-1])
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", str(ctx.exception).lower())

    def test_corrupt_file_detected(self):
        target = self.fx.pack / "model" / "model.bin"
        target.write_bytes(b"tampered")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", str(ctx.exception).lower())

    def test_extra_file_detected(self):
        (self.fx.pack / "model" / "stray.bin").write_bytes(b"stray")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("extra", str(ctx.exception).lower())

    def test_extra_with_forged_row_rejected(self):
        stray = self.fx.pack / "model" / "stray.bin"
        stray.write_bytes(b"stray")
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'stray')}  model/stray.bin\n")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("extra", str(ctx.exception).lower())

    def test_missing_model_row_rejected(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "model/model.bin" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", str(ctx.exception).lower())

    def test_empty_sums_rejected(self):
        (self.fx.pack / "SHA256SUMS").write_text("", encoding="utf-8")
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("sha256sums row", str(ctx.exception).lower())

    def test_unknown_listed_path_rejected(self):
        with (self.fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{sha256_bytes(b'ghost')}  model/ghost.bin\n")
        with self.assertRaises(SystemExit):
            self._verify()

    def test_missing_run_translate_row_rejected(self):
        kept = [ln for ln in (self.fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if "run/translate.py" not in ln]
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


class TestBuildVerifyOnly(unittest.TestCase):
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
        self._verify()

    def test_missing_model_file_rejected(self):
        (self.fx.pack / "model" / "model.bin").unlink()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("missing", (self.last_out + str(ctx.exception)).lower())

    def test_changed_bytes_with_updated_sums_rejected(self):
        target = self.fx.pack / "model" / "model.bin"
        target.write_bytes(b"tampered-model-bytes")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("mismatch", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_omitting_model_rejected(self):
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["files"] = []
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("pack.json", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_missing_role_rejected(self):
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        for row in pack_json["files"]:
            row.pop("role", None)
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("pack.json", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_filename_role_mismatch_rejected(self):
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        for row in pack_json["files"]:
            if row["name"] == "source.spm":
                row["role"] = "model"
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("pack.json", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_changed_direction_rejected(self):
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["direction"] = {"source": "en", "target": "pt", "target_token": ">>por<<"}
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        with self.assertRaises(SystemExit) as ctx:
            self._verify()
        self.assertIn("pack.json", (self.last_out + str(ctx.exception)).lower())

    def test_divergent_pack_json_model_row_missing_name_single_failure(self):
        # A model row that omits `name` must yield a clean model-row shape
        # failure and STOP: pack_json_problems returns after the model-row
        # validation instead of crashing / adding misleading metadata-comparison
        # ("model <name> != lock") problems.
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        for row in pack_json["files"]:
            if row.get("name") == "model.bin":
                row.pop("name", None)
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        problems = build_mod.pack_json_problems(self.fx.pack, self.lock)
        # Only model-row shape problems; no downstream "!= lock" comparison noise.
        self.assertTrue(any("model rows must be exactly the five model names" in p for p in problems), problems)
        self.assertFalse(any("!= lock" in p for p in problems), problems)
        with self.assertRaises(SystemExit):
            self._verify()


class TestBuilderRunnerParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = self._saved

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
                translate_mod.verify_pack()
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
                if "run/translate.py" not in ln]
        (self.fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
        self._assert_parity()
        self.assertFalse(self._builder_ok())

    def test_duplicate_wheel_filename_parity(self):
        dup = dict(self.fx.lock["wheels"][0])
        dup["arch"] = "aarch64"
        dup["sha256"] = sha256_bytes(b"conflicting")
        dup["bytes"] = len(b"conflicting")
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["wheels"] = [dup] + pack_json["wheels"]
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())

    def test_spm_from_source_digest_parity(self):
        # Tamper source.spm AND recompute sums: the canonical inventory (from
        # source_files) must reject it in BOTH verifiers.
        target = self.fx.pack / "model" / "source.spm"
        target.write_bytes(b"tampered-spm")
        self.fx._write_sums()
        self._assert_parity()
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())


class TestBuilderRejectsExternalMismatch(unittest.TestCase):
    """A replacement pack the runner accepts is rejected by the builder vs the lock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = self._saved

    def test_replacement_pack_passes_runner_rejected_by_builder(self):
        # Replace model.bin, update PACK.json's inventory row + SHA256SUMS so the
        # pack is internally consistent (runner trusts PACK.json -> passes).
        new_bytes = b"replacement-model-bytes"
        (self.fx.pack / "model" / "model.bin").write_bytes(new_bytes)
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        for row in pack_json["files"]:
            if row["name"] == "model.bin":
                row["bytes"] = len(new_bytes)
                row["digest"] = sha256_bytes(new_bytes)
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n", encoding="utf-8")
        self.fx._write_sums()
        # Runner passes (it trusts PACK.json's inventory).
        with contextlib.redirect_stdout(io.StringIO()):
            count = translate_mod.verify_pack()
        self.assertEqual(count, 10)
        # Builder rejects: PACK.json canonical inventory != external lock.
        buf = io.StringIO()
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(buf):
                build_mod.verify_pack(self.fx.pack, self.lock)
        self.assertIn("pack.json", buf.getvalue().lower())


class TestFinalizePackPublication(unittest.TestCase):
    def _full_lock(self, fx):
        return fx.lock

    def _build_case(self, mutate):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        fx = PackFixture(root)
        staging = root / "staging"
        staging.mkdir()
        lock = self._full_lock(fx)
        args = build_mod.argparse.Namespace(
            staging=str(staging), dry_run=False, verify_only=False, yes=True, reference_convert=False)

        def fake_convert(args, lock, pack, staging):
            # `pack` is the fresh temp build dir; mutate it here so a dirty build
            # is caught by _finalize_pack/verify_pack before the atomic swap.
            model_dir = pack / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            for name, data in fx.model_bytes.items():
                (model_dir / name).write_bytes(data)
            for name, data in fx.spm_bytes.items():
                (model_dir / name).write_bytes(data)
            wheel_dir = pack / "wheels" / "x86_64" / "cp311"
            wheel_dir.mkdir(parents=True, exist_ok=True)
            (wheel_dir / fx.lock["wheels"][0]["filename"]).write_bytes(fx.wheel_bytes)
            cache_source = pack.parent / ".opus-mt-cache" / "source"
            cache_source.mkdir(parents=True, exist_ok=True)
            (cache_source / "README.md").write_text("upstream\n", encoding="utf-8")
            if mutate is not None:
                mutate(pack, fx)

        buf = io.StringIO()
        err = None
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "load_lock", lambda: lock), \
                    unittest.mock.patch.object(build_mod, "convert", fake_convert), \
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
    def _m_stray(pack, fx):
        (pack / "model").mkdir(parents=True, exist_ok=True)
        (pack / "model" / "stray.bin").write_bytes(b"stray")

    @staticmethod
    def _m_model_part(pack, fx):
        (pack / "model").mkdir(parents=True, exist_ok=True)
        (pack / "model" / "model.bin.part").write_bytes(b"partial")

    @staticmethod
    def _m_notices_part(pack, fx):
        (pack / "NOTICES").mkdir(parents=True, exist_ok=True)
        (pack / "NOTICES" / "leftover.part").write_bytes(b"partial")

    @staticmethod
    def _m_notices_extra(pack, fx):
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

    def test_failed_rebuild_leaves_prior_pack_intact(self):
        # A forced mid-build failure must leave the previous pack intact (and
        # verifying), with no temp/backup dirs left behind.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(staging)  # a valid prior pack at staging/PACK_NAME
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        args = build_mod.argparse.Namespace(
            staging=str(staging), dry_run=False, verify_only=False, yes=True,
            reference_convert=False)

        def boom(args, lock, pack, staging):
            raise SystemExit("mid-build failure")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "load_lock", lambda: lock), \
                    unittest.mock.patch.object(build_mod, "convert", boom), \
                    unittest.mock.patch.object(
                        build_mod.shutil, "disk_usage",
                        lambda p: type("D", (), {"free": 10 ** 12})()), \
                    unittest.mock.patch.object(build_mod.os, "geteuid", lambda: 1):
                with self.assertRaises(SystemExit):
                    build_mod.build(args)
        # The prior pack is untouched and still verifies offline.
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        leftovers = [p.name for p in staging.iterdir()
                     if p.name.startswith("." + build_mod.PACK_NAME)]
        self.assertEqual(leftovers, [])
        self.assertNotIn("Published", buf.getvalue())

    def test_clean_build_publishes_and_swaps(self):
        # A clean build publishes the new pack atomically and leaves no
        # temp/backup sibling dirs behind.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(Path(tmp.name))  # source of lock/model bytes (elsewhere)
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        args = build_mod.argparse.Namespace(
            staging=str(staging), dry_run=False, verify_only=False, yes=True,
            reference_convert=False)

        def fake_convert(args, lock, pack, staging):
            model_dir = pack / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            for name, data in fx.model_bytes.items():
                (model_dir / name).write_bytes(data)
            for name, data in fx.spm_bytes.items():
                (model_dir / name).write_bytes(data)
            wheel_dir = pack / "wheels" / "x86_64" / "cp311"
            wheel_dir.mkdir(parents=True, exist_ok=True)
            (wheel_dir / fx.lock["wheels"][0]["filename"]).write_bytes(fx.wheel_bytes)
            cache_source = pack.parent / ".opus-mt-cache" / "source"
            cache_source.mkdir(parents=True, exist_ok=True)
            (cache_source / "README.md").write_text("upstream\n", encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "load_lock", lambda: lock), \
                    unittest.mock.patch.object(build_mod, "convert", fake_convert), \
                    unittest.mock.patch.object(
                        build_mod.shutil, "disk_usage",
                        lambda p: type("D", (), {"free": 10 ** 12})()), \
                    unittest.mock.patch.object(build_mod.os, "geteuid", lambda: 1):
                build_mod.build(args)
        self.assertIn("Published", buf.getvalue())
        self.assertTrue(pack.is_dir())
        # The published pack verifies offline.
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        leftovers = [p.name for p in staging.iterdir()
                     if p.name.startswith("." + build_mod.PACK_NAME)]
        self.assertEqual(leftovers, [])


class TestVerifierContainment(unittest.TestCase):
    def _fresh(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fx = PackFixture(tmp.name)
        saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = fx.pack
        translate_mod.WHEELS = fx.pack / "wheels"
        translate_mod.MODEL_DIR = fx.pack / "model"

        def restore():
            (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = saved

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
        orig_th, orig_tg = translate_mod.sha256_file, translate_mod.git_blob_sha1

        def spy_rt(path, *a, **k):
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
                unittest.mock.patch.object(translate_mod, "sha256_file", wrap(orig_th)), \
                unittest.mock.patch.object(translate_mod, "git_blob_sha1", wrap(orig_tg)):
            builder_rejected = self._expect_exit(lambda: build_mod.verify_pack(fx.pack, fx.lock))
            runner_rejected = self._expect_exit(lambda: translate_mod.verify_pack())
        marker_resolved = str((root / marker).resolve())
        return builder_rejected, runner_rejected, accessed, marker_resolved

    def _assert_case(self, mutate):
        br, rr, accessed, marker = self._run_case(mutate)
        self.assertTrue(br, "builder accepted an off-pack entry")
        self.assertTrue(rr, "runner accepted an off-pack entry")
        self.assertNotIn(marker, accessed,
                         f"content of {marker} was accessed before rejection: {accessed}")

    def test_offpack_metadata(self):
        def mutate(fx, root):
            ext = root / "external-sums.txt"
            ext.write_text((fx.pack / "SHA256SUMS").read_text(encoding="utf-8"), encoding="utf-8")
            (fx.pack / "SHA256SUMS").unlink()
            (fx.pack / "SHA256SUMS").symlink_to(ext)
            return "external-sums.txt"
        self._assert_case(mutate)

    def test_listed_parent_traversal(self):
        def mutate(fx, root):
            ext = root / "external-secret.bin"
            ext.write_bytes(b"secret")
            with (fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
                fh.write(f"{sha256_bytes(b'secret')}  ../external-secret.bin\n")
            return "external-secret.bin"
        self._assert_case(mutate)

    def test_listed_absolute(self):
        def mutate(fx, root):
            ext = root / "external-secret.bin"
            ext.write_bytes(b"secret")
            with (fx.pack / "SHA256SUMS").open("a", encoding="utf-8") as fh:
                fh.write(f"{sha256_bytes(b'secret')}  {ext}\n")
            return "external-secret.bin"
        self._assert_case(mutate)

    def test_locked_symlink_with_row(self):
        def mutate(fx, root):
            ext = root / "external-model.bin"
            ext.write_bytes(fx.model_bytes["model.bin"])
            model = fx.pack / "model" / "model.bin"
            model.unlink()
            model.symlink_to(ext)
            return "external-model.bin"
        self._assert_case(mutate)

    def test_locked_symlink_without_row(self):
        def mutate(fx, root):
            ext = root / "external-model.bin"
            ext.write_bytes(fx.model_bytes["model.bin"])
            model = fx.pack / "model" / "model.bin"
            model.unlink()
            model.symlink_to(ext)
            kept = [ln for ln in (fx.pack / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                    if "model/model.bin" not in ln]
            (fx.pack / "SHA256SUMS").write_text("\n".join(kept) + "\n", encoding="utf-8")
            return "external-model.bin"
        self._assert_case(mutate)

    def test_symlinked_wheels_dir_not_traversed(self):
        # A symlinked directory under wheels/ must be refused, never descended
        # into, so an unlisted Python target dir reached via the link is not
        # scanned (and its content is never accessed) in EITHER verifier.
        def mutate(fx, root):
            ext = root / "external-target"
            ext.mkdir()
            (ext / "evil.py").write_bytes(b"print('pwned')\n")
            link = fx.pack / "wheels" / "aarch64"
            link.symlink_to(ext, target_is_directory=True)
            return "external-target/evil.py"
        self._assert_case(mutate)


class FakeSP:
    def __init__(self, pieces=None, decode_text="reunião sexta nove"):
        self._pieces = pieces
        self._decode = decode_text
        self.encode_calls = 0

    def encode(self, text, out_type=str):
        self.encode_calls += 1
        return list(self._pieces)

    def decode(self, tokens):
        return self._decode


class FakeResult:
    """Mimics ctranslate2.TranslationResult: .hypotheses is list[list[str]]."""

    def __init__(self, tokens):
        self.hypotheses = [list(tokens)]


class FakeTranslator:
    def __init__(self, tokens=None):
        self._tokens = tokens or ["reunião", "sexta", "nove"]
        self.calls = []

    def translate_batch(self, batch, beam_size=None, max_input_length=None,
                        max_decoding_length=None):
        self.calls.append((len(batch), beam_size, max_input_length, max_decoding_length))
        return [FakeResult(self._tokens) for _ in batch]


class TestTargetToken(unittest.TestCase):
    def test_per_segment_tag_refused_pre_encode(self):
        for tag in (">>por<<", ">>pob<<", ">>xxx<<"):
            sp = FakeSP(pieces=["x"])
            with self.assertRaises(SystemExit) as ctx:
                translate_mod._encode(f"{tag} hello", sp)
            self.assertIn("target tag", str(ctx.exception).lower())
            # The tag check must run BEFORE encoding: encode() is never called.
            self.assertEqual(sp.encode_calls, 0)

    def test_midsegment_tag_refused_pre_encode(self):
        # A Marian tag anywhere in the segment (not only as a prefix) is refused,
        # and the refusal happens BEFORE encoding (encode() is never called).
        sp = FakeSP(pieces=["x"])
        with self.assertRaises(SystemExit) as ctx:
            translate_mod._encode("hello >>por<< world", sp)
        self.assertIn("target tag", str(ctx.exception).lower())
        self.assertEqual(sp.encode_calls, 0)

    def test_vocab_missing_target_fails(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "model").mkdir()
        (root / "model" / "shared_vocabulary.json").write_text(
            json.dumps({"vocab": ["</s>", "hello"]}), encoding="utf-8")
        saved = translate_mod.PACK
        translate_mod.PACK = root
        try:
            with self.assertRaises(SystemExit) as ctx:
                translate_mod._assert_vocab_has_target()
        finally:
            translate_mod.PACK = saved
        self.assertIn(">>pob<<", str(ctx.exception))

    def test_output_tag_rejected(self):
        sp = FakeSP(pieces=["a"], decode_text=">>por<< something")
        with self.assertRaises(SystemExit) as ctx:
            translate_mod._translate_segment(FakeTranslator(), sp, sp, "hello")
        self.assertIn("output", str(ctx.exception).lower())

    def test_decode_uses_target_processor(self):
        # The source and target processors decode differently; the output must
        # come from the TARGET processor, never the source one.
        src = FakeSP(pieces=["p"], decode_text="SOURCE-DECODE")
        tgt = FakeSP(pieces=["p"], decode_text="TARGET-DECODE")
        out = translate_mod._translate_segment(FakeTranslator(), src, tgt, "hello")
        self.assertEqual(out, "TARGET-DECODE")

    def test_max_decoding_length_passed(self):
        t = FakeTranslator()
        sp = FakeSP(pieces=["p"])
        translate_mod._translate_batch(t, sp, sp, ["a"])
        self.assertEqual(t.calls[0][3], translate_mod.MODEL_TOKEN_CEILING)
        self.assertEqual(t.calls[0][1], 4)   # beam_size
        self.assertEqual(t.calls[0][2], 0)   # max_input_length

    def test_truncation_fails_closed(self):
        # A result that reaches the token ceiling is treated as truncated.
        t = FakeTranslator(tokens=["x"] * translate_mod.MODEL_TOKEN_CEILING)
        sp = FakeSP(pieces=["p"])
        with self.assertRaises(SystemExit) as ctx:
            translate_mod._translate_segment(t, sp, sp, "hello")
        self.assertIn("truncat", str(ctx.exception).lower())

    def test_502_accept_at_500_reject_at_501(self):
        sp500 = FakeSP(pieces=["p"] * 500)
        out = translate_mod._translate_segment(FakeTranslator(), sp500, sp500, "hello")
        self.assertEqual(out, "reunião sexta nove")
        sp501 = FakeSP(pieces=["p"] * 501)
        with self.assertRaises(SystemExit) as ctx:
            translate_mod._translate_segment(FakeTranslator(), sp501, sp501, "hello")
        self.assertIn("cap", str(ctx.exception).lower())

    def test_over_512_rejected(self):
        # Raise the source cap so _encode passes; the separate 512 ceiling fires.
        with unittest.mock.patch.object(translate_mod, "SOURCE_PIECE_CAP", 600):
            sp511 = FakeSP(pieces=["p"] * 511)  # final = 1 + 511 + 1 = 513
            with self.assertRaises(SystemExit) as ctx:
                translate_mod._translate_segment(FakeTranslator(), sp511, sp511, "hello")
            self.assertIn("ceiling", str(ctx.exception).lower())
            sp510 = FakeSP(pieces=["p"] * 510)  # final = 512 -> accept
            self.assertEqual(
                translate_mod._translate_segment(FakeTranslator(), sp510, sp510, "hello"),
                "reunião sexta nove")

    def test_batch_size_bound(self):
        segments = [f"s{i}" for i in range(100)]
        sizes = [len(b) for b in translate_mod._batches(segments)]
        self.assertTrue(all(s <= translate_mod.BATCH_MAX for s in sizes))
        self.assertEqual(sum(sizes), 100)
        self.assertEqual(translate_mod.BATCH_MAX, 32)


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
        translate_mod.PACK = self.pack
        translate_mod.WHEELS = self.pack / "wheels"
        self.addCleanup(self._restore)

    def _restore(self):
        translate_mod.PACK = Path(translate_mod.__file__).resolve().parent.parent
        translate_mod.WHEELS = translate_mod.PACK / "wheels"

    def test_unsafe_member_rejected(self):
        with tempfile.TemporaryDirectory() as dest:
            with self.assertRaises(SystemExit) as ctx:
                translate_mod.unzip_wheels(
                    "x86_64", "cp311", Path(dest),
                    [{"filename": "evil.whl", "arch": "x86_64", "python": "cp311"}])
        self.assertIn("unsafe path", str(ctx.exception).lower())


class TestNoNetwork(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)

    def test_verify_makes_no_network_calls(self):
        def guard(*a, **k):
            raise AssertionError("network access attempted")

        saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        try:
            with unittest.mock.patch.object(socket, "socket", guard):
                with contextlib.redirect_stdout(io.StringIO()):
                    translate_mod.verify_pack()
        finally:
            (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = saved


class TestRehearsalScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.docker_log = self.root / "docker.log"
        stub = self.bin / "docker"
        stub.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$DOCKER_LOG"\n'
            'if [[ "$1" == run ]]; then exit "${DOCKER_EXIT:-0}"; fi\nexit 0\n',
            encoding="utf-8")
        stub.chmod(0o755)
        self.script = TP / "rehearse-translation.sh"
        self.pack = self.root / "pack"
        self.pack.mkdir()
        (self.pack / "SHA256SUMS").write_text("", encoding="utf-8")
        self.kit = self.root / "kit"
        self.samples = self.kit / "samples"
        self.samples.mkdir(parents=True)
        (self.samples / "REFERENCES.txt").write_text(
            "EN: The meeting is on Friday at nine.\nPT: A reunião é sexta às nove.\n",
            encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  REFERENCES.txt\n",
            encoding="utf-8")
        self.caller = self.root / "caller"
        self.caller.mkdir()

    def _env(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env["DOCKER_LOG"] = str(self.docker_log)
        return env

    def _run(self, args, docker_exit=None):
        env = self._env()
        if docker_exit is not None:
            env["DOCKER_EXIT"] = str(docker_exit)
        return subprocess.run(["bash", str(self.script)] + args, cwd=str(self.caller),
                              env=env, capture_output=True, text=True)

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
        self.assertIn("--en-line", line)
        self.assertIn("--expect-pt", line)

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
        self.assertIn(f"source={self.samples.resolve()}", line)
        self.assertNotIn(f"source={link}", line)

    def test_missing_samples_fails_before_docker(self):
        badkit = self.root / "badkit"
        badkit.mkdir()
        res = self._run(["--pack", str(self.pack), "--kit", str(badkit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_missing_en_line_fails_before_docker(self):
        (self.samples / "REFERENCES.txt").write_text("PT: só português.\n", encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  REFERENCES.txt\n",
            encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_missing_references_row_fails_before_docker(self):
        # A SHA256SUMS that verifies some OTHER sample but has no REFERENCES.txt
        # row must fail before docker (the references would be unverified).
        (self.samples / "OTHER.txt").write_text("x", encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes(b'x')}  OTHER.txt\n", encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_comment_references_row_fails_before_docker(self):
        # A "# REFERENCES.txt" comment plus a valid OTHER.txt row passes
        # `sha256sum --strict -c` (comments are ignored) but must NOT satisfy the
        # REFERENCES.txt pin: the rehearsal must fail before docker.
        (self.samples / "OTHER.txt").write_text("x", encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"# REFERENCES.txt\n"
            f"{sha256_bytes(b'x')}  OTHER.txt\n", encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_real_references_row_proceeds_to_docker(self):
        # A genuine 64-hex REFERENCES.txt checksum row lets the rehearsal proceed.
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertEqual(res.returncode, 0, res.stderr)
        self._assert_mounts(self._run_line())

    def test_samples_prefixed_references_row_fails_before_docker(self):
        # `sha256sum --strict -c` runs FROM the samples dir, so a valid row's
        # filename field is exactly REFERENCES.txt with no directory prefix. A
        # "samples/REFERENCES.txt" row would verify samples/samples/REFERENCES.txt
        # (a different file) and must be rejected before docker. Create that
        # nested file with the matching digest so `sha256sum --strict -c` PASSES
        # and the REFERENCES.txt regex gate (not an early checksum failure) is
        # what rejects the run.
        (self.samples / "OTHER.txt").write_text("x", encoding="utf-8")
        nested = self.samples / "samples"
        nested.mkdir()
        (nested / "REFERENCES.txt").write_bytes(
            (self.samples / "REFERENCES.txt").read_bytes())
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  samples/REFERENCES.txt\n"
            f"{sha256_bytes(b'x')}  OTHER.txt\n", encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_trailing_space_references_row_fails_before_docker(self):
        # A trailing space after the filename field must NOT satisfy the pin (the
        # regex requires the name field to be exactly REFERENCES.txt at EOL).
        # Create a file literally named "REFERENCES.txt " with the matching
        # digest so `sha256sum --strict -c` PASSES and the regex gate (not an
        # early checksum failure) is what rejects the run.
        (self.samples / "OTHER.txt").write_text("x", encoding="utf-8")
        trailing = self.samples / "REFERENCES.txt "
        trailing.write_bytes((self.samples / "REFERENCES.txt").read_bytes())
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  REFERENCES.txt \n"
            f"{sha256_bytes(b'x')}  OTHER.txt\n", encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_duplicate_en_line_fails_before_docker(self):
        (self.samples / "REFERENCES.txt").write_text(
            "EN: one.\nEN: two.\n", encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  REFERENCES.txt\n",
            encoding="utf-8")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._run_line(), None)

    def test_container_nonzero_propagated(self):
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)], docker_exit=3)
        self.assertEqual(res.returncode, 3, res.stderr)
        self._assert_mounts(self._run_line())

    def test_arm64_not_run_exit_zero(self):
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit), "--platform", "arm64"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("NOT-RUN", res.stdout)
        self.assertEqual(self._run_line(), None)


class TestManifestCandidates(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_manifest_validates(self):
        artifacts = usb_manifest.validate_manifest(self.data)
        self.assertEqual(len(artifacts), 7)

    def test_translation_candidates_lock_fields_null(self):
        cands = {c["id"]: c for c in usb_manifest.candidates(self.data)}
        for cid in ("opus-mt-tc-big-en-pt", "opus-mt-en-pt-ct2-int8-gow-solucoes"):
            self.assertIn(cid, cands)
            self.assertIsNone(cands[cid]["revision"])
            self.assertIsNone(cands[cid]["sha256"])
            self.assertIsNone(cands[cid]["bytes"])

    def test_gow_research_only(self):
        cands = {c["id"]: c for c in usb_manifest.candidates(self.data)}
        gow = cands["opus-mt-en-pt-ct2-int8-gow-solucoes"]
        self.assertEqual(gow["status"], "research-only")
        self.assertEqual(gow["role"], "translation")
        self.assertEqual(gow["base_repo"], "Helsinki-NLP/opus-mt-tc-big-en-pt")

    def test_v2_rows_and_totals_unchanged(self):
        rows = usb_manifest.load_v2_rows(MANIFEST)
        self.assertEqual(len(rows), 8)


class TestRequirementsPlacement(unittest.TestCase):
    """B1: requirements.txt must land in the dir mounted at /wheels."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_source = self.root / "cache-source"; self.cache_source.mkdir()
        self.cache_build = self.root / "cache-build"; self.cache_build.mkdir()
        self.convert_tmp = self.root / "ct"
        self.wheel_bytes = b"fake-build-wheel"
        self.lock = {
            "source_files": [
                {"name": n, "bytes": 1, "lfs": True, "sha256": sha256_bytes(b"x")}
                for n in build_mod.SOURCE_INPUTS],
            "converter": {"image": "python:3.12-slim@sha256:" + "a" * 64, "build_wheels": [{
                "filename": "ctranslate2-4.0.0-cp312.whl",
                "url": "https://example.invalid/ctranslate2-4.0.0-cp312.whl",
                "bytes": len(self.wheel_bytes), "sha256": sha256_bytes(self.wheel_bytes)}]},
        }
        for n in build_mod.SOURCE_INPUTS:
            (self.cache_source / n).write_bytes(b"x")
        (self.cache_build / "ctranslate2-4.0.0-cp312.whl").write_bytes(self.wheel_bytes)

    def test_requirements_in_mounted_build_wheels(self):
        in_dir, out_dir, build_dir = build_mod._build_convert_tmp(
            self.lock, self.convert_tmp, self.cache_source, self.cache_build)
        build_mod._write_requirements(self.lock, build_dir)
        req = build_dir / "requirements.txt"
        self.assertTrue(req.is_file())
        # The mounted build-wheels dir carries both the wheel and requirements.
        self.assertEqual({p.name for p in build_dir.iterdir()},
                         {"ctranslate2-4.0.0-cp312.whl", "requirements.txt"})
        text = req.read_text(encoding="utf-8")
        self.assertIn("file:///wheels/ctranslate2-4.0.0-cp312.whl", text)
        self.assertIn("--hash=sha256:" + sha256_bytes(self.wheel_bytes), text)
        # The argv references the requirements file inside /wheels.
        argv = build_mod._convert_argv(
            self.lock, in_dir, out_dir, build_dir)
        self.assertIn("-r /wheels/requirements.txt", " ".join(argv))


class TestRuntimeAndBuildWheels(unittest.TestCase):
    """B2: runtime wheels published per target; build wheels fetched+verified."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pack = self.root / "staging" / build_mod.PACK_NAME
        self.wheel_bytes = b"runtime-wheel-bytes"
        self.build_bytes = b"build-wheel-bytes"
        self.lock = {
            "files": [],
            "wheels": [{
                "package": "ctranslate2", "version": "4.0.0",
                "filename": "ctranslate2-4.0.0-cp311.whl", "arch": "x86_64", "python": "cp311",
                "url": "https://example.invalid/ctranslate2-4.0.0-cp311.whl",
                "bytes": len(self.wheel_bytes), "sha256": sha256_bytes(self.wheel_bytes)}],
            "converter": {"image": "python:3.12-slim@sha256:" + "a" * 64, "build_wheels": [{
                "filename": "torch-2.0.0+cpu-cp312.whl",
                "url": "https://example.invalid/torch-2.0.0+cpu-cp312.whl",
                "bytes": len(self.build_bytes), "sha256": sha256_bytes(self.build_bytes)}]},
        }

    def test_runtime_wheel_published_and_verifies(self):
        calls = []

        def fake_fetch(url, dest, exp_bytes, exp_hash, kind):
            calls.append((url, Path(dest)))
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(self.wheel_bytes)
            return exp_hash

        with unittest.mock.patch.object(build_mod, "fetch_file", fake_fetch):
            build_mod._publish_runtime_wheels(self.lock, self.pack)
        target = self.pack / "wheels" / "x86_64" / "cp311" / "ctranslate2-4.0.0-cp311.whl"
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), self.wheel_bytes)
        self.assertEqual(len(calls), 1)
        # The published path is a canonical locked path and verifies.
        self.assertIn("wheels/x86_64/cp311/ctranslate2-4.0.0-cp311.whl",
                      build_mod.locked_paths(self.lock))

    def test_empty_runtime_wheel_set_ok(self):
        # A pinned build with wheels:[] must succeed with an empty set.
        build_mod._publish_runtime_wheels({"wheels": []}, self.pack)
        self.assertFalse((self.pack / "wheels").exists())

    def test_build_wheels_fetched_and_verified(self):
        calls = []

        def fake_fetch(url, dest, exp_bytes, exp_hash, kind):
            calls.append((url, Path(dest), exp_bytes, exp_hash, kind))
            Path(dest).parent.mkdir(parents=True, exist_ok=True)
            Path(dest).write_bytes(self.build_bytes)
            return exp_hash

        cache_build = self.root / "cache-build"
        with unittest.mock.patch.object(build_mod, "fetch_file", fake_fetch):
            build_mod._stage_build_wheels(self.lock, cache_build)
        dest = cache_build / "torch-2.0.0+cpu-cp312.whl"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes(), self.build_bytes)
        self.assertEqual(calls[0][2], len(self.build_bytes))
        self.assertEqual(calls[0][3], sha256_bytes(self.build_bytes))
        self.assertEqual(calls[0][4], "sha256")


class TestReferencePreconditions(unittest.TestCase):
    """Should-fix: --reference-convert fails fast before any download/docker."""

    def _lock(self):
        return {
            "converter": {"image": "python:3.12-slim@sha256:" + "a" * 64},
            "source_files": [
                {"name": n, "bytes": 1, "lfs": True, "sha256": "b" * 64}
                for n in build_mod.SOURCE_INPUTS],
            "files": [{"name": n, "role": "model", "bytes": None, "digest": None}
                      for n in build_mod.GENERATED_OUTPUTS]
                     + [{"name": "source.spm", "role": "source_spm", "from_source": "source.spm"},
                        {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"}],
        }

    def test_all_pins_present_ok(self):
        build_mod._check_reference_preconditions(self._lock())  # no raise

    def test_unpinned_image_fails(self):
        lock = self._lock(); lock["converter"]["image"] = "python:3.12-slim"
        with self.assertRaises(SystemExit) as ctx:
            build_mod._check_reference_preconditions(lock)
        self.assertIn("converter.image", str(ctx.exception))

    def test_missing_source_pin_fails(self):
        lock = self._lock()
        lock["source_files"] = [e for e in lock["source_files"] if e["name"] != "vocab.json"]
        with self.assertRaises(SystemExit) as ctx:
            build_mod._check_reference_preconditions(lock)
        self.assertIn("vocab.json", str(ctx.exception))

    def test_reference_convert_fails_before_stage(self):
        # No download/docker: the precondition check raises before _stage_source_inputs.
        lock = self._lock(); lock["converter"]["image"] = None
        with unittest.mock.patch.object(build_mod, "_stage_source_inputs",
                                         side_effect=AssertionError("staged too early")):
            with self.assertRaises(SystemExit):
                build_mod.reference_convert(None, lock, Path("/x"), Path("/y"))


class TestConvertOutputsDrive(unittest.TestCase):
    """Test gaps: model.bin != lock, and nonzero convert exit moves nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.staging = self.root / "staging"; self.staging.mkdir()
        self.pack = self.staging / build_mod.PACK_NAME
        self.cache_source = self.root / "cache-source"; self.cache_source.mkdir()
        self.model_bytes = b"converted-model"
        self.lock = {
            "files": [
                {"name": "model.bin", "role": "model", "bytes": len(self.model_bytes),
                 "digest_kind": "sha256", "digest": sha256_bytes(self.model_bytes)},
                {"name": "config.json", "role": "model", "bytes": 3,
                 "digest_kind": "sha256", "digest": sha256_bytes(b"cfg")},
                {"name": "shared_vocabulary.json", "role": "model", "bytes": 4,
                 "digest_kind": "sha256", "digest": sha256_bytes(b"voca")},
                {"name": "source.spm", "role": "source_spm", "from_source": "source.spm"},
                {"name": "target.spm", "role": "target_spm", "from_source": "target.spm"},
            ],
            "source_files": [
                {"name": n, "bytes": 1, "lfs": True, "sha256": sha256_bytes(b"x")}
                for n in build_mod.SOURCE_INPUTS],
            "wheels": [],
            "converter": {"image": "x@sha256:" + "a" * 64, "build_wheels": []},
        }
        for n in build_mod.SOURCE_INPUTS:
            (self.cache_source / n).write_bytes(b"x")
        self._saved = (build_mod._stage_source_inputs, build_mod._stage_build_wheels,
                       build_mod._publish_runtime_wheels, build_mod._write_requirements,
                       build_mod._build_convert_tmp, build_mod._run_convert,
                       build_mod._collect_outputs)
        self.addCleanup(self._restore)

    def _restore(self):
        (build_mod._stage_source_inputs, build_mod._stage_build_wheels,
         build_mod._publish_runtime_wheels, build_mod._write_requirements,
         build_mod._build_convert_tmp, build_mod._run_convert,
         build_mod._collect_outputs) = self._saved

    def _drive(self, model_bytes, run_exit=0):
        ct2 = self.root / "ct2"; ct2.mkdir(exist_ok=True)
        (ct2 / "model.bin").write_bytes(model_bytes)
        (ct2 / "config.json").write_bytes(b"cfg")
        (ct2 / "shared_vocabulary.json").write_bytes(b"voca")
        (ct2 / "source.spm").write_bytes(b"x")
        (ct2 / "target.spm").write_bytes(b"x")

        def fake_tmp(lock, convert_tmp, cache_source, cache_build):
            d = convert_tmp / "build-wheels"; d.mkdir(parents=True, exist_ok=True)
            return convert_tmp / "in", convert_tmp / "out", d

        class R:
            returncode = run_exit

        with unittest.mock.patch.object(build_mod, "_stage_source_inputs", lambda *a: None), \
                unittest.mock.patch.object(build_mod, "_stage_build_wheels", lambda *a: None), \
                unittest.mock.patch.object(build_mod, "_publish_runtime_wheels", lambda *a: None), \
                unittest.mock.patch.object(build_mod, "_write_requirements", lambda *a: None), \
                unittest.mock.patch.object(build_mod, "_build_convert_tmp", fake_tmp), \
                unittest.mock.patch.object(build_mod.subprocess, "run", lambda *a, **k: R()), \
                unittest.mock.patch.object(build_mod, "_collect_outputs", lambda *a: ct2):
            build_mod.convert(None, self.lock, self.pack, self.staging)

    def test_model_bin_differs_from_lock_fails(self):
        with self.assertRaises(SystemExit) as ctx:
            self._drive(b"tampered-model")
        self.assertIn("does not match", str(ctx.exception))
        self.assertFalse((self.pack / "model" / "model.bin").exists())

    def test_nonzero_exit_fails_nothing_moved(self):
        with self.assertRaises(SystemExit) as ctx:
            self._drive(self.model_bytes, run_exit=7)
        self.assertIn("exited 7", str(ctx.exception))
        self.assertFalse((self.pack / "model").exists())
        # The per-run convert tmp is cleaned up even on failure.
        self.assertFalse((self.staging / ".convert-tmp").exists())


class TestNonLfsSpm(unittest.TestCase):
    """B4: a non-LFS source.spm/target.spm uses git_blob_sha1 in the inventory."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        # Make source.spm non-LFS (git blob) and rebuild lock + PACK.json.
        data = self.fx.spm_bytes["source.spm"]
        for e in self.fx.lock["source_files"]:
            if e["name"] == "source.spm":
                e["lfs"] = False
                e["sha256"] = None
                e["git_blob_sha1"] = git_blob_sha1_bytes(data)
        rows = build_mod.canonical_inventory(self.fx.lock)
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["files"] = rows
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n",
                                                encoding="utf-8")
        self.fx._write_sums()
        self._saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = self._saved

    def test_row_uses_git_blob_sha1(self):
        row = next(r for r in build_mod.canonical_inventory(self.fx.lock)
                   if r["name"] == "source.spm")
        self.assertEqual(row["digest_kind"], "git_blob_sha1")
        self.assertEqual(row["digest"], git_blob_sha1_bytes(self.fx.spm_bytes["source.spm"]))

    def test_both_verifiers_accept(self):
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(self.fx.pack, self.fx.lock)
            translate_mod.verify_pack()


class TestRunnerParityChecks(unittest.TestCase):
    """B5d: the runner rejects role-missing, wrong role, duplicate row, mapping."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fx = PackFixture(self.tmp.name)
        self.lock = self.fx.lock
        self._saved = (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR)
        translate_mod.PACK = self.fx.pack
        translate_mod.WHEELS = self.fx.pack / "wheels"
        translate_mod.MODEL_DIR = self.fx.pack / "model"
        self.addCleanup(self._restore)

    def _restore(self):
        (translate_mod.PACK, translate_mod.WHEELS, translate_mod.MODEL_DIR) = self._saved

    def _rewrite(self, files):
        pack_json = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))
        pack_json["files"] = files
        (self.fx.pack / "PACK.json").write_text(json.dumps(pack_json, indent=2) + "\n",
                                                encoding="utf-8")
        self.fx._write_sums()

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
                translate_mod.verify_pack()
            return True
        except SystemExit:
            return False

    def _both_reject(self):
        self.assertFalse(self._builder_ok())
        self.assertFalse(self._runner_ok())

    def test_role_missing_both_reject(self):
        files = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))["files"]
        for row in files:
            row.pop("role", None)
        self._rewrite(files)
        self._both_reject()

    def test_role_wrong_both_reject(self):
        files = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))["files"]
        for row in files:
            if row["name"] == "target.spm":
                row["role"] = "model"
        self._rewrite(files)
        self._both_reject()

    def test_duplicate_row_both_reject(self):
        files = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))["files"]
        files.append(dict(files[0]))
        self._rewrite(files)
        self._both_reject()

    def test_mapping_mismatch_both_reject(self):
        files = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))["files"]
        for row in files:
            if row["name"] == "source.spm":
                row["role"] = "target_spm"
        self._rewrite(files)
        self._both_reject()

    def test_non_dict_files_row_both_reject(self):
        # A files[] row that is a JSON array (not an object) must fail closed in
        # BOTH verifiers before any .get() is called on it.
        files = json.loads((self.fx.pack / "PACK.json").read_text(encoding="utf-8"))["files"]
        files.append(["not", "a", "dict"])
        self._rewrite(files)
        self._both_reject()


class TestRehearsalScriptExtra(unittest.TestCase):
    """B6 + should-fix: unknown platform exits 2; empty EN: rejected pre-docker."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"; self.bin.mkdir()
        self.docker_log = self.root / "docker.log"
        stub = self.bin / "docker"
        stub.write_text(
            '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$DOCKER_LOG"\n'
            'if [[ "$1" == run ]]; then exit "${DOCKER_EXIT:-0}"; fi\nexit 0\n',
            encoding="utf-8")
        stub.chmod(0o755)
        self.script = TP / "rehearse-translation.sh"
        self.pack = self.root / "pack"; self.pack.mkdir()
        (self.pack / "SHA256SUMS").write_text("", encoding="utf-8")
        self.kit = self.root / "kit"
        self.samples = self.kit / "samples"; self.samples.mkdir(parents=True)
        self._write_refs("EN: The meeting is on Friday at nine.\n")
        self.caller = self.root / "caller"; self.caller.mkdir()

    def _write_refs(self, text):
        (self.samples / "REFERENCES.txt").write_text(text, encoding="utf-8")
        (self.samples / "SHA256SUMS").write_text(
            f"{sha256_bytes((self.samples / 'REFERENCES.txt').read_bytes())}  REFERENCES.txt\n",
            encoding="utf-8")

    def _env(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env["DOCKER_LOG"] = str(self.docker_log)
        return env

    def _run(self, args):
        return subprocess.run(["bash", str(self.script)] + args, cwd=str(self.caller),
                              env=self._env(), capture_output=True, text=True)

    def _docker_called(self):
        return self.docker_log.exists() and "run " in self.docker_log.read_text(encoding="utf-8")

    def test_unknown_platform_exit_2_no_docker(self):
        for plat in ("foo", "x86_64"):
            with self.subTest(plat=plat):
                if self.docker_log.exists():
                    self.docker_log.unlink()
                res = self._run(["--pack", str(self.pack), "--kit", str(self.kit),
                                 "--platform", plat])
                self.assertEqual(res.returncode, 2, res.stderr)
                self.assertFalse(self._docker_called())

    def test_empty_en_line_rejected_before_docker(self):
        self._write_refs("EN:   \n")
        res = self._run(["--pack", str(self.pack), "--kit", str(self.kit)])
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(self._docker_called())


class TestRunnerBatchBound(unittest.TestCase):
    """Should-fix: translate in bounded batches with beam_size=4, max_input_length=0."""

    def test_translate_batch_calls_once_per_batch(self):
        calls = []

        class T:
            def translate_batch(self, finals, beam_size=None, max_input_length=None,
                                max_decoding_length=None):
                calls.append((len(finals), beam_size, max_input_length, max_decoding_length))
                return [FakeResult(["reunião"]) for _ in finals]

        sp = FakeSP(pieces=["p"])
        out = translate_mod._translate_batch(T(), sp, sp, ["a", "b", "c"])
        self.assertEqual(len(out), 3)
        self.assertEqual(calls, [(3, 4, 0, translate_mod.MODEL_TOKEN_CEILING)])

    def test_translate_text_batches_32(self):
        # 70 segments -> batches of 32,32,6; each batch one translate_batch call.
        import types
        sizes = []

        class T:
            def translate_batch(self, finals, beam_size=None, max_input_length=None,
                                max_decoding_length=None):
                sizes.append(len(finals))
                return [FakeResult(["ok"]) for _ in finals]

        sp = FakeSP(pieces=["p"])
        sp.Load = lambda *a, **k: None
        fake_ct2 = types.SimpleNamespace(Translator=lambda *a, **k: T())
        fake_sp_mod = types.SimpleNamespace(SentencePieceProcessor=lambda: sp)
        with unittest.mock.patch.object(translate_mod, "_assert_vocab_has_target", lambda: None), \
                unittest.mock.patch.dict("sys.modules",
                                         {"ctranslate2": fake_ct2, "sentencepiece": fake_sp_mod}), \
                unittest.mock.patch.object(translate_mod, "_split_segments",
                                           lambda text: [f"s{i}" for i in range(70)]):
            out = translate_mod.translate_text("x", 1)
        self.assertEqual(sizes, [32, 32, 6])
        self.assertEqual(len(out), 70)


class TestExpectPtKeywords(unittest.TestCase):
    """--expect-pt must exit nonzero when PT keywords are missing, zero when present."""

    def _run_main(self, outputs):
        argv = ["translate.py", "--text", "hello", "--expect-pt"]
        fake_outputs = list(outputs)

        def fake_translate(text, threads):
            return fake_outputs

        buf = io.StringIO()
        with unittest.mock.patch.object(translate_mod, "verify_pack", lambda: 10), \
                unittest.mock.patch.object(translate_mod, "target_dir",
                                           lambda: ("x86_64", "cp311")), \
                unittest.mock.patch.object(translate_mod, "load_pack_json",
                                           lambda path: {"wheels": []}), \
                unittest.mock.patch.object(translate_mod, "unzip_wheels",
                                           lambda arch, py, dest, wheels: None), \
                unittest.mock.patch.object(translate_mod, "translate_text", fake_translate), \
                unittest.mock.patch.object(translate_mod.sys, "argv", argv), \
                contextlib.redirect_stdout(buf):
            rc = translate_mod.main()
        return rc, buf.getvalue()

    def test_missing_keyword_fails(self):
        # Output lacks "nove": expect a nonzero exit and a FAIL verdict.
        for outputs in (["reunião sexta"], ["reunião", "sexta"], ["foo bar"]):
            with self.subTest(outputs=outputs):
                rc, out = self._run_main(outputs)
                self.assertNotEqual(rc, 0)
                self.assertIn("FAIL", out)
                self.assertNotIn("PASS", out)

    def test_all_keywords_pass(self):
        # All three keywords present (across lines): expect zero exit and PASS.
        rc, out = self._run_main(["reunião", "sexta nove"])
        self.assertEqual(rc, 0)
        self.assertIn("PASS", out)


class TestFetchFilePartCleanup(unittest.TestCase):
    """A size-match but digest-MISMATCH must discard the rejected .part file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.dest = self.root / "file.bin"

    def _run(self, kind, expected_bytes, expected_hash, payload):
        def fake_download(url, partial):
            Path(partial).write_bytes(payload)

        with unittest.mock.patch.object(build_mod, "download", fake_download):
            with self.assertRaises(SystemExit):
                build_mod.fetch_file("https://example.invalid/x", self.dest,
                                     expected_bytes, expected_hash, kind)

    def test_sha256_mismatch_discards_part(self):
        # Same size, wrong digest -> .part removed, dest absent.
        self._run("sha256", 10, sha256_bytes(b"Y" * 10), b"X" * 10)
        self.assertFalse(self.dest.with_name(self.dest.name + ".part").exists())
        self.assertFalse(self.dest.exists())

    def test_gitblob_mismatch_discards_part(self):
        self._run("gitblob", 10, git_blob_sha1_bytes(b"Y" * 10), b"X" * 10)
        self.assertFalse(self.dest.with_name(self.dest.name + ".part").exists())
        self.assertFalse(self.dest.exists())


class TestSwapRecovery(unittest.TestCase):
    """Blocker 2: an interrupted swap self-heals; the prior pack is never stranded."""

    def _run_build(self, staging, lock, fx, free=10 ** 12):
        args = build_mod.argparse.Namespace(
            staging=str(staging), dry_run=False, verify_only=False, yes=True,
            reference_convert=False)

        def fake_convert(args, lock, pack, staging):
            model_dir = pack / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            for name, data in fx.model_bytes.items():
                (model_dir / name).write_bytes(data)
            for name, data in fx.spm_bytes.items():
                (model_dir / name).write_bytes(data)
            wheel_dir = pack / "wheels" / "x86_64" / "cp311"
            wheel_dir.mkdir(parents=True, exist_ok=True)
            (wheel_dir / fx.lock["wheels"][0]["filename"]).write_bytes(fx.wheel_bytes)
            cache_source = pack.parent / ".opus-mt-cache" / "source"
            cache_source.mkdir(parents=True, exist_ok=True)
            (cache_source / "README.md").write_text("upstream\n", encoding="utf-8")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch.object(build_mod, "load_lock", lambda: lock), \
                    unittest.mock.patch.object(build_mod, "convert", fake_convert), \
                    unittest.mock.patch.object(
                        build_mod.shutil, "disk_usage",
                        lambda p: type("D", (), {"free": free})()), \
                    unittest.mock.patch.object(build_mod.os, "geteuid", lambda: 1):
                build_mod.build(args)
        return buf.getvalue()

    def _no_leftovers(self, staging):
        self.assertEqual(build_mod._leftover_backups(staging), [])

    def test_interrupted_swap_then_new_run_restores_prior_pack(self):
        # Simulate an interruption after pack->backup but before temp->pack: the
        # prior pack sits under a .bak-<pid> sibling and pack/ is missing. A new
        # run's startup recovery must restore it (no stranding) and then publish.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(staging)  # a valid prior pack at staging/PACK_NAME
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        backup = staging / f".{build_mod.PACK_NAME}.bak-99999"
        os.replace(pack, backup)
        self.assertFalse(pack.exists())
        out = self._run_build(staging, lock, fx)
        self.assertIn("Published", out)
        self.assertTrue(pack.is_dir())
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        self._no_leftovers(staging)

    def test_clean_build_with_prior_pack_swaps_and_verifies(self):
        # A clean build over an existing valid pack swaps in the new pack and
        # verifies, leaving no temp/backup siblings behind.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(staging)
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        out = self._run_build(staging, lock, fx)
        self.assertIn("Published", out)
        self.assertTrue(pack.is_dir())
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        self._no_leftovers(staging)

    def test_leftover_backup_with_pack_present_is_dropped(self):
        # If pack/ already exists the swap completed; a stale leftover backup is
        # removed, not restored over the fresh pack.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(staging)
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        stale = staging / f".{build_mod.PACK_NAME}.bak-99999"
        stale.mkdir()
        (stale / "junk.bin").write_bytes(b"junk")
        build_mod._recover_leftover_backup(pack, staging)
        self.assertTrue(pack.is_dir())
        self.assertFalse(stale.exists())
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        self._no_leftovers(staging)

    def test_leftover_backup_recovers_even_below_space_threshold(self):
        # An interrupted swap leaves BOTH the .bak-<pid> backup and the temp pack
        # on disk; that can push free space under the build threshold. Recovery
        # must run BEFORE the space gate, so the prior pack is restored (not
        # stranded) even when the run then fails on low space. Before the fix the
        # space gate ran first and fail()ed before recovery, stranding the pack.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        staging = Path(tmp.name) / "staging"
        staging.mkdir()
        fx = PackFixture(staging)
        lock = fx.lock
        pack = staging / build_mod.PACK_NAME
        backup = staging / f".{build_mod.PACK_NAME}.bak-99999"
        os.replace(pack, backup)
        self.assertFalse(pack.exists())
        # free below the ~6 GB threshold (need >= 5 GB slack alone): the run must
        # still fail on space, but ONLY after the prior pack has been recovered.
        with self.assertRaises(SystemExit) as ctx:
            self._run_build(staging, lock, fx, free=1)
        self.assertIn("low free space", str(ctx.exception))
        # Recovery preceded the gate: the prior pack is restored and verified.
        self.assertTrue(pack.is_dir())
        with contextlib.redirect_stdout(io.StringIO()):
            build_mod.verify_pack(pack, lock)
        self._no_leftovers(staging)


if __name__ == "__main__":
    unittest.main()