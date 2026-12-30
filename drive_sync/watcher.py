"""Observa o filesystem e enfileira jobs de sincronização.

Características importantes:

1. Debounce: alterações em rajada (ex.: salvar um arquivo grande gera
   centenas de eventos) viram um único job, disparado X segundos após
   o último evento.

2. Deduplicação de subpastas configuradas: se /home/user/A e /home/user/A/B
   estão ambas no config, alterações dentro de B não disparam o job de A
   *além* do job de B — caso contrário, B seria sincronizado duas vezes
   (como sub de A e como tarefa própria). B também não ganha watch próprio
   quando o de A a alcança: os eventos dela vão para o job de B.

3. Os jobs são posts em uma asyncio.Queue; o "scheduler" do daemon
   consome essa fila com N workers em paralelo.
"""
from __future__ import annotations

import asyncio
import errno
import logging
import os
import threading
import time
from pathlib import Path

from watchdog.events import (
    EVENT_TYPE_CLOSED_NO_WRITE,
    EVENT_TYPE_OPENED,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from .config import AppConfig, FolderConfig

# Eventos que NÃO representam mudança no FS (#29) — filtrados no handler.
_READ_ONLY_EVENT_TYPES = frozenset({EVENT_TYPE_OPENED, EVENT_TYPE_CLOSED_NO_WRITE})

# Literal, não import: só versões recentes do watchdog definem o evento.
_EVENTS_LOST = "events_lost"

log = logging.getLogger(__name__)


class WatchLimitError(RuntimeError):
    """Esgotamento de recursos inotify (ENOSPC watches / EMFILE instances).

    Condição de ambiente, não bug: o watcher não pode subir, mas o daemon
    pode continuar em poll-only via periodic full-sync (#20).
    """


_WATCH_LIMIT_ERRNOS = frozenset({errno.ENOSPC, errno.EMFILE})


# ---------------------------------------------------------------------------
# Resolução de qual tarefa "dona" cobre um caminho — usada para dedupe
# ---------------------------------------------------------------------------
def owning_folder(path: Path, folders: list[FolderConfig]) -> FolderConfig | None:
    """Retorna a tarefa cujo local_path é o ancestral *mais específico* de path.

    Ex.: folders = [A=~/X, B=~/X/Y]
         path=~/X/Y/file.txt → devolve B (mais específico).
         path=~/X/file.txt   → devolve A.
    """
    best: FolderConfig | None = None
    best_len = -1
    for f in folders:
        try:
            path.relative_to(f.local_path)
        except ValueError:
            continue
        n = len(f.local_path.parts)
        if n > best_len:
            best_len = n
            best = f
    return best


def watch_roots(folders: list[FolderConfig]) -> list[FolderConfig]:
    """Tarefas que precisam de watch próprio: as que nenhuma outra já cobre (#97).

    O watch é recursivo, então o de ~/X já vê tudo sob ~/X/Y. Registrar os dois
    percorre a árvore duas vezes, e o registro domina o tempo de partida. Fica
    com watch próprio a pasta que o watch de cima não alcança (`_reaches`).

    Limite: a decisão é da partida. Se ~/X/Y, ou um diretório no caminho até
    ela, virar symlink ou perder a leitura com o daemon rodando, ela fica só no
    ciclo periódico até o próximo restart.
    """
    roots: list[FolderConfig] = []
    for f in sorted(folders, key=lambda f: len(f.local_path.parts)):
        if not any(_reaches(r.local_path, f.local_path) for r in roots):
            roots.append(f)
    return roots


def _reaches(root: Path, path: Path) -> bool:
    """True se o watch recursivo de `root` chega a `path`.

    O watchdog não segue symlink e pula em silêncio diretório que não pode listar.
    """
    if not path.is_relative_to(root):
        return False
    while path != root:
        if path.is_symlink() or not os.access(path.parent, os.R_OK | os.X_OK):
            return False
        path = path.parent
    return True


# ---------------------------------------------------------------------------
# Handler do watchdog que apenas posta na fila (com debounce por tarefa)
# ---------------------------------------------------------------------------
class _DebouncingHandler(FileSystemEventHandler):
    """Recebe os eventos de uma árvore e enfileira a tarefa dona de cada um.

    Com `dedupe_subpaths`, o dono é a tarefa mais específica que cobre o path,
    que pode ser uma subpasta configurada sem watch próprio (`watch_roots`).
    Sem ele, só a tarefa `folder` reage.
    """

    def __init__(
        self,
        folder: FolderConfig,
        all_folders: list[FolderConfig],
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[str],
        dedupe_subpaths: bool,
    ):
        super().__init__()
        self.folder = folder
        self.all_folders = all_folders
        self.loop = loop
        self.queue = queue
        self.dedupe = dedupe_subpaths
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def _owner(self, raw_path: str | bytes) -> FolderConfig:
        """Tarefa que deve reagir a uma mudança em `raw_path`.

        O path não é resolvido: um symlink pertence a quem o contém, não à
        tarefa para onde aponta.
        """
        if not self.dedupe:
            return self.folder
        path = Path(os.fsdecode(raw_path))
        return owning_folder(path, self.all_folders) or self.folder

    def _covered(self) -> list[FolderConfig]:
        """Tarefas sob a raiz deste watch.

        Inclui as que têm watch próprio: num estouro elas são enfileiradas duas
        vezes, o que custa no máximo um sync a mais.
        """
        if not self.dedupe:
            return [self.folder]
        root = self.folder.local_path
        return [f for f in self.all_folders if f.local_path.is_relative_to(root)]

    def on_any_event(self, event: FileSystemEvent) -> None:
        # Leituras não são mudança (#29): watchdog >= 4 emite opened/
        # closed_no_write — as leituras do PRÓPRIO classify (git remote -v,
        # find_git_repos) retroalimentavam o watcher num loop perpétuo no
        # ritmo do debounce; qualquer leitor externo (ls, IDE) idem.
        if event.event_type in _READ_ONLY_EVENT_TYPES:
            return
        # Fila do kernel estourou: não há como saber qual tarefa mudou.
        if event.event_type == _EVENTS_LOST:
            for folder in self._covered():
                self._debounce(folder)
            return
        # Eventos de diretório também contam — criação de pasta vazia é um
        # caso real. Um move entre duas tarefas da mesma árvore chega como um
        # evento só, e as duas mudaram: a da origem e a do destino.
        owners: dict[str, FolderConfig] = {}
        for raw_path in (event.src_path, event.dest_path):
            if raw_path:
                owner = self._owner(raw_path)
                owners[owner.name] = owner
        for owner in owners.values():
            self._debounce(owner)

    def _debounce(self, folder: FolderConfig) -> None:
        with self._lock:
            previous = self._timers.get(folder.name)
            if previous is not None:
                previous.cancel()
            timer = threading.Timer(folder.debounce_seconds, self._fire, (folder.name,))
            timer.daemon = True
            self._timers[folder.name] = timer
            timer.start()

    def _fire(self, name: str) -> None:
        log.debug("Debounce expirou para tarefa %r — enfileirando.", name)
        # Posta na asyncio.Queue de forma thread-safe.
        asyncio.run_coroutine_threadsafe(self.queue.put(name), self.loop)


# ---------------------------------------------------------------------------
# Watcher de alto nível (gerencia 1 Observer com vários handlers)
# ---------------------------------------------------------------------------
class FilesystemWatcher:
    def __init__(
        self,
        cfg: AppConfig,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[str],
    ):
        self.cfg = cfg
        self.loop = loop
        self.queue = queue
        self.observer = Observer()
        self._enabled_folders = [f for f in cfg.folders if f.enabled]

    def start(self) -> None:
        """Agenda watches recursivos e sobe o Observer.

        Pré-condição: os local_paths existem — materialização é setup do
        daemon (`_ensure_local_paths`), compartilhado com o modo poll-only.
        O try cobre APENAS a superfície inotify (schedule/start): um ENOSPC
        de outra origem (ex.: disco cheio) não pode ser classificado como
        esgotamento de watches.

        Raises:
            WatchLimitError: esgotamento inotify (ENOSPC/EMFILE) no setup —
                watches parciais já criados são liberados (best-effort)
                antes do raise (sem watcher parcial: daria falsa sensação
                de sync em tempo real por folder).
        """
        dedupe = self.cfg.dedupe.skip_subpaths_of_configured_folders
        # Sem dedupe, mãe e filha reagem ao mesmo evento: cada uma com seu watch.
        roots = watch_roots(self._enabled_folders) if dedupe else self._enabled_folders
        root_names = {f.name for f in roots}
        try:
            for folder in roots:
                handler = _DebouncingHandler(
                    folder=folder,
                    all_folders=self._enabled_folders,
                    loop=self.loop,
                    queue=self.queue,
                    dedupe_subpaths=dedupe,
                )
                self.observer.schedule(handler, str(folder.local_path), recursive=True)
            for folder in self._enabled_folders:
                log.info(
                    "Observando %s (debounce=%ds%s)",
                    folder.local_path,
                    folder.debounce_seconds,
                    "" if folder.name in root_names else ", pelo watch da pasta de cima",
                )

            # O custo está aqui, não no schedule(): um watch por diretório (#97).
            started = time.monotonic()
            self.observer.start()
            log.info("Watches registrados em %.1fs.", time.monotonic() - started)
        except OSError as exc:
            if exc.errno not in _WATCH_LIMIT_ERRNOS:
                raise
            self._teardown_partial()
            raise WatchLimitError(
                f"inotify esgotado ({errno.errorcode.get(exc.errno, exc.errno)}: {exc})"
            ) from exc

    def _teardown_partial(self) -> None:
        """Libera watches/emitters criados antes do esgotamento — best-effort.

        Passo a passo: falha num passo não pula os seguintes — pular o stop()
        deixaria emitters vivos enfileirando eventos com o daemon em poll-only.
        WARNING (não DEBUG): teardown incompleto significa watches retidos que
        o operador precisa saber que só um restart libera.
        """
        try:
            self.observer.unschedule_all()
        except Exception as exc:  # noqa: BLE001
            log.warning("Teardown parcial: unschedule_all falhou: %s", exc)
        try:
            self.observer.stop()
            if self.observer.is_alive():
                self.observer.join(timeout=5)
        except Exception as exc:  # noqa: BLE001
            log.warning("Teardown parcial: stop do observer falhou: %s", exc)

    def stop(self) -> None:
        self.observer.stop()
        self.observer.join(timeout=5)
