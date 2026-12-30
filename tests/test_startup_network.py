"""Espera de rede na partida (#97): segue assim que responde, com teto."""
import asyncio
import time
from types import SimpleNamespace

from drive_sync import daemon


def _wait(limit, monkeypatch, answers):
    """Roda a espera com respostas roteirizadas; devolve (sondas, duração)."""
    calls = []

    async def fake(timeout):
        calls.append(timeout)
        return answers(len(calls))

    monkeypatch.setattr(daemon, "_network_reachable", fake)
    monkeypatch.setattr(daemon, "_NETWORK_PROBE_INTERVAL_SECONDS", 0.05)
    stub = SimpleNamespace(
        cfg=SimpleNamespace(watcher=SimpleNamespace(startup_delay_seconds=limit))
    )
    started = time.monotonic()
    asyncio.run(daemon.SyncDaemon._wait_for_network(stub))
    return calls, time.monotonic() - started


def test_network_up_does_not_wait(monkeypatch):
    calls, took = _wait(30, monkeypatch, lambda n: True)
    assert len(calls) == 1 and took < 1


def test_waits_until_network_answers(monkeypatch):
    calls, took = _wait(30, monkeypatch, lambda n: n == 4)
    assert len(calls) == 4 and took < 2


def test_gives_up_at_the_limit(monkeypatch, caplog):
    calls, took = _wait(1, monkeypatch, lambda n: False)
    assert 0.9 <= took < 2
    assert "Rede sem resposta" in caplog.text


def test_zero_skips_the_probe(monkeypatch):
    calls, _ = _wait(0, monkeypatch, lambda n: True)
    assert calls == []


def test_probe_against_real_sockets(monkeypatch):
    async def scenario():
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(daemon, "_NETWORK_PROBE_HOST", "127.0.0.1")
        monkeypatch.setattr(daemon, "_NETWORK_PROBE_PORT", port)
        up = await daemon._network_reachable(2)
        server.close()
        await server.wait_closed()
        return up, await daemon._network_reachable(2)

    assert asyncio.run(scenario()) == (True, False)


def test_unresolvable_host_is_not_reachable(monkeypatch):
    monkeypatch.setattr(daemon, "_NETWORK_PROBE_HOST", "nao-existe.invalid")
    assert asyncio.run(daemon._network_reachable(5)) is False
