# Problem Brief: auto-recuperação data-safe de rc=7 stale-listings no daemon

- Frozen at: pendente
- Mode: verifiable
- Distilled from dossier: auto-resync-gated-rc7-stale-listings (`.throughline/dossiers/`)
- Brief version: v2
- Status: DRAFT (aguarda aprovação do operador)
- Parent frame: `briefs/recovery-safety-abort-bisync.md` (v1) — este Brief é o braço de CÓDIGO (daemon) da mesma família de recovery; o pai cobre o playbook MANUAL (J1) e defere a auto-recuperação de rc=1 (seu N2) com `Trigger-source: #47`. Este Brief é esse #47.

## Problem statement
Uma queda de rede no meio de um `rclone bisync` longo destrói o estado de listagem (`.lst`) do bisync —
os dados locais e remotos ficam intactos, só o estado de baseline morre — e o daemon passa a abortar
aquela pasta a cada ciclo com um erro stale-listings ("cannot find prior Path1 or Path2 listings / Must
run --resync to recover"), permanecendo degradado **indefinidamente até uma recuperação manual**. O modo
de falha é estrutural em pastas grandes (quanto maior a árvore, mais longa a janela de listagem em que uma
queda de rede corrompe o estado). A pasta quase sempre pode
ser retomada sem violar o espírito de "nunca auto-recuperar divergência genuína": ou existe registro da
última rodada boa, ou só falta enviar arquivos do disco.

## Jobs in scope
- J1: Quando uma interrupção (queda de rede, processo morto, falha de envio) derrubar o estado de
  sincronização de uma pasta, retomá-la sozinho no ciclo seguinte, em vez de deixá-la parada até um conserto
  manual. Há dois casos:
  - **Existe registro da última rodada boa:** retomar a partir dele, com as mesmas regras de uma
    sincronização normal (exclusão se propaga; se os dois lados mudaram, vence o mais novo).
  - **Não existe:** reconstruir o estado, e só com prova de que isso no máximo envia arquivos do disco (C2).

## Non-goals (explicitly out of scope)
- N1: Auto-recuperação do abort too-many-deletes (remoção legítima em massa >50%) — bare scope-boundary
  aqui, mas é um deferral value-affirmed no Brief-pai (seu N2), cujo guard-rail é mais delicado (divergência
  real; a direção da recuperação importa). Este Brief é o gatilho que o pai nomeia. — `Trigger-source:` a
  reavaliação do N2 do Brief-pai — fires when o mecanismo deste Brief (J1) estiver implementado e a extensão
  ao too-many-deletes puder herdar o padrão do pre-check.
- N2: Discriminar o abort stale-listings de outras causas do mesmo exit-code (ex.: colisões
  case-insensitive) — parser de stderr é infra compartilhada, mas a discriminação é eixo próprio. Bare
  scope-boundary: este Brief assume que o classificador reconhece a assinatura stale-listings específica.
- N3: O procedimento de recuperação MANUAL para operador/agente frio — já entregue pelo Brief-pai. Bare
  scope-boundary (superfície distinta: doc vs código).
- N4: Refinar o texto do invariante na doutrina do repo com o caminho de reconstrução-de-baseline — doc,
  sibling. Bare scope-boundary.

## Constraints
- C1: **Preservar o ESPÍRITO do invariante "erros de bisync não auto-recuperam": nunca agir por adivinhação.**
  Só se retoma com registro da última rodada boa ou com a prova de C2; no resto, a pasta fica parada e
  sinalizada. As paradas de proteção continuam valendo depois de uma interrupção: exclusão de mais da metade
  dos arquivos e pasta vazia.
- C2: **Sem registro da última rodada boa, a recuperação é uma UNIÃO (F2):** copia para cada lado o que só
  existe no outro, e não distingue "novo de um lado" de "apagado do outro". O pre-check tem de provar, ANTES
  de agir, que ela no máximo **envia ao remoto arquivos que só existem no disco**:
  - **Item só no remoto reprova:** pode ser algo apagado no disco, que a união **ressuscitaria**.
  - **Arquivo com tamanho ou data diferente nos dois lados reprova:** uma das versões seria sobrescrita.
  - Um proxy raso, que não veja divergência aninhada, é insuficiente; uma verificação que não terminou não
    prova nada.

  Fonte de C1 e C2: recomendação do agente; escolha e risco delegados pelo operador em 2026-12-29 ("Delego").
- C3: **Custo proporcional; roda sob o lock serializado de rclone.** O pre-check ocorre no mesmo caminho
  serializado das chamadas rclone (uma corre por vez). Aceita-se o custo de uma passada de listagem (a
  operação de recuperação faria essa passada de qualquer modo); recusa-se custo que exceda isso
  materialmente (ex.: comparação de hash item-a-item da árvore inteira).

## Success criteria
- S1: O tempo-até-recuperação cai de horas/dias para ~1 ciclo depois que a causa passa. — verifiable: dada
  uma rodada interrompida, a pasta retoma sem intervenção manual (a) quando há registro da última rodada boa,
  com ou sem mudança no disco no intervalo, e (b) quando não há, se só faltam arquivos do disco. Um envio
  maior que o limite de tempo do job continua a cada ciclo de onde parou, desde que nenhum arquivo sozinho
  exceda o limite.
- S2: Nenhuma perda fora das regras da sincronização normal. — verifiable: (a) com registro, uma exclusão
  feita no intervalo se propaga, e exclusão de mais da metade ou pasta vazia param a pasta sem apagar nada;
  (b) sem registro, qualquer item só no remoto ou arquivo diferente nos dois lados impede a ação.
  Limites aceitos:
  - arquivo que subiu na rodada cortada e foi apagado do disco antes da seguinte volta ao disco;
  - sem registro, arquivo apagado do Proton por fora e ainda presente no disco é reenviado;
  - mudança feita entre a prova e a recuperação não é vista pela prova.
- S3: Observabilidade house-style. — verifiable: o dispatch da auto-recuperação (tentada / bem-sucedida /
  reprovada / inconclusiva) é greppável no journal com tag dedicada, no padrão das tags de erro existentes;
  sem double-signal indevido com o watchdog externo.

## Key facts and provenance
- F1: A subject deste Brief é o daemon drive-sync (sync bidirecional com Proton Drive via `rclone bisync`).
  — basis: model-prior.
- F2: A operação de recuperação `rclone bisync --resync` produz um SUPERSET (união) — arquivos presentes só
  no Path2 (remoto) são copiados de volta para o Path1 (local). Logo, disparar recuperação com item só no
  remoto RESSUSCITA no local conteúdo movido/deletado. — basis: retrieved (Brief-pai
  `recovery-safety-abort-bisync.md` F2; incidente drive-sync 2026-08-26, verificado ao vivo).
- F3: Deletar o marker de first-run do bisync (`~/.cache/rclone/bisync/drive-sync.<hash>.initialized`,
  `sync_engine.py:_state_marker_for`) faz o daemon disparar `--resync` no próximo ciclo com os flags/excludes
  EXATOS e ao vivo (git_handling-aware), evitando transcrição manual — este é o mecanismo de auto-cura
  disponível. — basis: retrieved (código + Brief-pai F3, 2026-08-26).
- F4: O safety-check do rclone compara o scan atual de Path1 contra o baseline `.lst`; enquanto o baseline
  não for reconstruído (via resync), o abort persiste — deletar só cópias stale de um lado não resolve. —
  basis: retrieved (Brief-pai F4, 2026-08-26).
- F5: O rclone tem um modo próprio de retomada (`--recover`), que guarda a listagem da última rodada boa e
  volta a ela depois de uma interrupção. Ensaios em pastas locais e numa pasta
  descartável do Proton: retomou, propagou a exclusão feita no
  intervalo e manteve as paradas de C1 (estas só em pastas locais); sem essa listagem, não ajuda. — basis: retrieved (documentação do
  rclone e ensaios v1.76.1, #92, 2026-12-29).
- F6: Incidente-instância: folder grande (~105k arquivos), queda de rede mid-bisync, travado ~38h até
  `--resync` manual; a recuperação manual transferiu 0 B e fez 0 deleções (o caso benigno que este Brief
  auto-cura). — basis: retrieved (incidente drive-sync 2026-08-22/24).
- F7: Existe no repo o precedente de uma exceção-restrita gated-por-probe ao mesmo invariante de
  auto-recover (classe de flakiness transitória de provedor, com auto-resume só após um probe de sucesso
  real) — a forma "exceção restrita + gate + fail-safe para degradado" já está estabelecida. — basis:
  retrieved (ADR-016, 2026-08-27).

- F8: O log do `--resync --dry-run` não distingue uma adição de uma sobrescrita (as duas saem como `Skipped
  copy`); a comparação das listagens dos dois lados distingue. — basis: retrieved (experimento local em #92,
  2026-09-21, rclone v1.74.3).
- F9: Dos 7 pre-checks reprovados cujas listagens ainda existem (2026-09-02 a 2026-12-29), 6 tinham só
  arquivos a mais no disco e 1 tinha também itens só no remoto e versões diferentes. A amostra é a que
  sobreviveu no cache, não o total de reprovações. — basis: retrieved (medição com
  `drive_sync/listing_diff.py`, 2026-12-29).

## Deliberate exclusions (from the dossier)
- Aceitar também itens **só no remoto** quando nada seria sobrescrito — rejeitado: sem baseline vivo, não há
  como separar "arquivo novo no remoto" de "apagado no disco e não propagado" (C2); aconteceu com 164
  arquivos em 2026-10-09 (#106). — recomendação do agente, escolha delegada pelo operador, 2026-12-29.
- Candidato de pre-check "comparação top-level de árvores" (a direção original do item de tracker) —
  carried-narrowed → NÃO adotado como o gate: é um PROXY raso que deixa passar divergência aninhada,
  violando C2 (S2). Sobrevive apenas como otimização possível (early-reject barato antes do pre-check
  data-safe), não como a prova. — decisão de risco do operador, 2026-08-27.
- Candidato de pre-check "comparação de hash item-a-item da árvore inteira" — rejeitado: seguro mas excede
  o custo aceitável (C3) sem ganho sobre a prova de C2.
- A postura "ficar manual / não auto-mutar" (fechar o item como não-vale-resolver) — considerada e NÃO
  adotada: o operador escolheu a auto-recuperação com o gate data-safe mais forte. Registrado como fork
  decidido, não como escopo reduzido.

## Solution-space status (NOT a solution)
- Vehicle: committed (código no daemon). Postura de risco: retomar da última rodada boa quando há registro;
  sem registro, a prova direta de C2.
- Settled when: a fase de solução resolve as mecânicas (flags, critério, vereditos, sinalização).

## Open questions carried forward
- Ao fechar o build: reavaliar se o item de doc do invariante (sibling N4) é satisfeito por ponteiro, e
  re-firar o `Trigger-source` do N2 do Brief-pai (rc=1) agora que J1 existe.
