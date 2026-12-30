"""Gate só de envio do auto-resync (ADR-019, #92, #105, Spec SP-T7).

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

import pytest

from drive_sync import sync_engine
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
    RcloneEngine,
    StuckJobError,
    _state_marker_for,
    remote_uri_for,
)

pytestmark = pytest.mark.skipif(
    shutil.which("rclone") is None, reason="rclone não instalado"
)
_BIG = 9_000_000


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
        # O Proton não lista envio incompleto; uma pasta local, sim.
        for partial in self.dst.glob("*.partial"):
            partial.unlink()
        (lck,) = self.bisync_dir.glob("*.lck")
        data = json.loads(lck.read_text())
        data["TimeExpires"] = "2000-01-01T00:00:00-03:00"
        lck.write_text(json.dumps(data))

    def remote_names(self) -> set[str]:
        return {p.name for p in self.dst.iterdir()}

    def tree(self, root: Path) -> dict[str, bytes | None]:
        return {
            str(p.relative_to(root)): None if p.is_dir() else p.read_bytes()
            for p in root.rglob("*")
        }


@pytest.fixture
def pair(tmp_path, monkeypatch):
    conf = tmp_path / "rclone.conf"
    conf.write_text(f"[proton]\ntype = alias\nremote = {tmp_path / 'remote'}\n")
    monkeypatch.setenv("RCLONE_CONFIG", str(conf))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    p = Pair(tmp_path)
    p.seed()
    return p


@pytest.fixture
def calls(monkeypatch):
    """Rodadas do gate que passaram por `_run`: "dry" e "real"."""
    seen: list[str] = []
    real_run = sync_engine._run

    async def spy(cmd, timeout=None):
        if "--resync" in cmd:
            seen.append("dry" if "--dry-run" in cmd else "real")
        return await real_run(cmd, timeout=timeout)

    monkeypatch.setattr(sync_engine, "_run", spy)
    return seen


def test_disk_only_items_recover_in_same_call(pair, calls, caplog):
    pair.cut()
    (pair.src / "novo dir" / "vazio").mkdir(parents=True)
    (pair.src / "novo dir" / "ação.txt").write_text("novo\n")
    before = pair.tree(pair.src)
    with caplog.at_level(logging.INFO):
        assert pair.sync()
    assert calls == ["dry", "real"]
    assert pair.tree(pair.src) == before == pair.tree(pair.dst)
    assert "[BISYNC_AUTORESYNC] recovered" in caplog.text
    assert "4 itens só do disco" in caplog.text
    assert pair.sync() and calls == ["dry", "real"], "volta à rodada normal"


@pytest.mark.parametrize("extra_on_disk", [False, True])
def test_item_only_on_remote_is_not_brought_back(pair, calls, caplog, extra_on_disk):
    pair.cut()
    (pair.src / "f1").unlink()
    if not extra_on_disk:
        (pair.src / "big").unlink()
    remote = pair.tree(pair.dst)
    assert not pair.sync()
    assert not pair.sync()
    assert calls == ["dry"], "o guard evita repetir o dry-run"
    assert not (pair.src / "f1").exists()
    assert pair.tree(pair.dst) == remote
    assert "skipped (divergent: 1 só no remoto (ex.: 'f1')" in caplog.text


@pytest.mark.parametrize("how", ["size", "date", "file-vs-dir"])
def test_item_that_differs_keeps_both_versions(pair, calls, how):
    pair.cut()
    target = pair.dst / "f2"
    if how == "size":
        target.write_text("outra versão\n")
    elif how == "date":
        os.utime(target, (1_700_000_000, 1_700_000_000))
    else:
        target.unlink()
        target.mkdir()
    sides = pair.tree(pair.src), pair.tree(pair.dst)
    assert not pair.sync()
    assert calls == ["dry"]
    assert (pair.tree(pair.src), pair.tree(pair.dst)) == sides


def test_emptied_remote_is_not_refilled(pair, calls, caplog):
    for f in pair.dst.iterdir():
        f.unlink()
    assert not pair.sync()
    assert not pair.sync()
    assert "real" not in calls and not pair.tree(pair.dst)
    assert "remoto vazio" in caplog.text


@pytest.mark.parametrize("born_empty", [True, False])
def test_first_file_of_an_empty_folder_is_sent(pair, calls, born_empty):
    for side in (pair.src, pair.dst):
        for f in side.iterdir():
            f.unlink()
    if born_empty:
        for state in pair.bisync_dir.iterdir():
            state.unlink()
    else:
        pair.marker.unlink()
    assert pair.sync(), "baseline vazio"
    calls.clear()
    (pair.src / "a.txt").write_text("primeiro\n")
    assert pair.sync()
    assert calls == ["dry", "real"]
    assert (pair.dst / "a.txt").read_text() == "primeiro\n"


def test_same_name_in_other_unicode_form_recovers(pair, calls):
    nfc, nfd = "a\u00e7\u00e3o", "ac\u0327a\u0303o"
    (pair.src / nfc).write_text("x\n")
    shutil.copy2(pair.src / nfc, pair.dst / nfd)
    pair.cut()
    assert pair.sync()
    assert calls == ["dry", "real"]
    assert nfd in pair.remote_names() and nfc not in pair.remote_names()


def test_failed_first_run_does_not_reach_the_gate(pair, calls):
    pair.marker.unlink()
    (pair.src / "f1").chmod(0)
    if os.access(pair.src / "f1", os.R_OK):
        pytest.skip("rodando como root")
    (pair.dst / "f1").unlink()
    assert not pair.sync()
    assert calls == ["real"]


def test_summary_skips_track_renames_notice():
    text = (
        "x ERROR : Ignoring --track-renames as it doesn't work with copy or move\n"
        "x ERROR : permission denied\n"
    )
    assert "permission denied" in sync_engine._FIRST_ERROR_RE.search(text).group(0)


def test_file_restored_after_applied_delete_is_kept(pair):
    """A rodada cortada já apagou `f1` do disco; restaurá-lo tem de valer."""
    backup = pair.src.parent / "f1.bak"
    shutil.copy2(pair.src / "f1", backup)
    (pair.dst / "f1").unlink()
    pair.cut()
    assert not (pair.src / "f1").exists(), "a rodada cortada devia ter apagado f1"
    shutil.copy2(backup, pair.src / "f1")
    assert pair.sync()
    assert (pair.src / "f1").read_bytes() == (pair.dst / "f1").read_bytes()


@pytest.mark.parametrize("why", ["rc", "no-listing", "torn-listing", "disk-error"])
def test_inconclusive_dry_run_does_not_act_and_retries(
    pair, calls, monkeypatch, caplog, why
):
    pair.cut()
    spied_run, real_tmp = sync_engine._run, sync_engine.tempfile.TemporaryDirectory

    async def broken(cmd, timeout=None):
        rc, out, err = await spied_run(cmd, timeout=timeout)
        if "--dry-run" in cmd:
            err += "ERROR : detalhe do dry-run\n"
            workdir = Path(cmd[cmd.index("--workdir") + 1])
            (lst,) = workdir.glob("*.path2.lst-dry")
            if why == "rc":
                rc = 1
            elif why == "no-listing":
                lst.unlink()
            else:
                lst.write_text(lst.read_text()[:-20])
        return rc, out, err

    def no_space(*_a, **_k):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        if why == "disk-error":
            m.setattr(sync_engine.tempfile, "TemporaryDirectory", no_space)
        else:
            m.setattr(sync_engine, "_run", broken)
        assert not pair.sync()
    assert "real" not in calls
    assert "skipped (inconclusive" in caplog.text
    assert pair.marker not in pair.engine._autoresync_attempted
    log = pair.src.parent / "state" / "drive-sync" / "last-stderr-bisync-autoresync-t.log"
    assert ("detalhe do dry-run" in log.read_text()) == (why != "disk-error")
    assert sync_engine.tempfile.TemporaryDirectory is real_tmp
    assert pair.sync(), "o ciclo seguinte tenta de novo e recupera"


def test_dry_run_leaves_bisync_cache_untouched(pair, monkeypatch):
    pair.cut()
    snaps: list[dict] = []
    real_run = sync_engine._run

    async def watch(cmd, timeout=None):
        if "--dry-run" not in cmd:
            return await real_run(cmd, timeout=timeout)
        snaps.append(pair.tree(pair.bisync_dir))
        result = await real_run(cmd, timeout=timeout)
        snaps.append(pair.tree(pair.bisync_dir))
        return result

    monkeypatch.setattr(sync_engine, "_run", watch)
    assert pair.sync()
    assert len(snaps) == 2 and snaps[0] == snaps[1]


def test_real_resync_killed_by_time_limit_releases_guard(pair, monkeypatch):
    pair.cut()
    real_run = sync_engine._run

    async def stuck(cmd, timeout=None):
        if "--resync" in cmd and "--dry-run" not in cmd:
            raise StuckJobError(1)
        return await real_run(cmd, timeout=timeout)

    with monkeypatch.context() as m:
        m.setattr(sync_engine, "_run", stuck)
        with pytest.raises(StuckJobError):
            pair.sync()
    assert pair.sync()
