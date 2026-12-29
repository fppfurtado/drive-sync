# ADR-023: Sobrescrever rascunho de upload preso no Proton

**Data:** 2026-12-29
**Status:** Aceito

## Origem

- **Tracker:** [#120](https://github.com/fppfurtado/drive-sync/issues/120).
- O rclone cria um rascunho no Proton antes de enviar o conteúdo. Se o envio falha no meio, o rascunho
  fica, e toda tentativa seguinte do mesmo arquivo falha com `a draft exist`. No bisync, um arquivo
  assim aborta o folder inteiro. Em 2026-12-29 isso aconteceu três vezes; em duas, a falha foi
  classificada como `proton_infra` e pausou todos os folders, embora esperar não remova o rascunho.

## Decisão

Passar `--protondrive-replace-existing-draft=true` em toda chamada do rclone, via `_base_cmd()`
(constante `_REPLACE_STALE_DRAFT`), o mesmo ponto único do [ADR-017](ADR-017-campo-2fa-nunca-persistido-flag-override.md).

O flag vem **antes** dos `rclone.global_flags`. No rclone vence a última ocorrência, então
`--protondrive-replace-existing-draft=false` no config desliga o comportamento, sem knob novo.

## Por que é seguro

Lido no código em uso (rclone 1.76.1, Proton-API-Bridge v1.0.5, `handleRevisionConflict`):

| No Proton | O que o flag apaga | Conteúdo já completo |
|---|---|---|
| Arquivo que só tem rascunho | o rascunho | não existe |
| Arquivo completo com rascunho de nova versão | só o rascunho | intacto até a nova versão fechar |

Confirmado ao vivo em 2026-12-29, numa pasta de teste do Proton, matando o envio (`kill -9`) no meio e
comparando o SHA-1 no remoto:

| Caso | Sem o flag | Com o flag |
|---|---|---|
| Arquivo novo | `a draft exist`; nada no remoto | envio concluído, SHA-1 confere |
| Arquivo existente (v1 → v2) | `a draft exist`; v1 intacta | v2 no lugar, SHA-1 confere |

A prova usou `rclone copyto`; o bisync passa pelo mesmo código de envio do backend. O envio simultâneo
por outro cliente não foi testado, só lido no código.

## Consequências

- **Positiva:** um envio interrompido se resolve na tentativa seguinte, sem ação manual.
- **Não conserta** o que interrompe o envio, nem o rc=7 de um job morto pelo limite de tempo (#92).
- **Envio simultâneo por outro cliente:** se outro aparelho estiver enviando o mesmo arquivo, para o
  mesmo caminho, no mesmo instante, o rascunho dele é apagado e o envio dele falha. Há também uma janela
  curta em que esse envio pode terminar entre a consulta e a exclusão; nesse caso a cópia dele no Proton
  é apagada, sem passar pela lixeira. Aceito: exige o mesmo caminho no mesmo instante, e o daemon é o
  escritor normal da pasta `Sync` (ADR-001 serializa as chamadas dele).

**Reabre a decisão:** um segundo escritor regular na mesma pasta remota, ou mudança do flag no rclone.

## Alternativas consideradas

- **Só no `config.yaml` do host.** Resolve esta máquina e deixa o default quebrado. Rejeitada.
- **Só depois de detectar `a draft exist`, com nova rodada.** O bisync já abortou nesse ponto, e repetir
  custa a listagem inteira (cerca de 20 min em `areas`). Rejeitada.
- **Tratar o erro como transitório e esperar.** É o que acontecia: a pausa não remove o rascunho.
