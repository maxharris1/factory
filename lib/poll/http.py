"""urllib HTTP transport with a hard cutoff."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from lib import watchdog
from lib.poll.errors import PollSourceError


@dataclass(frozen=True)
class HTTPResult:
    status: int
    body: str
    headers: Mapping[str, str] = field(default_factory=dict)


LinearTransport = Callable[[str, Mapping[str, str], bytes, float], HTTPResult]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Cutoff:
    """urllib's timeout is per socket operation, so a reply trickling bytes
    never times out."""

    def __init__(self, timeout: float) -> None:
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        self.fired = False
        self.deadline = time.monotonic() + timeout

    def track(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.append(sock)
            if self.fired:
                _shut(sock)

    def fire(self) -> None:
        with self._lock:
            self.fired = True
            for sock in self._sockets:
                _shut(sock)


def _shut(sock: socket.socket) -> None:
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class _Tracked:
    def __init__(self, *args: Any, cutoff: _Cutoff, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cutoff = cutoff
        self._create_connection = self._open_tracked_before_tunnel

    def _open_tracked_before_tunnel(
        self,
        address: tuple[str, int],
        _timeout: object = None,
        source_address: tuple[str, int] | None = None,
    ) -> socket.socket:
        """socket.create_connection gives each resolved address the full
        timeout and returns no socket to cut off until one connects."""
        host, port = address
        error = OSError("getaddrinfo returns an empty list")
        for family, kind, proto, _, peer in socket.getaddrinfo(
            host, port, 0, socket.SOCK_STREAM
        ):
            remaining = self._cutoff.deadline - time.monotonic()
            if self._cutoff.fired or remaining <= 0:
                raise TimeoutError
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                self._cutoff.track(sock)
                sock.settimeout(remaining)
                if source_address:
                    sock.bind(source_address)
                sock.connect(peer)
                return sock
            except OSError as exc:
                if sock is not None:
                    sock.close()
                error = exc
        raise error


class _TrackedHTTP(_Tracked, HTTPConnection):
    pass


class _TrackedHTTPS(_Tracked, HTTPSConnection):
    def connect(self) -> None:
        HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(
            self.sock,
            server_hostname=self._tunnel_host or self.host,
            do_handshake_on_connect=False,
        )
        self._cutoff.track(self.sock)
        self.sock.do_handshake()


class _CutoffHTTP(HTTPHandler):
    def __init__(self, cutoff: _Cutoff) -> None:
        super().__init__()
        self._cutoff = cutoff

    def http_open(self, req: Request) -> Any:
        return self.do_open(_TrackedHTTP, req, cutoff=self._cutoff)


class _CutoffHTTPS(HTTPSHandler):
    def __init__(self, cutoff: _Cutoff) -> None:
        super().__init__()
        self._cutoff = cutoff

    def https_open(self, req: Request) -> Any:
        return self.do_open(
            _TrackedHTTPS, req, context=self._context, cutoff=self._cutoff
        )


def post_json(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
) -> HTTPResult:
    """POST with timeout as the whole request's deadline, not per socket read."""
    cutoff = _Cutoff(timeout)
    timer = threading.Timer(timeout, cutoff.fire)
    timer.daemon = True
    timer.start()
    opener = build_opener(_NoRedirect, _CutoffHTTP(cutoff), _CutoffHTTPS(cutoff))
    try:
        request = Request(url, data=body, method="POST", headers=dict(headers))
        with opener.open(request, timeout=timeout) as response:
            result = HTTPResult(
                response.status,
                response.read().decode("utf-8"),
                dict(response.headers.items()),
            )
    except HTTPError as exc:
        return HTTPResult(exc.code, "", dict(exc.headers.items()))
    except TimeoutError:
        raise
    except URLError as exc:
        if cutoff.fired or isinstance(exc.reason, TimeoutError):
            raise TimeoutError from None
        raise PollSourceError(
            f"Linear request failed: {type(exc).__name__}"
        ) from None
    except (OSError, ValueError, HTTPException) as exc:
        if cutoff.fired:
            raise TimeoutError from None
        raise PollSourceError(
            f"Linear request failed: {type(exc).__name__}"
        ) from None
    finally:
        timer.cancel()
        watchdog.beat()
    if cutoff.fired:
        raise TimeoutError
    return result
