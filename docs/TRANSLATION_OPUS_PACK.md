# OPUS-MT EN→pt-BR translation pack (offline, research-only)

Este documento descreve o pacote de tradução offline **opcional** para o modelo
`opus-mt-en-ptbr-ct2-int8` (repo `Helsinki-NLP/opus-mt-tc-big-en-pt`, revisão
`9f2863d…`). O pacote é montado no laptop e **nunca** faz parte do kit base,
nunca entra num total do manifesto e os campos de trava do candidato em
`scripts/usb-build/artifacts.json` continuam `null` até promoção. A qualidade
INT8 ainda não foi medida e a revisão da licença `cc-by-4.0` está `pending`, então
o pacote é **research-only**.

## English summary

The pack converts the first-party Marian model to a CTranslate2 int8 model at the
pinned revision `9f2863d…` inside a digest-pinned `python:3.12-slim` image, then
publishes a checksummed tree. The host builder is stdlib only and Python
3.10-compatible; it refuses to write into the frozen kit, any prepared USB, or the
repo, builds a fresh `/in` with exactly the nine verified inputs (allow-list, not
deny-list) and a separate writable `/out` sibling (never an ancestor of `/in`),
runs the conversion container with `--network none --read-only --require-hashes`
against a local wheelhouse, and verifies the canonical role inventory against the
external lock before printing "Published". The conversion container runs as
**root** with `--security-opt no-new-privileges --cap-drop=all` and an **exec** `/tmp` tmpfs
(`--tmpfs /tmp:rw,exec,nosuid,nodev`): under this host's Docker userns-remap,
container-root maps to the real host uid that owns the bind-mounted `/out`, so an
explicit `--user <uid>:<gid>` cannot write `/out`; and Docker mounts `/tmp` noexec
by default, which breaks importing the installed CTranslate2 `_ext…so`. The
one-shot container is already `--network none --read-only` on a pinned image, so
dropping all caps and forbidding privilege escalation keeps it tight. The shipped
`run/translate.py` verifies
`SHA256SUMS`, unzips the pinned wheels with the stdlib (no pip on target), forces
Hugging Face offline, and translates with the `>>pob<<` target token. The
rehearsal runs it under Docker `--network none` with the pack and the frozen kit
references read-only; aarch64 prints `NOT-RUN` (no arm64 image).

## Português primeiro

### O que o pacote contém

- `model/` — os cinco arquivos do CT2: `model.bin`, `config.json`,
  `shared_vocabulary.json` (gerados, pinados no lock `PINNED`), `source.spm` e
  `target.spm` (cópia verbatim dos arquivos de primeira parte).
- `wheels/{x86_64,aarch64}/{cp311,cp312}/` — as rodas de runtime fixadas
  por URL, bytes e sha256 (`ctranslate2`, `sentencepiece`, `numpy`, `pyyaml` +
  dependências do METADATA da roda ctranslate2). torch/transformers nunca vão.
  `cp313` fica de fora (não há roda `sentencepiece` cp313).
- `run/translate.py` — o executor offline embarcado.
- `NOTICES/ATTRIBUTION.txt` — a cadeia de atribuição (Helsinki-NLP/OPUS-MT,
  Tiedemann et al.), ainda `pending`, com "modified: converted to CTranslate2
  int8 by edge-llm".
- `NOTICES/UPSTREAM-README.md` — o README de primeira parte, verbatim.
- `PACK.json` e `SHA256SUMS` — metadados (inventário canônico com `role`
  explícito) e soma de verificação de tudo.

### Como montar (laptop, com aprovação de download)

```bash
python3 scripts/translation-pack/build_translation_pack.py --staging /tmp/tp --dry-run
python3 scripts/translation-pack/build_translation_pack.py --staging /tmp/tp --yes
python3 scripts/translation-pack/build_translation_pack.py --staging /tmp/tp --verify-only
```

`--dry-run` mostra o plano (entradas, rodas de build/runtime, imagem) sem rede.
O lock versionado já está **PINNED** (os pins gerados foram gravados a partir das
conversões de referência do operador — ver a transição abaixo), então o checkout
normal usa `--yes`, que exige lock **PINNED** e verifica cada arquivo gerado
contra o lock antes de mover para `pack/model/`. `--reference-convert` só é
permitido em lock **BOOTSTRAP** e **não** faz parte do fluxo normal de um lock
já pinado (falha por design em lock PINNED). O script recusa escrever no kit
congelado, em qualquer USB preparado ou dentro do repositório, e recusa rodar
como root.

#### Transição BOOTSTRAP → PINNED (já concluída para o lock versionado)

O lock versionado (`scripts/translation-pack/opus-mt-en-ptbr-ct2-int8.lock.json`)
**nasceu BOOTSTRAP** (imagem, nove `source_files[]` e os três `digest`/`bytes`
gerados `null`) e **já foi pinado** pelo operador: as duas conversões de
referência produziram pins byte-idênticos (comparador `gow-solucoes` = MATCH) e
os três `digest`/`bytes` gerados (`model.bin`, `config.json`,
`shared_vocabulary.json`) foram gravados no lock, tornando-o **PINNED**. A
sequência que o operador seguiu (reproduzível do zero) foi:

1. Pinar `converter.image` (`name@sha256:<64hex>`), os nove `source_files[]`
   (bytes + sha256/git_blob_sha1, incluindo `README.md`) e as rodas de
   build/runtime.
2. Rodar `--reference-convert` (com lock BOOTSTRAP válido) e **copiar os
   `generated digests` impressos** (`bytes=`/`sha256=`) para os três arquivos
   gerados no lock, tornando-o **PINNED**.
3. Commitar o lock PINNED. Só então `--yes` constrói e publica.

Ou seja: `--reference-convert` imprime os pins; o operador os grava no lock e
commita; `--yes` só funciona depois dessa transição para PINNED — que para o
lock versionado **já ocorreu**.

### Comparador (gow-solucoes)

`gow-solucoes/opus-mt-en-pt-ct2` é registrado **apenas** como candidato
research-only no `artifacts.json` e como bloco `comparator` no lock. A conversão
de referência **reporta** se o nosso `model.bin` é byte-idêntico ao dele; qualquer
resposta é apenas registrada. Nada no build do pacote baixa do gow-solucoes.

### Ensaio offline (x86_64)

```bash
bash scripts/translation-pack/rehearse-translation.sh \
  --pack /tmp/tp/opus-mt-en-ptbr-ct2-int8 \
  --kit /home/luandro/edge-workshop-kit-archive/edge-llm-usb
```

Roda `run/translate.py` em `edge-usb-rehearsal:amd64` com `--network none`, pacote
e referências somente-leitura. Lê exatamente uma linha `EN:` de
`samples/REFERENCES.txt` após conferir os checksums. `aarch64` imprime `NOT-RUN`
(sem imagem arm64; o LLM EN→PT via `qwen35-08b-q4` continua o fallback). PASS
significa que carrega e traduz a frase sintética (reunião/sexta/nove), não que a
qualidade INT8 foi medida.

### Racional do token `>>pob<<`

O modelo `opus-mt-tc-big-en-pt` usa o token de destino `>>pob<<` (português do
Brasil). `>>por<<` nunca é emitido; o executor recusa qualquer prefixo `>>…<<`
fornecido pelo usuário e rejeita saídas que ainda comecem com `>>…<<`. A
asserção de vocabulário (`>>pob<<` em `shared_vocabulary.json`) falha fechado.

### pt→en (follow-up) e bloqueio de licença

pt→en está fora de escopo: `opus-mt-tc-big-pt-en` não existe (401); a única rota
é `opus-mt-ROMANCE-en` (licença `unknown`). Follow-up após revisão da licença.

### Riscos

- Acurácia INT8 não medida; a amostra é sintética (PASS = carrega + traduz).
- RAM/disco do build torch (~3–5 GB RAM, >1 GB de rodas; `--memory 8g`; só laptop).
- Determinismo do CT2 (duas execuções devem bater, ou escalar).
- Licença `cc-by-4.0` com atribuição + "changes made"; `pending` bloqueia promoção.
- Tamanho de sentença (cap de 500 pieces, splitter ingênuo, falha alto).
- Token de múltiplos alvos (guardado por asserção de vocab + recusa de prefixo).
- Lacunas de roda aarch64 (cai o alvo, nunca sdist; ensaio aarch64 NOT-RUN).