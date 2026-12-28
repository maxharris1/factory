"""Serve `gh api` REST GETs, --paginate reads and GraphQL queries in-process, printing exactly what gh would."""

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
import urllib.parse
import zlib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from lib import watchdog
from lib.github_actions import GhResult
from lib.github_app_token import select_token

HOST = "api.github.com"
USER_AGENT = "GitHub CLI (factory)"
LOGIN_SECONDS = 10.0
MAX_READ_WORKERS = 8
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
_PLACEHOLDER = re.compile(r":(owner|repo|branch)\b|\{[a-z]+\}", re.ASCII)
_INT = re.compile(r"[+-]?[0-9]+")
_INT_RANGE = range(-(2**63), 2**63)
_LITERALS = {"true": True, "false": False, "null": None}
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_LINK = re.compile(r'<([^>]+)>;[\t\n\f\r ]*rel="([^"]+)"')
_GO_ESCAPES = (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029"))
_FIELDS = {"-f": False, "--raw-field": False, "-F": True, "--field": True}
_API_URL = f"https://{HOST}/"
_UNRESOLVED = "error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com\n"

Connect = Callable[[float], http.client.HTTPConnection]


@dataclass(frozen=True)
class ApiRead:
    path: str
    headers: tuple[tuple[str, str], ...]
    include: bool
    cache_ttl: float | None
    body: bytes | None = None
    paginate: bool = False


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
    methods: set[str] = set()
    fields: list[tuple[bool, str]] = []
    include = paginate = False
    ttl: float | None = None
    rest = iter(args[1:])
    for arg in rest:
        flag, inline, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        if flag in ("--include", "-i") and not inline:
            include = True
            continue
        if flag == "--paginate" and not inline:
            paginate = True
            continue
        if flag not in ("-H", "--header", "-X", "--method", "--cache", *_FIELDS):
            if arg.startswith("-"):
                return None
            endpoints.append(arg)
            continue
        if not inline:
            value = next(rest, None)
            if value is None:
                return None
        if flag in ("-X", "--method"):
            methods.add(value)
        elif flag in _FIELDS:
            fields.append((_FIELDS[flag], value))
        elif flag == "--cache":
            if not _TTL.fullmatch(value):
                return None
            ttl = sum(int(amount) * _TTL_UNIT_SECONDS[unit] for amount, unit in _TTL_PART.findall(value)) or None
        else:
            name, colon, text = value.partition(":")
            name = name.strip()
            servable = _HEADER_NAME.fullmatch(name) and _HEADER.fullmatch(value)
            if not colon or not servable or name.lower() in ("accept-encoding", "content-length"):
                return None
            headers.append((name, text.strip()))
    if len(endpoints) != 1:
        return None
    endpoint = endpoints[0]
    if "{" in endpoint or _PLACEHOLDER.search(endpoint) or "://" in endpoint or not _ENDPOINT.fullmatch(endpoint):
        return None
    if endpoint == "graphql":
        if paginate or not methods <= {"POST"}:
            return None
        try:
            return ApiRead(endpoint, tuple(headers), include, ttl, _graphql_body(fields))
        except (_Unservable, UnicodeEncodeError):
            return None
    if fields or not methods <= {"GET"} or (paginate and include):
        return None
    path = endpoint.lstrip("/")
    return ApiRead(_with_per_page(path) if paginate else path, tuple(headers), include, ttl, paginate=paginate)


def _graphql_body(fields: Sequence[tuple[bool, str]]) -> bytes:
    params: dict[str, object] = {}
    for magic, field in fields:
        key, equals, value = field.partition("=")
        if not equals or not key or "[" in key or "]" in key or key in params:
            raise _Unservable
        params[key] = _typed(value) if magic else value
    query = params.get("query")
    if not isinstance(query, str) or not query.lstrip().startswith(("query", "{")):
        raise _Unservable
    grouped = {key: params.pop(key) for key in ("query", "operationName") if key in params}
    if params:
        grouped["variables"] = params
    text = json.dumps(grouped, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escaped in _GO_ESCAPES:
        text = text.replace(char, escaped)
    return text.encode()


def _typed(value: str) -> object:
    if value.startswith("@"):
        raise _Unservable
    if _INT.fullmatch(value) and int(value) in _INT_RANGE:
        return int(value)
    if value in _LITERALS:
        return _LITERALS[value]
    if _PLACEHOLDER.search(value):
        raise _Unservable
    return value


def _with_per_page(path: str) -> str:
    _, mark, query = path.partition("?")
    if not mark:
        return f"{path}?per_page=100"
    return path if _per_page_given(query) else f"{path}&per_page=100"


def _per_page_given(query: str) -> bool:
    first: bytes | None = None
    for part in query.split("&"):
        if ";" in part or _BAD_ESCAPE.search(part):
            return False
        key, _, value = (urllib.parse.unquote_to_bytes(text.replace("+", " ")) for text in part.partition("="))
        if key == b"per_page" and first is None:
            first = value
    return bool(first)


def _page_body(body: str, first: bool, last: bool) -> str:
    if not first and body.startswith("["):
        body = (" " if body[1:2] == "]" else ",") + body[1:]
    if not last and body.endswith("]"):
        body = body[:-1]
    return body


def _printed(response: Response, read: ApiRead, first: bool, last: bool) -> str:
    head = ""
    if read.include:
        lines = "".join(f"{name}: {value}\r\n" for name, value in response.headers)
        head = f"HTTP/1.1 {response.status} {response.reason}\n{lines}\r\n"
    body = _page_body(response.body, first, last) if read.paginate and _is_json(response) else response.body
    return head + body


def _rate_headers(response: Response) -> dict[str, str] | None:
    return {
        name.lower(): value for name, value in response.headers if name.lower().startswith("x-ratelimit-")
    } or None


def _is_json(response: Response) -> bool:
    return _JSON_TYPE.search(dict(response.headers).get("Content-Type", "")) is not None


def _error_message(response: Response, graphql: bool) -> str | None:
    message = None
    if (response.status >= 400 or graphql) and _is_json(response):
        message = _parse_error_response(response.body, response.status)
    if not message and response.status > 299:
        return f"HTTP {response.status}"
    return message


def _next_path(response: Response) -> str | None:
    for target, rel in _LINK.findall(dict(response.headers).get("Link", "")):
        if rel == "next":
            path = target.removeprefix(_API_URL)
            if path == target or not _ENDPOINT.fullmatch(path):
                raise _Unservable
            return path
    return None


class _Unservable(Exception):
    pass


class _GoUnmarshalError(_Unservable):
    pass


class _Object(tuple):
    pass


def _reject(constant: str) -> object:
    raise _GoUnmarshalError


def _named(key: str, name: str) -> bool:
    if key.isascii():
        return key.lower() == name
    if key.casefold() == name:
        raise _GoUnmarshalError
    return False


def _text(value: object, current: str) -> str:
    if value is None:
        return current
    if not isinstance(value, str):
        raise _GoUnmarshalError
    return value


def _parse_error_response(body: str, status: int) -> str | None:
    try:
        data = json.loads(body, object_pairs_hook=_Object, parse_constant=_reject)
    except (ValueError, RecursionError):
        raise _GoUnmarshalError from None
    if data is None:
        return None
    if not isinstance(data, _Object):
        raise _GoUnmarshalError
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
    if read.body is not None:
        defaults.append(("Content-Type", "application/json; charset=utf-8"))
    sized = [] if read.body is None else [("Content-Length", str(len(read.body)))]
    return [
        *(header for header in defaults if header[0].lower() not in given),
        ("Accept-Encoding", "gzip"),
        *sized,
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
        self._login_lock = threading.Lock()

    def token(self, account: str | None, deadline: _Deadline) -> str | None:
        if account is not None and self._app_dir is not None:
            app = select_token(self._app_dir, account, self._now())
            if app is not None:
                return app
        login = self._login
        if login is not None:
            return login
        with self._login_lock:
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

    def forget_login(self, rejected: str) -> None:
        with self._login_lock:
            if self._login == rejected:
                self._login = None


class GitHubHttp:
    def __init__(
        self,
        tokens: Tokens,
        environ: Mapping[str, str],
        *,
        connect: Connect | None = None,
        clock: Callable[[], float] = time.monotonic,
        pool_size: int = MAX_READ_WORKERS,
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
        self._cache: dict[tuple[object, ...], tuple[float, float, Response]] = {}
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
        finally:
            watchdog.beat()

    def _settle(self, done: Future[GhResult | None], read: ApiRead, account: str | None, deadline: _Deadline) -> None:
        try:
            done.set_result(self._serve(read, account, deadline))
        except Exception as error:
            done.set_exception(error)

    def _serve(self, read: ApiRead, account: str | None, deadline: _Deadline) -> GhResult | None:
        page: ApiRead | None = read
        stdout = ""
        try:
            token = self._tokens.token(account, deadline)
            if token is None:
                return None
            replayed = True
            rate_headers = None
            while page is not None:
                response, token, hit = self._fetch(page, account, token, deadline)
                next_path = _next_path(response) if read.paginate else None
                message = _error_message(response, read.body is not None)
                stdout += _printed(response, read, first=page is read, last=next_path is None)
                replayed = replayed and hit
                if not hit:
                    rate_headers = _rate_headers(response)
                page = None if message or next_path is None else replace(read, path=next_path)
            return GhResult(
                1 if message else 0,
                stdout,
                f"gh: {message}\n" if message else "",
                replayed=replayed,
                rate_headers=rate_headers,
            )
        except TimeoutError:
            raise
        except socket.gaierror:
            return GhResult(1, "", _UNRESOLVED, replayed=False) if page is read else None
        except (_Unservable, *_FAILURES):
            return None

    def _fetch(
        self, read: ApiRead, account: str | None, token: str, deadline: _Deadline
    ) -> tuple[Response, str, bool]:
        key = (account, read.path, read.headers, read.body)
        if read.cache_ttl is not None and (hit := self._cached(key, read.cache_ttl)) is not None:
            return hit, token, True
        response = self._exchange(read, token, deadline)
        if response.status == 401:
            self._tokens.forget_login(token)
            fresh = self._tokens.token(account, deadline)
            if fresh is not None and fresh != token:
                token = fresh
                response = self._exchange(read, token, deadline)
        if 300 <= response.status < 400 and response.status != 304:
            raise _Unservable
        if read.cache_ttl is not None and response.status < 500 and response.status != 403:
            self._store(key, read.cache_ttl, response)
        return response, token, False

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()

    def _cached(self, key: tuple[object, ...], ttl: float) -> Response | None:
        with self._lock:
            entry = self._cache.get(key)
        return entry[2] if entry is not None and self._clock() - entry[0] < ttl else None

    def _store(self, key: tuple[object, ...], ttl: float, response: Response) -> None:
        now = self._clock()
        with self._lock:
            self._cache = {
                kept: entry for kept, entry in self._cache.items() if now - entry[0] < entry[1]
            }
            self._cache[key] = (now, ttl, response)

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
            connection.putrequest("GET" if read.body is None else "POST", f"/{read.path}", skip_accept_encoding=True)
            for name, value in _request_headers(read, token):
                connection.putheader(name, value)
            connection.endheaders(read.body)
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

