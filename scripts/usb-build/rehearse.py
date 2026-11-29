"""Real offline model inference in disposable containers; not target performance."""
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

# The container mounts the repo at /repo, so this file's parent is
# /repo/scripts/usb-build and the loader lives in /repo/scripts. Import it
# without writing bytecode into the read-only mount.
sys.dont_write_bytecode = True
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from usb_manifest import load_v2_rows  # noqa: E402


def required_models(arch, rows):
    """The LLM bundle filenames the rehearsal must find for one architecture.

    A non-STT row is an LLM bundle. The set is derived from the catalog rows
    for arch, never a hardcoded literal, so the rehearsal and the manifest
    cannot drift. Importable so a test exercises the real selection.
    """
    return {filename for _profile, _repo, filename, arch_csv in rows
            if _profile != "stt" and arch in arch_csv.split(",")}


def stt_model(arch, rows):
    """The STT (Whisper) filename the rehearsal must find for one architecture."""
    return next(filename for _profile, _repo, filename, arch_csv in rows
                if _profile == "stt" and arch in arch_csv.split(","))


def lfm_base_model(arch, rows):
    """The LFM base bundle filename for one architecture, or None.

    Derived from the catalog's ``lfm3`` row for arch, never a hardcoded
    literal, so the rehearsal and the manifest cannot drift.
    """
    return next((filename for profile, _repo, filename, arch_csv in rows
                 if profile == "lfm3" and arch in arch_csv.split(",")), None)


def lfm_adapter_model(arch, rows):
    """The LFM LoRA adapter filename for one architecture, or None.

    Derived from the catalog's ``lfm3-lora`` row for arch. A catalog that
    restricts the adapter to one architecture yields None for the other, so
    the caller never verifies or loads an adapter the kit does not ship.
    """
    return next((filename for profile, _repo, filename, arch_csv in rows
                 if profile == "lfm3-lora" and arch in arch_csv.split(",")), None)


def verify(directory, names):
    found = {}
    for line in (directory / "SHA256SUMS").read_text().splitlines():
        h, name = line.split()
        assert name in names and name not in found
        with (directory / name).open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        assert digest == h, f"checksum mismatch: {name}"
        found[name] = h
    assert set(found) == set(names)


def copied(source, dest):
    shutil.copyfile(source, dest)
    dest.chmod(0o755)
    return str(dest)


def run(args, timeout=120):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=timeout).stdout


def infer(binary, model, work, adapter=None):
    log = work / "server.log"
    start = time.monotonic()
    with log.open("w+") as f:
        proc = subprocess.Popen([binary, "-m", str(model), "--host", "127.0.0.1",
                                "--port", "18080", "-c", "8192" if "gemma" in model.name else "4096", "-ngl", "0", "-t", "2",
                                "-np", "1", "--jinja"] + (["--lora", str(adapter)] if adapter else []), stdout=f, stderr=f)
        try:
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"server exited {proc.returncode}: {log.read_text()[-3000:]}")
                try:
                    with urllib.request.urlopen("http://127.0.0.1:18080/v1/models", timeout=2) as res:
                        model_id = json.load(res)["data"][0]["id"]
                    break
                except OSError:
                    time.sleep(1)
            else:
                raise TimeoutError("model load")
            for prompt in ["Resuma em português: A reunião será sexta-feira às 9h. Três moradores confirmaram presença.",
                           "Translate to Brazilian Portuguese: The meeting is on Friday at nine."]:
                # Qwen3.5 reasoning models can spend the whole max_tokens budget in
                # reasoning_content and return an empty final answer. Disabling reasoning
                # is required for a bounded, assertable rehearsal.
                body = json.dumps({"model": model_id, "messages": [{"role":"user","content":prompt}],
                                   "max_tokens":256, "temperature":0,
                                   "reasoning_effort":"none"}).encode()
                req = urllib.request.Request("http://127.0.0.1:18080/v1/chat/completions", body,
                                             {"Content-Type":"application/json"})
                with urllib.request.urlopen(req, timeout=600) as res:
                    out = json.load(res)
                answer = out["choices"][0]["message"]
                assert answer.get("content"), f"empty answer {answer}"
                print(json.dumps({"model":model.name,"prompt":prompt,"answer":answer,
                                  "usage":out.get("usage"),"elapsed_s":round(time.monotonic()-start,2)},ensure_ascii=False),flush=True)
        finally:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main(argv=None, root=None, rows=None):
    # argv/root/rows default to the script invocation, the frozen kit and the
    # catalog loader, so the rehearsal behaves exactly as before. The test
    # passes a temporary kit and a synthetic catalog to drive the real loop.
    if argv is None:
        argv = sys.argv[1:]
    arch, mode = argv
    if root is None:
        root = pathlib.Path("/kit/portable") / arch
    # Derive the expected LLM bundles and the STT filename from the catalog rows
    # for this architecture, instead of a hardcoded set.
    if rows is None:
        rows = load_v2_rows()
    expected = required_models(arch, rows)
    stt = stt_model(arch, rows)
    # Derive the LFM base and adapter filenames from the catalog rows for this
    # architecture. A catalog that ships the adapter on one architecture only
    # yields None here for the other, so the adapter is neither verified nor
    # loaded where the kit does not contain it.
    lfm_base = lfm_base_model(arch, rows)
    lfm_adapter = lfm_adapter_model(arch, rows)
    assert {p.name for p in (root / "llm").iterdir() if p.is_dir()} >= expected
    with tempfile.TemporaryDirectory() as d:
        work = pathlib.Path(d)
        for model in sorted(expected):
            bundle = root / "llm" / model
            verify(bundle, ["llama-server", model])
            binary = copied(bundle / "llama-server", work / "llama-server")
            print(arch, model, run([binary,"--version"]).strip(),flush=True)
            if model == lfm_adapter:
                continue
            if mode == "full" or (mode == "small" and "0.8B" in model):
                infer(binary, bundle / model, work)
                if model == lfm_base and lfm_adapter in expected:
                    verify(root / "llm" / lfm_adapter, ["llama-server", lfm_adapter])
                    infer(binary, bundle / model, work, root / "llm" / lfm_adapter / lfm_adapter)
        bundle = root / "stt"
        verify(bundle, ["whisper-cli", stt])
        binary = copied(bundle / "whisper-cli", work / "whisper-cli")
        run([binary,"--help"])
        if mode != "version":
            for language in ["pt","en"]:
                start = time.monotonic()
                result = run([binary,"-m",str(bundle/stt),"-f",f"/kit/samples/sample-{language}.wav",
                              "-l",language,"-t","2"], timeout=600)
                print(json.dumps({"stt":language,"elapsed_s":round(time.monotonic()-start,2),"output":result[-2500:]},ensure_ascii=False),flush=True)
    print(f"PASS {arch} {mode}: binary/manifest checks; inspect any inference outputs for quality. Not physical target validation.",flush=True)


if __name__ == "__main__":
    main()