"""Spec m8-launch L5: a lost local connection must not stop a run forever."""

import asyncio
import os
import socket
import time
from typing import Any

import pytest

from evidence_warden import socketpairs
from evidence_warden.socketpairs import bounded_socketpair


def test_the_pair_is_connected_both_ways_and_blocks_like_pythons_own() -> None:
    server, client = bounded_socketpair()
    with server, client:
        assert server.gettimeout() is None
        assert client.gettimeout() is None
        server.sendall(b"ping")
        assert client.recv(4) == b"ping"
        client.sendall(b"pong")
        assert server.recv(4) == b"pong"


def test_a_connection_that_never_arrives_is_tried_again() -> None:
    seen: list[socket.socket] = []

    def lose_the_first(client: socket.socket, address: Any) -> None:
        seen.append(client)
        if len(seen) > 1:
            socketpairs._connect(client, address)

    server, client = bounded_socketpair(limit=0.05, connect=lose_the_first)
    with server, client:
        assert len(seen) == 2
        assert seen[0].fileno() == -1  # closed, not leaked


def test_the_last_attempt_ends_with_an_error_and_not_with_a_wait() -> None:
    started = time.monotonic()
    with pytest.raises(ConnectionError, match="after 3 attempts"):
        bounded_socketpair(limit=0.05, attempts=3, connect=lambda client, address: None)
    assert time.monotonic() - started < 2


def test_a_stranger_on_the_port_is_not_taken_for_the_other_end() -> None:
    strangers: list[socket.socket] = []

    def somebody_else_first(client: socket.socket, address: Any) -> None:
        if not strangers:
            strangers.append(socket.create_connection(address))
        else:
            socketpairs._connect(client, address)

    server, client = bounded_socketpair(connect=somebody_else_first)
    with server, client, strangers[0]:
        assert server.getpeername() == client.getsockname()


@pytest.mark.skipif(os.name != "nt", reason="Linux and macOS have a real socketpair()")
def test_the_gateway_puts_it_under_every_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from evidence_warden import llm  # noqa: F401 (installs it)

    assert socket.socketpair is socketpairs.socketpair

    calls: list[int] = []

    def counted() -> socketpairs.Pair:
        calls.append(1)
        return bounded_socketpair()

    monkeypatch.setattr(socketpairs, "bounded_socketpair", counted)
    asyncio.run(asyncio.sleep(0))
    assert calls == [1]
