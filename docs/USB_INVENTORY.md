# USB artifact inventory

Generated: 2026-11-30

- Kit revision (`.portable-complete`): `a0bfbb6eaf4265dc98ada9275d8bd9f527eebc25`
- Manifest schema: `edge-llm-artifacts/1`
- Manifest source (`generated_from`): `scripts/usb-build/models.tsv`
- Manifest artifacts: 7
- Read-only: generated from the manifest and the kit files; no value is inferred. A status of OK means the model file was hashed and matches the declared sha256, not merely that the checksum record and size agree.

## aarch64

| id | pack / profiles | repo | filename | quant | sha256 | bytes | license | dependencies / fallback | status |
|---|---|---|---|---|---|---|---|---|---|
| qwen35-08b-q4 | core / pi4 | unsloth/Qwen3.5-0.8B-GGUF | Qwen3.5-0.8B-Q4_K_M.gguf | Q4_K_M | bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517 | 532517120 | apache-2.0 (verified) | fallback=Qwen3.5-2B-Q4_K_M.gguf | OK |
| qwen35-2b-q4 | core / pi8 | unsloth/Qwen3.5-2B-GGUF | Qwen3.5-2B-Q4_K_M.gguf | Q4_K_M | aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223 | 1280835840 | apache-2.0 (verified) | fallback=Qwen3.5-0.8B-Q4_K_M.gguf | OK |
| qwen35-4b-q4 | core / pi16,nuc16 | ggml-org/Qwen3.5-4B-GGUF | Qwen3.5-4B-Q4_K_M.gguf | Q4_K_M | 217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14 | 3032091584 | apache-2.0 (verified) | fallback=Qwen3.5-2B-Q4_K_M.gguf | OK |
| lfm3-17b-q4 | optional / lfm3 | LiquidAI/LFM3-1.7B-GGUF | LFM3-1.7B-Q4_K_M.gguf | Q4_K_M | 3793e1e6e2266919d6e015287221b41100175a98eddaba92e111aed3b05c93c4 | 1099627808 | lfm-1.0 (pending) | fallback=Qwen3.5-0.8B-Q4_K_M.gguf | OK |
| lfm3-hermes-lora-f16 | optional / lfm3-lora | harness-hub/LFM3-1.7B-hermes-GGUF | LFM3-1.7B-harbor-hermes-lora-F16.gguf | F16 | 66f03073ac573cb0e2660ccd49e29bd883a54d1657564d172ecc814334708794 | 65897536 | lfm-1.0 (pending) | deps=lfm3-17b-q4, fallback=LFM3-1.7B-Q4_K_M.gguf | OK |
| whisper-base | core / stt | ggerganov/whisper.cpp | ggml-base.bin | n/a | 60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe | 147951465 | mit (verified) | none | OK |

## x86_64

| id | pack / profiles | repo | filename | quant | sha256 | bytes | license | dependencies / fallback | status |
|---|---|---|---|---|---|---|---|---|---|
| qwen35-08b-q4 | core / pi4 | unsloth/Qwen3.5-0.8B-GGUF | Qwen3.5-0.8B-Q4_K_M.gguf | Q4_K_M | bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517 | 532517120 | apache-2.0 (verified) | fallback=Qwen3.5-2B-Q4_K_M.gguf | OK |
| qwen35-2b-q4 | core / pi8 | unsloth/Qwen3.5-2B-GGUF | Qwen3.5-2B-Q4_K_M.gguf | Q4_K_M | aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223 | 1280835840 | apache-2.0 (verified) | fallback=Qwen3.5-0.8B-Q4_K_M.gguf | OK |
| qwen35-4b-q4 | core / pi16,nuc16 | ggml-org/Qwen3.5-4B-GGUF | Qwen3.5-4B-Q4_K_M.gguf | Q4_K_M | 217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14 | 3032091584 | apache-2.0 (verified) | fallback=Qwen3.5-2B-Q4_K_M.gguf | OK |
| gemma-4-e4b-q4 | core / k11 | unsloth/gemma-4-E4B-it-GGUF | gemma-4-E4B-it-Q4_K_M.gguf | Q4_K_M | 85a896a047553e842f25297ee5b031d64ff30147d9c4af17b1e4b394cd1fab87 | 4977171584 | apache-2.0 (verified) | fallback=Qwen3.5-4B-Q4_K_M.gguf | OK |
| lfm3-17b-q4 | optional / lfm3 | LiquidAI/LFM3-1.7B-GGUF | LFM3-1.7B-Q4_K_M.gguf | Q4_K_M | 3793e1e6e2266919d6e015287221b41100175a98eddaba92e111aed3b05c93c4 | 1099627808 | lfm-1.0 (pending) | fallback=Qwen3.5-0.8B-Q4_K_M.gguf | OK |
| lfm3-hermes-lora-f16 | optional / lfm3-lora | harness-hub/LFM3-1.7B-hermes-GGUF | LFM3-1.7B-harbor-hermes-lora-F16.gguf | F16 | 66f03073ac573cb0e2660ccd49e29bd883a54d1657564d172ecc814334708794 | 65897536 | lfm-1.0 (pending) | deps=lfm3-17b-q4, fallback=LFM3-1.7B-Q4_K_M.gguf | OK |
| whisper-base | core / stt | ggerganov/whisper.cpp | ggml-base.bin | n/a | 60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe | 147951465 | mit (verified) | none | OK |

## Deduped byte totals

| scope | artifacts | declared bytes |
|---|---|---|
| aarch64 | 6 | 6158921353 |
| x86_64 | 7 | 11136092937 |
| pack core | 5 | 9970567593 |
| pack optional | 2 | 1165525344 |
| pack research | 0 | 0 |

## Counts

- Missing items: 0
- Mismatched items: 0
- Unlocked items (no declared sha256): 0

## Delta

- 7 of 7 declared artifacts are verified (OK) on every architecture they declare: qwen35-08b-q4, qwen35-2b-q4, qwen35-4b-q4, gemma-4-e4b-q4, lfm3-17b-q4, lfm3-hermes-lora-f16, whisper-base
