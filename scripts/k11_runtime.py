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
import signal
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
# and some builds print it on stderr. Only a recognized version line counts:
# a bare `b12345` token anywhere in the output is not evidence, because the
# fallback below is reached exactly when the real version line is missing.
_VERSION_RE = re.compile(r"^\s*(?:llama\.cpp\s+)?version:\s*b?(\d+)\b",
                         re.IGNORECASE | re.MULTILINE)
# A build number is bounded: a 5000-digit integer is a parse error and a
# denial of service, not a version.
_MAX_BUILD_DIGITS = 12
_MAX_VERSION_OUTPUT = 64 * 1024

# GGUF value types, including the unsigned 8/16-bit widths real files use
# (`split.no` and `split.count` are u16). Omitting 0-3 made every real model
# fail with "unknown GGUF value type".
_U8, _I8, _U16, _I16 = 0, 1, 2, 3
_U32, _I32, _F32, _BOOL = 4, 5, 6, 7
_STRING, _ARRAY = 8, 9
_U64, _I64, _F64 = 10, 11, 12
_FIXED = {_U8: 1, _I8: 1, _U16: 2, _I16: 2, _U32: 4, _I32: 4, _F32: 4,
          _BOOL: 1, _U64: 8, _I64: 8, _F64: 8}
_SUPPORTED_GGUF_VERSIONS = (2, 3)

# Metadata keys and value tokens that hint at a ternary/Hadamard format.
_MARKER_KEYS = ("ternary", "hadamard", "fwht", "ptq", "pq2", "quant")
_MARKER_TOKENS = ("ternary", "hadamard", "fwht", "ptq1_0", "pq2_0")

# A cumulative budget for the whole metadata block, plus per-value caps. A
# real tokenizer holds 150k+ tokens, so a per-array cap of a few thousand
# would reject every real model; the aggregate budget is what bounds the work.
_MAX_META_BYTES = 32 * 1024 * 1024
_MAX_KV = 4096
_MAX_ARRAY_ELEMENTS = 10_000_000
_MAX_STRING_BYTES = 16 * 1024 * 1024
# Arrays of arrays are rejected outright: they multiply the work and are not
# used by any metadata we report on.
_MAX_DEPTH = 1

# The self-test answer must be deterministic to be evidence. An old binary
# emits plausible-looking prose, so "non-empty" proves nothing.
_SELF_TEST_EXPECTED = "ok"


class PreflightError(Exception):
    """A fail-closed condition the caller must report and exit non-zero on."""


def parse_build(text):
    """The llama.cpp build number in `text`, or None when it cannot be proven.

    Only a recognized `version:` line counts. Unknown, empty, garbled or
    oversized output yields None: the caller must then refuse, never assume a
    new enough binary.
    """
    if not text or len(text) > _MAX_VERSION_OUTPUT:
        return None
    for match in _VERSION_RE.finditer(text):
        digits = match.group(1)
        if len(digits) > _MAX_BUILD_DIGITS:
            return None
        try:
            return int(digits)
        except ValueError:
            return None
    return None


def resolve_server(binary):
    """One absolute executable path, or None.

    Resolving once and reusing the result closes the gap where a bare name
    passes the file check against a local file but is then run through PATH,
    so the probed binary and the executed binary could differ.
    """
    if not binary:
        return None
    path = Path(binary).expanduser()
    if not path.is_absolute():
        found = shutil.which(binary)
        if not found:
            return None
        path = Path(found)
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    return str(resolved)


def probe_version(binary, timeout=20):
    """Run `binary --version` and return its parsed build, or None.

    A missing, non-executable, failing or hanging binary is None, not a guess.
    A non-zero exit is a refusal even when the output parses: a build that
    cannot describe itself is not evidence.
    """
    resolved = resolve_server(binary)
    if not resolved:
        return None
    try:
        result = subprocess.run([resolved, "--version"], text=True,
                                capture_output=True, timeout=timeout,
                                errors="replace")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    return parse_build((result.stdout or "") + (result.stderr or ""))


def require_build(group, build):
    """Raise unless `build` is proven to meet the group's minimum.

    An unknown build (None) is a refusal for a gated group: compatibility must
    be proven, not assumed from a filename. A proven-too-old build is also a
    refusal with no override: `--self-test` is only for an unverifiable
    version, because an old binary's plausible-looking output is exactly what
    this gate exists to catch.
    """
    minimum = MIN_LLAMA_BUILD.get(group)
    if minimum is None:
        return
    if build is None:
        raise PreflightError(
            f"{group} needs llama.cpp b{minimum}+ but the installed "
            f"llama-server version could not be determined; pass --server with "
            f"a build that reports 'version: b{minimum}+', or use --self-test "
            f"to prove this unverifiable binary handles the model")
    if build < minimum:
        raise PreflightError(
            f"{group} needs llama.cpp b{minimum}+ (Hadamard/FWHT support) but "
            f"the installed llama-server is b{build}; build upstream llama.cpp "
            f"b{minimum}+. --self-test cannot override a proven-too-old build")


class _Budget:
    """A cumulative byte and element budget for one metadata block."""

    def __init__(self, limit):
        self.limit = limit
        self.used = 0

    def spend(self, amount):
        self.used += amount
        if self.used > self.limit:
            raise ValueError("GGUF metadata exceeds the size budget")


def _read_exact(stream, count):
    data = stream.read(count)
    if len(data) != count:
        raise ValueError("truncated GGUF header")
    return data


def _read_string(stream, budget):
    # Charge the 8-byte length prefix too, so the budget matches the bytes
    # actually read: an array of empty strings would otherwise read 8 bytes
    # per unit charged.
    budget.spend(8)
    length = int.from_bytes(_read_exact(stream, 8), "little")
    if length > _MAX_STRING_BYTES:
        raise ValueError("GGUF string too long")
    budget.spend(length)
    return _read_exact(stream, length).decode("utf-8", "replace")


def _skip_value(stream, value_type, budget, depth):
    if value_type in _FIXED:
        budget.spend(_FIXED[value_type])
        _read_exact(stream, _FIXED[value_type])
        return
    if value_type == _STRING:
        _read_string(stream, budget)
        return
    if value_type == _ARRAY:
        if depth >= _MAX_DEPTH:
            raise ValueError("nested GGUF arrays are not supported")
        element = int.from_bytes(_read_exact(stream, 4), "little")
        count = int.from_bytes(_read_exact(stream, 8), "little")
        if count > _MAX_ARRAY_ELEMENTS:
            raise ValueError("GGUF array too long")
        budget.spend(count)
        # A string array is the common case (tokenizer tokens): each element
        # is a length-prefixed string, not a fixed-width value.
        for _ in range(count):
            if element == _STRING:
                _read_string(stream, budget)
            else:
                _skip_value(stream, element, budget, depth + 1)
        return
    raise ValueError(f"unknown GGUF value type {value_type}")


def read_gguf_metadata(path):
    """The interesting GGUF metadata of `path`, or raise ValueError.

    Returns {"version", "keys": {name: text}, "markers": sorted tokens}. Only
    scalar values under the keys we report on are kept, so the result stays
    small and printable. A malformed, truncated or oversized header raises:
    the caller turns that into a refusal, never a warning.
    """
    budget = _Budget(_MAX_META_BYTES)
    with open(path, "rb") as stream:
        if _read_exact(stream, 4) != b"GGUF":
            raise ValueError("not a GGUF file")
        version = int.from_bytes(_read_exact(stream, 4), "little")
        if version not in _SUPPORTED_GGUF_VERSIONS:
            raise ValueError(f"unsupported GGUF version {version}")
        _read_exact(stream, 8)  # tensor count
        kv_count = int.from_bytes(_read_exact(stream, 8), "little")
        if kv_count > _MAX_KV:
            raise ValueError("too many GGUF metadata entries")
        keys = {}
        for _ in range(kv_count):
            key = _read_string(stream, budget)
            value_type = int.from_bytes(_read_exact(stream, 4), "little")
            lowered = key.lower()
            interesting = any(token in lowered for token in _MARKER_KEYS)
            if value_type == _STRING:
                value = _read_string(stream, budget)
            elif value_type in _FIXED:
                width = _FIXED[value_type]
                budget.spend(width)
                value = int.from_bytes(_read_exact(stream, width), "little")
            else:
                _skip_value(stream, value_type, budget, 0)
                continue
            if interesting:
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


# A loopback request must never go through a proxy: with http_proxy set,
# urllib would otherwise send the request (and the answer) elsewhere.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _stop_process(process):
    """Terminate the whole process group, then reap it.

    `--server` may be a wrapper script, so signalling only the direct child
    can leave the real server holding the port and GPU memory. The process
    was started with start_new_session=True, so its PID is the group ID; that
    ID is used directly because os.getpgid() fails once the wrapper has been
    reaped, while its descendants can still be running. The group is
    signalled even when the wrapper has already exited.
    """
    pgid = process.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None and not _group_alive(pgid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        pass


_SELF_TEST_MAX_TOKENS = 64
_THINK_RE = re.compile(r"<think>.*?(</think>|$)", re.DOTALL | re.IGNORECASE)


def self_test(binary, model, group, extra_args=(), timeout=180):
    """Serve the model briefly on loopback and require a known answer.

    This is the capability test for a runtime whose version cannot be proven.
    It starts the binary on an ephemeral loopback port in its own process
    group, sends one short deterministic completion, and stops the group. It
    never touches :8080 or any running service.

    `extra_args` must carry the same backend and flags as the real launch: the
    Hadamard path can differ between CPU and Vulkan, so a pass on one says
    little about the other.

    Returns a short report line. Raises PreflightError on any failure, so a
    binary that emits plausible-looking prose still fails closed.
    """
    resolved = resolve_server(binary)
    if not resolved:
        raise PreflightError(f"no llama-server to self-test: {binary!r}")
    port = _free_port()
    cmd = [resolved, "-m", str(model), "--host", "127.0.0.1", "--port", str(port),
           "-c", "1024", "-n", str(_SELF_TEST_MAX_TOKENS), "--jinja",
           "--alias", "k11-self-test", *extra_args]
    try:
        process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL,
                                   start_new_session=True)
    except OSError as exc:
        raise PreflightError(f"cannot start llama-server for the self-test: {exc}") from exc
    try:
        deadline = time.monotonic() + timeout
        payload = json.dumps({
            "model": "k11-self-test",
            "messages": [{"role": "user", "content": "Reply with the word OK."}],
            "max_tokens": _SELF_TEST_MAX_TOKENS, "temperature": 0,
            # Reasoning templates (Bonsai's Qwen base) open a <think> block by
            # default; reasoning tokens would eat the budget and leave an
            # empty answer from a compatible runtime. Ask for none.
            "chat_template_kwargs": {"enable_thinking": False},
            "reasoning_effort": "none",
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
                with _OPENER.open(request, timeout=10) as response:
                    body = json.loads(response.read(_MAX_VERSION_OUTPUT).decode("utf-8"))
                text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "")
                if isinstance(text, str):
                    text = _THINK_RE.sub("", text)
                if isinstance(text, str) and text.strip():
                    answer = text.strip().rstrip(".").lower()
                    if answer == _SELF_TEST_EXPECTED:
                        return f"{group}: self-test answered {text.strip()[:40]!r}"
                    # A confident but wrong answer is the failure mode this
                    # test exists for: an incompatible runtime answering
                    # fluently. Refuse instead of accepting any non-empty text.
                    raise PreflightError(
                        f"self-test for {group} answered {text.strip()[:40]!r}, "
                        f"not the expected {_SELF_TEST_EXPECTED!r}; the model or "
                        f"runtime is not usable")
                last = "empty answer"
            except (urllib.error.URLError, OSError, ValueError, IndexError) as exc:
                last = str(exc)
            time.sleep(1)
        raise PreflightError(
            f"self-test for {group} did not produce an answer in {timeout}s "
            f"({last}); the model or runtime is not usable")
    finally:
        _stop_process(process)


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