from __future__ import annotations

import math
import os
import re
import secrets
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from pathlib import Path

OPS = ("nudge", "pause", "resume", "stop")
MAX_TEXT_CHARS = 4000
MAX_ACTOR_CHARS = 64
SPOOL_ENV = "ORCH_STEER_SPOOL"
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{16,64}")
JOB_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


class SteerError(ValueError):
    pass


def _matches(pattern: re.Pattern[str]) -> Callable[[object], bool]:
    return lambda value: isinstance(value, str) and pattern.fullmatch(value) is not None


_is_job_id_shape = _matches(JOB_ID_PATTERN)

VALIDATORS: Mapping[str, Callable[[object], bool]] = {
    "id": _matches(ID_PATTERN),
    "job_id": lambda value: _is_job_id_shape(value) and value not in (".", ".."),
    "op": lambda value: isinstance(value, str) and value in OPS,
    "actor": lambda value: (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= MAX_ACTOR_CHARS
        and value.isprintable()
    ),
    "created_at": lambda value: (
        isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < math.inf
    ),
    "text": lambda value: value is None or (isinstance(value, str) and len(value) <= MAX_TEXT_CHARS),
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
    return path
