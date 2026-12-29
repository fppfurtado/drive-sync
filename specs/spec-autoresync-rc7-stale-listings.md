# Spec: auto-recuperação data-safe de rc=7 stale-listings no daemon

- Frozen at: pendente
- Spec version: v3
- Source: Problem Brief `briefs/auto-resync-gated-rc7-stale-listings.md` v2 — tracker #47, #92, #105
- Status: DRAFT (aguarda aprovação do operador)

> Sem PRD (rota Brief→Spec decidida com o operador 2026-08-27: feature de 1 job num
> daemon existente; o "what" já vive no Brief). A traceabilidade cita o Brief por ID
> (`brief:J1`, `brief:S1`…) no lugar de `PR*`.

## Design

Não é product-scale — não há componente novo, data store, nem escolha de arranjo de
módulos. É uma exceção restrita adicionada a UMA função existente
(`sync_engine.bisync_folder`) + um knob de config + testes. Portanto SEM subseções de
Architecture/Data-model/Interfaces/Tech-choices. Só as decisões de design que os open
questions do Brief genuinamente exigem, mais o cross-cutting de observabilidade.

**Approach:** dentro do branch `rc != 0` de `bisync_folder` (F5), quando o stderr casa a
assinatura stale-listings, o engine tenta uma auto-recuperação **gated por dry-run**:
prova que o `--resync` no máximo envia arquivos que só existem no disco (D7) e só então
reconstrói o baseline com o `--resync` real; senão permanece degradado. Guard de
1-tentativa-por-episódio em memória. Tudo em `sync_engine` (onde vivem o cmd/flags/marker
exatos); o daemon fica quase intocado — a recuperação é transparente (recupera→`True`;
falha→`False`, e o staleness ADR-005 sinaliza como hoje).

### Design decisions (resolvem os open questions do Brief)

- **D1 — Onde a exceção abre: em `sync_engine.bisync_folder`, no branch `rc != 0`, gated por
  assinatura stale-listings.** Só `bisync_folder` tem o cmd + flags + excludes + marker
  live e git_handling-aware (F3/F5); reconstruir o baseline exige re-invocar EXATAMENTE esse
  cmd. Segue o split do repo "sync_engine faz a mecânica rclone, daemon sinaliza". **NÃO**
  levanta erro tipado ao daemon (diferente de `StuckJobError`/`AuthDegradedError`): a
  recuperação re-invoca o cmd local, então mora onde o cmd é montado — não no daemon.

- **D2 — Gate = dry-run dedicado (2 passadas), não interpretar a própria tentativa** (resolve
  open-Q1). O `--resync` real é união e MUTA (F2: ressuscita conteúdo deletado). Logo não dá
  para "interpretar a saída da própria recuperação" — ela já agiu. A prova tem de ser um
  passo `--resync --dry-run` ANTES: se passar no critério de D7 → roda o `--resync` real;
  senão → não age. Custo: a passada extra de listagem do dry-run (C3 aceita
  "a passada que a recuperação faria de qualquer modo"; o dry-run é a prova adicional,
  bounded, e só ocorre num folder já preso). O candidato "interpretar a própria tentativa" é
  rejeitado por inseguro.

- **D3 — `--resync-mode` não é passado no caminho auto.** Ele só decide quem vence quando um
  arquivo difere nos dois lados, e D7 reprova esse caso antes. Se uma edição local cair entre
  o dry-run e o `--resync` real, vale o default do rclone (`path1`, o disco), que é o desejado.

- **D4 — Guard de 1-tentativa-por-episódio, in-memory** (resolve open-Q2: retry + "1
  tentativa"). `RcloneEngine` mantém `set[Path]` de markers com auto-recuperação já tentada
  neste episódio. Ao detectar stale-listings: marker no set → **pula** a auto-recuperação
  (loga skip, retorna `False`, segue degradado via ADR-005 como hoje); senão → registra o
  marker e tenta. Limpo em QUALQUER sucesso de bisync (o `marker.touch()` existente). Reseta
  no restart (novo processo → set vazio → 1 tentativa fresca; aceito, simétrico ao
  re-avaliar-janela pós-restart de ADR-007). **Retry = mesmo-ciclo** (dry-run + resync rodam
  inline na única chamada de `bisync_folder`), não próximo-ciclo — mais simples e
  self-contained. Sem loop: o caso divergente é tentado no máximo 1×/episódio, evitando o
  custo do dry-run a cada ciclo num folder divergente preso. "Tentada" conta só o veredito
  `divergent`; falha de execução e dry-run inconclusivo liberam o guard (D6, D8).

- **D5 — Kill-switch de config `rclone.auto_resync_stale_listings: bool` (default `true`).**
  C1 exige exceção restrita e fail-safe; precedente do repo é que toda feature de recovery
  ganha knob (`infra_storm_threshold`, `max_job_runtime_seconds`). Default ON (o ponto é
  reduzir MTTR); opt-out para o operador paranoico ou se a parse do dry-run algum dia se
  provar não-confiável. Validado em `load_config` como os irmãos. Com `false`, o comportamento
  é exatamente o de hoje (loga `BISYNC_FAIL`, segue degradado).

- **D6 — Falha de EXECUÇÃO do `--resync` real (rc≠0) libera o guard; só divergência o
  mantém latcheado (emenda #86, 2026-09-08).** A evidência de campo (incidente `home-bin`
  2026-09-07) refutou a decisão original de §Error handling ("resync real falha → retorna
  `False` sem re-tentar → degradado até restart"): uma falha **transitória** do `--resync`
  real — ex.: `connection refused` / 5xx que `_classify_rclone_stderr` NÃO reconhece como
  `AuthDegradedError` (não é HTTP status), então `_run` devolve como rc≠0 cru em vez de
  levantar — consumia a única tentativa do episódio (D4) e barrava a auto-recuperação
  **pela vida inteira do processo**, violando `brief:S1` (o folder ficou 12h+ degradado, não
  ~1 ciclo). **Correção:** o guard de 1-tentativa é **liberado** quando o `--resync` real
  falha por rc≠0 — a prova de D7 já passou, logo a falha é de **execução** (transitória),
  não de **divergência**; o próximo ciclo re-tenta. Simétrico ao `discard` que o caminho de
  **exceção** já fazia (`AuthDegradedError`/`StuckJobError` levantados) — a assimetria era só
  um artefato de o rclone sinalizar via rc≠0 em vez de exceção. O latch permanece **só** para
  a **divergência genuína** (veredito `divergent` de D8) — o alvo real do anti-thrash de
  D4. **Custo aceito:** um folder cujo `--resync` real falhe **persistentemente** (raro — infra
  fora derruba antes o `_ensure_remote_dir`, retornando `False` antes de chegar à
  auto-recuperação) re-roda o dry-run a cada ciclo; mesmo perfil de custo que o caminho de
  exceção já aceitava. Fail-safe preservado: nenhum `--resync` real roda sem a prova de D7.

- **D7 — Critério do gate: listagens, não o log.** O log não distingue adição de sobrescrita
  (brief:F8). O dry-run roda com `--workdir` temporário e exclusivo, e o engine compara as duas
  listagens `.lst-dry` que ele escreve, com `listing_diff.classify_dry_run` (o mesmo comparador
  de `drive-sync --dry-run-resync`). Aprova **se e só se**:
  - nenhum item (arquivo ou pasta) existe só no remoto;
  - nenhum item existe nos dois lados com tamanho ou data diferente (tolerância de 1s).

  Itens só no disco não reprovam, em qualquer quantidade. Sem teto de volume: o limite de tempo
  do job (ADR-018) já o contém, e o que subiu antes do corte não é reenviado. O predicado é
  próprio do daemon, mais estrito que o `additive_only` do diagnóstico manual, que aceita itens
  só no remoto. Substitui a leitura do log (`_dryrun_resync_is_noop`), que deixa de existir.

- **D8 — Três vereditos do dry-run** (resolve #105):

  | Veredito | Quando | Guard |
  |---|---|---|
  | aprovado | rc=0, listagens lidas, critério de D7 atendido | segue para o `--resync` real |
  | `divergent` | rc=0, listagens lidas, critério de D7 violado | latcheado (D4) |
  | `inconclusive` | rc≠0, ou listagem ausente, ilegível ou de formato inesperado | liberado |

  `inconclusive` nunca age. Libera o guard porque não é um veredito sobre os dados: um dry-run
  que caiu por rede não pode prender a pasta até o restart. Custo aceito: se a falha persistir,
  o dry-run roda de novo a cada ciclo.

### Cross-cutting

- **Observabilidade (brief:S3).** Tag dedicada `[BISYNC_AUTORESYNC]`, greppável, no padrão
  das tags de ADR-012, com os desfechos distintos:
  `attempted` · `recovered` · `skipped (divergent …)` · `skipped (inconclusive …)` ·
  `skipped (resync real falhou …)`. O `recovered` diz quantos itens só do disco foram enviados;
  o `divergent` diz quantos itens só no remoto e quantos diferentes, com até 3 exemplos de cada;
  o `inconclusive` grava o stderr completo (ADR-012) e aponta o arquivo.
  `journalctl --user -u drive-sync --grep "BISYNC_AUTORESYNC"` dá o dispatch.
- **Sem double-signal com o watchdog (brief:S3).** Auto-recuperação bem-sucedida é
  **silenciosa no notify-send** (só journal), como o reset de degraded de ADR-005 — não
  dispara alerta. O caso divergente/falho permanece degradado e sinaliza pelo caminho
  existente (staleness ADR-005 → watchdog ADR-014). Nenhum `Notifier` novo.
- **Error handling.** Se o `--resync` real (pós-prova) falhar por rc≠0 (ex.: `connection
  refused` / 5xx não-classificado no meio), retorna `False` (degradado NESTE ciclo) **e libera
  o guard** para re-tentar no próximo ciclo — a falha é de execução (transitória), não
  divergência (**D6/emenda #86**; a versão v1 mantinha o guard consumido → latch até restart,
  refutado em campo). Um `AuthDegradedError` ou `StuckJobError` levantado durante o dry-run/resync
  propaga normalmente (o daemon já os trata) e também libera o guard. **Janela entre o dry-run e o
  `--resync` real:** o lock serializado (ADR-001) impede outra chamada do daemon, mas não uma
  mudança local. Arquivo novo ou editado sobe, como desejado. Arquivo **apagado** do disco nessa
  janela volta do remoto. O limite já existia com o critério anterior e é aceito: a janela é o
  tempo de um dry-run (cerca de 25 min em `areas`), e o arquivo pode ser apagado de novo.

## Task plan

Ordenado por dependência. Sem PRD → cada task cita o Brief (`brief:*`). Acceptance = teste
pytest persistido (regressão), no padrão de `tests/`.

- **SP-T1** (spike): fixar o formato de saída de `rclone bisync --resync --dry-run` (v1.74.3)
  e a estratégia de parse robusta de "união no-op (0 transfers, 0 deletes)". — resolves: o
  risco R1 (a prova de segurança inteira repousa nessa parse). — done when: finding registrado
  em `docs/spikes/SP-T1-autoresync-dryrun-parse.md` com amostras reais de saída (caso benigno
  no-op E caso divergente), o sinal exato a parsear, e a decisão de parse (linha-summary vs
  contagem de operações). — depends on: —

- **SP-T2**: classificador da assinatura stale-listings em `sync_engine` (regex + helper
  `_is_stale_listings(stderr) -> bool`), irmão de `_classify_rclone_stderr`. — serves
  `brief:N2` (assume a assinatura reconhecida) — acceptance (EARS): "WHEN o stderr de um rc=7
  contém `cannot find prior Path1 or Path2 listings` E/OU `Must run --resync to recover`, o
  SISTEMA SHALL classificá-lo como stale-listings; IF o rc=7 vem de outra causa (ex.:
  case-duplicates `they exist?`) THEN o SISTEMA SHALL NOT classificá-lo como stale-listings."
  — depends on: —

- **SP-T3**: knob `rclone.auto_resync_stale_listings: bool = true` (D5) — campo em
  `RcloneConfig`, parse+default em `load_config`, doc em `config/config.yaml.example`. —
  serves `brief:C1` — acceptance (EARS): "the SISTEMA SHALL default `auto_resync_stale_listings`
  a `true` quando ausente; WHERE `auto_resync_stale_listings: false`, o SISTEMA SHALL manter o
  comportamento atual (loga `BISYNC_FAIL`, sem tentar auto-recuperação)." — depends on: —

- **SP-T4**: mecanismo gated de auto-recuperação em `bisync_folder` (D1-D4) — no branch
  `rc != 0`, se stale-listings (SP-T2) E habilitado (SP-T3) E guard permite: rodar
  `--resync --dry-run` (critério de D7); aprovado → rodar `--resync` real e retornar seu
  resultado; senão → `False`. Guard `set[Path]` em `RcloneEngine`, limpo no sucesso. Tag
  `[BISYNC_AUTORESYNC]` (D5). — implements `brief:J1`; serves `brief:S1`, `brief:S2`,
  `brief:C2`, `brief:C3` — acceptance (EARS):
  - "WHEN um folder aborta com rc=7 stale-listings E o dry-run de `--resync` é aprovado (D7),
    o SISTEMA SHALL rodar o `--resync` real e retomar o folder com sucesso na MESMA chamada,
    sem intervenção manual." (brief:S1)
  - "IF o dry-run de `--resync` mostra item só no remoto ou diferente nos dois lados, THEN o
    SISTEMA SHALL NOT disparar `--resync` e SHALL manter o folder degradado + sinalizado; zero
    transfer/delete é disparado pela auto-recuperação." (brief:S2 · C2)
  - "WHILE um folder já teve auto-recuperação tentada no episódio corrente (sem sucesso de
    bisync intermediário), o SISTEMA SHALL NOT re-tentar a auto-recuperação naquele folder
    (sem loop de dry-run)." (D4)
  - depends on: SP-T1, SP-T2, SP-T3
  - Critério do gate e vereditos: os de SP-T7.

- **SP-T5**: doc-sync + ADR (obrigatório: a feature muda o comportamento do invariante
  documentado). — (a) novo `docs/decisions/ADR-019-auto-resync-gated-rc7-stale-listings.md`
  registrando a decisão (promoção do design-decision, regra de decision-record); (b) nota
  mínima da **exceção-restrita** na linha do invariante `bisync errors do NOT auto-recover` em
  `CLAUDE.md` (superfície user-facing) apontando para o ADR-019; (c) atualizar o playbook
  `docs/operations/playbook-bisync-recovery.md` (branch rc=7) notando que o caso benigno agora
  auto-recupera (o passo manual vira fallback do caso disabled/divergente). — serves doc-sync +
  `brief:S3` — acceptance: os 3 docs referenciam a nova behavior; `--grep BISYNC_AUTORESYNC`
  aparece no playbook como sinal de investigação. — depends on: SP-T4

- **SP-T6** (emenda #86): liberar o guard de auto-resync em falha rc≠0 do `--resync` real
  (D6). `_attempt_gated_autoresync` passa a retornar um desfecho tri-estado
  (`recovered`/`divergent`/`resync_failed`); o caller em `bisync_folder` faz `discard` do
  marker no `resync_failed` (simétrico ao caminho de exceção). — implements `D6`; corrige a
  regressão de `brief:S1` — acceptance (EARS):
  - "WHEN o dry-run é aprovado E o `--resync` real falha com rc≠0, o SISTEMA SHALL
    manter o folder degradado NAQUELE ciclo (retorna `False`) MAS SHALL liberar o guard de
    1-tentativa, de modo que o próximo ciclo re-tente a auto-recuperação." (D6 · brief:S1)
  - "WHILE a divergência genuína foi provada pelo dry-run (veredito `divergent`), o SISTEMA SHALL
    manter o guard latcheado no episódio (anti-thrash D4 preservado)." (D4)
  - depends on: SP-T4

- **SP-T7**: gate por listagens e três vereditos (D7, D8) em `_attempt_gated_autoresync`; remover
  `_dryrun_resync_is_noop` e suas regexes; doc-sync em ADR-019, `CLAUDE.md` e playbook (seção
  rc=7). — implements `brief:J1`; serves `brief:S1`, `brief:S2`, `brief:S3`, `brief:C2` —
  acceptance (EARS), com rclone real entre pastas locais nos três primeiros:
  - "WHEN as árvores diferem só por arquivos presentes no disco, o SISTEMA SHALL recuperar a
    pasta na mesma chamada, e os arquivos SHALL existir no remoto ao final."
  - "IF existe qualquer item só no remoto, com ou sem itens só no disco, THEN o SISTEMA SHALL
    NOT rodar o `--resync` real, SHALL NOT criar esse item no disco e SHALL manter o guard."
  - "IF um arquivo difere em tamanho ou data nos dois lados, THEN o SISTEMA SHALL NOT rodar o
    `--resync` real, e as duas versões SHALL ficar intactas."
  - "IF o dry-run termina com rc≠0 ou sem listagens legíveis, THEN o SISTEMA SHALL NOT rodar o
    `--resync` real, SHALL liberar o guard e SHALL gravar o stderr completo."
  - "O dry-run SHALL NOT alterar os arquivos de listagem do cache de bisync da pasta."
  - depends on: SP-T4, SP-T6

## Coverage check (cada item in-scope → ≥1 task)

- `brief:J1` (auto-curar gated) → SP-T4, SP-T7
- `brief:S1` (MTTR benigno → ~1 ciclo) → SP-T4 (acceptance 1) + SP-T6 (falha transitória do resync real) + SP-T7 (arquivos só no disco)
- `brief:S2` (ZERO ressurreição ou sobrescrita) → SP-T4 (acceptance 2) + SP-T7 (acceptances 2 e 3)
- `brief:S3` (observabilidade + sem double-signal) → SP-T4 (tag) + SP-T5 (playbook)
- `brief:C1` (exceção restrita/fail-safe) → SP-T3 (kill-switch) + SP-T4 (fail-safe: falha→degradado)
- `brief:C2` (data-safety pela união) → SP-T7 (D7)
- `brief:C3` (custo proporcional) → SP-T4 (D2: dry-run + resync, sem hash item-a-item)
- `brief:N2` (assume assinatura reconhecida) → SP-T2
- Sem task órfã (nenhuma task sem item de Brief).

## Deliberate exclusions (do Brief)

- **`brief:N1`** (auto-recuperação de too-many-deletes rc=1) — fora de escopo, **deferral
  value-affirmed** já armado no Brief-pai. Este Spec É o gatilho: `Trigger-source:` a
  reavaliação do N2 do Brief-pai `briefs/recovery-safety-abort-bisync.md` — fires when SP-T4
  (J1) mergear e a extensão a rc=1 puder herdar o padrão do pre-check. (Também é o open-Q3 do
  Brief; ver Open questions.)
- **`brief:N3`** (procedimento manual para operador frio) — já entregue pelo Brief-pai
  (playbook). Bare scope-boundary. Não armado (não é deferral de capacidade deste esforço).
- **`brief:N4`** (refinar o TEXTO do invariante na doutrina — sibling doc) —
  **carried-narrowed**: a regra doc-sync do software-track proíbe enviar comportamento que
  contradiz o invariante documentado, então SP-T5 puxa a **nota mínima** da exceção-restrita +
  o ponteiro para ADR-019 para dentro deste Spec. Um refinamento de doutrina mais profundo que
  a nota (se merecer) permanece o sibling N4. Registrado como narrowing consciente, não
  compressão silenciosa. — Surfaçado ao operador (2026-08-27): decisão de puxar a nota mínima.
- Candidato de pre-check "comparação top-level de árvores" — NÃO adotado como o gate (é proxy
  raso que deixa passar divergência aninhada, fere C2/S2); herdado do Brief §Deliberate
  exclusions. Sobrevive só como possível otimização de early-reject barato ANTES do dry-run,
  não como a prova — não implementado neste Spec (`Value-rejected:` como gate; como otimização,
  deferido sem armar — grow-by-need, sem valor afirmado isolado).
- Candidato "hash item-a-item da árvore inteira" — rejeitado (excede C3). `Value-rejected:`
  custo desproporcional sem ganho sobre provar o no-op da própria união.

## Risks / unknowns

- **R1 — a segurança do gate repousa na leitura das listagens do bisync, formato interno do
  rclone.** — mitigação: o comparador recusa linha ou cabeçalho que não reconhece, o que dá
  `inconclusive` e não age.
- **R2 — uma atualização do rclone muda o formato ou o lugar das listagens.** — mitigação: mesmo
  fail-safe; os testes de SP-T7 rodam o rclone instalado; o kill-switch (D5) desliga. Sinal:
  `skipped (inconclusive …)` repetido.
- **R3 — a comparação é por tamanho e data, sem hash** (as listagens não trazem hash). Versões
  diferentes com o mesmo tamanho e data a menos de 1s passam por iguais. É o critério que o
  próprio bisync usa, então o `--resync` real também não as tocaria.

## Assumptions & invalidators

- **O `--resync` real faz só o que o dry-run mostrou** — invalidado se um `recovered` for seguido
  de arquivo novo no disco vindo do remoto, fora do limite declarado em §Error handling.
- **Guard in-memory + reset-no-restart é suficiente** — invalidado se um crash-loop de restart
  frequente fizer a auto-recuperação divergente re-disparar o dry-run com custo material; sinal:
  `[BISYNC_AUTORESYNC] attempted` repetido a cada restart num folder divergente.

## Open questions

- **open-Q1** (dry-run dedicado vs interpretar a própria tentativa) — **RESOLVIDO** em D2
  (dedicado; interpretar a própria é inseguro).
- **open-Q2** (retry mesmo-ciclo vs próximo; limite 1 tentativa) — **RESOLVIDO** em D4
  (mesmo-ciclo, 1 tentativa/episódio via guard in-memory).
- **open-Q3** (ao fechar o build: satisfazer o doc do invariante N4 por ponteiro + re-firar o
  `Trigger-source` do N2/rc=1 do Brief-pai) — **DEFERIDO ao close do build** (SP-T5 faz o
  ponteiro N4; a re-fira do gatilho rc=1 é ação de cycle-close, registrada no Deliberate
  exclusions acima como `Trigger-source` armado).
