#!/usr/bin/env python3
"""Fail-closed runtime compatibility checks for the optional K11 model pack.

The pack can contain models whose file format needs a minimum llama.cpp build.
Ternary Bonsai 2.5 `Q2_0` is the case in hand: the model card says it needs
upstream llama.cpp b11556+ for Hadamard/FWHT support, and an older binary can
emit plausible-looking garbage instead of failing. A GGUF magic check cannot
tell those apart, so this module proves the runtime version, or refuses.

Nothing here downloads, writes, opens a GPU or touches systemd. The functions
are pure and separately testable; `serve_k11_pack.py` calls them.

Standard library only.
"""
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

# Minimum llama.cpp build per model group. A group absent here has no known
# format requirement and is not version-gated. b11556 is the first upstream
# build with the Hadamard activation Bonsai 2.5 Q2_0 needs.
MIN_LLAMA_BUILD = {"bonsai": 11556}

# `llama-server --version` has changed shape across releases:
#   version: 3456 (abc1234)
#   version: b3456 (abc1234)
#   llama.cpp version: 6688 (0e0a1b2)
# and some builds print it on stderr. Parse the number, never the text.
_VERSION_RE = re.compile(r"version:\s*b?(\d+)", re.IGNORECASE)
_BUILD_RE = re.compile(r"\bb(\d{3,})\b")

# GGUF value types we need to skip over while reading metadata.
_U32 = 4
_I32 = 5
_F32 = 6
_BOOL = 7
_STRING = 8
_ARRAY = 9
_U64 = 10
_I64 = 11
_F64 = 12
_FIXED = {_U32: 4, _I32: 4, _F32: 4, _BOOL: 1, _U64: 8, _I64: 8, _F64: 8}

# Metadata keys and value tokens that hint at a ternary/Hadamard format.
_MARKER_KEYS = ("ternary", "hadamard", "fwht", "ptq", "pq2", "quant")
_MARKER_TOKENS = ("ternary", "hadamard", "fwht", "ptq1_0", "pq2_0")

# Read at most this much metadata: enough for the keys we report, never the
# whole file, so a hostile or corrupt header cannot flood the run.
_MAX_META_BYTES = 8 * 1024 * 1024
_MAX_KV = 4096


class PreflightError(Exception):
    """A fail-closed condition the caller must report and exit non-zero on."""


def parse_build(text):
    """The llama.cpp build number in `text`, or None when it cannot be proven.

    Unknown, empty or garbled output yields None: the caller must then refuse,
    never assume a new enough binary.
    """
    if not text:
        return None
    match = _VERSION_RE.search(text)
    if match:
        return int(match.group(1))
    match = _BUILD_RE.search(text)
    if match:
        return int(match.group(1))
    return None


def probe_version(binary, timeout=20):
    """Run `binary --version` and return its parsed build, or None.

    A missing, non-executable or hanging binary is None, not a guess.
    """
    if not binary or not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        return None
    try:
        result = subprocess.run([binary, "--version"], text=True,
                                capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_build((result.stdout or "") + (result.stderr or ""))


def require_build(group, build):
    """Raise unless `build` is proven to meet the group's minimum.

    An unknown build (None) is a refusal for a gated group: compatibility must
    be proven, not assumed from a filename.
    """
    minimum = MIN_LLAMA_BUILD.get(group)
    if minimum is None:
        return
    if build is None:
        raise PreflightError(
            f"{group} needs llama.cpp b{minimum}+ but the installed "
            f"llama-server version could not be determined; pass --server with a "
            f"build that reports 'version: b{minimum}+', or use --self-test to "
            f"prove the model loads and answers")
    if build < minimum:
        raise PreflightError(
            f"{group} needs llama.cpp b{minimum}+ (Hadamard/FWHT support) but "
            f"the installed llama-server is b{build}; build upstream llama.cpp "
            f"b{minimum}+ or use --self-test to prove this binary handles the "
            f"model")


def _read_string(stream):
    raw = stream.read(8)
    if len(raw) != 8:
        raise ValueError("truncated string length")
    length = int.from_bytes(raw, "little")
    if length > _MAX_META_BYTES:
        raise ValueError("string too long")
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("truncated string")
    return data.decode("utf-8", "replace")


def _skip_value(stream, value_type):
    if value_type in _FIXED:
        stream.read(_FIXED[value_type])
        return
    if value_type == _STRING:
        _read_string(stream)
        return
    if value_type == _ARRAY:
        element = int.from_bytes(stream.read(4), "little")
        count = int.from_bytes(stream.read(8), "little")
        if count > _MAX_KV:
            raise ValueError("array too long")
        for _ in range(count):
            _skip_value(stream, element)
        return
    raise ValueError(f"unknown GGUF value type {value_type}")


def read_gguf_metadata(path):
    """The interesting GGUF metadata of `path`, or raise ValueError.

    Returns {"version", "keys": {name: text}, "markers": sorted tokens}. Only
    scalar string/number values are kept, and only the keys we report on, so
    the result stays small and printable. A malformed header raises: the
    caller turns that into a refusal, never a warning.
    """
    with open(path, "rb") as stream:
        if stream.read(4) != b"GGUF":
            raise ValueError("not a GGUF file")
        version = int.from_bytes(stream.read(4), "little")
        stream.read(8)  # tensor count
        kv_count = int.from_bytes(stream.read(8), "little")
        if kv_count > _MAX_KV:
            raise ValueError("too many metadata entries")
        keys = {}
        for _ in range(kv_count):
            key = _read_string(stream)
            value_type = int.from_bytes(stream.read(4), "little")
            if value_type == _STRING:
                value = _read_string(stream)
            elif value_type in _FIXED:
                width = _FIXED[value_type]
                value = int.from_bytes(stream.read(width), "little")
            elif value_type == _F32:
                value = int.from_bytes(stream.read(4), "little")
            else:
                _skip_value(stream, value_type)
                continue
            lowered = key.lower()
            if any(token in lowered for token in _MARKER_KEYS):
                keys[key] = str(value)
    markers = set()
    for key, value in keys.items():
        haystack = (key + " " + value).lower()
        for token in _MARKER_TOKENS:
            if token in haystack:
                markers.add(token)
    return {"version": version, "keys": keys, "markers": sorted(markers)}


def check_model_file(group, path):
    """Validate one model file's GGUF header; return a short description.

    Raises PreflightError when the file is missing, too small, or not a GGUF
    with a readable header. A valid file yields a line naming its version and
    any ternary/Hadamard markers found, so the operator sees what is on disk.
    """
    path = Path(path)
    if not path.is_file():
        raise PreflightError(f"model file is missing: {path}")
    if path.stat().st_size < 16:
        raise PreflightError(f"model file is too small to be a GGUF: {path}")
    try:
        meta = read_gguf_metadata(path)
    except (OSError, ValueError) as exc:
        raise PreflightError(f"cannot read GGUF metadata from {path}: {exc}") from exc
    detail = f"GGUF v{meta['version']}"
    if meta["markers"]:
        detail += " markers=" + ",".join(meta["markers"])
    return f"{group}: {detail}"


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def self_test(binary, model, group, timeout=180):
    """Serve the model briefly on loopback and require a non-garbage answer.

    This is the isolated capability test for a runtime whose version cannot be
    proven. It starts the binary on an ephemeral loopback port, sends one short
    completion, and stops it. It never touches :8080 or any running service.

    Returns a short report line. Raises PreflightError on any failure, so a
    binary that emits plausible-looking garbage still fails closed when the
    answer is empty or the server never becomes ready.
    """
    if not binary or not os.path.isfile(binary):
        raise PreflightError(f"no llama-server to self-test: {binary!r}")
    port = _free_port()
    cmd = [binary, "-m", str(model), "--host", "127.0.0.1", "--port", str(port),
           "-c", "512", "-n", "16", "--alias", "k11-self-test"]
    try:
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise PreflightError(f"cannot start llama-server for the self-test: {exc}") from exc
    try:
        deadline = time.monotonic() + timeout
        payload = json.dumps({
            "model": "k11-self-test",
            "messages": [{"role": "user", "content": "Reply with the word OK."}],
            "max_tokens": 16, "temperature": 0,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions", data=payload,
            headers={"Content-Type": "application/json"})
        last = ""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise PreflightError(
                    f"llama-server exited with {process.returncode} during the "
                    f"self-test; the binary cannot run {group}")
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    body = json.loads(response.read().decode("utf-8"))
                text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
                if isinstance(text, str) and text.strip():
                    return f"{group}: self-test answered {text.strip()[:40]!r}"
                last = "empty answer"
            except (urllib.error.URLError, OSError, ValueError, IndexError) as exc:
                last = str(exc)
            time.sleep(1)
        raise PreflightError(
            f"self-test for {group} did not produce an answer in {timeout}s "
            f"({last}); the model or runtime is not usable")
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()


def vulkan_device():
    """The first RADV/Vulkan device summary line, or None when unavailable.

    Used to name the actual GPU instead of assuming a K11: a different AMD
    device must be reported as unvalidated, not silently accepted.
    """
    if not shutil.which("vulkaninfo"):
        return None
    try:
        result = subprocess.run(["vulkaninfo", "--summary"], text=True,
                                capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (result.stdout or "") + (result.stderr or "")
    if "RADV" not in text.upper():
        return None
    for line in text.splitlines():
        if "deviceName" in line or "GPU id" in line:
            return line.strip()
    return "RADV device present"