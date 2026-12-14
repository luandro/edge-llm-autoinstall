#!/usr/bin/env python3
"""Run an optional K11 USB model with a compatible existing llama-server (no installs)."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import k11_runtime

HOME = Path.home()
MODELS = {
    "bonsai": ("bonsai", "prism-ml/Ternary-Bonsai-2.5-27B-GGUF", "Ternary-Bonsai-2.5-27B-Q2_0.gguf", "", "", ""),
    "inkling-pi": ("inkling", "ggml-org/Inkling-2-Mini-GGUF", "Inkling-2-Mini-IQ4_NL.gguf", "harness-hub/Inkling-2-Mini-pi-adapted-preview-GGUF", "Inkling-2-Mini-pi-lora-F16.gguf", ""),
}
for name, adapter_repo, filename in (
    ("base", "", ""),
    ("pi", "harness-hub/Qwen3.8-27B-pi-adapted-GGUF", "Qwen3.8-27B-pi-lora-F16.gguf"),
    ("hermes", "harness-hub/Qwen3.8-27B-hermes-adapted-GGUF", "Qwen3.8-27B-hermes-lora-F16.gguf"),
    ("opencode", "harness-hub/Qwen3.8-27B-opencode-adapted-GGUF", "Qwen3.8-27B-opencode-lora-F16.gguf"),
    ("super", "harness-hub/Qwen3.8-27B-super-adapter-GGUF", "Qwen3.8-27B-super-adapter-lora-F16.gguf"),
):
    MODELS["qwen-" + name] = ("qwen", "ggml-org/Qwen3.8-27B-GGUF", "Qwen3.8-27B-Q4_K_M.gguf", adapter_repo, filename, "")
# Experimental (issue #20): official Nanbeige4.3-3B GGUF, one entry per quant.
# Needs a llama.cpp with the `nanbeige` architecture; an older build refuses
# to load the file rather than emitting garbage, so it is not build-gated.
for quant, filename in (("q4", "Nanbeige4.3-3B-Q4_K_M.gguf"),
                        ("q6", "Nanbeige4.3-3B-Q6_K.gguf"),
                        ("q8", "Nanbeige4.3-3B-Q8_0.gguf")):
    MODELS["nanbeige-" + quant] = ("nanbeige-" + quant, "Nanbeige/Nanbeige4.3-3B-GGUF",
                                   filename, "", "", "")
for harness in ("pi", "hermes", "opencode"):
    MODELS["twil-" + harness] = (
        "twil", "mradermacher/TwIL-8B-GGUF", "TwIL-8B.Q8_0.gguf",
        "harness-hub/TwIL-8B-" + harness + "-GGUF",
        "TwIL-8B-harbor-" + harness + "-lora-F16.gguf",
        "harness-hub/TwIL-8B-" + harness,
    )


def stop(msg):
    raise SystemExit("[k11-run] " + msg)


def usb_root(text):
    root = Path(text).expanduser().resolve(strict=True)
    for option in (root, root / "edge-llm-usb"):
        if (option / ".edge-llm-usb-v1").is_file():
            return option
    stop("No prepared USB kit found")


def check_file(path):
    check = path.with_name(path.name + ".sha256")
    if not path.is_file() or not check.is_file():
        stop("Missing model or SHA256 sidecar: " + str(path))
    expected = check.read_text().strip()
    if not re.fullmatch("[0-9a-f]{64}", expected):
        stop("Invalid SHA256 sidecar: " + str(check))
    h = hashlib.sha256()
    with path.open("rb") as r:
        for chunk in iter(lambda: r.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    if h.hexdigest() != expected:
        stop("Checksum failed: " + str(path))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--usb", help="prepared USB path")
    p.add_argument("--model", choices=sorted(MODELS), default="bonsai")
    p.add_argument("--server", help="existing llama-server executable, preferably Vulkan/RADV")
    p.add_argument("--backend", choices=["auto", "vulkan", "cpu"], default="auto")
    p.add_argument("--gpu-layers", type=int, default=99)
    p.add_argument("--threads", type=int, default=8,
                   help="CPU threads (8 for the K11; 2 or 4 on a 2-core NUC)")
    p.add_argument("--context", type=int, default=8192)
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--preflight", action="store_true",
                   help="check the runtime, model files and flags, then exit "
                        "without launching or changing any service")
    p.add_argument("--self-test", action="store_true",
                   help="prove an unverifiable runtime loads and answers; only "
                        "used when the llama.cpp version cannot be read")
    p.add_argument("--accept-noncommercial", action="store_true")
    args = p.parse_args()
    # Conflicting modes would report a success they did not perform: a dry run
    # that prints "preflight OK" after checking nothing, or a preflight that
    # silently becomes a self-test. Reject them instead.
    if args.dry_run and (args.preflight or args.self_test):
        stop("--dry-run cannot be combined with --preflight or --self-test")
    if args.preflight and args.self_test:
        stop("--preflight and --self-test are separate checks; use one")
    if not 1 <= args.threads <= 64:
        stop("--threads must be 1..64")
    if args.context < 512 or args.context > 65536 or args.gpu_layers < 0 or not 1024 < args.port <= 65535:
        stop("Context 512..65536, nonnegative GPU layers, port 1025..65535 required")
    if args.model.startswith("twil-") and not args.accept_noncommercial:
        stop("TwIL webAI NON-COMMERCIAL license requires --accept-noncommercial")
    if not args.usb and not args.dry_run:
        stop("Specify --usb /mounted/USB")
    group, base_repo, base_name, adapter_repo, adapter_name, template_repo = MODELS[args.model]
    root = usb_root(args.usb) if args.usb else Path("/mounted/edge-llm-usb")
    pack = root / "extras/k11/models" / group
    base = pack / base_repo / base_name
    adapter = pack / adapter_repo / adapter_name if adapter_name else None
    template = pack / template_repo / "chat_template.jinja" if template_repo else None
    # --dry-run must not touch the model, the GPU or the network: it only
    # prints the plan. Every probe below is behind not args.dry_run.
    if not args.dry_run:
        if sys.platform != "linux" or os.uname().machine != "x86_64":
            stop("Target launcher supports Linux x86-64 only")
        for file in (base, adapter, template):
            if file:
                check_file(file)
        # Fail closed on a model file that is not a readable GGUF, and show
        # any ternary/Hadamard markers so the operator sees the real format.
        try:
            print("[k11-run] " + k11_runtime.check_model_file(group, base), flush=True)
        except k11_runtime.PreflightError as exc:
            stop(str(exc))
        if adapter is not None and not adapter.is_file():
            stop(f"Adapter is missing: {adapter}")
        if template is not None and not template.is_file():
            stop(f"Chat template is missing: {template}")
    binary = args.server
    if not binary:
        candidates = [
            HOME / ".local/share/edge-llm/src/llama.cpp/build-vulkan/bin/llama-server",
            Path("/usr/local/bin/llama-server"),
        ]
        binary = next((str(c) for c in candidates if c.is_file() and os.access(c, os.X_OK)), "")
        binary = binary or shutil.which("llama-server")
    if not binary and not args.dry_run:
        stop("Build upstream llama.cpp Vulkan/RADV or pass --server /path/to/llama-server")
    binary = binary or "llama-server"
    layers = args.gpu_layers
    if args.backend == "cpu":
        layers = 0
    elif args.backend == "auto":
        # A dry run must not shell out to vulkaninfo: it is a probe, and the
        # plan is the same either way.
        if args.dry_run:
            pass
        elif not shutil.which("vulkaninfo"):
            print("[k11-run] Vulkan inspection unavailable; CPU fallback (GPU layers=0)", file=sys.stderr)
            layers = 0
        else:
            result = subprocess.run(["vulkaninfo", "--summary"], text=True, capture_output=True, timeout=20)
            if "RADV" not in (result.stdout + result.stderr).upper():
                print("[k11-run] RADV not detected; CPU fallback (GPU layers=0)", file=sys.stderr)
                layers = 0
    elif args.backend == "vulkan" and not args.dry_run:
        result = subprocess.run(["vulkaninfo", "--summary"], text=True, capture_output=True, timeout=20) if shutil.which("vulkaninfo") else None
        if not result or "RADV" not in result.stdout.upper() + result.stderr.upper():
            stop("Requested Vulkan but no RADV detected")
    if not args.dry_run:
        # Prove the runtime supports this model's format before serving. One
        # absolute path is resolved and reused, so the binary probed is the
        # binary exec'd. An unreadable version is a refusal for a gated group,
        # never a guess; a proven-too-old build has no override.
        resolved = k11_runtime.resolve_server(binary)
        if not resolved:
            stop(f"llama-server is not an executable file: {binary}")
        binary = resolved
        build = k11_runtime.probe_version(binary)
        label = f"b{build}" if build is not None else "unknown"
        print(f"[k11-run] llama-server: {binary} ({label})", flush=True)
        try:
            k11_runtime.require_build(group, build)
        except k11_runtime.PreflightError as exc:
            if build is not None:
                # A proven-too-old build always refuses: its plausible-looking
                # output is exactly what this gate exists to catch.
                stop(str(exc))
            if not args.self_test:
                stop(str(exc))
            # The version could not be proven: fall back to an isolated
            # capability test that proves the model loads and answers.
            run_self_test(binary, base, group, layers, args.model)
        else:
            if args.self_test and (build is None
                                   or group not in k11_runtime.MIN_LLAMA_BUILD):
                # An ungated group has no build to prove: a version number says
                # nothing about architecture support (Nanbeige), so a requested
                # self-test always runs the known-answer check.
                run_self_test(binary, base, group, layers, args.model)
            elif args.self_test:
                # Say so rather than silently ignoring the flag.
                print("[k11-run] --self-test not needed: the version is proven",
                      flush=True)
    if layers >= 99 and not args.dry_run:
        needed = {"inkling": 20, "qwen": 22, "twil": 12}.get(group, 0)
        sizes = []
        for f in Path("/sys/class/drm").glob("card*/device/mem_info_gtt_total"):
            try:
                sizes.append(int(f.read_text().strip()))
            except (OSError, ValueError):
                continue
        if needed and sizes and max(sizes) < needed * (1024**3):
            stop(f"Full offload needs ~{needed} GiB GPU-addressable GTT. Use --gpu-layers 16 or --backend cpu, without kernel tuning.")
    cmd = [binary, "-m", str(base), "--alias", args.model, "--host", "127.0.0.1",
           "--port", str(args.port), "--jinja", "-t", str(args.threads), "-c", str(args.context),
           "-np", "1", "-ub", "256", "-ngl", str(layers),
           "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0"]
    if adapter:
        cmd.extend(["--lora", str(adapter)])
    if template:
        cmd.extend(["--chat-template-file", str(template)])
    cmd.extend(model_flags(args.model))
    print(f"K11 model: {args.model} | GPU layers: {layers} | context: {args.context} | http://127.0.0.1:{args.port}/v1", flush=True)
    print("Launch:", " ".join(shlex_quote(arg) for arg in cmd), flush=True)
    if args.preflight:
        # Everything above is verified; stop before exec so no service starts.
        # --dry-run with --preflight was rejected above, so this OK is real.
        print("[k11-run] preflight OK; not launching (--preflight)", flush=True)
        return
    if not args.dry_run:
        os.execv(binary, cmd)


def model_flags(model):
    """The per-model launch flags, shared by the real launch and self-test.

    Keeping one definition is deliberate: the Hadamard path can differ between
    CPU and Vulkan, so a self-test run with different flags would prove little
    about the real launch.
    """
    if model == "inkling-pi":
        return ["--chat-template-kwargs", '{"reasoning_effort":"none"}']
    if model in ("qwen-pi", "qwen-hermes", "qwen-opencode"):
        return ["--chat-template-kwargs", '{"enable_thinking":false}']
    if model == "bonsai":
        return ["--min-p", "0"]
    if model.startswith("nanbeige-"):
        # Publisher's llama-server settings for reasoning/chat. The launcher's
        # q8_0/q8_0 KV cache is the publisher's broad-compatibility choice for
        # every quant. Agentic use may raise --temp to 1.0 per the card.
        return ["--reasoning-format", "deepseek", "--temp", "0.6",
                "--top-p", "0.95", "--top-k", "20"]
    return []


def run_self_test(binary, base, group, layers, model):
    """Run the isolated known-answer self-test, or stop on failure."""
    try:
        print("[k11-run] " + k11_runtime.self_test(
            binary, base, group,
            extra_args=serve_args(layers) + model_flags(model)), flush=True)
    except k11_runtime.PreflightError as exc:
        stop(str(exc))


def serve_args(layers):
    """The backend flags the real launch uses, for the self-test to match."""
    return ["-ngl", str(layers), "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0"]


def shlex_quote(text):
    import shlex
    return shlex.quote(text)


if __name__ == "__main__":
    main()
