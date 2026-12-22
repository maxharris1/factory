from __future__ import annotations

import contextlib
import fcntl
import shlex
import socket
import sys
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

_BOUND_HTTP_SERVER = Path(__file__).with_name("bound_http_server.py")


@contextlib.contextmanager
def reserved_port(
    *, inheritable: bool = False, family: socket.AddressFamily = socket.AF_INET, host: str = "127.0.0.1",
    options: Sequence[tuple[int, int, int]] = (),
) -> Iterator[socket.socket]:
    sock = socket.socket(family)
    try:
        for level, option, value in options:
            sock.setsockopt(level, option, value)
        sock.bind((host, 0))
        if inheritable:
            fd = fcntl.fcntl(sock.fileno(), fcntl.F_DUPFD_CLOEXEC, 10)
            sock.close()
            sock = socket.socket(fileno=fd)
        yield sock
    finally:
        sock.close()


def port_of(sock: socket.socket) -> int:
    return int(sock.getsockname()[1])


def bound_http_server_fd(fd: int, directory: str | None = None) -> str:
    with socket.socket(fileno=fd) as view:
        port = port_of(view)
        view.detach()
    lock = Path(tempfile.gettempdir()) / f"factory-loopback-{port}.lock"
    command = [sys.executable, str(_BOUND_HTTP_SERVER), str(fd), str(lock)]
    if directory is not None:
        command.append(directory)
    return shlex.join(command)


def bound_http_server(sock: socket.socket, directory: str | None = None) -> str:
    return bound_http_server_fd(sock.fileno(), directory)


LISTEN_FD_ENV = "QA_STARTUP_LISTEN_FD"
