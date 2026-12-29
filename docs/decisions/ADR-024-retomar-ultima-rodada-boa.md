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

A rodada normal de bisync leva `--recover`. O rclone guarda uma listagem de reserva de uma rodada boa (`.lst-old`) e,
quando a atual se perdeu, volta a ela e segue as regras de uma rodada normal.

- **Onde entra:** só em `bisync_folder`, quando a chamada não leva `--resync`. A primeira sincronização, o gate
  e o `--dry-run-resync` não o levam.
- **Kill-switch:** o mesmo `rclone.auto_resync_stale_listings`; `false` desliga a retomada e o gate.
- **Sem `.lst-old`** (até a segunda rodada boa da pasta), o abort segue para o gate do ADR-019.
- **Journal:** `[BISYNC_AUTORESYNC] resumed (última rodada boa)`. Token diferente do `recovered` do gate, porque
  a retomada transfere e apaga legitimamente.

## Por que é seguro

O `--resync` é uma união e não distingue "novo de um lado" de "apagado do outro". A retomada tem o registro
anterior, então distingue. Ensaios com rclone v1.76.1, matando o processo no meio de um envio:

| Depois do corte | Sem `--recover` | Com `--recover` |
|---|---|---|
| Exclusão, renomeação e edição no disco | rc=7 | retoma e propaga as três |
| Mesmo arquivo editado nos dois lados | rc=7 | vence o mais novo, como sempre |
| Mais da metade apagada no disco | rc=7 | para em `too many deletes` |
| Disco vazio | rc=7 | para (rc=7), nada apagado; retoma quando os arquivos voltam |

A primeira linha foi repetida no Proton, em pasta descartável, com `--recover --resilient`. As outras são de
pastas locais. Regressão em `tests/test_recover_last_good.py`.

## Limites aceitos

- Arquivo que subiu na rodada cortada e foi apagado do disco antes da seguinte **volta ao disco**: o registro
  é anterior a ele. Risco delegado pelo operador e aprovado no Spec em 2026-12-29.
- `.lst-old` pode ser anterior ao último `--resync`, até a próxima rodada normal. No ensaio desse caso, nenhum
  arquivo se perdeu.

## Alternativas consideradas

- **O gate aceitar "arquivo existe só no disco":** serviria só à pasta nova cortada antes da segunda rodada boa.
  Reabre se uma pasta com a retomada ligada for reprovada no gate só por arquivos a mais no disco.
- **`--resilient` junto:** sem ganho nos ensaios; `--recover` sozinho cobriu também a falha de envio de um
  arquivo.
