"""Serve `gh api` REST GETs in-process, printing exactly what gh would."""

from __future__ import annotations

import gzip
import http.client
import json
import re
import socket
import ssl
import subprocess
import threading
import time
import zlib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from lib.github_actions import GhResult
from lib.github_app_token import select_token

HOST = "api.github.com"
USER_AGENT = "GitHub CLI (factory)"
LOGIN_SECONDS = 10.0
_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
_HOP_BY_HOP = frozenset({"connection", "keep-alive", "transfer-encoding"})
_DECODED = _HOP_BY_HOP | {"content-encoding", "content-length"}
_STALE = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, http.client.RemoteDisconnected)
_FAILURES = (OSError, http.client.HTTPException, EOFError, zlib.error)
_JSON_TYPE = re.compile(r"[/+]json($|;)")
_ENDPOINT = re.compile(r"[\x21-\x7e]+")
_HEADER = re.compile(r"[\x20-\x7e]*")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_TTL = re.compile(r"(?:[0-9]+[hms])+")
_TTL_PART = re.compile(r"([0-9]+)([hms])")
_TTL_UNIT_SECONDS = {"s": 1.0, "m": 60.0, "h": 3600.0}
_UNRESOLVED = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n"

Connect = Callable[[float], http.client.HTTPConnection]


@dataclass(frozen=True)
class ApiRead:
    path: str
    headers: tuple[tuple[str, str], ...]
    include: bool
    cache_ttl: float | None


@dataclass(frozen=True)
class Response:
    status: int
    reason: str
    headers: tuple[tuple[str, str], ...]
    body: str


def parse_api_read(args: Sequence[str]) -> ApiRead | None:
    if not args or args[0] != "api":
        return None
    endpoints: list[str] = []
    headers: list[tuple[str, str]] = []
    include = False
    ttl: float | None = None
    rest = iter(args[1:])
    for arg in rest:
        flag, inline, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        if flag in ("--include", "-i") and not inline:
            include = True
            continue
        if flag not in ("-H", "--header", "-X", "--method", "--cache"):
            if arg.startswith("-"):
                return None
            endpoints.append(arg)
            continue
        if not inline:
            value = next(rest, None)
            if value is None:
                return None
        if flag in ("-X", "--method"):
            if value != "GET":
                return None
        elif flag == "--cache":
            if not _TTL.fullmatch(value):
                return None
            ttl = sum(int(amount) * _TTL_UNIT_SECONDS[unit] for amount, unit in _TTL_PART.findall(value))
        else:
            name, colon, text = value.partition(":")
            name = name.strip()
            servable = _HEADER_NAME.fullmatch(name) and _HEADER.fullmatch(value)
            if not colon or not servable or name.lower() == "accept-encoding":
                return None
            headers.append((name, text.strip()))
    if len(endpoints) != 1:
        return None
    endpoint = endpoints[0]
    if endpoint == "graphql" or "{" in endpoint or "://" in endpoint or not _ENDPOINT.fullmatch(endpoint):
        return None
    return ApiRead(endpoint.lstrip("/"), tuple(headers), include, ttl)


def render(response: Response, include: bool) -> GhResult:
    head = ""
    if include:
        lines = "".join(f"{name}: {value}\r\n" for name, value in response.headers)
        head = f"HTTP/1.1 {response.status} {response.reason}\n{lines}\r\n"
    message = _error_message(response)
    stderr = f"gh: {message}\n" if message else ""
    return GhResult(1 if message else 0, head + response.body, stderr, replayed=False)


def _error_message(response: Response) -> str | None:
    content_type = dict(response.headers).get("Content-Type", "")
    message = None
    if response.status >= 400 and _JSON_TYPE.search(content_type):
        message = _json_message(response.body, response.status)
    if not message and response.status > 299:
        return f"HTTP {response.status}"
    return message


class _Unrenderable(Exception):
    pass


class _Object(tuple):
    pass


def _reject(constant: str) -> object:
    raise _Unrenderable


def _named(key: str, name: str) -> bool:
    if key.isascii():
        return key.lower() == name
    if key.casefold() == name:
        raise _Unrenderable
    return False


def _text(value: object, current: str) -> str:
    if value is None:
        return current
    if not isinstance(value, str):
        raise _Unrenderable
    return value


def _json_message(body: str, status: int) -> str | None:
    """Port of gh's parseErrorResponse. _Unrenderable marks where Go's json.Unmarshal fails."""
    try:
        data = json.loads(body, object_pairs_hook=_Object, parse_constant=_reject)
    except (ValueError, RecursionError):
        raise _Unrenderable from None
    if data is None:
        return None
    if not isinstance(data, _Object):
        raise _Unrenderable
    message, errors = "", None
    for key, value in data:
        if _named(key, "message"):
            message = _text(value, message)
        elif _named(key, "errors"):
            errors = value
    if isinstance(errors, str) and errors:
        return f"{errors} ({message})" if message else errors
    if message:
        return f"{message} (HTTP {status})"
    if not isinstance(errors, list):
        return None
    parts: list[str] = []
    last = ""
    for item in errors:
        if isinstance(item, _Object):
            for key, value in item:
                if _named(key, "message"):
                    last = _text(value, last)
            parts.append(last)
        elif isinstance(item, str):
            parts.append(item)
    return "\n".join(parts)


def _canonical(name: str) -> str:
    return "-".join(part[:1].upper() + part[1:].lower() for part in name.split("-"))


def _read(raw: http.client.HTTPResponse) -> Response:
    has_body = raw.length != 0
    data = raw.read()
    gzipped = has_body and (raw.getheader("Content-Encoding") or "").strip().lower() == "gzip"
    if gzipped:
        data = gzip.decompress(data)
    dropped = _DECODED if gzipped else _HOP_BY_HOP
    grouped: dict[str, list[str]] = {}
    for name, value in raw.getheaders():
        if name.lower() not in dropped:
            grouped.setdefault(_canonical(name), []).append(value)
    headers = tuple(sorted((name, ", ".join(values)) for name, values in grouped.items()))
    return Response(raw.status, raw.reason, headers, data.decode("utf-8", errors="replace"))


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _Deadline:
    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._expired = False
        self._sock: socket.socket | None = None

    def remaining(self) -> float:
        left = self._at - time.monotonic()
        if self._expired or left <= 0:
            raise TimeoutError
        return left

    def watch(self, sock: socket.socket | None) -> None:
        with self._lock:
            if self._expired:
                if sock is not None:
                    _shutdown(sock)
                raise TimeoutError
            self._sock = sock

    def expire(self) -> None:
        with self._lock:
            self._expired = True
            if self._sock is not None:
                _shutdown(self._sock)


def _request_headers(read: ApiRead, token: str) -> list[tuple[str, str]]:
    given = {name.lower() for name, _ in read.headers}
    defaults = [("Accept", "*/*"), ("Authorization", f"token {token}"), ("User-Agent", USER_AGENT)]
    return [
        *(header for header in defaults if header[0].lower() not in given),
        ("Accept-Encoding", "gzip"),
        *read.headers,
    ]


class _Stale(Exception):
    pass


class Tokens:
    def __init__(
        self,
        gh: Sequence[str],
        app_dir: Path | None,
        *,
        run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._gh = tuple(gh)
        self._app_dir = app_dir
        self._run = run
        self._now = now
        self._login: str | None = None

    def token(self, account: str | None, deadline: _Deadline) -> str | None:
        if account is not None and self._app_dir is not None:
            app = select_token(self._app_dir, account, self._now())
            if app is not None:
                return app
        if self._login is None:
            argv = [*self._gh, "auth", "token", "--hostname", "github.com"]
            timeout = min(LOGIN_SECONDS, deadline.remaining())
            try:
                done = self._run(argv, capture_output=True, text=True, timeout=timeout, check=False)
            except subprocess.TimeoutExpired:
                deadline.remaining()
                return None
            except OSError:
                return None
            if done.returncode == 0 and done.stdout.strip():
                self._login = done.stdout.strip()
        return self._login

    def forget_login(self) -> None:
        self._login = None


class GitHubHttp:
    def __init__(
        self,
        tokens: Tokens,
        environ: Mapping[str, str],
        *,
        connect: Connect | None = None,
        clock: Callable[[], float] = time.monotonic,
        pool_size: int = 4,
    ) -> None:
        if connect is None:
            context = ssl.create_default_context()
            connect = lambda timeout: http.client.HTTPSConnection(HOST, 443, timeout=timeout, context=context)
        self._tokens = tokens
        self._enabled = (environ.get("GH_HOST") or "github.com") == "github.com" and not any(
            environ.get(name) for name in _PROXY_VARIABLES
        )
        self._connect = connect
        self._clock = clock
        self._pool_size = pool_size
        self._idle: list[http.client.HTTPConnection] = []
        self._cache: dict[tuple[object, ...], tuple[float, Response]] = {}
        self._horizon = 0.0
        self._lock = threading.Lock()

    def run(self, args: Sequence[str], account: str | None, timeout: float) -> GhResult | None:
        read = parse_api_read(args)
        if read is None or not self._enabled:
            return None
        deadline = _Deadline(timeout)
        done: Future[GhResult | None] = Future()
        threading.Thread(target=self._settle, args=(done, read, account, deadline), daemon=True).start()
        try:
            return done.result(timeout)
        except TimeoutError:
            deadline.expire()
            raise subprocess.TimeoutExpired(cmd=["gh", "api", read.path], timeout=timeout) from None

    def _settle(self, done: Future[GhResult | None], read: ApiRead, account: str | None, deadline: _Deadline) -> None:
        try:
            done.set_result(self._serve(read, account, deadline))
        except Exception as error:
            done.set_exception(error)

    def _serve(self, read: ApiRead, account: str | None, deadline: _Deadline) -> GhResult | None:
        try:
            token = self._tokens.token(account, deadline)
            if token is None:
                return None
            key = (account, read.path, read.headers)
            if read.cache_ttl is not None and (hit := self._cached(key, read.cache_ttl)) is not None:
                return replace(render(hit, read.include), replayed=True)
            response = self._exchange(read, token, deadline)
            if response.status == 401:
                self._tokens.forget_login()
                fresh = self._tokens.token(account, deadline)
                if fresh is not None and fresh != token:
                    response = self._exchange(read, fresh, deadline)
            if 300 <= response.status < 400 and response.status != 304:
                return None
            if read.cache_ttl is not None and response.status < 500 and response.status != 403:
                self._store(key, response)
            return render(response, read.include)
        except TimeoutError:
            raise
        except socket.gaierror:
            return GhResult(1, "", _UNRESOLVED, replayed=False)
        except (_Unrenderable, *_FAILURES):
            return None

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()

    def _cached(self, key: tuple[object, ...], ttl: float) -> Response | None:
        with self._lock:
            self._horizon = max(self._horizon, ttl)
            entry = self._cache.get(key)
        return entry[1] if entry is not None and self._clock() - entry[0] < ttl else None

    def _store(self, key: tuple[object, ...], response: Response) -> None:
        now = self._clock()
        with self._lock:
            self._cache = {k: entry for k, entry in self._cache.items() if now - entry[0] < self._horizon}
            self._cache[key] = (now, response)

    def _exchange(self, read: ApiRead, token: str, deadline: _Deadline) -> Response:
        with self._lock:
            reused = self._idle.pop() if self._idle else None
        if reused is not None:
            try:
                return self._attempt(reused, read, token, deadline, retryable=True)
            except _Stale:
                pass
        connection = self._connect(deadline.remaining())
        return self._attempt(connection, read, token, deadline, retryable=False)

    def _attempt(
        self, connection: http.client.HTTPConnection, read: ApiRead, token: str, deadline: _Deadline, retryable: bool
    ) -> Response:
        raw = None
        try:
            if connection.sock is None:
                connection.timeout = deadline.remaining()
                connection.connect()
            sock = connection.sock
            deadline.watch(sock)
            sock.settimeout(deadline.remaining())
            connection.putrequest("GET", f"/{read.path}", skip_accept_encoding=True)
            for name, value in _request_headers(read, token):
                connection.putheader(name, value)
            connection.endheaders()
            raw = connection.getresponse()
            response = _read(raw)
            deadline.remaining()
            deadline.watch(None)
        except BaseException as error:
            connection.close()
            if raw is not None:
                raw.close()
            if retryable and raw is None and isinstance(error, _STALE):
                raise _Stale from None
            raise
        if raw.will_close:
            connection.close()
        else:
            self._checkin(connection)
        return response

    def _checkin(self, connection: http.client.HTTPConnection) -> None:
        with self._lock:
            if len(self._idle) < self._pool_size:
                self._idle.append(connection)
                return
        connection.close()

