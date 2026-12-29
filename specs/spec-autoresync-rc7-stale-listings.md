# Spec: auto-recuperação data-safe de rc=7 stale-listings no daemon

- Frozen at: 2026-12-29 (aprovado pelo operador em 2026-12-29: "Sim")
- Spec version: v3
- Source: Problem Brief `briefs/auto-resync-gated-rc7-stale-listings.md` v2 — tracker #47, #92
- Status: FROZEN

> Sem PRD (rota Brief→Spec decidida com o operador 2026-08-27: feature de 1 job num
> daemon existente; o "what" já vive no Brief). A traceabilidade cita o Brief por ID
> (`brief:J1`, `brief:S1`…) no lugar de `PR*`.

## Design

Não é product-scale — não há componente novo, data store, nem escolha de arranjo de
módulos. É uma exceção restrita adicionada a UMA função existente
(`sync_engine.bisync_folder`) + um knob de config + testes. Portanto SEM subseções de
Architecture/Data-model/Interfaces/Tech-choices. Só as decisões de design que os open
questions do Brief genuinamente exigem, mais o cross-cutting de observabilidade.

**Approach:** `--recover` faz o rclone retomar sozinho da última rodada boa (D7). Quando não há
essa listagem, vale o gate: dentro do branch `rc != 0` de `bisync_folder`, quando o stderr casa a
assinatura stale-listings, o engine tenta uma auto-recuperação **gated por dry-run**:
prova que `--resync` é união no-op (0 transfers / 0 deletes) e só então reconstrói o
baseline com o `--resync` real; senão permanece degradado (caminho de hoje). Guard de
1-tentativa-por-episódio em memória. Tudo em `sync_engine` (onde vivem o cmd/flags/marker
exatos); o daemon fica quase intocado — a recuperação é transparente (recupera→`True`;
falha→`False`, e o staleness ADR-005 sinaliza como hoje).

### Design decisions (resolvem os open questions do Brief)

- **D1 — Onde a exceção abre: em `sync_engine.bisync_folder`, no branch `rc != 0`, gated por
  assinatura stale-listings.** Só `bisync_folder` tem o cmd + flags + excludes + marker
  live e git_handling-aware (F3); reconstruir o baseline exige re-invocar EXATAMENTE esse
  cmd. Segue o split do repo "sync_engine faz a mecânica rclone, daemon sinaliza". **NÃO**
  levanta erro tipado ao daemon (diferente de `StuckJobError`/`AuthDegradedError`): a
  recuperação re-invoca o cmd local, então mora onde o cmd é montado — não no daemon.

- **D2 — Gate = dry-run dedicado (2 passadas), não interpretar a própria tentativa** (resolve
  open-Q1). O `--resync` real é união e MUTA (F2: ressuscita conteúdo deletado). Logo não dá
  para "interpretar a saída da própria recuperação" — ela já agiu. A prova tem de ser um
  passo `--resync --dry-run` ANTES: se reportar união no-op (0 transfers, 0 deletes) → roda o
  `--resync` real; senão → não age. Custo: a passada extra de listagem do dry-run (C3 aceita
  "a passada que a recuperação faria de qualquer modo"; o dry-run é a prova adicional,
  bounded, e só ocorre num folder já preso). O candidato "interpretar a própria tentativa" é
  rejeitado por inseguro.

- **D3 — `--resync-mode path1` NÃO é usado no caminho auto.** A recuperação manual do
  Brief-pai usou `--resync-mode path1` (F6), mas ele só importa quando há divergência a
  resolver. Aqui o `--resync` real só dispara APÓS o dry-run provar união no-op — não há nada
  a copiar/deletar em direção alguma, então `--resync-mode` é inócuo. Omiti-lo mantém o cmd
  mais simples sem perder segurança (a segurança vem do gate dry-run, não do mode).

- **D4 — Guard de 1-tentativa-por-episódio, in-memory** (resolve open-Q2: retry + "1
  tentativa"). `RcloneEngine` mantém `set[Path]` de markers com auto-recuperação já tentada
  neste episódio. Ao detectar stale-listings: marker no set → **pula** a auto-recuperação
  (retorna `False`, segue degradado via ADR-005 como hoje); senão → registra o
  marker e tenta. Limpo em QUALQUER sucesso de bisync (o `marker.touch()` existente). Reseta
  no restart (novo processo → set vazio → 1 tentativa fresca; aceito, simétrico ao
  re-avaliar-janela pós-restart de ADR-007). **Retry = mesmo-ciclo** (dry-run + resync rodam
  inline na única chamada de `bisync_folder`), não próximo-ciclo — mais simples e
  self-contained. Sem loop: o caso divergente é tentado no máximo 1×/episódio, evitando o
  custo do dry-run a cada ciclo num folder divergente preso.

- **D5 — Kill-switch de config `rclone.auto_resync_stale_listings: bool` (default `true`).**
  C1 exige exceção restrita e fail-safe; precedente do repo é que toda feature de recovery
  ganha knob (`infra_storm_threshold`, `max_job_runtime_seconds`). Default ON (o ponto é
  reduzir MTTR); opt-out para o operador paranoico ou se a parse do dry-run algum dia se
  provar não-confiável. Validado em `load_config` como os irmãos. Com `false`, o comportamento
  é o de antes da feature: nem o gate nem o `--recover` (D7) agem, e o abort segue o
  caminho de erro comum (`BISYNC_FAIL`), sem linha `[BISYNC_AUTORESYNC]`.

- **D6 — Falha de EXECUÇÃO do `--resync` real (rc≠0) libera o guard; só divergência o
  mantém latcheado (emenda #86, 2026-09-08).** A evidência de campo (incidente `home-bin`
  2026-09-07) refutou a decisão original de §Error handling ("resync real falha → retorna
  `False` sem re-tentar → degradado até restart"): uma falha **transitória** do `--resync`
  real — ex.: `connection refused` / 5xx que `_classify_rclone_stderr` NÃO reconhece como
  `AuthDegradedError` (não é HTTP status), então `_run` devolve como rc≠0 cru em vez de
  levantar — consumia a única tentativa do episódio (D4) e barrava a auto-recuperação
  **pela vida inteira do processo**, violando `brief:S1` (o folder ficou 12h+ degradado, não
  ~1 ciclo). **Correção:** o guard de 1-tentativa é **liberado** quando o `--resync` real
  falha por rc≠0 — a prova no-op já passou, logo a falha é de **execução** (transitória),
  não de **divergência**; o próximo ciclo re-tenta. Simétrico ao `discard` que o caminho de
  **exceção** já fazia (`AuthDegradedError`/`StuckJobError` levantados) — a assimetria era só
  um artefato de o rclone sinalizar via rc≠0 em vez de exceção. O latch permanece **só** para
  a **divergência genuína** (dry-run provou transfer/delete) — o alvo real do anti-thrash de
  D4. **Custo aceito:** um folder cujo `--resync` real falhe **persistentemente** (raro — infra
  fora derruba antes o `_ensure_remote_dir`, retornando `False` antes de chegar à
  auto-recuperação) re-roda o dry-run a cada ciclo; mesmo perfil de custo que o caminho de
  exceção já aceitava. Fail-safe preservado: nada muda no gate data-safe (dry-run continua
  provando no-op antes de qualquer `--resync` real).

- **D7 — `--recover` na rodada normal de bisync**, quando o kill-switch de D5 está ligado (sem
  knob novo) e a reserva é a última rodada boa. `bisync_folder` o acrescenta só quando a chamada
  não leva `--resync`: a primeira sincronização, o gate e o `--dry-run-resync` ficam sem ele.
  Depois de uma interrupção, o rclone volta à reserva (`.lst-old`) e segue as regras de uma rodada
  normal, sem `--resync`. Seguem valendo `too many deletes` e a parada por pasta vazia. Sem
  `--resilient`: nos ensaios, `--recover` sozinho cobriu também a falha de envio de um arquivo.
  - **Reserva = última rodada boa, provada.** O rclone deixa em `.lst-old` a penúltima, e retomar
    dela esqueceria a última: um arquivo restaurado poderia ser apagado. Por isso o daemon mantém
    cópia própria. No começo da rodada, se `.lst` está inteiro (os dois lados listam o mesmo
    conteúdo), ele vira a cópia; se falta ou foi cortado, vale a cópia feita quando a rodada
    interrompida começou. A cópia vai para `.lst-old`, e o sucesso da rodada a apaga. Sem cópia que
    bata e tenha itens, a rodada vai sem `--recover`.
  - **Sem reserva**, o abort segue rc=7 stale-listings e cai no gate (D2), inalterado.
  - **Com reserva**, vão ao gate a reserva que sumiu (`cannot find prior`) e a pasta vazia (`Empty …
    listing`): vazia dos dois lados, ele a recupera; vazia só no disco, reprova, e a rodada normal
    retoma quando os arquivos voltam. Uma falha de envio não vai ao gate: a rodada seguinte retoma.
  - **Trava vencida** (ADR-022): deixa de levar a rc=7 quando há reserva.

### Cross-cutting

- **Observabilidade (brief:S3).** Tag dedicada `[BISYNC_AUTORESYNC]`, greppável, no padrão
  das tags de ADR-012, com os desfechos distintos:
  `attempted` · `recovered` · `resumed` (D7) · `skipped (divergent …)` ·
  `skipped (resync real falhou …)`.
  `journalctl --user -u drive-sync --grep "BISYNC_AUTORESYNC"` dá o dispatch.
- **Retomada visível.** Rodada com rc=0 cujo stderr traz `Reverting to prior backup` (NOTICE, visível no
  nível padrão do rclone) loga `[BISYNC_AUTORESYNC] resumed (última rodada boa)`. O token difere de
  `recovered`, que é do gate, porque uma retomada transfere e apaga legitimamente. Se a rodada falha, vale o `[BISYNC_FAIL]`.
- **Sem double-signal com o watchdog (brief:S3).** Auto-recuperação bem-sucedida é
  **silenciosa no notify-send** (só journal), como o reset de degraded de ADR-005 — não
  dispara alerta. O caso divergente/falho permanece degradado e sinaliza pelo caminho
  existente (staleness ADR-005 → watchdog ADR-014). Nenhum `Notifier` novo.
- **Error handling.** Se o `--resync` real (pós-prova) falhar por rc≠0 (ex.: `connection
  refused` / 5xx não-classificado no meio), retorna `False` (degradado NESTE ciclo) **e libera
  o guard** para re-tentar no próximo ciclo — a falha é de execução (transitória), não
  divergência (**D6/emenda #86**; a versão v1 mantinha o guard consumido → latch até restart,
  refutado em campo). Um `AuthDegradedError` ou `StuckJobError` levantado durante o dry-run/resync
  propaga normalmente (o daemon já os trata) e também libera o guard. O TOCTOU dry-run→resync sob o lock serializado (ADR-001) só admite mudança de FS
  local benigna (upload de arquivo novo é desejado, nunca ressurreição); o remote só muda via
  este daemon, que segura o lock — risco benigno, registrado como invalidator.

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
  `--resync --dry-run` (parse de SP-T1); provado no-op → rodar `--resync` real e retornar seu
  resultado; senão → `False`. Guard `set[Path]` em `RcloneEngine`, limpo no sucesso. Tag
  `[BISYNC_AUTORESYNC]` (D5). — implements `brief:J1`; serves `brief:S1`, `brief:S2`,
  `brief:C2`, `brief:C3` — acceptance (EARS):
  - "WHEN um folder aborta com rc=7 stale-listings E o dry-run de `--resync` prova união no-op,
    o SISTEMA SHALL rodar o `--resync` real e retomar o folder com sucesso na MESMA chamada,
    sem intervenção manual." (brief:S1)
  - "IF o dry-run de `--resync` reporta QUALQUER transfer ou delete (divergência real), THEN o
    SISTEMA SHALL NOT disparar `--resync` e SHALL manter o folder degradado + sinalizado; zero
    transfer/delete é disparado pela auto-recuperação." (brief:S2 · C2)
  - "WHILE um folder já teve auto-recuperação tentada no episódio corrente (sem sucesso de
    bisync intermediário), o SISTEMA SHALL NOT re-tentar a auto-recuperação naquele folder
    (sem loop de dry-run)." (D4)
  - depends on: SP-T1, SP-T2, SP-T3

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
  - "WHEN o dry-run prova união no-op E o `--resync` real falha com rc≠0, o SISTEMA SHALL
    manter o folder degradado NAQUELE ciclo (retorna `False`) MAS SHALL liberar o guard de
    1-tentativa, de modo que o próximo ciclo re-tente a auto-recuperação." (D6 · brief:S1)
  - "WHILE a divergência genuína foi provada pelo dry-run (transfer/delete), o SISTEMA SHALL
    manter o guard latcheado no episódio (anti-thrash D4 preservado)." (D4)
  - depends on: SP-T4

- **SP-T7**: `--recover` (D7), log da retomada, novo ADR, e doc-sync em ADR-019, ADR-022,
  `specs/spec-orphaned-lock-max-lock.md` (D6: a trava vencida só leva a rc=7 sem `.lst-old`),
  `CLAUDE.md`, playbook e `config/config.yaml.example`. — implements `brief:J1`; serves
  `brief:S1`, `brief:S2`, `brief:S3`, `brief:C1` — acceptance (EARS), com rclone real entre pastas
  locais, processo morto no meio do envio e trava vencida:
  - "WHEN há rodada boa anterior, o SISTEMA SHALL retomar a pasta na rodada seguinte sem
    `--resync`, um arquivo apagado do disco no intervalo SHALL sumir do remoto, e o journal SHALL
    registrar a retomada."
  - "IF o disco perdeu mais da metade dos arquivos ou ficou vazio, THEN o SISTEMA SHALL NOT
    apagar nada no remoto."
  - "WHEN um arquivo apagado e sincronizado antes do corte é restaurado depois dele, em qualquer
    dos lados, o SISTEMA SHALL mantê-lo nos dois lados."
  - "IF o marker do par não registra a reserva, THEN o comando SHALL NOT conter `--recover`."
  - "WHERE `auto_resync_stale_listings: false`, o comando SHALL NOT conter `--recover`."
  - depends on: SP-T3

## Coverage check (cada item in-scope → ≥1 task)

- `brief:J1` (retomar sozinho) → SP-T4 (sem registro) + SP-T7 (com registro)
- `brief:S1` (MTTR benigno → ~1 ciclo) → SP-T4 (acceptance 1) + SP-T6 (não regride sob falha transitória do resync real) + SP-T7 (acceptance 1)
- `brief:S2` (nenhuma perda fora das regras) → SP-T4 (acceptance 2) + SP-T7 (acceptances 1 e 2)
- `brief:S3` (observabilidade + sem double-signal) → SP-T4 (tag) + SP-T5 (playbook)
- `brief:C1` (exceção restrita/fail-safe) → SP-T3 (kill-switch) + SP-T4 (fail-safe: falha→degradado)
- `brief:C2` (data-safety pela união) → SP-T1 (parse) + SP-T4 (acceptance 2)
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

- **R1 — parse da saída de `rclone bisync --resync --dry-run` é frágil / version-específica.**
  Toda a garantia de data-safety (S2) repousa em detectar corretamente "união no-op". Uma parse
  que falhe para o lado errado (achar no-op quando há divergência) causaria a ressurreição que
  a feature existe para evitar. — mitigação: **SP-T1 (spike dedicado)** fixa o formato em
  v1.74.3 com amostras reais dos dois casos ANTES de SP-T4; fail-safe por construção (parse
  ambígua/erro → trata como NÃO-no-op → não age, segue degradado).
- **R2 — rclone atualiza e muda o formato de saída do dry-run.** — mitigação: o kill-switch
  (D5) permite desligar; SP-T1 registra a versão testada; parse conservadora (fail para
  não-agir). Gatilho de revisão: bump de rclone major/minor.

## Assumptions & invalidators

- **A parse de SP-T1 detecta no-op de forma confiável em v1.74.3** — invalidado se, no build,
  a saída do dry-run não expuser um sinal robusto de "0 operações" (então: escalar para um gate
  alternativo — ex.: `rclone check` dos dois lados — ou manter a feature desligada por default).
- **O `--resync` real dispara apenas após prova no-op, tornando `--resync-mode` inócuo (D3)** —
  invalidado se um caso real mostrar transfer/delete no `--resync` real apesar do dry-run
  no-op (TOCTOU não-benigno) — sinal: um `[BISYNC_AUTORESYNC] recovered` seguido de bytes
  transferidos no log do resync. Improvável sob o lock serializado (ADR-001).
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
