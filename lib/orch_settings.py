"""Changing one orch.yml number from Mission Control.

A spool body `{id, actor, requested_at, target: "orch", field, expect, value,
config}` takes lib/settings_apply.py's path. `field` must be one of
lib/orch_yml.py EDITABLE; every other field is changed in the terminal.
`config` is the fingerprint of the settings the page showed and `expect` the
value it showed: when the settings differ now, nothing is written and the
refusal names both values. Otherwise orch.local.yml, never orch.yml, gets a
line edit, after orch.yml with the new overlay loads and differs in that field
alone.

`orch poll` records the fingerprint of the settings it started with
(`record_loaded`). The change is `applied` once a poller started after the
write reports the fingerprint written. If none does within
Applier.confirm_seconds, the overlay is put back, unless someone has edited it
since, the poller is restarted on it and the change is `failed`. A poller this
account may not restart, or that is held stopped, even while this waits for it,
leaves it `pending`, and the page shows it applied once that poller reports it.

A pass killed after the write leaves the request unaudited. PROGRESS says what
it wrote, so the next pass carries on from the restart instead of refusing its
own change as someone else's.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from lib import heal
from lib.config_overlay import digest_of, effective, overlay_path, trial
from lib.load import is_strict_int
from lib.orch_yml import EDITABLE, load_orch_yml
from lib.settings_apply import (
    APPLIED,
    FAILED,
    PENDING,
    REFUSED,
    AuditEntry,
    BadRequest,
    Deferred,
    Refused,
    _clip,
    _comments,
    _key_lines,
    _replace,
    _set_key,
    _validate_envelope,
    approve,
    editable_overlay,
    restart_service,
    restored_text,
    sha256_of,
    stopped,
    unwritten,
)

if TYPE_CHECKING:
    from lib.settings_apply import Applier

KEYS = frozenset({"id", "actor", "requested_at", "target", "field", "expect", "value", "config"})
TABLE = "orch_loaded"
PROGRESS = "settings-orch.json"
CONFIRM_POLL_SECONDS = 0.25
# After a rollback the wait only words the error, and other requests queue behind it.
ROLLBACK_CONFIRM_SECONDS = 15.0
HELD = "held stopped"


@dataclass(frozen=True)
class OrchRequest:
    target: ClassVar[str] = "orch"
    id: str
    actor: str
    requested_at: str
    field: str
    expect: object
    value: object
    config: str


@dataclass(frozen=True)
class Change:
    id: str
    previous: object
    before: str
    after: str
    written: str
    backup: str | None


def parse(data: dict, stem: str) -> OrchRequest:
    if frozenset(data) != KEYS:
        raise BadRequest("bad-keys")
    _validate_envelope(data, stem)
    for key in ("field", "config"):
        if not isinstance(data[key], str):
            raise BadRequest(f"bad-{key}")
    return OrchRequest(**{key: value for key, value in data.items() if key != "target"})


def fingerprint(data: dict) -> str:
    # Short: the page's redaction hides any longer run of hex.
    return digest_of(data)[:16]


def fingerprint_of(orch: Path) -> str | None:
    data = effective(orch)
    return None if data is None else fingerprint(data)


def value_at(data: object, field: str) -> object:
    for key in field.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _with(data: object, field: str, value: object) -> dict:
    head, _, rest = field.partition(".")
    held = dict(data) if isinstance(data, dict) else {}
    held[head] = _with(held.get(head), rest, value) if rest else value
    return held


def view(orch: Path | None, loaded: str | None) -> dict | None:
    """What the page shows: the editable fields, and the settings' fingerprint."""
    data = None if orch is None else effective(orch)
    if data is None:
        return None
    return {
        "config": fingerprint(data),
        "loaded": loaded,
        "fields": [
            {"field": field, "label": spec.label, "value": value_at(data, field), "default": spec.default,
             "min": spec.allowed.start, "max": spec.allowed[-1], "step": spec.allowed.step}
            for field, spec in EDITABLE.items()
        ],
    }


# --- what the poller started with ------------------------------------------------------------


def record_loaded(db: Path, config: str, now: float) -> None:
    with closing(sqlite3.connect(db, timeout=30)) as connection, connection:
        connection.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (id INTEGER PRIMARY KEY CHECK (id = 1), "
                           "config TEXT NOT NULL, pid INTEGER NOT NULL, started_at REAL NOT NULL)")
        connection.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (1, ?, ?, ?)", (config, os.getpid(), now))


def read_loaded(connection: sqlite3.Connection) -> tuple[str, int, float] | None:
    try:
        return connection.execute(f"SELECT config, pid, started_at FROM {TABLE}").fetchone()
    except sqlite3.OperationalError:
        return None


def _loaded(db: Path) -> tuple[str, int, float] | None:
    with closing(sqlite3.connect(db, timeout=5)) as connection:
        return read_loaded(connection)


# --- the edit --------------------------------------------------------------------------------


def edit(text: str, field: str, value: int) -> str | None:
    """text with `field` (`key` or `section.key`) set on its own line, or None
    when it cannot be edited by line."""
    section, _, key = field.rpartition(".")
    lines = text.splitlines(keepends=True)
    if not lines:
        return f"{section}:\n  {key}: {value}\n" if section else f"{key}: {value}\n"
    whole = (0, len(lines) - 1, 0)
    if not section:
        return _set_key(lines, whole, len(lines) - 1, key, value)
    heads = _key_lines(lines, whole, section)
    eol = "\r\n" if lines[0].endswith("\r\n") else "\n"
    if not heads:
        ended = "" if lines[-1].endswith("\n") else eol
        return text + ended + f"{section}:{eol}  {key}: {value}{eol}"
    top = heads[0][0]
    if len(heads) > 1 or not re.fullmatch(rf"{section}:[ \t]*(#.*)?", lines[top].rstrip("\r\n")):
        return None
    inside: list[int] = []
    for index in range(top + 1, len(lines)):
        content = lines[index].strip()
        if not content or content.startswith("#"):
            continue
        if not lines[index].startswith(" "):
            break
        inside.append(index)
    if not inside:
        return _set_key(lines, (top, top, 2), top, key, value)
    first = lines[inside[0]]
    block = (inside[0], inside[-1], len(first) - len(first.lstrip(" ")))
    return _set_key(lines, block, inside[-1], key, value)


def _changed(request: OrchRequest, now: object) -> Refused:
    def words(value: object) -> str:
        return "not set" if value is None else str(value)[:20]

    if request.expect == now:
        return Refused(f"changed: other settings were edited since the page loaded; this one is still {words(now)}",
                       now)
    return Refused(f"changed: the page showed {words(request.expect)}, it is now {words(now)}", now)


def _write(request: OrchRequest, applier: Applier) -> Change:
    spec = EDITABLE.get(request.field)
    if spec is None:
        raise Refused("this field can only be changed in the terminal")
    data = effective(applier.orch)
    if data is None:
        raise Refused(f"{applier.orch.name} or {overlay_path(applier.orch).name} is invalid")
    now = value_at(data, request.field)
    if not is_strict_int(request.value) or request.value not in spec.allowed:
        raise Refused("bad-value", now)
    if request.config != fingerprint(data) or request.expect != now:
        raise _changed(request, now)
    if request.value == now:
        raise Refused("no-change", now)
    if applier.db is None or not applier.db.is_file():
        raise Refused("no-orch-db", now)
    old = editable_overlay(applier.orch)
    text = (old or b"").decode("utf-8")
    new_text = edit(text, request.field, request.value)
    if new_text is None or _comments(new_text) != _comments(text):
        raise Refused(f"cannot edit {request.field} in {overlay_path(applier.orch).name} by line", now)
    with trial(applier.orch, new_text) as copy:
        config, findings = load_orch_yml(copy)
        after = effective(copy)
    error = next((f.message for f in findings if f.severity == "error"), None if config else "invalid")
    if error is not None or after is None:
        raise Refused(f"invalid after the edit: {error}"[:200], now)
    if digest_of(after) != digest_of(_with(data, request.field, request.value)):
        raise Refused("the edit changed more than that field", now)
    new = new_text.encode("utf-8")
    change = Change(request.id, now, fingerprint(data), fingerprint(after), hashlib.sha256(new).hexdigest(),
                    applier.backup_overlay(applier.orch, old))
    with unwritten():
        _replace(applier.state_dir / PROGRESS, json.dumps(asdict(change)).encode("utf-8"), 0o600)
    applier.write_overlay(applier.orch, old, new)
    return change


def _unfinished(request: OrchRequest, applier: Applier) -> Change | None:
    """The change a killed pass wrote for this same request and left in place."""
    try:
        change = Change(**json.loads((applier.state_dir / PROGRESS).read_bytes()))
    except (OSError, ValueError, TypeError):
        return None
    same = change.id == request.id and sha256_of(overlay_path(applier.orch)) == change.written
    return change if same else None


# --- restart, confirm, roll back -------------------------------------------------------------


def _restart(applier: Applier, wanted: str | None, seconds: float) -> str | None:
    """Restart the poller; why it is not running on the `wanted` settings
    after `seconds`, HELD when the operator stopped it meanwhile, or None.
    Without `wanted` it is only restarted."""
    assert applier.db is not None
    before = _loaded(applier.db)
    code = restart_service(applier.run, heal.POLLER_SERVICE, applier.deploy, applier.environ, applier.state_dir)
    if code != 0:
        return f"restart poller exited {code}"
    if wanted is None:
        return None
    deadline = time.monotonic() + seconds
    while True:
        found = _loaded(applier.db)
        if found is not None and found != before and found[0] == wanted:
            return None
        if time.monotonic() >= deadline:
            # Asked last: any other restart of the poller leaves this mark for a moment.
            if stopped(heal.POLLER_SERVICE, applier.state_dir):
                return HELD
            return f"the poller did not come back with these settings within {seconds:g}s"
        time.sleep(CONFIRM_POLL_SECONDS)


def _restore(change: Change, applier: Applier) -> str | None:
    local = overlay_path(applier.orch)
    try:
        old = None if change.backup is None else local.with_name(change.backup).read_bytes()
        with applier.settings_held():
            return applier.unwrite_overlay(applier.orch, old, change.written)
    except (Deferred, OSError) as exc:
        return f"not restored: {exc}"


def apply(request: OrchRequest, applier: Applier) -> AuditEntry:
    def entry(result: str, previous: object, error: str | None = None, **extra: object) -> AuditEntry:
        return AuditEntry(
            id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
            applied_at=heal.stamp(applier.clock()), device=None, field=_clip(request.field),
            previous=_clip(previous), new=_clip(request.value), result=result, error=error,
            target=request.target, **extra)

    try:
        approve(request, applier.approver)
        with applier.settings_held():
            change = _unfinished(request, applier) or _write(request, applier)
    except Refused as refusal:
        return entry(REFUSED, refusal.previous, refusal.error)
    done = {"backup": change.backup, "config": change.after}
    held = stopped(heal.POLLER_SERVICE, applier.state_dir) or heal.POLLER_SERVICE not in applier.restart
    failure = HELD if held else _restart(applier, change.after, applier.confirm_seconds)
    if failure == HELD:
        return entry(PENDING, change.previous, pending=(heal.POLLER_SERVICE,), **done)
    if failure is None:
        return entry(APPLIED, change.previous, restarted=(heal.POLLER_SERVICE,), **done)
    kept = _restore(change, applier)
    again = _restart(applier, change.before if kept is None else None,
                     min(applier.confirm_seconds, ROLLBACK_CONFIRM_SECONDS))
    error = f"{failure}; " + (kept or restored_text(applier.orch, change.backup))
    if again is not None:
        error += f"; then {again}"
    return entry(FAILED, change.previous, error, restarted=(heal.POLLER_SERVICE,), **done)
