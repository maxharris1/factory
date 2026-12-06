from __future__ import annotations

import contextlib
import dataclasses
import errno
import json
import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path

OPS = ("nudge", "pause", "resume", "stop")
MAX_TEXT_CHARS = 4000
MAX_ACTOR_CHARS = 64
SPOOL_ENV = "ORCH_STEER_SPOOL"
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,64}")
JOB_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
SPOOL_NAME_PATTERN = re.compile(r"\d{20}-([A-Za-z0-9_-]{16,64})\.json")
SURROGATE_PATTERN = re.compile("[\ud800-\udfff]")
ACK_STATUSES = ("applied", "rejected", "failed")
MODE = 0o640
MAX_BODY_BYTES = 64 * 1024
MAX_DETAIL_CHARS = 500
ACK_RETENTION_SECONDS = 24 * 3600
SKIPPED_OPEN_ERRNOS = frozenset({errno.ENOENT, errno.ELOOP, errno.ENXIO})


class SteerError(ValueError):
    pass


class SpoolReadError(SteerError):
    def __init__(self, message: str, requests: Sequence[SteerRequest] = ()) -> None:
        super().__init__(message)
        self.requests = list(requests)


def _matches(pattern: re.Pattern[str]) -> Callable[[object], bool]:
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


_is_job_id_shape = _matches(JOB_ID_PATTERN)


def _is_text(value: object, max_chars: int) -> bool:
    return isinstance(value, str) and len(value) <= max_chars and SURROGATE_PATTERN.search(value) is None


VALIDATORS: Mapping[str, Callable[[object], bool]] = {
    "id": _matches(ID_PATTERN),
    "job_id": lambda value: _is_job_id_shape(value) and value not in (".", ".."),
    "op": lambda value: isinstance(value, str) and value in OPS,
    "actor": lambda value: _is_text(value, MAX_ACTOR_CHARS) and bool(value.strip()) and value.isprintable(),
    "created_at": lambda value: (
        isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < math.inf
    ),
    "text": lambda value: value is None or _is_text(value, MAX_TEXT_CHARS),
    "pin_to_pr": lambda value: type(value) is bool,
}


@dataclass(frozen=True)
class SteerRequest:
    id: str
    job_id: str
    op: str
    actor: str
    created_at: float
    text: str | None = None
    pin_to_pr: bool = False

    def __post_init__(self) -> None:
        for name, valid in VALIDATORS.items():
            if not valid(getattr(self, name)):
                raise SteerError(f"invalid steer request field: {name}")
        if self.op == "nudge" and not (self.text or "").strip():
            raise SteerError("nudge requires non-empty text")


FIELDS = frozenset(field.name for field in fields(SteerRequest))
REQUIRED = frozenset({"id", "job_id", "op", "actor", "created_at"})


def parse_request(data: object) -> SteerRequest:
    if not isinstance(data, Mapping):
        raise SteerError("steer request must be a mapping")
    if unknown := set(data) - FIELDS:
        raise SteerError(f"unknown steer request keys: {sorted(map(str, unknown))}")
    if missing := REQUIRED - set(data):
        raise SteerError(f"missing steer request keys: {sorted(missing)}")
    return SteerRequest(**data)


def new_request(
    job_id: str,
    op: str,
    actor: str,
    *,
    text: str | None = None,
    pin_to_pr: bool = False,
    now: Callable[[], float] = time.time,
) -> SteerRequest:
    return SteerRequest(
        id=secrets.token_hex(16),
        job_id=job_id,
        op=op,
        actor=actor,
        created_at=now(),
        text=text,
        pin_to_pr=pin_to_pr,
    )


def spool_dir(environ: Mapping[str, str]) -> Path | None:
    raw = environ.get(SPOOL_ENV)
    if raw is None:
        return None
    path = Path(raw)
    if not path.is_absolute():
        raise SteerError(f"{SPOOL_ENV} must be an absolute path")
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise SteerError(f"{SPOOL_ENV} is not readable: {exc.strerror}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise SteerError(f"{SPOOL_ENV} must be a directory, not a symlink or file")
    if info.st_mode & stat.S_IRWXO:
        raise SteerError(f"{SPOOL_ENV} must not grant world access")
    if not os.access(path, os.R_OK | os.W_OK | os.X_OK):
        raise SteerError("the spool requires read, write and search access")
    return path


def _check_root(spool: Path) -> None:
    try:
        info = os.lstat(spool)
    except OSError as exc:
        raise SteerError(f"steer spool is not readable: {exc.strerror}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise SteerError("steer spool must be a directory, not a symlink or file")


def _write(spool: Path, name: str, body: Mapping[str, object]) -> Path:
    final = spool / name
    if final.parent != spool:
        raise SteerError(f"steer spool entry escapes the spool: {name!r}")
    temp = spool / f".{name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, MODE)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"))
            out.flush()
            os.fchmod(out.fileno(), MODE)
            os.fsync(out.fileno())
        os.replace(temp, final)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return final


def _read(path: Path) -> object | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in SKIPPED_OPEN_ERRNOS:
            return None
        raise
    try:
        info = os.fstat(fd)
    except OSError:
        os.close(fd)
        raise
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BODY_BYTES:
        os.close(fd)
        return None
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_BODY_BYTES + 1)
    try:
        return json.loads(raw.decode("utf-8")) if len(raw) <= MAX_BODY_BYTES else None
    except ValueError:
        return None


def _entries(spool: Path, request_id: str | None = None) -> tuple[list[tuple[Path, object]], list[str]]:
    found, unreadable = [], []
    for name in sorted(os.listdir(spool)):
        match = SPOOL_NAME_PATTERN.fullmatch(name)
        if match is None or request_id not in (None, match.group(1)):
            continue
        try:
            body = _read(spool / name)
        except OSError as exc:
            unreadable.append(f"{name}: {exc.strerror}")
            continue
        if body is not None:
            found.append((spool / name, body))
    return found, unreadable


def _unreadable_error(unreadable: list[str], requests: Sequence[SteerRequest] = ()) -> SpoolReadError:
    return SpoolReadError(f"steer spool entries unreadable: {'; '.join(unreadable)}", requests)


ACK_VALIDATORS: Mapping[str, Callable[[object], bool]] = {
    "status": lambda value: isinstance(value, str) and value in ACK_STATUSES,
    "detail": lambda value: _is_text(value, MAX_DETAIL_CHARS),
    "acked_at": VALIDATORS["created_at"],
}


def _acked_at(body: object) -> float | None:
    if not isinstance(body, dict):
        return None
    ack = body.get("ack")
    if not isinstance(ack, dict) or set(ack) != set(ACK_VALIDATORS):
        return None
    if not all(valid(ack[name]) for name, valid in ACK_VALIDATORS.items()):
        return None
    try:
        parse_request({key: value for key, value in body.items() if key != "ack"})
    except SteerError:
        return None
    return ack["acked_at"]


def _pending(body: object) -> SteerRequest | None:
    if isinstance(body, dict) and "ack" in body:
        return None
    try:
        return parse_request(body)
    except SteerError:
        return None


def enqueue_request(spool_dir: Path, request: SteerRequest | Mapping[str, object]) -> Path:
    _check_root(spool_dir)
    if isinstance(request, Mapping):
        request = parse_request(request)
    elif not isinstance(request, SteerRequest):
        raise SteerError("steer request must be a SteerRequest or mapping")
    return _write(spool_dir, f"{time.time_ns():020d}-{request.id}.json", dataclasses.asdict(request))


def poll_requests(spool_dir: Path, job_id: str, *, now: Callable[[], float] = time.time) -> list[SteerRequest]:
    _check_root(spool_dir)
    if not VALIDATORS["job_id"](job_id):
        raise SteerError("invalid job id")
    cutoff = now() - ACK_RETENTION_SECONDS
    requests = []
    entries, unreadable = _entries(spool_dir)
    for path, body in entries:
        acked_at = _acked_at(body)
        if acked_at is not None and acked_at < cutoff:
            with contextlib.suppress(OSError):
                path.unlink()
        request = _pending(body)
        if request is not None and request.job_id == job_id:
            requests.append(request)
    if unreadable:
        raise _unreadable_error(unreadable, requests)
    return requests


def ack_request(
    spool_dir: Path,
    request_id: str,
    status: str,
    detail: str = "",
    *,
    now: Callable[[], float] = time.time,
) -> bool:
    _check_root(spool_dir)
    if not VALIDATORS["id"](request_id):
        raise SteerError("invalid steer request id")
    if not isinstance(detail, str):
        raise SteerError("ack detail must be a string")
    ack = {"status": status, "detail": detail[:MAX_DETAIL_CHARS], "acked_at": now()}
    for name, valid in ACK_VALIDATORS.items():
        if not valid(ack[name]):
            raise SteerError(f"invalid ack field: {name}")
    entries, unreadable = _entries(spool_dir, request_id)
    if unreadable:
        raise _unreadable_error(unreadable)
    acked = False
    for path, body in entries:
        request = _pending(body)
        if request is not None and request.id == request_id:
            _write(spool_dir, path.name, {**dataclasses.asdict(request), "ack": ack})
            acked = True
    return acked
