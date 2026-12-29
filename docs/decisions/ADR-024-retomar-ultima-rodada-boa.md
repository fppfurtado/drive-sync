# ADR-024: Retomar da última rodada boa depois de uma interrupção

**Data:** 2026-12-29
**Status:** Aceito

## Origem

- **Tracker:** [#92](https://github.com/fppfurtado/drive-sync/issues/92). Brief
  `briefs/auto-resync-gated-rc7-stale-listings.md` v2, Spec `specs/spec-autoresync-rc7-stale-listings.md` v3 (D7).
- Um bisync interrompido (rede, processo morto, falha de envio) deixa a pasta em rc=7. O gate do
  [ADR-019](ADR-019-auto-resync-gated-rc7-stale-listings.md) só a recupera se as duas árvores coincidirem,
  e recusa o caso comum: arquivos ainda por enviar ou apagados no intervalo.

## Decisão

A rodada normal de bisync leva `--recover`: quando a listagem atual se perdeu, o rclone volta à de reserva
(`.lst-old`) e segue as regras de uma rodada normal.

- **A reserva é a última rodada boa, e quem garante é o daemon.** O rclone deixa em `.lst-old` a *penúltima*;
  retomar dela esquece a última rodada e pode apagar um arquivo restaurado (reproduzido). O daemon mantém cópia
  própria (`drive-sync.<hash>.good1` e `.good2`, `_prepare_reserve`):
  - no começo da rodada, copia `.lst` se ele está inteiro, e põe a cópia em `.lst-old`;
  - se `.lst` falta ou foi cortado no meio da gravação, usa a cópia de quando a rodada interrompida começou;
  - o sucesso da rodada apaga a cópia, então ela nunca é de antes da última rodada boa.
- **Inteiro** quer dizer que os dois lados listam o mesmo conteúdo, o que uma rodada boa garante. Medido em
  2026-12-29 nas 13 pastas ativas: nenhuma diferença em até 32 mil itens, 0,7 s na maior.
- **Na dúvida, não retoma:** sem o nome das listagens no marker, sem cópia que bata ou com erro de disco, a
  rodada vai sem `--recover`.
- **Onde entra:** só em `bisync_folder`, quando a chamada não leva `--resync`. A primeira sincronização, o gate
  e o `--dry-run-resync` não o levam.
- **Gate do ADR-019:** atua quando não há reserva e quando a pasta está vazia. Uma falha de envio não passa por
  ele; a rodada seguinte retoma.
- **Kill-switch:** o mesmo `rclone.auto_resync_stale_listings`; `false` desliga a retomada e o gate.
- **Journal:** `[BISYNC_AUTORESYNC] resumed (última rodada boa)`. Token diferente do `recovered` do gate, porque
  a retomada transfere e apaga legitimamente. A linha falta se a rodada que voltou à reserva falhar por outro
  motivo e só a seguinte concluir.

## Por que é seguro

O `--resync` é uma união e não distingue "novo de um lado" de "apagado do outro". A retomada tem o registro
anterior, então distingue. Ensaios com rclone v1.76.1, matando o processo no meio de um envio:

| Depois do corte | Sem `--recover` | Com `--recover` |
|---|---|---|
| Exclusão, renomeação e edição no disco | rc=7 | retoma e propaga as três |
| Mesmo arquivo editado nos dois lados | rc=7 | vence o mais novo, como sempre |
| Mais da metade apagada no disco | rc=7 | para em `too many deletes` |
| Disco vazio | rc=7 | para (rc=7), nada apagado; retoma quando os arquivos voltam |

A primeira linha foi repetida no Proton, em pasta descartável, com `--recover --resilient` e a reserva do próprio
rclone. As outras são de
pastas locais. Regressão em `tests/test_recover_last_good.py`.

## Limites aceitos

- **O que subiu na rodada cortada não está no registro**, então desfazê-lo no disco antes da rodada seguinte
  não vale: arquivo apagado volta ao disco, e versão antiga restaurada com a data original perde para a que subiu.

## Alternativas consideradas

- **O gate aceitar "arquivo existe só no disco":** serviria só à pasta que perdeu a reserva.
  Reabre se uma pasta com a retomada ligada for reprovada no gate só por arquivos a mais no disco.
- **`--resilient` junto:** sem ganho nos ensaios; `--recover` sozinho cobriu também a falha de envio de um
  arquivo.
