"""Diagnóstico `--dry-run-resync <folder>` (#94).

Responde, ANTES de qualquer ação, à pergunta que governa o recovery de um abort
rc=7: **o `--resync` deste folder só enviaria itens do disco (seguro), ou traria
algo de volta do Proton ou sobrescreveria conteúdo divergente?** O critério é o
mesmo do gate automático (`Divergence.upload_only`, ADR-019), menos num caso: só o
gate sabe que o Proton já estava vazio na última rodada boa.

Existe porque o playbook manual pedia ao operador (a) um pré-check que só compara
o top-level — cego para a divergência que de fato decide — e (b) transcrever ~45
flags/excludes à mão para rodar o dry-run, com o risco de o veredito não
corresponder ao que o daemon faria. Aqui os flags vêm de
`RcloneEngine.build_bisync_cmd`, a mesma fonte que o daemon usa.

Não muta nada: roda com `--dry-run` e num `--workdir` temporário próprio, de modo
que o cache de bisync real (`~/.cache/rclone/bisync`) fica intocado — o daemon
pode seguir rodando sem ver estado estranho.
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from .config import AppConfig, FolderConfig
from .git_handler import bundle_repos, classify_repos, repo_excludes
from .listing_diff import Divergence, ListingParseError, classify_dry_run
from .sync_engine import (
    AuthDegradedError,
    RcloneEngine,
    StuckJobError,
    _run,
    remote_uri_for,
)

# Limite de paths listados por seção no relatório (o resto vira "… e mais N").
_MAX_SHOWN = 20


class DryRunResyncError(Exception):
    """Falha ao produzir um veredito (folder inválido, rclone falhou, parse)."""


def _format_section(title: str, paths: list[str]) -> list[str]:
    if not paths:
        return []
    out = [f"{title} ({len(paths)}):"]
    for p in paths[:_MAX_SHOWN]:
        out.append(f"  {p}")
    if len(paths) > _MAX_SHOWN:
        out.append(f"  … e mais {len(paths) - _MAX_SHOWN}")
    return out


def render_report(folder_name: str, remote: str, div: Divergence) -> str:
    """Relatório legível, com o veredito data-safe em destaque."""
    lines = [f"folder: {folder_name}", f"remote: {remote}", ""]

    if div.is_noop:
        lines.append("VEREDITO: união NO-OP — as duas árvores já batem.")
        lines.append("")
        lines.append("O `--resync` reconstruiria o baseline sem transferir nada.")
        lines.append(f"({div.identical} paths idênticos nos dois lados)")
        return "\n".join(lines)

    lines.extend(_format_section("Só no Path1 (local) — seriam ENVIADOS", div.only_path1))
    if div.only_path1:
        lines.append("")
    lines.extend(_format_section("Só no Path2 (remote) — seriam BAIXADOS", div.only_path2))
    if div.only_path2:
        lines.append("")
    lines.extend(
        _format_section(
            "Divergentes nos DOIS lados — seriam SOBRESCRITOS (perda do lado perdedor)",
            div.overwrites,
        )
    )
    if div.overwrites:
        lines.append("")

    if div.upload_only:
        lines.append("VEREDITO: SÓ-ADIÇÕES — data-safe.")
        lines.append("")
        lines.append(
            "Os itens acima só existem no disco: o `--resync` apenas os envia.\n"
            "Recovery pelo playbook rc=7 (deletar o marker do par) é seguro."
        )
    elif div.overwrites:
        lines.append("VEREDITO: TEM OVERWRITE — NÃO é data-safe.")
        lines.append("")
        lines.append(
            "Arquivos divergentes existem nos DOIS lados com size/mtime diferente. Um\n"
            "`--resync` sobrescreveria o lado perdedor, destruindo aquela versão —\n"
            "e no log isso apareceria como uma inócua `Skipped copy`.\n"
            "Decida a direção conscientemente antes de agir (playbook rc=7)."
        )
    elif div.remote_emptied:
        lines.append("VEREDITO: PROTON VAZIO — confira antes de recuperar.")
        lines.append("")
        lines.append(
            "O disco tem itens e a pasta no Proton, nenhum. O `--resync` reenviaria tudo.\n"
            "Se o Proton foi esvaziado de propósito, não recupere (playbook rc=7). Se a\n"
            "pasta sempre foi vazia e só agora ganhou arquivo, recuperar é seguro."
        )
    else:
        lines.append("VEREDITO: TRAZ DE VOLTA DO PROTON — confira antes de recuperar.")
        lines.append("")
        lines.append(
            "O `--resync` baixaria ao disco os itens que só existem no Proton. Se algum\n"
            "foi apagado ou movido no disco, apague-o antes no Proton e rode de novo\n"
            "(playbook rc=7)."
        )
    lines.append("")
    lines.append(f"({div.identical} paths idênticos nos dois lados)")
    return "\n".join(lines)


async def _classify(
    cfg: AppConfig, folder: FolderConfig, workdir: Path
) -> tuple[str, Divergence]:
    engine = RcloneEngine(cfg)
    remote = remote_uri_for(folder, cfg)
    extra_excludes: list[str] = []
    if folder.git_handling == "skip":
        raise DryRunResyncError("pasta com git_handling=skip: o daemon não roda bisync nela.")
    if folder.git_handling == "bundle" and bundle_repos(folder, cfg.git):
        raise DryRunResyncError(
            "pasta com git_handling=bundle e repositórios: o daemon não roda bisync nela."
        )
    if folder.git_handling == "auto":
        classifications = classify_repos(folder, cfg.git)
        if any(c.repo_subpath == "" for c in classifications):
            raise DryRunResyncError(
                f"{folder.local_path} é um repositório git: o daemon não roda bisync nele."
            )
        extra_excludes = repo_excludes(classifications)
    cmd = engine.build_bisync_cmd(folder, folder.local_path, remote, extra_excludes)
    cmd += ["--resync", "--dry-run", "--workdir", str(workdir)]

    # Teto de runtime pelo mesmo knob do daemon (ADR-018/#45): um job rclone pode
    # pendurar indefinidamente — o incidente que motivou o ADR segurou o lock 14h.
    # Sem teto, um uso scriptado (o exit code é contrato) travaria para sempre.
    timeout = engine._job_timeout(folder)  # noqa: SLF001
    rc, _out, err = await _run(cmd, timeout=timeout)
    # rc≠0 não prova nada, mesmo que as listagens existam (mesma regra do gate).
    if rc != 0:
        raise DryRunResyncError(
            f"rclone falhou (rc={rc}); nenhum veredito produzido.\n{err.strip()[-800:]}"
        )
    try:
        div = classify_dry_run(workdir)
    except ListingParseError as exc:
        raise DryRunResyncError(str(exc)) from exc
    return remote, div


def run_dry_run_resync(cfg: AppConfig, folder_name: str) -> int:
    """Executa o diagnóstico e imprime o relatório.

    Exit code: 0 = seguro (no-op ou só-adições) · 1 = traz item de volta do Proton,
    tem overwrite ou Proton vazio · 2 = erro, sem veredito.
    O código é o contrato para scripting; o relatório é para o operador.
    """
    folder = next((f for f in cfg.folders if f.name == folder_name), None)
    if folder is None:
        known = ", ".join(f.name for f in cfg.folders) or "(nenhum)"
        print(f"erro: folder {folder_name!r} não existe no config. Conhecidos: {known}")
        return 2

    try:
        with tempfile.TemporaryDirectory(prefix="drive-sync-dryrun-") as tmp:
            remote, div = asyncio.run(_classify(cfg, folder, Path(tmp)))
    except AuthDegradedError as exc:
        # NUNCA cair no exit 1: esse código é veredito de divergência e um
        # script o leria como veredito de divergência destrutiva. Uma falha de
        # auth não é veredito algum — é ausência de veredito (exit 2).
        print(
            f"erro: autenticação degradada ({exc}) — nenhum veredito produzido.\n"
            "Recupere a auth primeiro (ADR-003: `rclone config reconnect proton:` "
            "+ restart, ou aguarde, conforme o kind) e rode de novo."
        )
        return 2
    except StuckJobError as exc:
        print(
            f"erro: o dry-run excedeu o teto de runtime ({exc}) e foi morto — "
            "nenhum veredito produzido.\n"
            "Aumente `rclone.max_job_runtime_seconds` (ou o override do folder) "
            "se o folder é legitimamente grande."
        )
        return 2
    except (DryRunResyncError, OSError) as exc:
        print(f"erro: {exc}")
        return 2

    print(render_report(folder.name, remote, div))
    return 0 if div.upload_only else 1
