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
`--protondrive-replace-existing-draft=false` em `rclone.global_flags` (`config.yaml`) desliga o
comportamento, sem knob novo. Só a forma com `=` funciona: `false` como item separado da lista vira
comando desconhecido e derruba toda chamada. O valor no `rclone.conf` é ignorado, porque a linha de
comando tem precedência.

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

- **Positiva:** a retentativa do rclone, na mesma execução, substitui o rascunho e conclui o envio; um
  erro transitório deixa de abortar o folder. Vale também para rascunhos deixados por execuções
  anteriores.
- **Não conserta o depois do aborto:** se a execução abortar mesmo assim (ou for morta pelo limite de
  tempo), o bisync já inicializado fica em rc=7, e o auto-resync recusa enquanto faltar arquivo (#92).
- **Risco de travamento em arquivos acima de 4 MB.** No Proton-API-Bridge v1.0.5, cada falha de envio de
  um arquivo com mais de um bloco prende até 7 das 20 vagas de upload do processo
  ([rclone#10224](https://github.com/rclone/rclone/issues/10224), correção aberta em
  rclone/Proton-API-Bridge#8). Sem o flag, a retentativa parava em `a draft exist` e a execução
  terminava. Com ele, o rclone continua tentando, e cerca de 3 falhas dessas na mesma execução podem
  travá-lo. O travamento segura a fila de todos os folders (ADR-001) até o limite de tempo (ADR-018, 2h
  por default; **sem limite se `max_job_runtime_seconds: 0`**). Arquivos de até 4 MB não são afetados.
  Neste host, em 2026-12-29, 540 de 135.391 arquivos (0,4%) passavam de 4 MB.
- **Envio simultâneo por outro cliente:** se outro aparelho estiver enviando o mesmo arquivo, para o
  mesmo caminho, no mesmo instante, o rascunho dele é apagado e o envio dele falha. Há também uma janela
  curta em que esse envio pode terminar entre a consulta e a exclusão; nesse caso a cópia dele no Proton
  é apagada, sem passar pela lixeira. Aceito: exige o mesmo caminho no mesmo instante, e o daemon é o
  escritor normal da pasta `Sync` (ADR-001 serializa as chamadas dele).

**Reabre a decisão:** `[STUCK_JOB]` recorrente com `502` em `storage/blocks`; a chegada da correção do
rclone#10224 (elimina o risco de travamento); um segundo escritor regular na mesma pasta remota, ou mudança do flag no rclone.

## Alternativas consideradas

- **Só no `config.yaml` do host.** Resolve esta máquina e deixa o default quebrado. Rejeitada.
- **Só depois de detectar `a draft exist`, com nova rodada.** O bisync já abortou nesse ponto, e repetir
  custa a listagem inteira (cerca de 20 min em `areas`). Rejeitada.
- **Tratar o erro como transitório e esperar.** É o que acontecia: a pausa não remove o rascunho.
