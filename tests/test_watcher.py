"""Tests for watcher.owning_folder — the sub-path deduplication logic."""
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from drive_sync.config import FolderConfig
from drive_sync.watcher import FilesystemWatcher, _DebouncingHandler, owning_folder


def _folder(name: str, path: str) -> FolderConfig:
    return FolderConfig(name=name, local_path=Path(path), remote_subpath=name)


def test_single_folder_matches_child_path():
    folders = [_folder("a", "/home/user/A")]
    result = owning_folder(Path("/home/user/A/file.txt"), folders)
    assert result is not None
    assert result.name == "a"


def test_picks_most_specific_ancestor():
    folders = [
        _folder("parent", "/home/user/A"),
        _folder("child", "/home/user/A/B"),
    ]
    result = owning_folder(Path("/home/user/A/B/file.txt"), folders)
    assert result is not None
    assert result.name == "child"


def test_picks_parent_when_path_not_under_child():
    folders = [
        _folder("parent", "/home/user/A"),
        _folder("child", "/home/user/A/B"),
    ]
    result = owning_folder(Path("/home/user/A/other.txt"), folders)
    assert result is not None
    assert result.name == "parent"


def test_no_match_returns_none():
    folders = [_folder("a", "/home/user/A")]
    result = owning_folder(Path("/home/user/B/file.txt"), folders)
    assert result is None


def test_empty_folder_list_returns_none():
    result = owning_folder(Path("/home/user/A/file.txt"), [])
    assert result is None


def test_exact_root_path_matches():
    folders = [_folder("a", "/home/user/A")]
    result = owning_folder(Path("/home/user/A"), folders)
    assert result is not None
    assert result.name == "a"


def test_sibling_folders_do_not_cross_match():
    folders = [
        _folder("alpha", "/home/user/alpha"),
        _folder("beta", "/home/user/beta"),
    ]
    assert owning_folder(Path("/home/user/alpha/x"), folders).name == "alpha"
    assert owning_folder(Path("/home/user/beta/x"), folders).name == "beta"


# ---------------------------------------------------------------------------
# _DebouncingHandler — eventos de leitura não são mudança (#29)
# ---------------------------------------------------------------------------

def _make_handler():
    from unittest.mock import MagicMock
    from drive_sync.watcher import _DebouncingHandler
    folder = _folder("a", "/home/user/A")
    folder.debounce_seconds = 40
    return _DebouncingHandler(
        folder=folder, all_folders=[folder],
        loop=MagicMock(), queue=MagicMock(), dedupe_subpaths=False,
    )


def test_opened_event_is_ignored():
    from watchdog.events import FileOpenedEvent
    h = _make_handler()
    h.on_any_event(FileOpenedEvent("/home/user/A/.git/config"))
    assert h._timers == {}


def test_closed_no_write_event_is_ignored():
    from watchdog.events import FileClosedNoWriteEvent
    h = _make_handler()
    h.on_any_event(FileClosedNoWriteEvent("/home/user/A/.git/HEAD"))
    assert h._timers == {}


def test_modified_event_schedules_debounce():
    from watchdog.events import FileModifiedEvent
    h = _make_handler()
    h.on_any_event(FileModifiedEvent("/home/user/A/x.txt"))
    assert list(h._timers) == ["a"]
    h._timers["a"].cancel()


def test_closed_after_write_event_schedules_debounce():
    from watchdog.events import FileClosedEvent
    h = _make_handler()
    h.on_any_event(FileClosedEvent("/home/user/A/x.txt"))
    assert list(h._timers) == ["a"]
    h._timers["a"].cancel()


# ---------------------------------------------------------------------------
# Um watch por árvore (#97)
# ---------------------------------------------------------------------------

def _roots(folders):
    from drive_sync.watcher import watch_roots
    return [f.name for f in watch_roots(folders)]


def test_nested_folder_needs_no_watch_of_its_own(tmp_path):
    (tmp_path / "A/B/C").mkdir(parents=True)
    (tmp_path / "AB").mkdir()
    folders = [
        _folder("c", f"{tmp_path}/A/B/C"),
        _folder("a", f"{tmp_path}/A"),
        _folder("ab", f"{tmp_path}/AB"),  # prefixo de string, não subpasta
    ]
    assert sorted(_roots(folders)) == ["a", "ab"]


def test_folder_reached_by_symlink_keeps_its_watch(tmp_path):
    (tmp_path / "A").mkdir()
    (tmp_path / "fora").mkdir()
    (tmp_path / "A/link").symlink_to(tmp_path / "fora")
    folders = [_folder("a", f"{tmp_path}/A"), _folder("l", f"{tmp_path}/A/link")]
    assert _roots(folders) == ["a", "l"]


def test_folder_below_symlink_keeps_its_watch(tmp_path):
    (tmp_path / "A").mkdir()
    (tmp_path / "fora/B").mkdir(parents=True)
    (tmp_path / "A/link").symlink_to(tmp_path / "fora")
    folders = [_folder("a", f"{tmp_path}/A"), _folder("b", f"{tmp_path}/A/link/B")]
    assert _roots(folders) == ["a", "b"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root lista qualquer diretório")
def test_folder_below_unlistable_dir_keeps_its_watch(tmp_path):
    (tmp_path / "A/priv/B").mkdir(parents=True)
    (tmp_path / "A/priv").chmod(0o311)
    try:
        folders = [_folder("a", f"{tmp_path}/A"), _folder("b", f"{tmp_path}/A/priv/B")]
        assert _roots(folders) == ["a", "b"]
    finally:
        (tmp_path / "A/priv").chmod(0o755)


def _names_fired_by(event):
    folders = [
        _folder("a", "/home/user/A"),
        _folder("b", "/home/user/A/B"),
        _folder("d", "/home/user/D"),
    ]
    h = _DebouncingHandler(
        folder=folders[0], all_folders=folders,
        loop=MagicMock(), queue=MagicMock(), dedupe_subpaths=True,
    )
    h.on_any_event(event)
    for t in h._timers.values():
        t.cancel()
    return sorted(h._timers)


def test_lost_events_reach_every_folder_under_the_watch():
    lost = MagicMock(event_type="events_lost", src_path="/home/user/A", dest_path="")
    assert _names_fired_by(lost) == ["a", "b"]


def test_lost_events_name_matches_watchdog():
    from watchdog import events
    from drive_sync.watcher import _EVENTS_LOST
    if not hasattr(events, "EVENT_TYPE_EVENTS_LOST"):
        pytest.skip("este watchdog não emite o evento")
    assert events.EVENT_TYPE_EVENTS_LOST == _EVENTS_LOST


def test_symlink_belongs_to_the_folder_that_holds_it(observed):
    _, after = observed()
    assert after(lambda b: (b / "A/l").symlink_to(b / "A/B")) == ["a"]


@pytest.fixture
def observed(tmp_path):
    """Watcher real (inotify) sobre mãe `A` e filha `A/B`; devolve quem disparou."""
    started = []

    def _start(dedupe=True):
        base = tmp_path.resolve()
        (base / "A/B").mkdir(parents=True)
        (base / "A/antes.txt").write_text("x")
        folders = [_folder("a", f"{base}/A"), _folder("b", f"{base}/A/B")]
        for f in folders:
            f.debounce_seconds = 0.2
        cfg = MagicMock(folders=folders)
        cfg.dedupe.skip_subpaths_of_configured_folders = dedupe
        w = FilesystemWatcher(cfg, loop=MagicMock(), queue=MagicMock())
        fired = []
        with patch.object(_DebouncingHandler, "_fire", lambda self, name: fired.append(name)):
            w.start()
            started.append(w)

        def after(act):
            with patch.object(
                _DebouncingHandler, "_fire", lambda self, name: fired.append(name)
            ):
                act(base)
                time.sleep(1.0)
            return sorted(set(fired))

        return w, after

    yield _start
    for w in started:
        w.stop()


def test_change_in_child_fires_only_child(observed):
    w, after = observed()
    assert len(w.observer.emitters) == 1
    assert after(lambda b: (b / "A/B/novo.txt").write_text("x")) == ["b"]


def test_change_in_parent_fires_only_parent(observed):
    _, after = observed()
    assert after(lambda b: (b / "A/novo.txt").write_text("x")) == ["a"]


def test_move_from_parent_to_child_fires_both(observed):
    _, after = observed()
    assert after(lambda b: (b / "A/antes.txt").rename(b / "A/B/antes.txt")) == ["a", "b"]


def test_move_event_alone_reaches_origin_and_destination():
    """O watchdog costuma emitir também o modified da pasta de destino, que mascara
    o caso no teste real; não quando o destino é a própria raiz da filha."""
    from watchdog.events import DirMovedEvent
    assert _names_fired_by(DirMovedEvent("/home/user/A/tmp", "/home/user/A/B")) == ["a", "b"]


def test_without_dedupe_both_react(observed):
    w, after = observed(dedupe=False)
    assert len(w.observer.emitters) == 2
    assert after(lambda b: (b / "A/B/novo.txt").write_text("x")) == ["a", "b"]
