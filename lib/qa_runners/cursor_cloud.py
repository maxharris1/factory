from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import http.client
import json
import math
import os
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request

from lib.qa_runners import LaunchError, LaunchFailed, RunnerOutage, UsageLimit

RUNNER_NAME = "cursor-cloud"
DEFAULT_API_BASE = "https://api.cursor.com"
KEY_ENV_VAR = "ORCH_QA_CURSOR_API_KEY_ENV"
DEFAULT_KEY_ENV = "CURSOR_API_KEY"
WORK_ROOT_ENV = "ORCH_QA_CURSOR_WORK_ROOT"
DEFAULT_WORK_ROOT = Path("/tmp") / "factory-qa-cursor"
API_VERSION = "cursor-api-v1"
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_LAUNCH_TIMEOUT_SECONDS = 30.0

_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_ERROR_DETAIL_CHARS = 200
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ENV_NAME_PATTERN = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_USAGE_PATTERN = re.compile(
    r"(?:usage\s+limit|quota|rate[\s_]+limit|too\s+many\s+requests)",
    re.IGNORECASE,
)
_AUTH_TOKEN_PATTERN = re.compile(r"\b(?:Bearer|Basic)\s+\S+", re.IGNORECASE)
_AUTH_WORD_PATTERN = re.compile(r"authorization", re.IGNORECASE)


class _RedirectRefusedError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"redirect refused ({status})")
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        raise _RedirectRefusedError(code)

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
    ) -> object:
        close = getattr(fp, "close", None)
        if callable(close):
            try:
                close()
            except (OSError, http.client.HTTPException):
                pass
        raise _RedirectRefusedError(code)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


@dataclass(frozen=True)
class _ParsedError:
    code: str
    message: str
    fallback: str


def _validate_api_base(raw: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise LaunchFailed("api_base must be a non-empty URL")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise LaunchFailed("api_base contains whitespace or control characters")
    if "?" in raw or "#" in raw:
        raise LaunchFailed("api_base must not contain a query or fragment")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LaunchFailed("api_base must not contain embedded credentials")
    try:
        _ = parsed.port
    except ValueError:
        raise LaunchFailed("api_base has an invalid port") from None
    host = parsed.hostname
    if not host:
        raise LaunchFailed("api_base must include a hostname")
    scheme = parsed.scheme.lower()
    if scheme == "http":
        if host.lower() not in _LOOPBACK_HOSTS:
            raise LaunchFailed("api_base must use https except for loopback hosts")
    elif scheme != "https":
        raise LaunchFailed("api_base must use https or loopback http")
    return f"{scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def _validate_timeout(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise LaunchFailed(f"{label} must be a positive finite number")
    return float(value)


def _validate_key_env(name: str) -> str:
    if not isinstance(name, str) or not _ENV_NAME_PATTERN.fullmatch(name):
        raise LaunchFailed("key_env must be a valid environment variable name")
    return name


def _validate_work_root(value: Path) -> Path:
    if not isinstance(value, (Path, str)):
        raise LaunchFailed("work_root must be a valid path")
    raw = str(value)
    if not raw.strip() or "\x00" in raw or "\r" in raw or "\n" in raw:
        raise LaunchFailed("work_root is invalid")
    return Path(raw)


def _redact(text: str, secret: str) -> str:
    cleaned = text
    if secret:
        cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = _AUTH_TOKEN_PATTERN.sub("<redacted>", cleaned)
    cleaned = _AUTH_WORD_PATTERN.sub("<redacted>", cleaned)
    return cleaned


def _trim_detail(text: str, secret: str) -> str:
    redacted = _redact(text, secret)
    compact = re.sub(r"\s+", " ", redacted).strip()
    return compact[:_MAX_ERROR_DETAIL_CHARS]


def _parse_error_body(raw_text: str) -> _ParsedError:
    stripped = raw_text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            nested = data.get("error")
            source = nested if isinstance(nested, dict) else data
            code = source.get("code") if isinstance(source.get("code"), str) else ""
            message = source.get("message") if isinstance(source.get("message"), str) else ""
            if code or message:
                return _ParsedError(code=code, message=message, fallback="")
    return _ParsedError(code="", message="", fallback=stripped)


def _classify(
    status: int | None,
    body: bytes | str,
    *,
    method: str,
    path_template: str,
    reason: str = "",
    secret: str = "",
) -> LaunchError:
    raw_text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    parsed = _parse_error_body(raw_text)

    if status == 429:
        exc_type: type[LaunchError] = UsageLimit
    elif status is None or 500 <= status < 600:
        exc_type = RunnerOutage
    elif any(_USAGE_PATTERN.search(part) for part in (parsed.code, parsed.message, raw_text) if part):
        exc_type = UsageLimit
    else:
        exc_type = LaunchFailed

    code = _trim_detail(parsed.code, secret)
    detail = _trim_detail(parsed.message or parsed.fallback or reason, secret)

    context_parts: list[str] = []
    if status is not None:
        context_parts.append(f"HTTP {status}")
    if code:
        context_parts.append(code)
    context = f" ({', '.join(context_parts)})" if context_parts else ""
    suffix = f": {detail}" if detail else ""
    summary = _redact(f"{RUNNER_NAME} {method} {path_template} failed{context}{suffix}", secret)
    return exc_type(summary)


@dataclass(frozen=True)
class CursorCloudConfig:
    api_base: str = DEFAULT_API_BASE
    key_env: str = DEFAULT_KEY_ENV
    work_root: Path = DEFAULT_WORK_ROOT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    launch_timeout_seconds: float = DEFAULT_LAUNCH_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_base", _validate_api_base(self.api_base))
        object.__setattr__(self, "key_env", _validate_key_env(self.key_env))
        object.__setattr__(self, "work_root", _validate_work_root(self.work_root))
        object.__setattr__(
            self,
            "timeout_seconds",
            _validate_timeout(self.timeout_seconds, "timeout_seconds"),
        )
        object.__setattr__(
            self,
            "launch_timeout_seconds",
            _validate_timeout(self.launch_timeout_seconds, "launch_timeout_seconds"),
        )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> CursorCloudConfig:
        env = os.environ if environ is None else environ
        raw_key_env = env.get(KEY_ENV_VAR, "").strip()
        key_env = raw_key_env if raw_key_env else DEFAULT_KEY_ENV
        raw_work_root = env.get(WORK_ROOT_ENV, "").strip()
        work_root = Path(raw_work_root) if raw_work_root else DEFAULT_WORK_ROOT
        return cls(
            api_base=DEFAULT_API_BASE,
            key_env=key_env,
            work_root=work_root,
        )


class _RedactedEnv:
    __slots__ = ("_environ",)

    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ

    def get(self, name: str) -> str:
        return self._environ.get(name, "")

    def __repr__(self) -> str:
        return "_RedactedEnv(<redacted>)"


class CursorCloudRunner:
    def __init__(
        self,
        config: CursorCloudConfig | None = None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.config = config if config is not None else CursorCloudConfig.from_env(env)
        self._env = _RedactedEnv(env)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _read_api_key(self) -> str:
        raw = self._env.get(self.config.key_env)
        if "\r" in raw or "\n" in raw or "\x00" in raw:
            raise LaunchFailed(f"{self.config.key_env} is invalid")
        key = raw.strip()
        if not key:
            raise LaunchFailed(f"{self.config.key_env} is not set")
        return key

    def _request(
        self,
        method: str,
        path: str,
        *,
        path_template: str | None = None,
        payload: Mapping[str, object] | None = None,
        timeout: float | None = None,
    ) -> dict[str, object]:
        if not path.startswith("/") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in path):
            raise LaunchFailed("request path must start with '/' and contain no control characters")
        template = path if path_template is None else path_template
        effective_timeout = self.config.timeout_seconds if timeout is None else _validate_timeout(timeout, "timeout")
        key = self._read_api_key()
        url = f"{self.config.api_base}{path}"
        data = json.dumps(dict(payload)).encode("utf-8") if payload is not None else None

        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        req.add_unredirected_header("Authorization", f"Bearer {key}")

        try:
            with self._opener.open(req, timeout=effective_timeout) as response:
                raw_body = response.read(_MAX_RESPONSE_BYTES + 1)
        except _RedirectRefusedError as exc:
            raise _classify(
                exc.status,
                b"",
                method=method,
                path_template=template,
                reason="redirect refused",
                secret=key,
            ) from None
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(_MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException):
                err_body = b""
            finally:
                try:
                    exc.close()
                except (OSError, http.client.HTTPException):
                    pass
            raise _classify(
                exc.code,
                err_body[:_MAX_RESPONSE_BYTES],
                method=method,
                path_template=template,
                reason=str(exc.reason or ""),
                secret=key,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            reason = str(exc.reason) if isinstance(exc, urllib.error.URLError) and exc.reason else str(exc)
            raise _classify(
                None,
                b"",
                method=method,
                path_template=template,
                reason=reason or type(exc).__name__,
                secret=key,
            ) from None

        if len(raw_body) > _MAX_RESPONSE_BYTES:
            raise LaunchFailed(f"{RUNNER_NAME} {method} {template} response exceeded size limit")
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise LaunchFailed(f"{RUNNER_NAME} {method} {template} returned invalid JSON") from None
        if not isinstance(parsed, dict):
            raise LaunchFailed(f"{RUNNER_NAME} {method} {template} returned unexpected JSON payload") from None
        return parsed

    def ping(self) -> str:
        self._request("GET", "/v1/environments", path_template="/v1/environments")
        return API_VERSION
