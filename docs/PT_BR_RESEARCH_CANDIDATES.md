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
`complements` (another candidate id), an optional `upstream_snapshot
{revision, observed, lastModified, used_storage_bytes}`, and an optional
`model_type` (e.g. `nemo-conformer-tdt`). Kit/pack keys (`kit_path`,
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
Parakeet (NVIDIA → alefiury → calneymgp); a cadeia de atribuição ainda não está
verificada. As licenças `unknown` (alefiury 30s, opus-mt-ROMANCE-en) e as
`pending` precisam de assinatura antes de qualquer promoção.

## Por que calneymgp complementa alefiury

O candidato `parakeet-tdt-ptbr-tagarela-int8-calneymgp` **complementa** (não
substitui) `parakeet-tdt-ptbr-30s-int8`:

- É um fine-tune diferente (TAGARELA, não 30s).
- A quantização INT8 foi feita por um terceiro (calneymgp), não pelo autor.
- É maior: ~0,93 GB contra ~0,67 GB.
- O WER no card é só do baseline FP32; nenhum WER INT8 foi medido
  (`publisher-claim` com escopo "FP32-baseline WER only; no INT8 WER
  measured").
- O `upstream_snapshot` registra o SHA observado
  (`7d84392…`, 2026-11-30, 933.479.028 bytes de armazenamento do repositório,
  que pode incluir histórico e **nunca** entra nos totais).

Ambos devem passar por um A/B `onnx-asr` no laptop antes de qualquer promoção.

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

- `upstream-metadata` e `publisher-claim` do calneymgp apontam para
  <https://huggingface.co/calneymgp/parakeet-tdt-0.6b-v3-ptBR-TAGARELA-onnx-int8>.
- Este documento é a âncora em repositório para as notas de pesquisa.