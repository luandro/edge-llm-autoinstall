# Candidatos de pesquisa PT-BR (fora do kit)

Este documento descreve a lista `candidates` do manifesto
`scripts/usb-build/artifacts.json` (schema `edge-llm-artifacts/1`). Um
**candidato** é uma entrada de pesquisa: um modelo que ainda **não** está no
kit USB. Nenhum peso é baixado, nenhum `kit_path` existe e os campos de trava
(`revision`, `sha256`, `bytes`) ficam **presentes e `null`** até que um fetch
seja aprovado. O candidato nunca entra em nenhum total do `plan`, do
`verify-kit` ou do `inventory`, e as linhas `tsv`/`v2-rows` permanecem
idênticas com ou sem a lista.

## English summary

A `candidates` array is optional and sits beside `artifacts`; the schema string
stays `edge-llm-artifacts/1`. `validate_manifest()` still returns only the
artifacts, so `tsv`, `v2-rows`, `plan` totals, `verify-kit` and the `inventory`
core tables are byte-identical with or without candidates. A broken candidate
fails every command (fail-closed). Each candidate records `id`, `repo`, `role`
(`llm|stt|vad|translation|summarization`), `host` (`huggingface|github`),
`targets` (`pi5-4gb|nuc-n95|k11`), `status` (`candidate|research-only`),
`proposed_pack`, `license {id, review, attribution_required}`, `files` (bare
filenames, `[]` when unresolved), `revision`/`sha256`/`bytes` (present and
null), `evidence [{kind, ref}]`, `fallback_artifact` (an existing artifact id),
`complements` (another candidate id), an optional `base_repo` (the upstream
project this entry was derived from, a repo path), an optional
`upstream_snapshot {revision, observed, lastModified, used_storage_bytes}`, and
an optional `model_type` (e.g. `nemo-conformer-tdt`). Kit/pack keys (`kit_path`,
`bundle_files`, `pack`, `profiles`, `standalone_load`, `dependencies`,
`fallback`) are forbidden on a candidate.

## O que significa "candidato"

- Não há pesos no USB e nenhum caminho de kit.
- `revision`, `sha256` e `bytes` são `null` (não adivinhados).
- `status` é `candidate` (em avaliação) ou `research-only` (apenas registro).
- `fallback_artifact` aponta para um artefato real do kit que cobre o papel
  enquanto o candidato não é promovido.
- `complements` aponta para outro candidato relacionado (não para si mesmo).

## Tipos de evidência (`evidence[].kind`)

- `upstream-metadata` — metadados lidos do próprio upstream (API/model card).
- `publisher-claim` — afirmação do publicador, ainda não medida por nós.
- `independent-measurement` — medição de terceiros.
- `laptop-measurement` — medição feita no laptop de preparação.
- `target-measurement` — medição feita no hardware-alvo (Pi/NUC/K11).
- `estimate` — estimativa, sem medição.

`evidence[].ref` é uma URL `http(s)` ou um caminho relativo do repositório que
existe na árvore (por exemplo, este documento).

## Revisão de licença e atribuição

Cada candidato tem `license.review` `verified` ou `pending` e
`license.attribution_required` (booleano). Licenças `cc-by-4.0` exigem
atribuição (`attribution_required: true`) e passam por três mãos no caso do
Parakeet (NVIDIA → alexandreacff → alefiury, e alefiury → calneymgp no
comparador); a cadeia de atribuição ainda não está verificada. A licença
`unknown` (opus-mt-ROMANCE-en) e as `pending` precisam de assinatura antes de
qualquer promoção.

## Parakeet 30s INT8 — primeira escolha para avaliação

O candidato `parakeet-tdt-ptbr-30s-int8` (repo
`alefiury/parakeet-tdt-v3-ptBR-30s-onnx`, derivado de
`alexandreacff/parakeet-tdt-v3-ptBR-30s`) é a **primeira escolha** para
avaliação de STT PT-BR. Diferente do calneymgp, os arquivos INT8 são de
primeira parte, no mesmo repositório do autor (`alefiury`):

- Seis arquivos, subtotal ~673 MB (`config.json`, `encoder-model.int8.onnx`
  654.315.598 B, `decoder_joint-model.int8.onnx` 18.309.430 B,
  `nemo128.onnx` 139.764 B, `vocab.txt` 93.939 B, `README.md` 10.397 B).
  Os exports FP32 (`encoder-model.onnx`, `encoder-model.onnx.data`,
  `decoder_joint-model.onnx`) ficam de fora.
- WER do publicador (só baseline FP32, `verified:false` no HF): 10,8% geral,
  7,2% preparado, 12,9% espontâneo. Nenhum WER INT8 independente foi medido
  (`publisher-claim` com escopo "FP32-baseline WER only; no independent INT8
  WER").
- `onnx-asr` tem suporte a Arm, mas o Pi 5 ainda não foi medido.
- Para áudio >30 s é preciso VAD; o export FP32 tem a ressalva de arquivos de
  dados externos (external-data).
- Licença `cc-by-4.0` com atribuição; a cadeia NVIDIA → alexandreacff → alefiury
  ainda está `pending`.
- O `upstream_snapshot` registra o SHA observado
  (`467eab0…`, 2026-11-30, `lastModified` 2026-11-12T15:14:17Z,
  3.222.548.801 bytes de armazenamento do repositório, que pode incluir
  histórico e **nunca** entra nos totais).

O candidato `parakeet-tdt-ptbr-tagarela-int8-calneymgp` é um comparador de
terceiros (~934 MB), agora `research-only`: é um fine-tune diferente (TAGARELA,
não 30s), com quantização INT8 feita por um terceiro (calneymgp), maior, e cujo
WER no card é só do baseline FP32 (nenhum WER INT8 medido). Ambos devem passar
por um A/B `onnx-asr` no laptop antes de qualquer promoção.

### Pacote STT offline (fora do kit)

O candidato `parakeet-tdt-ptbr-30s-int8` é montado num pacote offline separado
por `scripts/stt-pack/build_parakeet_pack.py`, com trava em
`scripts/stt-pack/parakeet-30s-int8.lock.json` (seis arquivos INT8 no SHA
`467eab0…` e as rodas `onnx-asr`/`onnxruntime`/`numpy`/`protobuf`/
`flatbuffers`/`packaging`). O pacote nunca entra no kit nem nos totais do
manifesto; os campos de trava do candidato aqui continuam `null` até promoção.
Veja [STT Parakeet pack](STT_PARAKEET_PACK.md).

### Pacote de tradução offline EN→pt-BR (fora do kit)

O candidato `opus-mt-tc-big-en-pt` (repo `Helsinki-NLP/opus-mt-tc-big-en-pt`,
revisão `9f2863d…`) é convertido num pacote offline separado por
`scripts/translation-pack/build_translation_pack.py`, com trava em
`scripts/translation-pack/opus-mt-en-ptbr-ct2-int8.lock.json` (nove entradas de
primeira parte, conversão CTranslate2 int8, token de destino `>>pob<<`). O
comparador `gow-solucoes/opus-mt-en-pt-ct2`
(`opus-mt-en-pt-ct2-int8-gow-solucoes`) fica `research-only`. O pacote nunca entra
no kit nem nos totais; os campos de trava dos candidatos aqui continuam `null` até
promoção. Veja [Translation OPUS pack](TRANSLATION_OPUS_PACK.md).

## Demais candidatos (nota de pesquisa, fora do manifesto)

- `joaorura` sherpa-onnx (~671 MB, sem WER reportado).
- `sandovs` Q4 (~752 MB, delta pareado +0,4–0,6 pp reportado, não
  substanciado de forma independente).
- `dmvieira` FP16.
- `luizhrocha` GGUF.
- Lacunas de acesso ao upstream permanecem em aberto.

## Exclusões (fora do manifesto)

Ficam de fora e são listadas apenas aqui: NLLB distilled (licença
não comercial); modelos grandes K11 (pertencem a `k11-models.tsv`); exports
FP32 do Parakeet e checkpoints NeMo GPU; Whisper medium/large; Vosk (acurácia
fraca, fora de HF/GitHub); FunctionGemma, Laya e Jev; o adaptador LFM3 Pi e
pesos combinados (PR separado com revisão da licença lfm-1.0); SmolLM3,
Hermes-3-Llama-3.2, BotPsy e mini-agent; Argos, Bergamot, M2M100, PTT5, mT5 e
Gemma 3 1B.

## Caminho de promoção

1. Resolver `files` reais a partir do upstream (nomes e hashes verificados).
2. Medir no laptop (`laptop-measurement`) e depois no alvo
   (`target-measurement`).
3. Revisar a licença (`review: verified`) e a atribuição.
4. Aprovar o fetch dos pesos e mover a entrada de `candidates` para
   `artifacts`, com `kit_path`, `bundle_files`, `pack` e trava preenchidos.
5. **Antes de validar**, atualizar as referências `complements` que apontam
   para o id promovido: remova-as ou redirecione-as para outro candidato que
   continue em `candidates`. Um `complements` que ainda nomeie o id promovido
   é rejeitado pela validação (o id deixou de pertencer a `candidates`), o que
   também bloqueia `v2-rows` e seus consumidores. Só depois de atualizar os
   `complements` rode `validate`; os campos obrigatórios do artefato, as travas
   e as verificações de licença continuam valendo.

## Âncoras de evidência

- `parakeet-tdt-ptbr-30s-int8` tem dois `upstream-metadata` apontando para
  <https://huggingface.co/api/models/alefiury/parakeet-tdt-v3-ptBR-30s-onnx> e
  <https://huggingface.co/api/models/alefiury/parakeet-tdt-v3-ptBR-30s-onnx/tree/main?recursive=true&expand=true>,
  e um `publisher-claim` para
  <https://huggingface.co/alefiury/parakeet-tdt-v3-ptBR-30s-onnx/raw/main/README.md>.
- `upstream-metadata` e `publisher-claim` do calneymgp apontam para
  <https://huggingface.co/calneymgp/parakeet-tdt-0.6b-v3-ptBR-TAGARELA-onnx-int8>.
- Este documento é a âncora em repositório para as notas de pesquisa.