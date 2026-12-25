"""A time limit for `socket.socketpair()` on Windows (spec: docs/specs/m8-launch.md, scope 4).

Every asyncio event loop starts with a pair of connected sockets, and LiteLLM starts a loop for its
logging on every streamed call. Windows has no such call, so Python connects two sockets over
127.0.0.1 and waits for the connection without a time limit. Now and then it never arrives, and a
run that has cost money stops forever after its last answer. This does the same with a time limit,
and starts again with new sockets when it passes.
"""

import contextlib
import os
import socket
from collections.abc import Callable
from typing import Any

LIMIT = 5.0
"""Seconds; a local connection normally takes less than a millisecond."""
ATTEMPTS = 4

type Pair = tuple[socket.socket, socket.socket]


def _connect(client: socket.socket, address: Any) -> None:
    client.setblocking(False)
    with contextlib.suppress(BlockingIOError, InterruptedError):
        client.connect(address)
    client.setblocking(True)


def bounded_socketpair(
    *,
    limit: float = LIMIT,
    attempts: int = ATTEMPTS,
    connect: Callable[[socket.socket, Any], None] = _connect,
) -> Pair:
    for _ in range(attempts):
        with socket.socket() as listener:
            client = socket.socket()
            try:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                listener.settimeout(limit)
                connect(client, listener.getsockname())
                server, _address = listener.accept()
            except TimeoutError:
                client.close()
                continue
            except BaseException:
                client.close()
                raise
        if _connected(server, client):
            return server, client
        server.close()
        client.close()
    raise ConnectionError(
        f"no local connection after {attempts} attempts of {limit:g} s: something on this machine "
        "blocks connections to 127.0.0.1"
    )


def _connected(server: socket.socket, client: socket.socket) -> bool:
    """Another program may have connected first. Python makes the same check."""
    try:
        ends = (server.getsockname(), client.getsockname())
        return ends == (client.getpeername(), server.getpeername())
    except OSError:
        return False


_original = socket.socketpair


def socketpair(*args: Any, **kwargs: Any) -> Pair:
    """The bounded pair for the default kind of socket, which is what asyncio asks for."""
    return _original(*args, **kwargs) if args or kwargs else bounded_socketpair()


def install() -> None:
    if os.name == "nt":
        socket.socketpair = socketpair
