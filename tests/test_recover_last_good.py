"""Retomada da última rodada boa via `--recover` (ADR-024, #92, Spec SP-T7).

Integração com o rclone real, passando por `bisync_folder`: o remote é um `alias`
para uma pasta local, o bisync leva SIGKILL no meio de um envio e a trava vence.
"""
import asyncio
import json
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from drive_sync.config import (
    AppConfig,
    CoverageAuditConfig,
    DedupeConfig,
    FolderConfig,
    GitConfig,
    HealthCheckConfig,
    LoggingConfig,
    RcloneConfig,
    WatcherConfig,
)
from drive_sync.sync_engine import (
    _PAIR_PREFIX,
    RcloneEngine,
    _prepare_reserve,
    _state_marker_for,
    remote_uri_for,
)

needs_rclone = pytest.mark.skipif(
    shutil.which("rclone") is None, reason="rclone não instalado"
)
_BIG = 9_000_000


def _write_reserve(bisync_dir: Path) -> None:
    for side in (1, 2):
        (bisync_dir / f"par.path{side}.lst").write_text(
            "# bisync listing v1 from 2026-01-01T00:00:00+0000\n"
            '- 1 - - 2026-01-01T00:00:00.000000000+0000 "f"\n'
        )


class Pair:
    """Um par local ↔ remote sincronizado pelo engine real."""

    def __init__(self, base: Path, enabled: bool = True):
        self.src, self.remote_base = base / "src", base / "remote"
        self.src.mkdir()
        self.remote_base.mkdir()
        self.dst = self.remote_base / "Sync" / "t"
        self.bisync_dir = base / "cache" / "rclone" / "bisync"
        self.app = AppConfig(
            rclone=RcloneConfig(
                remote_name="proton", remote_root="Sync",
                auto_resync_stale_listings=enabled,
            ),
            folders=[], git=GitConfig(), watcher=WatcherConfig(),
            dedupe=DedupeConfig(), health_check=HealthCheckConfig(),
            logging=LoggingConfig(), coverage_audit=CoverageAuditConfig(),
            source_path=Path("/fake/config.yaml"),
        )
        self.folder = FolderConfig(
            name="t", local_path=self.src, remote_subpath="t", auto_exclude=False
        )
        self.engine = RcloneEngine(self.app)
        self.remote = remote_uri_for(self.folder, self.app)
        self.marker = _state_marker_for(self.src, self.remote)

    def sync(self) -> bool:
        return asyncio.run(self.engine.bisync_folder(self.folder))

    def seed(self, rounds: int = 2) -> None:
        for i in range(1, 7):
            (self.src / f"f{i}").write_text(f"conteudo {i}\n")
        for _ in range(rounds):
            assert self.sync()

    def cut(self, name: str = "big") -> None:
        """Mata, no meio de um envio, a rodada que o daemon faria; a trava vence."""
        (self.src / name).write_bytes(os.urandom(_BIG))
        cmd = self.engine.build_bisync_cmd(self.folder, self.src, self.remote)
        if _prepare_reserve(self.marker):
            cmd.append("--recover")
        proc = subprocess.Popen(
            cmd + ["--bwlimit", "1M"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 20
            while not list(self.dst.glob(f"{name}.*.partial")):
                assert proc.poll() is None, "o bisync terminou antes do corte"
                assert time.monotonic() < deadline, "o envio não começou"
                time.sleep(0.05)
        finally:
            proc.kill()
            proc.wait()
        (lck,) = self.bisync_dir.glob("*.lck")
        data = json.loads(lck.read_text())
        data["TimeExpires"] = "2000-01-01T00:00:00-03:00"
        lck.write_text(json.dumps(data))

    def remote_files(self) -> set[str]:
        return {p.name for p in self.dst.iterdir() if not p.name.endswith(".partial")}


@pytest.fixture
def make_pair(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "rclone.conf"))
    (tmp_path / "rclone.conf").write_text(
        f"[proton]\ntype = alias\nremote = {tmp_path / 'remote'}\n"
    )
    return lambda **kw: Pair(tmp_path, **kw)


@needs_rclone
def test_resumes_from_last_good_round_and_propagates_deletion(make_pair, caplog):
    pair = make_pair()
    pair.seed()
    pair.cut()
    (pair.src / "f1").unlink()
    (pair.src / "f3").write_text("editado depois do corte\n")

    with caplog.at_level(logging.INFO, logger="drive_sync.sync_engine"):
        assert pair.sync()

    assert not (pair.src / "f1").exists(), "a exclusão não pode ser desfeita"
    assert pair.remote_files() == {"f2", "f3", "f4", "f5", "f6", "big"}
    assert (pair.dst / "f3").read_text() == "editado depois do corte\n"
    assert (pair.dst / "big").stat().st_size == _BIG
    assert "[BISYNC_AUTORESYNC] resumed" in caplog.text
    assert "[BISYNC_AUTORESYNC] attempted" not in caplog.text, "não devia usar o gate"


@needs_rclone
def test_ordinary_round_does_not_log_resumed(make_pair, caplog):
    pair = make_pair()
    with caplog.at_level(logging.INFO, logger="drive_sync.sync_engine"):
        pair.seed(rounds=3)
    assert "resumed" not in caplog.text


@needs_rclone
@pytest.mark.parametrize("keep", [("f6",), ()], ids=["mass-delete", "empty"])
def test_safety_stops_survive_interruption(make_pair, keep, caplog):
    pair = make_pair()
    pair.seed()
    pair.cut()
    for p in list(pair.src.iterdir()):
        if p.name not in keep:
            p.unlink()

    assert not pair.sync()
    assert not pair.sync(), "a segunda rodada também tem de parar"
    # Prova que parou pela proteção, com a retomada em ação, e não por falta dela.
    stop = "BISYNC_SAFETY_ABORT" if keep else "Empty current Path1 listing"
    assert stop in caplog.text
    assert "cannot find prior" not in caplog.text

    assert {f"f{i}" for i in range(1, 7)} <= pair.remote_files()
    assert {p.name for p in pair.src.iterdir()} == set(keep), "nada volta ao disco"


@needs_rclone
def test_emptied_folder_resumes_when_files_return(make_pair):
    pair = make_pair()
    pair.seed()
    saved = {p.name: p for p in pair.src.iterdir()}
    away = pair.src.parent / "away"
    away.mkdir()
    for p in saved.values():
        shutil.move(p, away / p.name)
    assert not pair.sync()
    for p in away.iterdir():
        shutil.move(p, pair.src / p.name)
    assert pair.sync()
    assert pair.remote_files() == set(saved)


@needs_rclone
def test_kill_switch_off_does_not_resume(make_pair, caplog):
    pair = make_pair(enabled=False)
    pair.seed()
    pair.cut()
    (pair.src / "f1").unlink()
    with caplog.at_level(logging.INFO, logger="drive_sync.sync_engine"):
        assert not pair.sync()
    assert "f1" in pair.remote_files()
    assert "BISYNC_AUTORESYNC" not in caplog.text


@needs_rclone
@pytest.mark.parametrize("side", ["src", "dst"])
@pytest.mark.parametrize("cuts", [1, 2])
def test_file_restored_after_cut_is_kept(make_pair, side, cuts):
    """Apagado e sincronizado antes do corte, restaurado depois: é arquivo novo."""
    pair = make_pair()
    pair.seed()
    backup = pair.src.parent / "f1.bak"
    shutil.copy2(pair.src / "f1", backup)
    (pair.src / "f1").unlink()
    assert pair.sync()
    for n in range(cuts):
        pair.cut(f"big{n}")
    shutil.copy2(backup, getattr(pair, side) / "f1")
    assert pair.sync()
    assert (pair.src / "f1").exists() and (pair.dst / "f1").exists()


@needs_rclone
def test_old_version_restored_after_cut_wins(make_pair):
    pair = make_pair()
    pair.seed()
    backup = pair.src.parent / "f1.bak"
    shutil.copy2(pair.src / "f1", backup)
    (pair.src / "f1").write_text("versão ruim\n")
    assert pair.sync()
    pair.cut()
    shutil.copy2(backup, pair.src / "f1")
    assert pair.sync()
    assert (pair.src / "f1").read_text() == "conteudo 1\n"
    assert (pair.dst / "f1").read_text() == "conteudo 1\n"


@needs_rclone
def test_file_of_last_good_round_deleted_after_cut_stays_deleted(make_pair):
    pair = make_pair()
    pair.seed()
    (pair.src / "novo").write_text("novo\n")
    assert pair.sync()
    pair.cut()
    (pair.src / "novo").unlink()
    assert pair.sync()
    assert not (pair.src / "novo").exists()
    assert "novo" not in pair.remote_files()


@needs_rclone
def test_unexcluded_file_returns_after_cut(make_pair):
    pair = make_pair()
    pair.seed()
    pair.folder.exclude.append("f1")
    assert pair.sync()
    (pair.src / "f1").unlink()
    pair.cut()
    pair.folder.exclude.clear()
    assert pair.sync()
    assert (pair.dst / "f1").exists() and (pair.src / "f1").exists()


@needs_rclone
def test_resumes_when_cut_right_after_first_sync(make_pair):
    pair = make_pair()
    pair.seed(rounds=1)
    pair.cut()
    (pair.src / "f1").unlink()
    assert pair.sync()
    assert "f1" not in pair.remote_files()


@needs_rclone
def test_failed_upload_resumes_without_gate(make_pair, caplog):
    pair = make_pair()
    pair.seed()
    (pair.src / "ruim").write_text("x\n")
    (pair.src / "ruim").chmod(0)
    if os.access(pair.src / "ruim", os.R_OK):
        pytest.skip("rodando como root")
    with caplog.at_level(logging.INFO, logger="drive_sync.sync_engine"):
        assert not pair.sync()
        (pair.src / "ruim").chmod(0o644)
        assert pair.sync()
    assert "attempted" not in caplog.text
    assert "ruim" in pair.remote_files()


@needs_rclone
def test_pair_learned_with_folders_running_together(
    tmp_path, make_pair, monkeypatch
):
    # Lock próprio: com disputa, asyncio.Lock se prende ao event loop do teste.
    monkeypatch.setattr("drive_sync.sync_engine._rclone_lock", asyncio.Lock())
    pair = make_pair()
    folders = []
    for n in ("x", "y", "z"):
        d = tmp_path / n
        d.mkdir()
        (d / "f").write_text(n)
        folders.append(FolderConfig(
            name=n, local_path=d, remote_subpath=n, auto_exclude=False
        ))

    async def two_rounds():
        for _ in range(2):
            assert all(await asyncio.gather(
                *(pair.engine.bisync_folder(f) for f in folders)
            ))
            for f in folders:
                marker = _state_marker_for(f.local_path, remote_uri_for(f, pair.app))
                assert _PAIR_PREFIX in marker.read_text()

    asyncio.run(two_rounds())


@needs_rclone
def test_restored_file_kept_when_previous_round_ended_unseen(make_pair):
    """Rodada concluída sem o daemon ver (restart no meio): `.lst` ainda conta."""
    pair = make_pair()
    pair.seed()
    backup = pair.src.parent / "f1.bak"
    shutil.copy2(pair.src / "f1", backup)
    (pair.src / "f1").unlink()
    cmd = pair.engine.build_bisync_cmd(pair.folder, pair.src, pair.remote)
    subprocess.run(cmd, check=True, capture_output=True)
    pair.cut()
    shutil.copy2(backup, pair.src / "f1")
    assert pair.sync()
    assert (pair.src / "f1").exists() and (pair.dst / "f1").exists()


@needs_rclone
@pytest.mark.parametrize("born_empty", [True, False])
def test_folder_empty_on_both_sides_is_not_stuck(make_pair, born_empty):
    pair = make_pair()
    if born_empty:
        assert pair.sync()
    else:
        pair.seed()
        for side in (pair.src, pair.dst):
            for p in side.iterdir():
                p.unlink()
    assert pair.sync()
    assert pair.sync()


@needs_rclone
def test_unusable_reserve_falls_back_to_gate(make_pair, caplog):
    pair = make_pair()
    pair.seed()
    for lst in pair.bisync_dir.glob("*.lst"):
        lst.write_text("")
    with caplog.at_level(logging.INFO, logger="drive_sync.sync_engine"):
        assert pair.sync()
    assert "[BISYNC_AUTORESYNC] recovered" in caplog.text


def _failed_round(pair: Pair) -> None:
    (pair.src / "ruim").write_text("x\n")
    (pair.src / "ruim").chmod(0)
    if os.access(pair.src / "ruim", os.R_OK):
        pytest.skip("rodando como root")
    assert not pair.sync()
    (pair.src / "ruim").chmod(0o644)


@needs_rclone
@pytest.mark.parametrize("how", ["zero", "half"])
@pytest.mark.parametrize("side", [1, 2])
def test_listing_torn_by_cut_resumes_from_own_copy(make_pair, how, side):
    pair = make_pair()
    pair.seed()
    pair.cut()
    (lst,) = pair.bisync_dir.glob(f"*.path{side}.lst")
    lines = lst.read_text().splitlines(keepends=True)
    lst.write_text("" if how == "zero" else "".join(lines[: len(lines) // 2]))
    (pair.src / "f1").unlink()
    assert pair.sync()
    assert not (pair.src / "f1").exists()
    assert "f1" not in pair.remote_files()


@needs_rclone
@pytest.mark.parametrize("why", ["switch-off", "disk-error", "by-hand"])
def test_unproven_reserve_is_not_used(make_pair, monkeypatch, why):
    """`.lst-old` do rclone é a penúltima; sem cópia do daemon, não há retomada."""
    pair = make_pair()
    pair.seed()
    backup = pair.src.parent / "f1.bak"
    shutil.copy2(pair.src / "f1", backup)
    (pair.src / "f1").unlink()

    def no_space(*_a, **_k):
        raise OSError(28, "No space left on device")

    if why == "by-hand":
        cmd = pair.engine.build_bisync_cmd(pair.folder, pair.src, pair.remote)
        subprocess.run(cmd, check=True, capture_output=True)
        (pair.src / "ruim").write_text("x\n")
        (pair.src / "ruim").chmod(0)
        subprocess.run(cmd, capture_output=True)
        (pair.src / "ruim").chmod(0o644)
    else:
        pair.app.rclone.auto_resync_stale_listings = why != "switch-off"
        assert pair.sync()
        with monkeypatch.context() as m:
            if why == "disk-error":
                m.setattr("drive_sync.sync_engine.shutil.copy2", no_space)
            _failed_round(pair)
        pair.app.rclone.auto_resync_stale_listings = True
    shutil.copy2(backup, pair.src / "f1")
    pair.sync()
    assert (pair.src / "f1").exists(), "o arquivo restaurado não pode ser apagado"


@needs_rclone
def test_own_copy_lives_only_while_round_is_unfinished(make_pair):
    pair = make_pair()
    pair.seed()
    assert not list(pair.bisync_dir.glob("*.good*"))
    pair.cut()
    assert len(list(pair.bisync_dir.glob("*.good[12]"))) == 2
    assert pair.sync()
    assert not list(pair.bisync_dir.glob("*.good*"))


@pytest.mark.parametrize(
    "enabled,marker,expected",
    [
        (True, f"{_PAIR_PREFIX}par\n", True),
        (True, "", False),
        (True, None, False),
        (False, f"{_PAIR_PREFIX}par\n", False),
    ],
    ids=["normal", "legacy-marker", "first-sync", "kill-switch"],
)
def test_recover_only_with_reserve(make_pair, enabled, marker, expected):
    pair = make_pair(enabled=enabled)
    if marker is not None:
        path = _state_marker_for(pair.src, pair.remote)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marker)
        _write_reserve(path.parent)
    cmds: list[list[str]] = []

    async def fake_run(cmd, timeout=None):
        cmds.append(cmd)
        return 0, "", ""

    with patch("drive_sync.sync_engine._run", fake_run):
        assert pair.sync()
    (cmd,) = [c for c in cmds if "bisync" in c]
    assert ("--recover" in cmd) is expected
    assert ("--resync" in cmd) is (marker is None)


def test_gate_commands_do_not_carry_recover(make_pair):
    pair = make_pair()
    path = _state_marker_for(pair.src, pair.remote)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{_PAIR_PREFIX}par\n")
    _write_reserve(path.parent)
    cmds: list[list[str]] = []

    async def fake_run(cmd, timeout=None):
        cmds.append(cmd)
        if "bisync" not in cmd:
            return 0, "", ""
        if "--resync" not in cmd:
            return 7, "", "ERROR : cannot find prior Path1 or Path2 listings"
        return 0, "", "Transferred:   \t          0 B / 0 B, -, 0 B/s, ETA -"

    with patch("drive_sync.sync_engine._run", fake_run):
        assert pair.sync()
    resyncs = [c for c in cmds if "--resync" in c]
    assert len(resyncs) == 2
    assert all("--recover" not in c for c in resyncs)
