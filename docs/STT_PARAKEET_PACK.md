# Parakeet PT-BR STT pack (offline, research-only)

Este documento descreve o pacote STT offline **opcional** para o modelo
`parakeet-tdt-ptbr-30s-int8` (repo `alefiury/parakeet-tdt-v3-ptBR-30s-onnx`,
derivado de `alexandreacff/parakeet-tdt-v3-ptBR-30s`). O pacote é montado no
laptop e **nunca** faz parte do kit base, nunca entra num total do manifesto e
os campos de trava do candidato em `scripts/usb-build/artifacts.json` continuam
`null` até promoção. A acurácia INT8 ainda não foi medida e a revisão da licença
`cc-by-4.0` está `pending`, então o pacote é **research-only**.

## English summary

The optional pack downloads the six INT8 files at the pinned revision
`467eab0…` (three LFS files with sha256 oids, three non-LFS git blobs checked by
git-blob sha1) plus pinned `onnx-asr`/`onnxruntime`/`numpy`/`protobuf`/
`flatbuffers`/`packaging` wheels resolved from PyPI. The host script is stdlib
only and Python 3.10-compatible; it refuses to write into the frozen kit, any
prepared USB, or the repo, downloads resumably, verifies every file, and
publishes a checksummed tree. The shipped runner verifies `SHA256SUMS`, unzips
wheels with the stdlib (no pip on target), forces Hugging Face offline, and runs
`load_model("nemo-conformer-tdt", <model dir>, quantization="int8")`. The
rehearsal runs it under Docker `--network none` with the pack and the frozen kit
samples read-only; aarch64 prints `NOT-RUN` (no arm64 image).

## Portuguese first

### O que o pacote contém

- `model/` — os seis arquivos INT8: `encoder-model.int8.onnx` (654.315.598 B),
  `decoder_joint-model.int8.onnx` (18.309.430 B), `nemo128.onnx` (139.764 B),
  `config.json` (91 B), `vocab.txt` (93.939 B), `README.md` (10.397 B).
- `wheels/{x86_64,aarch64}/{cp311,cp312,cp313}/` — as rodas fixadas por URL,
  bytes e sha256 do PyPI. As rodas puras (`onnx-asr`, `protobuf`,
  `flatbuffers`, `packaging`) são publicadas em cada alvo; `onnxruntime` e
  `numpy` só no seu próprio arch/python.
- `run/transcribe.py` — o executor offline embarcado.
- `NOTICES/ATTRIBUTION.txt` — a cadeia de atribuição (NVIDIA →
  alexandreacff → alefiury), ainda `pending`.
- `PACK.json` e `SHA256SUMS` — metadados e soma de verificação de tudo.

### Como montar (laptop, com aprovação de download)

```bash
python3 scripts/stt-pack/build_parakeet_pack.py --staging /tmp/stt --dry-run
python3 scripts/stt-pack/build_parakeet_pack.py --staging /tmp/stt --yes
python3 scripts/stt-pack/build_parakeet_pack.py --staging /tmp/stt --verify-only
```

O script recusa escrever no kit congelado, em qualquer USB preparado ou dentro
do repositório. Downloads resumem; cada arquivo é verificado (sha256 LFS,
git-blob sha1 dos não-LFS, sha256 gravado após o download). A publicação usa
temp+rename seguro, como `usb_publish`.

### Ensaio offline (x86_64)

```bash
bash scripts/stt-pack/rehearse-parakeet.sh \
  --pack /tmp/stt/parakeet-tdt-ptbr-30s-int8
```

Roda `run/transcribe.py` em `edge-usb-rehearsal:amd64` com `--network none`,
pacote e amostras somente-leitura. Lê as amostras PT/EN do kit congelado após
conferir os checksums. `aarch64` imprime `NOT-RUN` (sem imagem arm64; o
Whisper base continua o fallback aarch64). PASS significa que carrega e
transcreve, não que a acurácia INT8 foi medida.

### Riscos

- Acurácia INT8 não medida; a amostra é sintética.
- Áudio >30 s exige VAD (não incluído).
- O encoder de ~654 MB torna o uso junto do LLM num Pi 4 GB arriscado.
- A licença `cc-by-4.0` `pending` bloqueia promoção.
- Mudanças no PyPI/Hugging Face fazem a trava falhar, em vez de escolher outro.