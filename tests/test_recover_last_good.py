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
from drive_sync.sync_engine import RcloneEngine, _state_marker_for, remote_uri_for

needs_rclone = pytest.mark.skipif(
    shutil.which("rclone") is None, reason="rclone não instalado"
)
_BIG = 9_000_000


class Pair:
    """Um par local ↔ remote com duas rodadas boas, logo com `.lst-old`."""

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

    def sync(self) -> bool:
        return asyncio.run(self.engine.bisync_folder(self.folder))

    def seed(self, rounds: int = 2) -> None:
        for i in range(1, 7):
            (self.src / f"f{i}").write_text(f"conteudo {i}\n")
        for _ in range(rounds):
            assert self.sync()

    def cut(self) -> None:
        """Mata o bisync no meio do envio de um arquivo grande e vence a trava."""
        (self.src / "big").write_bytes(os.urandom(_BIG))
        cmd = self.engine.build_bisync_cmd(self.folder, self.src, self.remote)
        proc = subprocess.Popen(
            cmd + ["--bwlimit", "1M"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 20
            while not list(self.dst.glob("big*.partial")):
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
def test_safety_stops_survive_interruption(make_pair, keep):
    pair = make_pair()
    pair.seed()
    pair.cut()
    for p in list(pair.src.iterdir()):
        if p.name not in keep:
            p.unlink()

    assert not pair.sync()
    assert not pair.sync(), "a segunda rodada também tem de parar"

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


@pytest.mark.parametrize(
    "enabled,marker,expected",
    [(True, True, True), (True, False, False), (False, True, False)],
    ids=["normal", "first-sync", "kill-switch"],
)
def test_recover_only_on_normal_round(make_pair, enabled, marker, expected):
    pair = make_pair(enabled=enabled)
    if marker:
        path = _state_marker_for(pair.src, pair.remote)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    cmds: list[list[str]] = []

    async def fake_run(cmd, timeout=None):
        cmds.append(cmd)
        return 0, "", ""

    with patch("drive_sync.sync_engine._run", fake_run):
        assert pair.sync()
    (cmd,) = [c for c in cmds if "bisync" in c]
    assert ("--recover" in cmd) is expected
    assert ("--resync" in cmd) is not marker


def test_gate_commands_do_not_carry_recover(make_pair):
    pair = make_pair()
    path = _state_marker_for(pair.src, pair.remote)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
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
