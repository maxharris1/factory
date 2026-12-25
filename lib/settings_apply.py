"""`orch settings apply` (#777): apply device settings asked for in Mission Control.

The dashboard server writes each device settings request Max makes on the Machine screen
as one JSON file, `<id>.json`, into its spool directory
(deploy/factory-dashboard-http.py). It never touches the settings. This
command, driven by `orch poll` for fast passes (`<=15s`) with
`deploy/self-heal.sh once` as the 2-minute fallback, runs as the checkout
owner, reads the spool named by orch.yml `dashboard.settings`, and applies
each request it has not seen:

* The spool is on `dashboard.push.host` when the dashboard push is ssh, and
  is read there with one BatchMode ssh call using the push's ssh_config;
  otherwise it is a local directory. A file is trusted only if it is a
  regular file owned by `dashboard.settings.spool_owner` and neither it nor
  the spool directory is group- or world-writable.
* Only the overlay beside each file, machines.local.yml or orch.local.yml, is
  ever written, made when missing; the base files, which Git may track, never.
  Every write and restore holds config_move.settings_lock, the lock of every
  program that writes settings, taken before the one on orch.db.
* A request is refused, leaving the overlay byte-identical and writing no
  backup, unless its actor is `dashboard.settings.approver` (not a bot), the
  device exists, the field is in FIELDS with a valid value, `expect` equals
  the current value, and it does not disable a device that holds a running
  job (drain it first).
  That check, the backup and the replace below run inside one BEGIN IMMEDIATE
  on orch.db, the write lock every DevicePool.claim takes, and a claim reads
  the file under it: no job lands between the check and the write. The new
  text is a line edit inside that device's block, or a new block holding only
  its name and that field, so comments and other devices stay byte-for-byte;
  machines.yml is parsed with the old and the new overlay by load_machines_yml
  and must differ in exactly that one field.
* The overlay is copied to `machines.local.yml.bak-settings-<UTC stamp>` beside
  it, then replaced atomically, and still under the lock the new settings are
  written into the shared settings row (lib/live_settings.py, #852): a
  narrowing reaches every claim at once, a widening once the poller adopts
  the file and every machines.yml the row holds allows it. The entry records the row's `written` then as its `version`, and
  the dashboard shows the change pending until the poller has adopted it.
  The poller and then each waiter this account owns and has not held
  stopped are restarted through their service scripts (lib/heal.py
  service_argv) with heal's scrubbed environment, after the lock
  is released; services another account owns are listed as pending, and the
  result is then `pending`, not `applied`. A failed restart restores the
  backup under the same locks and writes it into the shared settings row (not
  when that would disable a device now holding a job, nor over a later edit),
  restarts them again and records `failed`.
* A body with `target: "orch"` changes one orch.yml number the same way, and
  is applied only once the poller reports the settings it started with
  (lib/orch_settings.py).
* A body with `target: "account"` is an account request (lib/account_settings.py)
  and takes this same path, with its own checks and line edit. A prepare or
  doctor request for one account on one device takes none of it: it runs
  `orch accounts prepare` over the doctor's ssh path with this machines.yml
  on stdin, then the doctor, and records the pair's
  account_signins status before and after. A signout request runs the
  harness's logout there instead, refused while the pair holds a running job.
  A signin request is the sign-in broker's (lib/signin_broker.py): the
  applier skips it, untrusted or malformed ones too, and writes no line.
* A body with `target: "routing"` is a routing save, reset or add-model
  request. Save and reset use `config/routing.yml` and `orch.db`; add-model
  registers a catalog slug in the DB without changing the mix or its audit.
  All three use `lib/routing_settings.py` without editing `machines.yml`,
  taking the claim lock, or restarting services.
* A body with `target: "intake"` pauses or resumes the feeder's intake
  (lib/intake_pause.py): from the approver only, when `expect` still equals
  the `feeder_pause` flag in an existing `orch.db`, checked and written in one
  BEGIN IMMEDIATE, with the same exemptions as routing. A replayed request id
  returns the outcome recorded with it.
* A body with `target: "job", op: "stop"` asks the queue to cancel a job
  on behalf of the approver and records the queue's outcome.
* A body with `target: "qa-ruling"` records the approver's right or wrong
  ruling, with an optional scrubbed reason, on one reported `qa_runs` row by
  run id (lib/dispatch/qa.py `rule_run`), on a ticket in any state.
* A body with `target: "restart"` asks to restart one service on one device
  (lib/device_requests.py): its service script runs once, if this account
  owns it and heal, judging the host as it is just then, would not hold it,
  with no drain, lock or signal, and the sign-in broker under heal's fence.
* A body with `target: "update-code"` asks to bring one device's checkout up
  to date (lib/device_requests.py), under the same approver, device, age and
  reach checks: the orch host runs its own deploy (lib/self_deploy.py), a
  remote device the device deploy for its checkouts alone
  (lib/device_deploy.py). These apply after every other request in the
  pass, and one that moved the orch host's HEAD ends the pass, so the rest
  wait for the new code.
* A body with `target: "linear-act"` asks to act on a Linear ticket that
  waits on Max (lib/linear_act.py): from the approver only, re-checked
  against `orch.db` with `max_actions.ticket_wait`. One that passes is
  posted once on the Linear issue with a `<!-- dashboard-act <id> -->`
  marker line and audited `applied` with the comment id. Without the
  `linear.api_key_env` key it is `failed no-linear-key` when `orch.yml`
  has no `linear` section; with one, the pass leaves it unaudited for a
  pass that has the key.
* After every pass, failed or not and still under the lock,
  `routing_settings.refresh_observed` rewrites the one-row `routing_live`
  table in `orch.db` with the last 7 days of build and review shares from the
  harness report once that row is 15 minutes old, and a failed refresh is one
  stderr line that changes neither the exit status nor the audit.
* Every outcome is one AuditEntry line in `<state>/settings-audit.jsonl`. An
  id already there is never applied again, so a pass is safe to repeat.
* Each locked pass records its status to `orch.health.db` (`lib/health.py`
  `record_settings_apply`) so repeated failures surface in Mission Control and
  `orch health`.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import functools
import hashlib
import json
import os
import pwd
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, suppress
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Literal, Protocol

import yaml

from lib import (
    account_doctor,
    account_requests,
    account_signin,
    config_home,
    config_move,
    dashboard_push,
    heal,
    health,
    intake_pause,
    item_owner,
    live_settings,
    routing_settings,
    self_deploy,
    venue_routing,
)
from lib.config_overlay import apply_overlay, entry_keys, overlay_enabled, overlay_path, trial
from lib.dashboard_config import PushConfig, SettingsConfig, is_approver
from lib.device_pool import RunningPair, running_pairs, slots_in_use
from lib.load import is_strict_int, load_yaml
from lib.machines_yml import Device, MachinesConfig, load_machines_yml
from lib.orch_yml import load_orch_yml
from lib.queue import QueueError, SQLiteJobQueue
from lib.redact import redact
from lib.remote import (
    _UNTRACE,
    PICK_PYTHON,
    PROBE_TIMEOUT_SECONDS,
    SSH_UNREACHABLE,
    ByteTransport,
    SshTransport,
    _login,
)
from lib.role_router import ROUTING_PATH, RoutingConfig, load_routing_yml
from lib.wait import OWNING_BOTS

if TYPE_CHECKING:
    from lib.account_settings import AccountRequest, PairRequest
    from lib.device_requests import Deploys, Host, RestartRequest, UpdateCodeRequest
    from lib.linear_act import LinearActRequest
    from lib.linear_upload import LinearClient
    from lib.orch_settings import OrchRequest

ROOT = Path(__file__).resolve().parent.parent
AUDIT_NAME = "settings-audit.jsonl"
LOCK_NAME = "settings-apply.lock"
WORK_LOCK_NAME = "self-heal-work.lock"
RETIRED_NAME = "orch-retired"
ORCH_MOVE_DRAIN = "orch-move"
EXIT_SKIPPED = 75
EXIT_RETIRED = 79
SLOT_MAX_LIMIT = 64
MAX_REQUEST_BYTES = 80 * 1024
SSH_TIMEOUT_SECONDS = 20
CLIP = 80
LOCAL_WATCH_SECONDS = 3.0
SSH_WATCH_SECONDS = 10.0
# How long a restarted poller has to report the settings it started with.
CONFIRM_SECONDS = 90.0

HasWork = Callable[[], bool]

APPLIED = "applied"
PENDING = "pending"
REFUSED = "refused"
FAILED = "failed"
SIGNED_OUT = "signed-out"

REQUEST_NAME = re.compile(r"^([A-Za-z0-9_-]{16,64})\.json$")
REQUESTED_AT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
REQUEST_KEYS = frozenset({"id", "actor", "requested_at", "device", "field", "expect", "value"})
ROUTING_KEYS = frozenset({"id", "actor", "requested_at", "target", "op", "expect"})
ADD_MODEL_KEYS = frozenset({"id", "actor", "requested_at", "target", "op", "harness", "model"})
REMOVE_MODEL_KEYS = ADD_MODEL_KEYS
ROUTING_OP_KEYS: Mapping[str, frozenset[str]] = MappingProxyType({
    **{op: (ROUTING_KEYS | {"value"} if op == "save" else ROUTING_KEYS) for op in routing_settings.ACTIONS},
    "add-model": ADD_MODEL_KEYS,
    "remove-model": REMOVE_MODEL_KEYS,
})
_ROUTING_MIX_KEYS = ("pools", "name")
VENUE_KEYS = frozenset({"id", "actor", "requested_at", "target", "op", "expect"})
VENUE_OVERRIDE_KEYS = frozenset(
    {"id", "actor", "requested_at", "target", "op", "repo", "ticket_id", "override"}
)
VENUE_OP_KEYS: Mapping[str, frozenset[str]] = MappingProxyType({
    "save": VENUE_KEYS | {"value"},
    "reset": VENUE_KEYS,
    "ticket-override": VENUE_OVERRIDE_KEYS,
})
INTAKE_KEYS = frozenset({"id", "actor", "requested_at", "target", "expect", "value"})
JOB_STOP_KEYS = frozenset({"id", "actor", "requested_at", "target", "op", "job_id"})
QA_RULING_KEYS = frozenset({"id", "actor", "requested_at", "target", "run_id", "ruling"})
QA_RULING_REASON_MAX = 2000
PREPARE_PROG = "orch accounts prepare"


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_slot_max(value: object) -> bool:
    return is_strict_int(value) and 1 <= value <= SLOT_MAX_LIMIT


FIELDS: Mapping[str, Callable[[object], bool]] = MappingProxyType(
    {"enabled": _is_bool, "drain": _is_bool, "slot_max": _is_slot_max}
)


@dataclass(frozen=True)
class SettingsRequest:
    target: ClassVar[str | None] = None
    account: ClassVar[str | None] = None
    id: str
    actor: str
    requested_at: str
    device: str
    field: str
    expect: object
    value: object


@dataclass(frozen=True)
class RoutingRequest:
    id: str
    actor: str
    requested_at: str
    op: routing_settings.Action
    expect: object
    value: object = None
    mix: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AddModelRequest:
    op: ClassVar[Literal["add-model"]] = "add-model"
    id: str
    actor: str
    requested_at: str
    harness: object
    model: object


@dataclass(frozen=True)
class RemoveModelRequest:
    op: ClassVar[Literal["remove-model"]] = "remove-model"
    id: str
    actor: str
    requested_at: str
    harness: object
    model: object


@dataclass(frozen=True)
class VenueRequest:
    id: str
    actor: str
    requested_at: str
    op: venue_routing.EditAction
    expect: object
    value: object = None


@dataclass(frozen=True)
class VenueOverrideRequest:
    op: ClassVar[Literal["ticket-override"]] = "ticket-override"
    id: str
    actor: str
    requested_at: str
    repo: object
    ticket_id: object
    override: object


@dataclass(frozen=True)
class IntakeRequest:
    id: str
    actor: str
    requested_at: str
    expect: bool
    value: bool


@dataclass(frozen=True)
class JobStopRequest:
    id: str
    actor: str
    requested_at: str
    job_id: str


@dataclass(frozen=True)
class QaRulingRequest:
    id: str
    actor: str
    requested_at: str
    run_id: str
    ruling: Literal["right", "wrong"]
    reason: str | None


class BadRequest(ValueError):
    pass


class Deferred(Exception):
    pass


def _validate_envelope(data: dict, stem: str) -> None:
    for key in ("id", "actor", "requested_at"):
        if not isinstance(data[key], str):
            raise BadRequest(f"bad-{key}")
    if data["id"] != stem:
        raise BadRequest("id-not-file-name")
    if REQUESTED_AT.fullmatch(data["requested_at"]) is None:
        raise BadRequest("bad-requested_at")


def _parse_job_stop(data: dict, stem: str) -> JobStopRequest:
    if frozenset(data) != JOB_STOP_KEYS:
        raise BadRequest("bad-keys")
    if data["op"] != "stop":
        raise BadRequest("bad-op")
    _validate_envelope(data, stem)
    if not isinstance(data["job_id"], str) or not data["job_id"].strip():
        raise BadRequest("bad-job_id")
    return JobStopRequest(data["id"], data["actor"], data["requested_at"], data["job_id"])


def _parse_qa_ruling(data: dict, stem: str) -> QaRulingRequest:
    if not QA_RULING_KEYS <= frozenset(data) <= QA_RULING_KEYS | {"reason"}:
        raise BadRequest("bad-keys")
    _validate_envelope(data, stem)
    if not isinstance(data["run_id"], str) or not data["run_id"].strip():
        raise BadRequest("bad-run_id")
    if data["ruling"] not in ("right", "wrong"):
        raise BadRequest("bad-ruling")
    reason = data.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise BadRequest("bad-reason")
    if reason is not None:
        reason = redact(reason)[:QA_RULING_REASON_MAX].strip() or None
    return QaRulingRequest(data["id"], data["actor"], data["requested_at"], data["run_id"], data["ruling"], reason)


def _parse_intake(data: dict, stem: str) -> IntakeRequest:
    if frozenset(data) != INTAKE_KEYS:
        raise BadRequest("bad-keys")
    _validate_envelope(data, stem)
    if type(data["expect"]) is not bool or type(data["value"]) is not bool:
        raise BadRequest("bad-value")
    return IntakeRequest(id=data["id"], actor=data["actor"], requested_at=data["requested_at"],
                         expect=data["expect"], value=data["value"])


def _parse_routing(data: dict, stem: str) -> RoutingRequest | AddModelRequest | RemoveModelRequest:
    keys = frozenset(data)
    op = data.get("op")
    if isinstance(op, str) and op in ROUTING_OP_KEYS:
        allowed = ROUTING_OP_KEYS[op]
        optional = allowed | set(_ROUTING_MIX_KEYS) if op == "save" else allowed
        if not allowed <= keys <= optional:
            raise BadRequest("bad-keys")
    elif keys not in ROUTING_OP_KEYS.values():
        raise BadRequest("bad-keys")
    else:
        raise BadRequest("bad-op")
    _validate_envelope(data, stem)
    if op == "add-model":
        return AddModelRequest(data["id"], data["actor"], data["requested_at"], data["harness"], data["model"])
    if op == "remove-model":
        return RemoveModelRequest(data["id"], data["actor"], data["requested_at"], data["harness"], data["model"])
    return RoutingRequest(
        id=data["id"],
        actor=data["actor"],
        requested_at=data["requested_at"],
        op=op,
        expect=data["expect"],
        value=data.get("value"),
        mix=MappingProxyType({key: data[key] for key in _ROUTING_MIX_KEYS if key in data}),
    )


def _parse_venue(data: dict, stem: str) -> VenueRequest | VenueOverrideRequest:
    keys = frozenset(data)
    op = data.get("op")
    if isinstance(op, str) and op in VENUE_OP_KEYS:
        if keys != VENUE_OP_KEYS[op]:
            raise BadRequest("bad-keys")
    elif keys not in VENUE_OP_KEYS.values():
        raise BadRequest("bad-keys")
    else:
        raise BadRequest("bad-op")
    _validate_envelope(data, stem)
    if op == "ticket-override":
        return VenueOverrideRequest(
            id=data["id"],
            actor=data["actor"],
            requested_at=data["requested_at"],
            repo=data["repo"],
            ticket_id=data["ticket_id"],
            override=data["override"],
        )
    return VenueRequest(
        id=data["id"],
        actor=data["actor"],
        requested_at=data["requested_at"],
        op=op,
        expect=data["expect"],
        value=data.get("value"),
    )


def parse_request(
    body: bytes, stem: str
) -> (
    SettingsRequest
    | AccountRequest
    | PairRequest
    | RoutingRequest
    | AddModelRequest
    | RemoveModelRequest
    | VenueRequest
    | VenueOverrideRequest
    | IntakeRequest
    | JobStopRequest
    | QaRulingRequest
    | RestartRequest
    | UpdateCodeRequest
    | LinearActRequest
    | item_owner.OwnerRequest
    | OrchRequest
):
    """The request in a spool file named `<stem>.json`; values are checked
    against FIELDS later, so a bad value is refused with its device named."""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadRequest("not-json") from None
    if not isinstance(data, dict):
        raise BadRequest("bad-keys")
    if "target" in data:
        if data["target"] == "account":
            from lib import account_settings

            return account_settings.parse(data, stem)
        if data["target"] == "routing":
            return _parse_routing(data, stem)
        if data["target"] == "venue":
            return _parse_venue(data, stem)
        if data["target"] == "job":
            return _parse_job_stop(data, stem)
        if data["target"] == "intake":
            return _parse_intake(data, stem)
        if data["target"] == "qa-ruling":
            return _parse_qa_ruling(data, stem)
        if data["target"] in ("restart", "update-code", "bootstrap"):
            from lib import device_requests

            return device_requests.parse(data, stem)
        if data["target"] == "linear-act":
            from lib import linear_act

            return linear_act.parse(data, stem)
        if data["target"] == "orch":
            from lib import orch_settings

            return orch_settings.parse(data, stem)
        if data["target"] == "owner":
            try:
                return item_owner.parse_request(data, stem, requested_at_re=REQUESTED_AT)
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
        raise BadRequest("bad-target")
    if set(data) != REQUEST_KEYS:
        raise BadRequest("bad-keys")
    for key in ("id", "actor", "requested_at", "device", "field"):
        if not isinstance(data[key], str):
            raise BadRequest(f"bad-{key}")
    if data["id"] != stem:
        raise BadRequest("id-not-file-name")
    if REQUESTED_AT.fullmatch(data["requested_at"]) is None:
        raise BadRequest("bad-requested_at")
    return SettingsRequest(**data)


@dataclass(frozen=True)
class AuditEntry:
    id: str
    actor: str | None
    requested_at: str | None
    applied_at: str
    device: str | None
    field: str | None
    previous: object
    new: object
    result: str
    error: str | None = None
    backup: str | None = None
    restarted: tuple[str, ...] = ()
    pending: tuple[str, ...] = ()
    version: int | None = None
    target: str | None = None
    account: str | None = None
    config: str | None = None

    def line(self) -> str:
        data = asdict(self)
        data["restarted"] = list(self.restarted)
        data["pending"] = list(self.pending)
        if self.config is None:
            del data["config"]
        return json.dumps(data, separators=(",", ":"))


def _clip(value: object) -> object:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return value[:CLIP]
    if isinstance(value, list):
        return [_clip(item) for item in value]
    return None


def audited_ids(path: Path) -> set[str]:
    ids: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ids
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            ids.add(entry["id"])
    return ids


def append_audit(path: Path, entry: AuditEntry) -> None:
    with open(path, "a", encoding="utf-8") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        out.write(entry.line() + "\n")
        out.flush()
        os.fsync(out.fileno())


def asked_at(body: bytes) -> str:
    if len(body) > MAX_REQUEST_BYTES:
        return ""
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    asked = data.get("requested_at") if isinstance(data, dict) else None
    return asked if isinstance(asked, str) else ""


def _target(body: bytes) -> object:
    if len(body) > MAX_REQUEST_BYTES:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data.get("target") if isinstance(data, dict) else None


def is_broker_request(body: bytes) -> bool:
    if len(body) > MAX_REQUEST_BYTES:
        return False
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return (isinstance(data, dict) and data.get("target") == "account"
            and isinstance(data.get("op"), str) and data["op"] in account_requests.BROKER_OPS)




class SpoolError(RuntimeError):
    pass


@dataclass(frozen=True)
class SpoolFile:
    name: str
    owner: str
    mode: int
    regular: bool
    body: bytes = b""


@dataclass(frozen=True)
class SpoolListing:
    directory: bool
    mode: int
    files: tuple[SpoolFile, ...]


class Spool(Protocol):
    def read(self) -> SpoolListing: ...


def untrusted(listing: SpoolListing, item: SpoolFile, owner: str) -> str | None:
    """Why a spool file may not be trusted, or None."""
    if not listing.directory:
        return "spool-not-a-directory"
    if listing.mode & 0o022:
        return "spool-writable-by-others"
    if not item.regular:
        return "not-a-regular-file"
    if item.owner != owner:
        return "untrusted-owner"
    if item.mode & 0o022:
        return "untrusted-mode"
    if len(item.body) > MAX_REQUEST_BYTES:
        return "too-large"
    return None


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _unreadable(path: Path, exc: OSError) -> SpoolError:
    message = f"spool unreadable: {path}: {type(exc).__name__}"
    if isinstance(exc, PermissionError):
        message += "; need 0750/2750 directory and 0640 files (group read, no group or world write)"
    return SpoolError(message)


class LocalSpool:
    def __init__(self, path: Path):
        self.path = Path(path)

    def read(self) -> SpoolListing:
        try:
            info = os.lstat(self.path)
        except OSError as exc:
            raise _unreadable(self.path, exc) from None
        if not stat.S_ISDIR(info.st_mode):
            return SpoolListing(False, stat.S_IMODE(info.st_mode), ())
        try:
            names = sorted(os.listdir(self.path))
        except OSError as exc:
            raise _unreadable(self.path, exc) from None
        files = []
        for name in names:
            if REQUEST_NAME.fullmatch(name) is not None:
                item = self._file(name)
                if item is not None:
                    files.append(item)
        return SpoolListing(True, stat.S_IMODE(info.st_mode), tuple(files))

    def _file(self, name: str) -> SpoolFile | None:
        path = self.path / name
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                return None
            except OSError as stat_exc:
                raise _unreadable(path, stat_exc) from None
            if stat.S_ISREG(info.st_mode):
                raise _unreadable(path, exc) from None
            return SpoolFile(name, _user(info.st_uid), stat.S_IMODE(info.st_mode), False)
        with os.fdopen(fd, "rb") as handle:
            try:
                info = os.fstat(handle.fileno())
                regular = stat.S_ISREG(info.st_mode)
                body = handle.read(MAX_REQUEST_BYTES + 1) if regular else b""
            except OSError as exc:
                raise _unreadable(path, exc) from None
        return SpoolFile(name, _user(info.st_uid), stat.S_IMODE(info.st_mode), regular, body)


# Lists the spool on the push host in one call: a `D <mode> <kind>` line for
# the directory, then `F <owner> <mode> <name> <base64 body>` per regular
# request file and `X <owner> <mode> <name>` for anything else.
REMOTE_LIST = """\
LC_ALL=C
export LC_ALL
d={path}
stat -c 'D %a %F' -- "$d" || exit 3
if [ ! -d "$d" ] || [ -L "$d" ]; then exit 0; fi
cd -- "$d" || exit 3
ls >/dev/null || exit 3
for f in *.json; do
  stem=${{f%.json}}
  case "$stem" in ''|*[!A-Za-z0-9_-]*) continue ;; esac
  [ "${{#stem}}" -ge 16 ] && [ "${{#stem}}" -le 64 ] || continue
  if [ -f "$f" ] && [ ! -L "$f" ]; then
    if ! s=$(stat -c 'F %U %a %n' -- "$f"); then
      [ -e "$f" ] && exit 4
      continue
    fi
    if ! b=$(
      exec 3>&1
      errs=$(
        {{
          {{ (head -c {limit} < "$f") 3>&- || echo 1 >&4; }} \\
          | {{ base64 3>&- || echo 1 >&4; }} \\
          | {{ tr -d '\\n' >&3 || echo 1 >&4; }}
        }} 4>&1
      )
      [ -z "$errs" ]
    ); then
      [ -e "$f" ] && exit 4
      continue
    fi
    printf '%s %s\\n' "$s" "$b"
  else
    stat -c 'X %U %a %n' -- "$f" 2>/dev/null || true
  fi
done
"""


class SshSpool:
    """The spool on the dashboard push host, read with the push's SSH login."""

    def __init__(
        self,
        host: str,
        path: str,
        *,
        ssh_config: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ):
        self.host = host
        self.path = path
        self.ssh_config = ssh_config
        self.runner = runner

    def read(self) -> SpoolListing:
        config = ["-F", self.ssh_config] if self.ssh_config else []
        script = REMOTE_LIST.format(path=f"'{self.path}'", limit=MAX_REQUEST_BYTES + 1)
        argv = ["ssh", *config, *dashboard_push.SSH_OPTIONS, "--", self.host, script]
        runner = self.runner or dashboard_push.run_in_own_group
        redact = dashboard_push.redact
        try:
            result = runner(argv, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=SSH_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired:
            raise SpoolError(f"ssh to {self.host} timed out") from None
        except FileNotFoundError:
            raise SpoolError("ssh is not installed") from None
        if result.returncode != 0:
            detail = next((line.strip() for line in (result.stderr or "").splitlines()
                           if line.strip()), "")
            raise SpoolError(f"ssh to {self.host} failed (exit {result.returncode})"
                             + (f": {redact(detail)[:200]}" if detail else ""))
        return parse_listing(result.stdout or "")


def parse_listing(text: str) -> SpoolListing:
    lines = text.splitlines()
    if not lines or not lines[0].startswith("D "):
        raise SpoolError("spool listing unreadable")
    try:
        _, mode, kind = lines[0].split(" ", 2)
        directory, dir_mode = kind == "directory", int(mode, 8)
        files = []
        for line in lines[1:]:
            parts = line.split(" ")
            if REQUEST_NAME.fullmatch(parts[3]) is None:
                continue
            if parts[0] == "F" and len(parts) in (4, 5):
                body = base64.b64decode(parts[4] if len(parts) == 5 else "", validate=True)
                files.append(SpoolFile(parts[3], parts[1], int(parts[2], 8), True, body))
            elif parts[0] == "X" and len(parts) == 4:
                files.append(SpoolFile(parts[3], parts[1], int(parts[2], 8), False))
            else:
                raise ValueError(line[:20])
    except (ValueError, IndexError, binascii.Error):
        raise SpoolError("spool listing unreadable") from None
    return SpoolListing(directory, dir_mode, tuple(files))




_ITEM = re.compile(r"^(?P<dash>[ ]*-[ ]+)(?P<rest>\S.*)$")


def _scalar(text: str) -> str:
    value = text.split(" #", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def _blocks(lines: Sequence[str], section: str) -> list[tuple[int, int, int]]:
    """(first line, last content line, key indent) of each `section` item."""
    head = re.compile(rf"^{section}:[ \t]*(#.*)?$")
    top = next((i for i, line in enumerate(lines) if head.match(line.rstrip("\r\n"))), None)
    if top is None:
        return []
    blocks: list[list[int]] = []
    dash = -1
    for index in range(top + 1, len(lines)):
        raw = lines[index].rstrip("\r\n")
        content = raw.lstrip(" ")
        if not content or content.startswith("#"):
            continue
        indent = len(raw) - len(content)
        item = _ITEM.match(raw)
        if item is not None and (not blocks or indent == dash):
            dash = indent
            blocks.append([index, index, len(item["dash"])])
        elif indent == 0 and not content.startswith("-"):
            break
        elif blocks and indent > dash:
            blocks[-1][1] = index
        else:
            return []
    return [(start, end, keys) for start, end, keys in blocks]


def _key_lines(lines: Sequence[str], block: tuple[int, int, int], key: str) -> list[tuple[int, int]]:
    """(line, column where `key:` starts) for each `key:` at the block's key level."""
    start, end, keys = block
    found = []
    for index in range(start, end + 1):
        raw = lines[index].rstrip("\r\n")
        column = keys if index == start or (len(raw) - len(raw.lstrip(" "))) == keys else None
        if column is not None and re.match(rf"{re.escape(key)}:(\s|$)", raw[column:]):
            found.append((index, column))
    return found


def _yaml_str(text: str) -> str:
    # PyYAML reads 1e3 as text but YAML 1.2 tools read it as a number, so any
    # string not starting with a letter is quoted too.
    if text[:1].isalpha() and load_yaml(text) == text:
        return text
    return json.dumps(text)


def _render(value: object) -> str:
    if isinstance(value, list):
        return f"[{', '.join(map(_yaml_str, value))}]"
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def _flow_parts(raw: str) -> tuple[str, dict, str] | None:
    """Parse a single-line flow YAML list item `- {...} # optional` into (dash, dict, trail)."""
    item = _ITEM.match(raw)
    if item is None or not item["rest"].startswith("{"):
        return None
    dash, rest = item["dash"], item["rest"]
    depth = 0
    quote: str | None = None
    escaped = False
    end = -1
    for i, ch in enumerate(rest):
        if quote is not None:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        return None
    tail = rest[end + 1:]
    if tail and not re.fullmatch(r"[ \t]*(?:#.*)?", tail):
        return None
    try:
        parsed = load_yaml(rest[:end + 1])
    except yaml.YAMLError:
        return None
    return (dash, parsed, tail) if isinstance(parsed, dict) else None


def _flow_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, list):
        return f"[{', '.join(_flow_scalar(item) for item in value)}]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}: {_flow_scalar(v)}" for k, v in value.items()) + "}"
    text = str(value)
    if text and text[:1].isalpha() and not re.search(r"[\s,:\[\]{}#\"'\\]", text) and load_yaml(text) == text:
        return text
    return json.dumps(text)


def _render_flow_mapping(data: Mapping[str, object]) -> str:
    return "{" + ", ".join(f"{k}: {_flow_scalar(v)}" for k, v in data.items()) + "}"


def _item(lines: Sequence[str], section: str, id_key: str,
          ident: str) -> tuple[tuple[int, int, int], int] | None:
    for block in _blocks(lines, section):
        start, end, _ = block
        if start == end:
            flow = _flow_parts(lines[start].rstrip("\r\n"))
            if flow is not None and flow[1].get(id_key) == ident:
                return block, start
        found = _key_lines(lines, block, id_key)
        if len(found) != 1:
            continue
        index, column = found[0]
        if _scalar(lines[index].rstrip("\r\n")[column + len(id_key) + 1:]) == ident:
            return block, index
    return None


def _set_key(lines: list[str], block: tuple[int, int, int], after: int, key: str,
             value: object) -> str | None:
    start, end, _ = block
    if start == end:
        raw = lines[start]
        eol = raw[len(raw.rstrip("\r\n")):]
        flow = _flow_parts(raw.rstrip("\r\n"))
        if flow is not None:
            dash, data, tail = flow
            data = dict(data)
            data[key] = value
            lines[start] = f"{dash}{_render_flow_mapping(data)}{tail}{eol}"
            return "".join(lines)
    found = _key_lines(lines, block, key)
    if len(found) > 1:
        return None
    if found:
        line, column = found[0]
        raw = lines[line]
        eol = raw[len(raw.rstrip("\r\n")):]
        body = raw.rstrip("\r\n")
        match = re.match(r"(?P<gap>[ \t]*)(?P<value>[^#]*?)(?P<trail>[ \t]+#.*)?$",
                         body[column + len(key) + 1:])
        if match is None or not match["value"]:
            return None
        lines[line] = (body[:column] + f"{key}: {_render(value)}"
                       + (match["trail"] or "") + eol)
    else:
        if not lines[after].endswith("\n"):
            lines[after] += "\n"
        eol = "\r\n" if lines[after].endswith("\r\n") else "\n"
        lines.insert(after + 1, " " * block[2] + f"{key}: {_render(value)}{eol}")
    return "".join(lines)


def add_item(text: str, section: str, entry: Sequence[str]) -> str | None:
    """text with one more `section` item, its `key: value` lines given, or
    None when the section is not a plain block list."""
    lines = text.splitlines(keepends=True)
    eol = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += eol
    top = next((i for i, line in enumerate(lines) if re.match(rf"{section}:(\s|$)", line)), None)
    if top is None:
        lines.append(f"{section}:{eol}")
        top = len(lines) - 1
    head = re.match(rf"{section}:(?P<empty>[ \t]*\[\])?(?P<rest>[ \t]*(?:#.*)?)$", lines[top].rstrip("\r\n"))
    if head is None:
        return None
    if head["empty"]:
        lines[top] = f"{section}:{head['rest']}{eol}"
    blocks = _blocks(lines, section)
    at, dash = top, "  - "
    if blocks:
        start, at, _ = blocks[-1]
        dash = _ITEM.match(lines[start].rstrip("\r\n"))["dash"]
    lines[at + 1:at + 1] = [(" " * len(dash) if index else dash) + line + eol
                            for index, line in enumerate(entry)]
    return "".join(lines)


def edit_device_field(text: str, device: str, key: str, value: object) -> str | None:
    """text with `key: value` set in the device's block, or None when the
    block cannot be found or edited by line."""
    lines = text.splitlines(keepends=True)
    found = _item(lines, "devices", "name", device)
    return None if found is None else _set_key(lines, *found, key, value)


def _comments(text: str) -> list[str]:
    return [found[1] for line in text.splitlines()
            if (found := re.search(r"(?:^|[ \t])(#.*)$", line)) is not None]


def _changes(old: MachinesConfig, new: MachinesConfig) -> list[tuple[str, str, object]] | None:
    if old.orch_host != new.orch_host or [d.name for d in old.devices] != [
        d.name for d in new.devices
    ]:
        return None
    return [
        (before.name, item.name, getattr(after, item.name))
        for before, after in zip(old.devices, new.devices)
        for item in fields(Device)
        if getattr(before, item.name) != getattr(after, item.name)
    ]


def _write(path: Path, data: bytes, mode: int, *, exclusive: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, mode), "wb") as out:
        out.write(data)
        out.flush()
        os.fchmod(out.fileno(), mode)
        os.fsync(out.fileno())


def _replace(path: Path, data: bytes, mode: int) -> None:
    # One name, as the caller holds settings_lock: a killed write's is reused.
    temp = path.with_name(f".{path.name}.settings.tmp")
    _write(temp, data, mode)
    os.replace(temp, path)
    # The new file is in place; a folder that cannot be synced undoes nothing.
    with suppress(OSError):
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)



class Refused(Exception):
    def __init__(self, error: str, previous: object = None):
        super().__init__(error)
        self.error = error
        self.previous = previous


def sha256_of(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def editable_overlay(base: Path) -> bytes | None:
    """The overlay of `base` as it is, None when there is none yet; Refused
    when no program would read it, or it is not a plain file: replacing a link
    would leave its target behind, unread."""
    if not overlay_enabled():
        raise Refused(f"{config_home.DISABLE_ENV} is set, so nothing reads {overlay_path(base).name}")
    local = overlay_path(base)
    if local.is_symlink() or (local.exists() and not local.is_file()):
        raise Refused(f"{local.name} is not a plain file; change it in the terminal")
    return local.read_bytes() if local.is_file() else None


@contextmanager
def unwritten() -> Iterator[None]:
    """An OSError before the overlay is replaced refuses this request alone."""
    try:
        yield
    except OSError as exc:
        raise Refused(f"nothing was written: {exc.strerror or type(exc).__name__}") from exc


def restored_text(base: Path, backup: str | None) -> str:
    return f"restored {backup}" if backup else f"removed the new {overlay_path(base).name}"


def service_name(service: str) -> str:
    return service.replace(":", "-")


def stopped(service: str, state_dir: Path) -> bool:
    """The operator holds the service stopped; a restart would override that."""
    return (state_dir / f"{service_name(service)}.stopped").exists()


def restart_service(run: heal.Runner, service: str, deploy: Path, environ: Mapping[str, str],
                    state_dir: Path) -> int:
    env = dict(environ)
    if service == heal.POLLER_SERVICE:
        env["ORCH_POLL_STOP_WAIT"] = heal.POLLER_STOP_WAIT
    return run(heal.service_argv(service, deploy), env, heal.service_log(service, state_dir))


def services(config_dir: Path, state_dir: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(heal service ids to restart, poller first; names of those this
    account does not own). A service held stopped is neither: a restart
    would override the operator's stop, and it reads the file when started."""
    facts = heal.facts_for("", config_dir, state_dir, None, 0.0)
    every = [heal.POLLER_SERVICE, *(f"waiter:{bot}" for bot in OWNING_BOTS)]
    restart = tuple(s for s in every if s in facts.owned and s not in facts.held)
    pending = tuple(service_name(s) for s in every if s not in facts.owned)
    return restart, pending


@dataclass(frozen=True)
class Held:
    running: Callable[[MachinesConfig], Mapping[str, int]]
    commit_version: Callable[[Path], int | None]
    pairs: Callable[[MachinesConfig], list[RunningPair]]
    hold: Callable[[str, str, str, float], bool]


def approve(request: SettingsRequest | AccountRequest | PairRequest | OrchRequest, approver: str) -> None:
    if not is_approver(request.actor, approver):
        raise Refused("not-approver")


def resolve_pair(request: PairRequest, machines: Path, approver: str,
                 db: Path | None) -> tuple[MachinesConfig, Device, str]:
    """The pair's (config, device, harness), or Refused naming why it may not run."""
    approve(request, approver)
    config, _ = load_machines_yml(machines)
    if config is None:
        raise Refused("machines.yml is invalid")
    account = config.account(request.account)
    if account is None:
        raise Refused("unknown-account")
    device = config.device(request.device)
    if device is None:
        raise Refused("unknown-device")
    if request.account not in config.accounts_on(device.name, account.harness):
        raise Refused(f"{request.account} is not signed in on {device.name}")
    if db is None or not db.is_file():
        raise Refused("no orch.db to record the doctor in")
    return config, device, account.harness


def _effective_machines_bytes(machines: Path) -> bytes:
    """Return machines.yml bytes with its host-local overlay merged when active."""
    if overlay_enabled() and overlay_path(machines).is_file():
        try:
            base = load_yaml(machines.read_text(encoding="utf-8"))
            if isinstance(base, dict):
                merged, findings = apply_overlay(machines, base)
                if merged is not None and not any(f.severity == "error" for f in findings):
                    return yaml.safe_dump(merged, sort_keys=False).encode("utf-8")
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            pass
    return machines.read_bytes()


def prepare_pair(transport: ByteTransport, machines: Path, config: MachinesConfig, device: Device,
                 harness: str, account: str) -> str | None:
    """Run `orch accounts prepare` for the pair on its device; the error, or None."""
    unreachable = account_doctor.no_ssh_path(device, harness)
    if unreachable is not None:
        return unreachable
    if config.accounts_on(device.name, harness)[:1] == (account,):
        return None
    command = shlex.join([f"{device.factory_root_for(harness)}/bin/orch", "accounts", "prepare",
                          "--device", device.name, "--account", account,
                          "--machines", "/dev/stdin"])
    exchanged = transport.exchange(
        account_doctor.ssh_argv(
            device, harness,
            _login(f'{_UNTRACE}{PICK_PYTHON}exec "$py" {command}', "orch-accounts-prepare", ()),
        ),
        timeout=PROBE_TIMEOUT_SECONDS, input=_effective_machines_bytes(machines))
    if exchanged.timed_out:
        return "unreachable"
    if exchanged.code == SSH_UNREACHABLE:
        return "unreachable"
    if exchanged.code == 0:
        return None
    said = _orch_lines_only(exchanged.stderr)
    return f"prepare exited {exchanged.code}" + (f": {_clip(said[-1])}" if said else "")


ClaimLock = Callable[[], AbstractContextManager[Held]]
NO_DATABASE = Held(running=lambda config: {}, commit_version=lambda machines: None,
                   pairs=lambda config: [], hold=lambda account, device, owner, now: True)


def claim_lock(db: Path) -> ClaimLock:
    @contextmanager
    def hold() -> Iterator[Held]:
        if not db.is_file():
            yield NO_DATABASE
            return
        connection = sqlite3.connect(db, timeout=30, isolation_level=None)
        try:
            connection.execute("BEGIN IMMEDIATE")

            def commit_version(machines: Path) -> int | None:
                try:
                    live = live_settings.requested(connection, machines)
                    updated, _ = load_machines_yml(machines)
                    if updated is not None:
                        account_doctor.extend_signin_fence(
                            connection, account_doctor.declared_pairs(updated),
                        )
                    connection.execute("COMMIT")
                except sqlite3.Error:
                    return None
                return live.written

            def hold_pair(account: str, device: str, owner: str, now: float) -> bool:
                taken = account_doctor.reserve_pair(connection, account, device, owner, now)
                connection.execute("COMMIT")
                return taken

            yield Held(running=lambda config: slots_in_use(connection, config),
                       commit_version=commit_version,
                       pairs=lambda config: running_pairs(connection, config),
                       hold=hold_pair)
        finally:
            connection.close()

    return hold


def scrubbed_env(environ: Mapping[str, str], orch_config: object) -> dict[str, str]:
    """heal's service environment: this one minus the webhook and config secrets."""
    grok = getattr(orch_config, "grok", None)
    secrets = tuple(getattr(orch_config, "secret_env_names", ()))
    webhook = (heal.Webhook(config_secret_envs=secrets) if grok is None else
               heal.Webhook(grok.webhook_url_env, grok.webhook_auth_env,
                            grok.webhook_key_env, secrets))
    return {k: v for k, v in environ.items() if k not in webhook.secret_names}


def _load_routing(path: Path) -> RoutingConfig | None:
    try:
        config, _ = load_routing_yml(path)
    except (OSError, UnicodeDecodeError):
        return None
    return config


def _has_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


@dataclass(frozen=True)
class Applier:
    machines: Path
    state_dir: Path
    deploy: Path
    approver: str
    environ: Mapping[str, str]
    restart: tuple[str, ...]
    pending: tuple[str, ...]
    claims: ClaimLock
    run: heal.Runner = heal.run_service
    clock: Callable[[], float] = time.time
    db: Path | None = None
    transport: ByteTransport = field(default_factory=SshTransport)
    repo: str | None = None
    routing: Path = ROOT / ROUTING_PATH
    look: Callable[[float], Host] | None = None
    deploys: Deploys | None = None
    linear: LinearClient | None = None
    linear_configured: bool = False
    orch: Path = ROOT / config_home.ORCH
    # Whether `machines` and `orch` are still the files every program reads:
    # `orch config move` may have run since this pass began.
    settled: Callable[[], bool] = lambda: True
    confirm_seconds: float = CONFIRM_SECONDS

    @property
    def audit_path(self) -> Path:
        return self.state_dir / AUDIT_NAME

    @contextmanager
    def settings_held(self) -> Iterator[None]:
        with ExitStack() as held:
            try:
                held.enter_context(config_move.settings_lock(config_home.folder(ROOT)))
            except TimeoutError as exc:
                raise Deferred(str(exc)) from None
            if not self.settled():
                raise Deferred("the settings files have moved")
            yield

    def backup_overlay(self, base: Path, old: bytes | None) -> str | None:
        """The name of a new backup of `old`, the overlay of `base`; None when
        there is no overlay yet. The caller of all three holds `settings_held`."""
        if old is None:
            return None
        local = overlay_path(base)
        with unwritten():
            return self._backup(old, stat.S_IMODE(os.stat(local).st_mode), target=local).name

    def write_overlay(self, base: Path, old: bytes | None, new: bytes) -> None:
        """Replace the overlay that still holds `old`; an editor takes no lock."""
        local = overlay_path(base)
        with unwritten():
            mode = stat.S_IMODE(os.stat(base if old is None else local).st_mode)
            if (local.read_bytes() if local.exists() else None) != old:
                raise Refused(f"changed: {local.name} was edited just now")
            _replace(local, new, mode)

    def unwrite_overlay(self, base: Path, old: bytes | None, written: str) -> str | None:
        """Put `old` back in place of the overlay with sha256 `written`; why
        not, or None."""
        local = overlay_path(base)
        if sha256_of(local) != written:
            return f"not restored: {local.name} was edited since"
        if old is None:
            local.unlink()
        else:
            _replace(local, old, stat.S_IMODE(os.stat(local).st_mode))
        return None

    def apply(
        self,
        request: (
            SettingsRequest
            | AccountRequest
            | PairRequest
            | RoutingRequest
            | AddModelRequest
            | RemoveModelRequest
            | VenueRequest
            | VenueOverrideRequest
            | IntakeRequest
            | JobStopRequest
            | QaRulingRequest
            | RestartRequest
            | UpdateCodeRequest
            | LinearActRequest
            | item_owner.OwnerRequest
            | OrchRequest
        ),
    ) -> AuditEntry:
        if isinstance(request, RoutingRequest):
            return self._apply_routing(request)
        if isinstance(request, AddModelRequest):
            return self._apply_add_model(request)
        if isinstance(request, RemoveModelRequest):
            return self._apply_remove_model(request)
        if isinstance(request, VenueRequest):
            return self._apply_venue(request)
        if isinstance(request, VenueOverrideRequest):
            return self._apply_venue_override(request)
        if isinstance(request, JobStopRequest):
            return self._apply_job_stop(request)
        if isinstance(request, QaRulingRequest):
            return self._apply_qa_ruling(request)
        if isinstance(request, IntakeRequest):
            return self._apply_intake(request)
        if isinstance(request, item_owner.OwnerRequest):
            return self._apply_owner(request)
        from lib import device_requests, orch_settings

        if isinstance(request, orch_settings.OrchRequest):
            return orch_settings.apply(request, self)
        if isinstance(request, device_requests.RestartRequest):
            return device_requests.apply_restart(
                request, look=self.look, approver=self.approver, run=self.run,
                deploy=self.deploy, environ=self.environ, state_dir=self.state_dir,
                clock=self.clock)
        if isinstance(request, device_requests.UpdateCodeRequest):
            return device_requests.apply_update(
                request, look=self.look, deploys=self.deploys, approver=self.approver,
                clock=self.clock)
        if isinstance(request, device_requests.BootstrapRequest):
            return self._apply_bootstrap(request)
        from lib import linear_act

        if isinstance(request, linear_act.LinearActRequest):
            return linear_act.apply(request, approver=self.approver, db=self.db, clock=self.clock,
                                    linear=self.linear, linear_configured=self.linear_configured)
        from lib.account_settings import PairRequest

        if isinstance(request, PairRequest):
            if request.op == "signout":
                return self._apply_signout(request)
            if request.op == "reset-auth":
                return self._apply_reset_auth(request)
            if request.op == "smoke-probe":
                return self._apply_smoke_probe(request)
            if request.op == "refresh-gh":
                return self._apply_refresh_gh(request)
            return self._apply_pair(request)
        try:
            with self.settings_held(), self.claims() as held:
                old_bytes, new_bytes, previous = self._plan(request, held)
                backup = self.backup_overlay(self.machines, old_bytes)
                self.write_overlay(self.machines, old_bytes, new_bytes)
                version = held.commit_version(self.machines)
        except Refused as refusal:
            return self._entry(request, REFUSED, refusal.previous, refusal.error)
        except sqlite3.Error:
            return self._entry(request, REFUSED, None, "cannot read running jobs")
        return self._restart_all(request, old_bytes, new_bytes, backup, previous, version)

    def _apply_routing(self, request: RoutingRequest) -> AuditEntry:
        now = self.clock()
        try:
            outcome = (
                routing_settings.recorded_outcome(self.db, request.id)
                if self.db is not None and _has_file(self.db)
                else None
            )
            if outcome is None:
                config = _load_routing(self.routing)
                if config is None:
                    return self._routing_entry(request, now, actor=None, result=REFUSED,
                                               error="no-routing-config")
                if self.db is None or not _has_file(self.db):
                    return self._routing_entry(request, now, actor=None, result=REFUSED,
                                               error="no-orch-db")
                outcome = routing_settings.change(
                    self.db,
                    config,
                    request_id=request.id,
                    actor=request.actor,
                    approver=self.approver,
                    action=request.op,
                    expect=request.expect,
                    value=(
                        {"shares": request.value, **request.mix}
                        if request.mix
                        else request.value
                    ),
                    now=now,
                )
        except sqlite3.Error:
            return self._routing_entry(request, now, actor=None, result=FAILED,
                                       error="routing-db")
        return self._routing_entry(
            request,
            now,
            actor=outcome.actor,
            result=outcome.result,
            previous=routing_settings.label(outcome.previous),
            new=routing_settings.label(outcome.new),
            error=outcome.error,
        )

    def _apply_add_model(self, request: AddModelRequest) -> AuditEntry:
        now = self.clock()
        if not is_approver(request.actor, self.approver):
            return self._routing_entry(request, now, actor="(other)", result=REFUSED, error="not-approver")
        actor = self.approver
        if self.db is None or not _has_file(self.db):
            return self._routing_entry(request, now, actor=actor, result=REFUSED, error="no-orch-db")
        try:
            with closing(sqlite3.connect(self.db)) as connection:
                label = routing_settings.label(routing_settings.mix(connection)["version"])
            routing_settings.add_model(self.db, request.harness, request.model)
        except routing_settings.OverrideRefused as refusal:
            return self._routing_entry(request, now, actor=actor, result=REFUSED, error=refusal.reason)
        except sqlite3.Error:
            return self._routing_entry(request, now, actor=actor, result=FAILED, error="routing-db")
        return self._routing_entry(request, now, actor=actor, result=APPLIED, previous=label, new=label)

    def _apply_remove_model(self, request: RemoveModelRequest) -> AuditEntry:
        now = self.clock()
        if not is_approver(request.actor, self.approver):
            return self._routing_entry(request, now, actor="(other)", result=REFUSED, error="not-approver")
        actor = self.approver
        config = _load_routing(self.routing)
        if config is None:
            return self._routing_entry(request, now, actor=actor, result=REFUSED, error="no-routing-config")
        if self.db is None or not _has_file(self.db):
            return self._routing_entry(request, now, actor=actor, result=REFUSED, error="no-orch-db")
        try:
            with closing(sqlite3.connect(self.db)) as connection:
                label = routing_settings.label(routing_settings.mix(connection)["version"])
            routing_settings.remove_model(self.db, config, request.harness, request.model)
        except routing_settings.OverrideRefused as refusal:
            return self._routing_entry(request, now, actor=actor, result=REFUSED, error=refusal.reason)
        except sqlite3.Error:
            return self._routing_entry(request, now, actor=actor, result=FAILED, error="routing-db")
        return self._routing_entry(request, now, actor=actor, result=APPLIED, previous=label, new=label)

    def _apply_job_stop(self, request: JobStopRequest) -> AuditEntry:
        authorized = is_approver(request.actor, self.approver)

        def entry(result: str, *, previous: str | None = None, new: str | None = None,
                  error: str | None = None) -> AuditEntry:
            return AuditEntry(
                id=request.id, actor=self.approver if authorized else "(other)",
                requested_at=request.requested_at, applied_at=heal.stamp(self.clock()),
                device=None, field="stop", previous=previous, new=new,
                result=result, error=error, target="job",
            )

        if not authorized:
            return entry(REFUSED, error="not-approver")
        if self.db is None or not _has_file(self.db):
            return entry(REFUSED, error="no-orch-db")
        try:
            queue = SQLiteJobQueue(self.db, clock=self.clock)
            stop = queue.stop(request.job_id, actor=self.approver)
        except (sqlite3.Error, QueueError):
            return entry(FAILED, error="job-db")
        if stop.outcome == "stopped":
            return entry(APPLIED, previous=stop.previous, new="cancelled")
        return entry(REFUSED, previous=stop.previous, error=stop.outcome)

    def _apply_qa_ruling(self, request: QaRulingRequest) -> AuditEntry:
        authorized = is_approver(request.actor, self.approver)

        def entry(result: str, previous: str | None = None, error: str | None = None) -> AuditEntry:
            return AuditEntry(
                id=request.id, actor=self.approver if authorized else "(other)",
                requested_at=request.requested_at, applied_at=heal.stamp(self.clock()),
                device=None, field="ruling", previous=previous, new=request.ruling,
                result=result, error=error, target="qa-ruling",
            )

        if not authorized:
            return entry(REFUSED, error="not-approver")
        if self.db is None or not _has_file(self.db):
            return entry(REFUSED, error="no-orch-db")
        from lib.dispatch.qa import rule_run

        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                previous, error = rule_run(
                    connection, request.run_id, ruling=request.ruling, by=self.approver,
                    at=self.clock(), reason=request.reason, request_id=request.id,
                )
        except sqlite3.Error:
            return entry(FAILED, error="qa-db")
        return entry(APPLIED if error is None else REFUSED, previous, error)

    def _apply_intake(self, request: IntakeRequest) -> AuditEntry:
        now = self.clock()

        def entry(result: str, previous: bool | None, error: str | None = None, at: float = now) -> AuditEntry:
            return AuditEntry(
                id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
                applied_at=heal.stamp(at), device=None, field="paused", previous=previous,
                new=request.value, result=result, error=error, target="intake",
            )

        if not is_approver(request.actor, self.approver):
            return entry(REFUSED, None, "not-approver")
        if self.db is None or not _has_file(self.db):
            return entry(REFUSED, None, "no-orch-db")
        try:
            outcome = intake_pause.change(
                self.db, request_id=request.id, actor=request.actor,
                expect=request.expect, value=request.value, now=now,
            )
        except sqlite3.Error:
            return entry(FAILED, None, "intake-db")
        return entry(APPLIED if outcome.error is None else REFUSED, outcome.previous, outcome.error, outcome.at)

    def _routing_entry(
        self,
        request: RoutingRequest | AddModelRequest | RemoveModelRequest,
        now: float,
        *,
        actor: str | None,
        result: str,
        previous: str | None = None,
        new: str | None = None,
        error: str | None = None,
    ) -> AuditEntry:
        return AuditEntry(
            id=request.id,
            actor=actor,
            requested_at=request.requested_at,
            applied_at=heal.stamp(now),
            device=None,
            field=request.op,
            previous=previous,
            new=new,
            result=result,
            error=error,
            target="routing",
        )

    def _venue_entry(
        self,
        request: VenueRequest | VenueOverrideRequest,
        now: float,
        *,
        actor: str | None,
        result: str,
        previous: str | None = None,
        new: str | None = None,
        error: str | None = None,
    ) -> AuditEntry:
        return AuditEntry(
            id=request.id,
            actor=actor,
            requested_at=request.requested_at,
            applied_at=heal.stamp(now),
            device=None,
            field=request.op,
            previous=previous,
            new=new,
            result=result,
            error=error,
            target="venue",
        )

    def _apply_venue(self, request: VenueRequest) -> AuditEntry:
        now = self.clock()
        if self.db is None or not _has_file(self.db):
            return self._venue_entry(
                request, now, actor=None, result=REFUSED, error="no-orch-db"
            )
        try:
            outcome = venue_routing.change_settings(
                self.db,
                request_id=request.id,
                actor=request.actor,
                approver=self.approver,
                action=request.op,
                expect=request.expect,
                value=request.value,
                now=now,
            )
        except sqlite3.Error:
            return self._venue_entry(
                request, now, actor=None, result=FAILED, error="venue-db"
            )
        return self._venue_entry(
            request,
            now,
            actor=outcome.actor,
            result=outcome.result,
            previous="defaults" if outcome.previous is None else f"v{outcome.previous}",
            new="defaults" if outcome.new is None else f"v{outcome.new}",
            error=outcome.error,
        )

    def _apply_venue_override(self, request: VenueOverrideRequest) -> AuditEntry:
        now = self.clock()
        if self.db is None or not _has_file(self.db):
            return self._venue_entry(
                request, now, actor=None, result=REFUSED, error="no-orch-db"
            )
        try:
            outcome = venue_routing.set_ticket_override(
                self.db,
                request_id=request.id,
                actor=request.actor,
                approver=self.approver,
                repo=request.repo,  # type: ignore[arg-type]
                ticket_id=request.ticket_id,  # type: ignore[arg-type]
                override=request.override,
                now=now,
            )
        except sqlite3.Error:
            return self._venue_entry(
                request, now, actor=None, result=FAILED, error="venue-db"
            )
        summary = (
            f"{outcome.repo}#{outcome.ticket_id}={outcome.override}"
            if outcome.result == APPLIED and outcome.repo and outcome.ticket_id
            else None
        )
        return self._venue_entry(
            request,
            now,
            actor=outcome.actor,
            result=outcome.result,
            new=summary,
            error=outcome.error,
        )

    def _apply_owner(self, request: item_owner.OwnerRequest) -> AuditEntry:
        now = self.clock()
        if isinstance(request, item_owner.OwnerFaultRequest):
            return self._apply_owner_fault(request, now)
        if self.db is None or not _has_file(self.db):
            return self._owner_entry(request, now, actor=None, result=REFUSED, error="no-orch-db")
        try:
            if isinstance(request, item_owner.OwnerTakeRequest):
                outcome = item_owner.apply_take(self.db, request, approver=self.approver, now=now)
            else:
                outcome = item_owner.apply_pass(self.db, request, approver=self.approver, now=now)
        except (sqlite3.Error, QueueError):
            return self._owner_entry(request, now, actor=None, result=FAILED, error="owner-db")
        return self._owner_entry(
            request,
            now,
            actor=outcome.actor,
            result=outcome.result,
            previous=outcome.previous,
            new=outcome.new,
            error=outcome.error,
        )

    def _apply_owner_fault(self, request: item_owner.OwnerFaultRequest, now: float) -> AuditEntry:
        from lib.fault_wake import hand_fault

        if not is_approver(request.actor, self.approver):
            return self._owner_entry(request, now, actor="(other)", result=REFUSED, error="not-approver")
        if self.db is None or not _has_file(self.db):
            return self._owner_entry(request, now, actor=None, result=REFUSED, error="no-orch-db")
        if not self.repo:
            return self._owner_entry(request, now, actor=None, result=REFUSED, error="no-orch-repo")
        try:
            queue = SQLiteJobQueue(self.db, clock=self.clock)
            try:
                outcome = hand_fault(queue, self.repo, request_id=request.id, fault=request.fault,
                                     device=request.device, text=request.text, actor=self.approver)
            except OSError:
                return self._owner_entry(request, now, actor=None, result=FAILED, error="fault-evidence")
        except (sqlite3.Error, QueueError, OSError):
            return self._owner_entry(request, now, actor=None, result=FAILED, error="owner-db")
        return self._owner_entry(request, now, actor=self.approver, result=outcome.result, error=outcome.error)

    def _owner_entry(
        self,
        request: item_owner.OwnerRequest,
        now: float,
        *,
        actor: str | None,
        result: str,
        previous: str | None = None,
        new: str | None = None,
        error: str | None = None,
    ) -> AuditEntry:
        return AuditEntry(
            id=request.id,
            actor=actor,
            requested_at=request.requested_at,
            applied_at=heal.stamp(now),
            device=None,
            field=request.op,
            previous=previous,
            new=new,
            result=result,
            error=error,
            target="owner",
        )

    def _entry(self, request: SettingsRequest | AccountRequest | PairRequest, result: str,
               previous: object, error: str | None = None, **extra: object) -> AuditEntry:
        return AuditEntry(
            id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
            applied_at=heal.stamp(self.clock()), device=_clip(request.device),
            field=_clip(request.field), previous=_clip(previous), new=_clip(request.value),
            result=result, error=error, target=request.target,
            account=_clip(request.account), **extra,
        )

    def _plan(self, request: SettingsRequest | AccountRequest,
              held: Held) -> tuple[bytes | None, bytes, object]:
        approve(request, self.approver)
        old, _ = load_machines_yml(self.machines)
        if old is None:
            raise Refused("machines.yml is invalid")
        old_bytes = editable_overlay(self.machines)
        text = (old_bytes or b"").decode("utf-8")
        if request.target == "account":
            from lib import account_settings

            new_text, previous = account_settings.plan(request, old, text, self.machines,
                                                       self._parse, held.pairs)
        else:
            new_text, previous = self._plan_device(request, old, text, held)
        if _comments(new_text) != _comments(text):
            raise Refused("the edit changed a comment", previous)
        return old_bytes, new_text.encode("utf-8"), previous

    def _apply_pair(self, request: PairRequest) -> AuditEntry:
        try:
            config, device, harness = resolve_pair(request, self.machines, self.approver, self.db)
        except Refused as refusal:
            return self._entry(request, REFUSED, None, refusal.error)
        previous = error = None
        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                account_doctor.ensure_table(connection)
                previous = _signin(connection, request)
                if request.op == "prepare":
                    error = prepare_pair(self.transport, self.machines, config, device, harness, request.account)
                account_doctor.run(
                    connection,
                    config,
                    self.transport,
                    self.clock(),
                    self.repo,
                    devices=(device.name,),
                    harnesses=(harness,),
                )
                new = _signin(connection, request)
        except sqlite3.Error as exc:
            error = "; ".join(filter(None, (error, f"doctor: {type(exc).__name__}")))
            return self._entry(request, FAILED, previous, error)
        entry = self._entry(request, FAILED if error else APPLIED, previous, error)
        return replace(entry, new=_clip(new))

    def _apply_signout(self, request: PairRequest) -> AuditEntry:
        try:
            config, device, harness = resolve_pair(request, self.machines, self.approver, self.db)
        except Refused as refusal:
            return self._entry(request, REFUSED, None, refusal.error)
        blocked = account_doctor.no_ssh_path(device, harness)
        previous = None
        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                account_doctor.ensure_table(connection)
                previous = _signin(connection, request)
                try:
                    with self.claims() as held:
                        busy = any(pair.account == request.account and pair.device == device.name
                                   for pair in held.pairs(config))
                        taken = busy or blocked is not None or held.hold(
                            request.account, device.name, request.id, self.clock())
                except sqlite3.Error:
                    return self._entry(request, REFUSED, previous, "cannot read running jobs")
                if busy:
                    return self._entry(request, REFUSED, previous, "running-job")
                if not taken:
                    return self._entry(request, REFUSED, previous, "signing-in")
                try:
                    error = blocked or self._logout(
                        device, harness, config.account_home(device.name, harness, request.account))
                    rows = account_doctor.run(
                        connection,
                        config,
                        self.transport,
                        self.clock(),
                        self.repo,
                        deliberate=(request.account, device.name),
                        devices=(device.name,),
                        harnesses=(harness,),
                    )
                    new = _signin(connection, request)
                finally:
                    account_doctor.release_pair(connection, request.account, device.name, request.id)
        except sqlite3.Error:
            return self._entry(request, FAILED, previous, "doctor-db")
        row = next((r for r in rows if (r.account, r.device) == (request.account, device.name)), None)
        harness_new = None if row is None else account_doctor.harness_status(row)
        if error is None and harness_new != "signed-out":
            error = "unreachable" if harness_new == "unreachable" else "still-signed-in"
        entry = self._entry(request, FAILED if error else SIGNED_OUT, previous, error)
        return replace(entry, new=_clip(new))

    def _apply_reset_auth(self, request: PairRequest) -> AuditEntry:
        from lib import account_diagnostics, account_vault

        try:
            config, device, harness = resolve_pair(request, self.machines, self.approver, self.db)
        except Refused as refusal:
            return self._entry(request, REFUSED, None, refusal.error)
        if request.account == config.accounts_on(device.name, harness)[0]:
            return self._entry(request, REFUSED, None, "default-account")
        blocked = account_doctor.no_ssh_path(device, harness)
        previous = None
        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                account_doctor.ensure_table(connection)
                previous = _signin(connection, request)
                try:
                    with self.claims() as held:
                        busy = any(pair.account == request.account and pair.device == device.name
                                   for pair in held.pairs(config))
                        taken = busy or blocked is not None or held.hold(
                            request.account, device.name, request.id, self.clock())
                except sqlite3.Error:
                    return self._entry(request, REFUSED, previous, "cannot read running jobs")
                if busy:
                    return self._entry(request, REFUSED, previous, "running-job")
                if not taken:
                    return self._entry(request, REFUSED, previous, "signing-in")
                try:
                    home = config.account_home(device.name, harness, request.account)
                    if blocked is not None:
                        error = blocked
                    elif home is None:
                        error = "no-home"
                    else:
                        exchanged = self.transport.exchange(
                            account_doctor.ssh_argv(device, harness, account_vault.reset_auth_script(home)),
                            timeout=PROBE_TIMEOUT_SECONDS,
                        )
                        if exchanged.timed_out:
                            error = "reset-timeout"
                        elif exchanged.code == SSH_UNREACHABLE:
                            error = "unreachable"
                        else:
                            error = None if exchanged.code == 0 else f"reset exited {exchanged.code}"
                    account_doctor.run(
                        connection,
                        config,
                        self.transport,
                        self.clock(),
                        self.repo,
                        deliberate=(request.account, device.name),
                        devices=(device.name,),
                        harnesses=(harness,),
                    )
                    new = _signin(connection, request)
                    account_diagnostics.record(
                        connection, account=request.account, device=device.name,
                        now=self.clock(), source="reset",
                        detail=error or "auth folder reset",
                    )
                finally:
                    account_doctor.release_pair(connection, request.account, device.name, request.id)
        except sqlite3.Error:
            return self._entry(request, FAILED, previous, "doctor-db")
        entry = self._entry(request, FAILED if error else APPLIED, previous, error)
        return replace(entry, new=_clip(new))

    def _apply_smoke_probe(self, request: PairRequest) -> AuditEntry:
        from lib import account_diagnostics

        try:
            config, device, harness = resolve_pair(request, self.machines, self.approver, self.db)
        except Refused as refusal:
            return self._entry(request, REFUSED, None, refusal.error)
        previous = error = None
        version = ""
        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                account_doctor.ensure_table(connection)
                previous = _signin(connection, request)
                error = prepare_pair(self.transport, self.machines, config, device, harness, request.account)
                if error is None and account_doctor.no_ssh_path(device, harness) is None:
                    cli_bin = {"claude": "claude", "codex": "codex", "cursor": "cursor-agent", "gemini": "agy"}[harness]
                    ver_cmd = _login(f"{_UNTRACE}{cli_bin} --version 2>&1 | head -n 1", "orch-smoke-ver", ())
                    ver_ex = self.transport.exchange(
                        account_doctor.ssh_argv(device, harness, ver_cmd), timeout=PROBE_TIMEOUT_SECONDS
                    )
                    if not ver_ex.timed_out and ver_ex.code == 0:
                        version = ver_ex.stdout.decode("utf-8", errors="replace").strip().splitlines()[0] if ver_ex.stdout.strip() else ""
                rows = account_doctor.run(
                    connection,
                    config,
                    self.transport,
                    self.clock(),
                    self.repo,
                    devices=(device.name,),
                    harnesses=(harness,),
                )
                new = _signin(connection, request)
                row = next((r for r in rows if (r.account, r.device) == (request.account, device.name)), None)
                account_diagnostics.record(
                    connection, account=request.account, device=device.name,
                    now=self.clock(), source="smoke",
                    cli_version=version,
                    fingerprint=None if row is None else row.fingerprint,
                    detail=error or ("" if row is None else row.detail),
                )
        except sqlite3.Error as exc:
            error = "; ".join(filter(None, (error, f"doctor: {type(exc).__name__}")))
            return self._entry(request, FAILED, previous, error)
        entry = self._entry(request, FAILED if error else APPLIED, previous, error)
        return replace(entry, new=_clip(new))

    def _apply_refresh_gh(self, request: PairRequest) -> AuditEntry:
        from lib import account_diagnostics, github_app_token

        try:
            config, device, harness = resolve_pair(request, self.machines, self.approver, self.db)
        except Refused as refusal:
            return self._entry(request, REFUSED, None, refusal.error)
        previous = error = None
        try:
            with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                account_doctor.ensure_table(connection)
                previous = _signin(connection, request)
                unreachable = account_doctor.no_ssh_path(device, harness)
                if unreachable is not None:
                    error = unreachable
                else:
                    froot = device.factory_root_for(harness)
                    home = device.home_for(harness)
                    if froot and home:
                        token_dir = f"{home.rstrip('/')}/{github_app_token.REMOTE_DIR}"
                        ex = self.transport.exchange(
                            account_doctor.ssh_argv(device, harness, github_app_token.bootstrap_gh_script(froot, token_dir)),
                            timeout=PROBE_TIMEOUT_SECONDS,
                        )
                        if ex.timed_out:
                            error = "gh-bootstrap-timeout"
                        elif ex.code == SSH_UNREACHABLE:
                            error = "unreachable"
                        elif ex.code != 0:
                            error = f"gh-bootstrap exited {ex.code}"
                    if error is None:
                        installer = self.deploy / "app-token-service.sh"
                        if installer.is_file():
                            code = self.run([str(installer), "once"], dict(self.environ),
                                            self.state_dir / "app-token-service.log")
                            if code != 0:
                                error = f"app-token refresh exited {code}"
                account_doctor.run(
                    connection,
                    config,
                    self.transport,
                    self.clock(),
                    self.repo,
                    devices=(device.name,),
                    harnesses=(harness,),
                )
                new = _signin(connection, request)
                account_diagnostics.record(
                    connection, account=request.account, device=device.name,
                    now=self.clock(), source="bootstrap",
                    detail=error or "gh refreshed",
                )
        except sqlite3.Error as exc:
            error = "; ".join(filter(None, (error, f"doctor: {type(exc).__name__}")))
            return self._entry(request, FAILED, previous, error)
        entry = self._entry(request, FAILED if error else APPLIED, previous, error)
        return replace(entry, new=_clip(new))

    def _apply_bootstrap(self, request: object) -> AuditEntry:
        from lib import account_vault, github_app_token

        now = self.clock()

        def entry(result: str, error: str | None = None, new: str | None = None) -> AuditEntry:
            return AuditEntry(
                id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
                applied_at=heal.stamp(now), device=_clip(request.device), field="bootstrap",
                previous=None, new=new, result=result, error=error, target="bootstrap",
            )

        if not is_approver(request.actor, self.approver):
            return entry(REFUSED, "not-approver")
        if self.look is not None:
            from lib import device_requests

            host = self.look(now)
            refusal = device_requests._refusal(request, host, self.approver, now)
            if refusal is not None:
                return entry(REFUSED, refusal)
        config, _ = load_machines_yml(self.machines)
        if config is None:
            return entry(REFUSED, "machines.yml is invalid")
        device = config.device(request.device)
        if device is None:
            return entry(REFUSED, "unknown-device")
        errors: list[str] = []
        prepared = 0
        for harness in sorted(device.harnesses):
            if account_doctor.no_ssh_path(device, harness) is not None:
                continue
            froot = device.factory_root_for(harness)
            home = device.home_for(harness)
            if froot and home:
                token_dir = f"{home.rstrip('/')}/{github_app_token.REMOTE_DIR}"
                ex = self.transport.exchange(
                    account_doctor.ssh_argv(device, harness, github_app_token.bootstrap_gh_script(froot, token_dir)),
                    timeout=PROBE_TIMEOUT_SECONDS,
                )
                if ex.timed_out or ex.code == SSH_UNREACHABLE:
                    errors.append(f"{harness} unreachable")
                elif ex.code != 0:
                    errors.append(f"{harness} gh-bootstrap failed")
            for acct_id in config.accounts_on(device.name, harness)[1:]:
                err = prepare_pair(self.transport, self.machines, config, device, harness, acct_id)
                if err is not None:
                    errors.append(f"{acct_id}: {err}")
                else:
                    prepared += 1
        installer = self.deploy / "app-token-service.sh"
        if installer.is_file():
            code = self.run([str(installer), "once"], dict(self.environ),
                            self.state_dir / "app-token-service.log")
            if code != 0:
                errors.append(f"app-token refresh exited {code}")
        vault_root = account_vault.vault_root_of(self.environ)
        fanout = account_vault.fanout_device(vault_root, config, self.transport, device.name)
        for acct_id, ok in fanout.items():
            if not ok:
                errors.append(f"{acct_id}: secret sync failed")
        if self.db is not None and _has_file(self.db):
            try:
                with closing(sqlite3.connect(self.db, timeout=30, isolation_level=None)) as connection:
                    account_doctor.run(connection, config, self.transport, self.clock(), self.repo,
                                       devices=(device.name,))
            except sqlite3.Error:
                errors.append("doctor-db")
        summary = f"{prepared} prepared, {sum(fanout.values())} secrets synced"
        if errors:
            return entry(FAILED, "; ".join(errors[:4]), summary)
        return entry(APPLIED, None, summary)

    def _logout(self, device: Device, harness: str, home: str | None) -> str | None:
        exchanged = self.transport.exchange(
            account_doctor.ssh_argv(device, harness, account_signin.logout_script(harness, home)),
            timeout=PROBE_TIMEOUT_SECONDS)
        if exchanged.timed_out:
            return "logout-timeout"
        if exchanged.code == SSH_UNREACHABLE:
            return "unreachable"
        return None if exchanged.code == 0 else "logout-exit"

    def _plan_device(self, request: SettingsRequest, old: MachinesConfig, text: str,
                     held: Held) -> tuple[str, object]:
        device = old.device(request.device)
        if device is None:
            raise Refused("unknown-device")
        check = FIELDS.get(request.field)
        if check is None:
            raise Refused("bad-field")
        previous = getattr(device, request.field)
        if not check(request.value) or not check(request.expect):
            raise Refused("bad-value", previous)
        if request.expect != previous:
            raise Refused("changed", previous)
        if request.value == previous:
            raise Refused("no-change", previous)
        if request.field == "enabled" and request.value is False:
            try:
                running = held.running(old).get(request.device, 0)
            except sqlite3.Error:
                raise Refused("cannot read running jobs", previous) from None
            if running:
                raise Refused(f"{request.device} holds {running} running job(s); drain it first",
                              previous)
        if request.device in entry_keys(self.machines, "devices"):
            new_text = edit_device_field(text, request.device, request.field, request.value)
        else:
            new_text = add_item(text, "devices", [f"name: {_yaml_str(request.device)}",
                                                  f"{request.field}: {_render(request.value)}"])
        if new_text is None:
            raise Refused("cannot edit the device's block", previous)
        new = self._parse(new_text, previous)
        if _changes(old, new) != [(request.device, request.field, request.value)]:
            raise Refused("the edit changed more than that field", previous)
        return new_text, previous

    def _parse(self, text: str, previous: object) -> MachinesConfig:
        with trial(self.machines, text) as copy:
            new, findings = load_machines_yml(copy)
        if new is None:
            error = next((f.message for f in findings if f.severity == "error"), "invalid")
            raise Refused(f"invalid after the edit: {error}"[:200], previous)
        return new

    def _restart_all(self, request: SettingsRequest | AccountRequest, old_bytes: bytes | None,
                     new_bytes: bytes, backup: str | None, previous: object,
                     version: int | None) -> AuditEntry:
        services = tuple(s for s in self.restart if not stopped(s, self.state_dir))
        restarted, failure = self._restart(services, stop_on_failure=True)
        if failure is None:
            return self._entry(request, PENDING if self.pending else APPLIED, previous,
                               backup=backup, restarted=restarted, pending=self.pending,
                               version=version)
        kept = self._restore(request, old_bytes, new_bytes)
        # The restart that failed, the last one tried, may have been killed halfway
        # and left the mark of a stopped service. On any other, it is the operator's.
        services = tuple(s for s in services
                         if service_name(s) in restarted[-1:] or not stopped(s, self.state_dir))
        again, refailure = self._restart(services, stop_on_failure=False)
        error = (f"{failure}; " + (kept or restored_text(self.machines, backup))
                 + (f"; then {refailure}" if refailure else ""))
        return self._entry(request, FAILED, previous, error,
                           backup=backup,
                           restarted=tuple(dict.fromkeys(restarted + again)),
                           pending=self.pending)

    def _restore(self, request: SettingsRequest | AccountRequest, old_bytes: bytes | None,
                 new_bytes: bytes) -> str | None:
        try:
            with self.settings_held(), self.claims() as held:
                now, _ = load_machines_yml(self.machines)
                if request.field == "enabled" and request.value is True:
                    running = 0 if now is None else held.running(now).get(request.device, 0)
                    if running:
                        return f"not restored: {request.device} holds {running} running job(s)"
                if now is not None:
                    from lib import account_settings

                    before = self._parse((old_bytes or b"").decode("utf-8"), None)
                    reason = account_settings.running_job_blocker(now.accounts, before.accounts,
                                                              held.pairs(now))
                    if reason is not None:
                        return f"not restored: {reason}"
                kept = self.unwrite_overlay(self.machines, old_bytes,
                                            hashlib.sha256(new_bytes).hexdigest())
                if kept is None:
                    held.commit_version(self.machines)
                return kept
        except sqlite3.Error:
            return "not restored: cannot read running jobs"
        except Deferred as exc:
            return f"not restored: {exc}"
        except Refused as refusal:
            return f"not restored: {refusal.error}"

    def _backup(self, data: bytes, mode: int, *, target: Path | None = None) -> Path:
        dest = self.machines if target is None else target
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.clock()))
        base = f"{dest.name}.bak-settings-{stamp}"
        for suffix in ("", *(f"-{n}" for n in range(2, 100))):
            path = dest.with_name(base + suffix)
            try:
                _write(path, data, mode, exclusive=True)
            except FileExistsError:
                continue
            self._prune_backups(preserve=path, target=dest)
            return path
        raise OSError("no free backup name")

    def _prune_backups(self, keep: int = 20, *, preserve: Path | None = None,
                       target: Path | None = None) -> None:
        dest = self.machines if target is None else target
        prefix = f"{dest.name}.bak-settings-"
        try:
            backups = sorted(
                p for p in dest.parent.iterdir()
                if p.is_file() and not p.is_symlink() and p.name.startswith(prefix)
            )
        except OSError:
            return
        if preserve is not None:
            backups = [p for p in backups if p != preserve]
            keep = max(0, keep - 1)
        stale_items = backups[:-keep] if keep > 0 and len(backups) > keep else (backups if keep == 0 else ())
        for stale in stale_items:
            stale.unlink(missing_ok=True)

    def _restart(self, services: tuple[str, ...], *, stop_on_failure: bool) -> tuple[tuple[str, ...], str | None]:
        done: list[str] = []
        failures: list[str] = []
        for service in services:
            code = restart_service(self.run, service, self.deploy, self.environ, self.state_dir)
            done.append(service_name(service))
            if code != 0:
                failures.append(f"restart {service_name(service)} exited {code}")
                if stop_on_failure:
                    break
        return tuple(done), "; ".join(failures) or None


def _orch_lines_only(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith(f"{PREPARE_PROG}:")]


def _signin(connection: sqlite3.Connection, request: PairRequest) -> str | None:
    row = connection.execute(
        f"SELECT status FROM {account_doctor.TABLE} WHERE account = ? AND device = ?",
        (request.account, request.device)).fetchone()
    return None if row is None else row[0]


def run_pass(applier: Applier, spool: Spool, owner: str) -> list[AuditEntry]:
    """Apply each request in the spool whose id is not in the audit log, in
    requested_at order, with changes that wait for the poller after the others
    and code updates last; one that moved this checkout
    leaves the rest for the next pass, which runs the new code. The dashboard
    stamps requested_at as it writes, so a logged request proves every request
    stamped strictly before it was logged first."""
    from lib import device_requests

    done = audited_ids(applier.audit_path)
    listing = spool.read()
    parsed = []
    for item in listing.files:
        stem = item.name[: -len(".json")]
        if stem in done or is_broker_request(item.body):
            continue
        request, reason = None, untrusted(listing, item, owner)
        if reason is None:
            try:
                request = parse_request(item.body, stem)
            except BadRequest as exc:
                reason = str(exc)
        rank = (2 if isinstance(request, device_requests.UpdateCodeRequest)
                else 1 if getattr(request, "target", None) == "orch" else 0)
        parsed.append((rank, asked_at(item.body),
                       stem, request, reason))
    parsed.sort(key=lambda found: found[:2])
    entries = []
    for _, _, stem, request, reason in parsed:
        if request is not None:
            try:
                entry = applier.apply(request)
            except BadRequest as exc:
                reason = str(exc)
            except Deferred as exc:
                print(f"settings: {stem} deferred {exc}", file=sys.stderr)
                continue
        if reason is not None:
            entry = AuditEntry(stem, None, None, heal.stamp(applier.clock()), None, None,
                               None, None, REFUSED, reason)
        append_audit(applier.audit_path, entry)
        entries.append(entry)
        if device_requests.moved_here(entry):
            break
    return entries


def describe(entry: AuditEntry) -> str:
    if entry.target == "restart":
        text = f"settings: {entry.id} {entry.result} restart {entry.field}@{entry.device}"
        return text + _describe_tail(entry)
    if entry.target == "update-code":
        text = f"settings: {entry.id} {entry.result} update-code@{entry.device}"
        if entry.new:
            text += f" {entry.previous} -> {entry.new}" if entry.previous else f" at {entry.new}"
        return text + _describe_tail(entry)
    if entry.target == "bootstrap":
        text = f"settings: {entry.id} {entry.result} bootstrap@{entry.device}"
        if entry.new:
            text += f" ({entry.new})"
        return text + _describe_tail(entry)
    subject = entry.device
    if entry.target == "account":
        subject = f"account {entry.account}" + (f"@{entry.device}" if entry.device else "")
    elif entry.target in ("routing", "venue", "intake", "owner", "job", "linear-act", "qa-ruling", "orch"):
        subject = entry.target
    text = (f"settings: {entry.id} {entry.result} {subject}.{entry.field} "
            f"{json.dumps(entry.previous)} -> {json.dumps(entry.new)}")
    return text + _describe_tail(entry)


def _describe_tail(entry: AuditEntry) -> str:
    text = ""
    if entry.error:
        text += f" ({entry.error})"
    if entry.restarted:
        text += f" restarted {','.join(entry.restarted)}"
    if entry.pending:
        text += f" pending {','.join(entry.pending)}"
    return text



USAGE = """\
orch settings apply [--state DIR] [--orch PATH] [--machines PATH] [--deploy DIR]
                    [--config DIR] [--exit-skipped]
"""


def _default_state_dir(environ: Mapping[str, str]) -> Path:
    home = Path(environ.get("HOME") or Path.home())
    return Path(environ.get("ORCH_STATE_DIR") or home / ".local/state/factory")


def _retired_marker(config_dir: Path) -> str | None:
    path = config_dir / RETIRED_NAME
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    first_line = lines[0] if lines else ""
    return f"{path}: {first_line}"


def _orch_move_drain(state_dir: Path) -> Path | None:
    try:
        candidates = sorted(state_dir.glob("waiter-*.drain"))
    except OSError:
        return None
    for path in candidates:
        try:
            if not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        if lines and lines[0] == ORCH_MOVE_DRAIN:
            return path
    return None


def _migration_blocked(state_dir: Path, config_dir: Path) -> bool:
    return _retired_marker(config_dir) is not None or _orch_move_drain(state_dir) is not None


def _local_has_work(spool: LocalSpool, audit_path: Path, *, keyless: bool = False) -> bool:
    try:
        info = os.lstat(spool.path)
    except OSError:
        return True
    if not stat.S_ISDIR(info.st_mode):
        return False
    try:
        names = [name for name in os.listdir(spool.path) if REQUEST_NAME.fullmatch(name) is not None]
    except OSError:
        return True
    if not names:
        return False
    try:
        done = audited_ids(audit_path)
    except OSError:
        return True
    for name in names:
        if name[: -len(".json")] in done:
            continue
        try:
            item = spool._file(name)
        except SpoolError:
            return True
        if item is None:
            continue
        if not item.regular:
            return True
        if is_broker_request(item.body) or (keyless and _target(item.body) == "linear-act"):
            continue
        return True
    return False


class SettingsWatcher:
    """Watches a settings spool for `orch poll` and spawns detached
    `orch settings apply` passes without waiting for them."""

    def __init__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str],
        interval: float,
        *,
        has_work: HasWork | None = None,
        blocked: Callable[[], bool] | None = None,
        spawn: dashboard_push.Spawn = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None],
    ) -> None:
        self.argv = list(argv)
        self.env = dict(env)
        self.interval = interval
        self.has_work = has_work
        self.blocked = blocked
        self.spawn = spawn
        self.clock = clock
        self.log = log
        self._child: object | None = None
        self._failures = 0
        self._retry_at: float | None = None
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._loop: health._Loop | None = None

    @property
    def watching(self) -> bool:
        with self._lock:
            loop = self._loop
        return loop is not None and loop._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._loop is not None and self._loop._thread.is_alive():
                return
            self._stopping.clear()
            loop = health._Loop(
                "settings-apply-watch",
                self.interval,
                self.tick,
                block_signals=False,
            )
            self._loop = loop
            loop.start()

    def stop(self) -> None:
        self._stopping.set()
        with self._lock:
            loop = self._loop
            self._loop = None
        if loop is not None:
            loop.stop()

    def _settle_locked(self, now: float) -> tuple[bool, str | None]:
        if self._child is None:
            return False, None
        code = self._child.poll()
        if code is None:
            return True, None
        self._child = None
        if code == 0:
            self._failures = 0
            self._retry_at = None
            return False, None
        if code == EXIT_SKIPPED:
            self._retry_at = None
            return False, None
        if code == EXIT_RETIRED:
            self._retry_at = None
            return True, None
        self._failures += 1
        pause = dashboard_push.backoff_seconds(self._failures)
        self._retry_at = now + pause
        message = (
            f"settings apply: failed (exit {code}), {self._failures} in a row; "
            f"paused for {pause:g}s"
        )
        return True, message

    def _record_error(self, exc: BaseException) -> None:
        now = self.clock()
        with self._lock:
            self._failures += 1
            failures = self._failures
            pause = dashboard_push.backoff_seconds(failures)
            self._retry_at = now + pause
        text = " ".join(str(exc).split()) or type(exc).__name__
        self.log(
            f"settings apply: {dashboard_push.redact(text)}, "
            f"{failures} in a row; paused for {pause:g}s"
        )

    def _spawn_locked(self) -> None:
        self._child = self.spawn(
            self.argv,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            shell=False,
        )

    def tick(self) -> None:
        try:
            with self._lock:
                if self._stopping.is_set():
                    return
                now = self.clock()
                busy, message = self._settle_locked(now)
                waiting = busy or (self._retry_at is not None and now < self._retry_at)
                need_probe = not waiting and self._failures == 0 and self.has_work is not None
            if message is not None:
                self.log(dashboard_push.redact(message))
            if waiting:
                return
            if self.blocked is not None and self.blocked():
                return
            if need_probe and self.has_work is not None and not self.has_work():
                return
            with self._lock:
                if self._stopping.is_set():
                    return
                now = self.clock()
                busy, message = self._settle_locked(now)
                if not busy and (self._retry_at is None or now >= self._retry_at):
                    self._spawn_locked()
            if message is not None:
                self.log(dashboard_push.redact(message))
        except Exception as exc:
            self._record_error(exc)


def settings_watcher_for(
    config: SettingsConfig | None,
    push: PushConfig,
    *,
    db: Path,
    orch: Path | None = None,
    machines: Path | None = None,
    state_dir: Path | None = None,
    environ: Mapping[str, str],
    spawn: dashboard_push.Spawn = subprocess.Popen,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None],
    linear_key_env: str | None = None,
) -> SettingsWatcher | None:
    if config is None:
        return None
    resolved_state = state_dir if state_dir is not None else _default_state_dir(environ)
    home = Path(environ.get("HOME") or Path.home())
    argv = [
        sys.executable,
        str(ROOT / "bin" / "orch"),
        "settings",
        "apply",
        "--state",
        str(resolved_state),
    ]
    if orch is not None:
        argv += ["--orch", str(orch)]
    if machines is not None:
        argv += ["--machines", str(machines)]
    argv.append("--exit-skipped")
    env = {name: environ[name] for name in dashboard_push.CHILD_ENV if name in environ}
    env["ORCH_DB"] = str(db)
    env["PYTHONUNBUFFERED"] = "1"
    if config_home.DISABLE_ENV in environ:
        env[config_home.DISABLE_ENV] = environ[config_home.DISABLE_ENV]
    if linear_key_env is not None and linear_key_env in environ:
        env[linear_key_env] = environ[linear_key_env]
    ssh = push.transport == "ssh"
    return SettingsWatcher(
        argv,
        env,
        SSH_WATCH_SECONDS if ssh else LOCAL_WATCH_SECONDS,
        has_work=None if ssh else functools.partial(
            _local_has_work, LocalSpool(Path(config.spool)), resolved_state / AUDIT_NAME,
            keyless=linear_key_env is not None and linear_key_env not in env,
        ),
        blocked=functools.partial(_migration_blocked, resolved_state, home / ".config/factory"),
        spawn=spawn,
        clock=clock,
        log=log,
    )


def spool_for(config: SettingsConfig, push: object) -> Spool:
    if getattr(push, "transport", "none") == "ssh":
        return SshSpool(push.host, config.spool, ssh_config=push.ssh_config)
    return LocalSpool(Path(config.spool))


def _refresh_observed(db: Path, now: float) -> None:
    try:
        routing_settings.refresh_observed(db, now=now)
    except Exception as exc:
        print(f"settings apply: routing live: {type(exc).__name__}", file=sys.stderr)


def main(argv: list[str], *, environ: Mapping[str, str] | None = None,
         clock: Callable[[], float] = time.time) -> int:
    environ = os.environ if environ is None else environ
    raw = dict(environ)
    if argv[:1] != ["apply"]:
        print(USAGE, end="", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="orch settings apply", usage=USAGE)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--deploy", type=Path, default=ROOT / "deploy")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--exit-skipped", action="store_true")
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    home = Path(environ.get("HOME") or Path.home())
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    machines_path = config_home.machines_yml(args.machines, root=ROOT)
    state_dir = args.state or _default_state_dir(environ)
    config_dir = args.config or home / ".config/factory"
    retired = _retired_marker(config_dir)
    if retired is not None:
        print(
            f"settings apply: refusing to run on a host retired as the orch host ({retired})",
            file=sys.stderr,
        )
        return EXIT_RETIRED
    orch_config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    if orch_config is None:
        error = next((f.message for f in findings if f.severity == "error"), "invalid")
        print(f"settings apply: {orch_path.name}: {error}", file=sys.stderr)
        return 1
    settings = orch_config.dashboard.settings
    if settings is None:
        return 0
    skip_code = EXIT_SKIPPED if args.exit_skipped else 0
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / WORK_LOCK_NAME, "a") as work_lock:
        try:
            fcntl.flock(work_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return skip_code
        retired = _retired_marker(config_dir)
        if retired is not None:
            print(
                f"settings apply: refusing to run on a host retired as the orch host ({retired})",
                file=sys.stderr,
            )
            return EXIT_RETIRED
        drain = _orch_move_drain(state_dir)
        if drain is not None:
            print(
                f"settings apply: skipping pass: orch-move export is draining ({drain})",
                file=sys.stderr,
            )
            return skip_code
        with open(state_dir / LOCK_NAME, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return skip_code
            db = Path(environ.get("ORCH_DB") or state_dir / "orch.db")
            try:
                from lib import device_requests, linear_upload

                key = raw.get(orch_config.linear.api_key_env) if orch_config.linear else None

                restart, pending = services(config_dir, state_dir)
                applier = Applier(
                    machines=machines_path, state_dir=state_dir, deploy=args.deploy, orch=orch_path,
                    settled=lambda: (orch_path, machines_path) == (
                        config_home.orch_yml(args.orch, root=ROOT),
                        config_home.machines_yml(args.machines, root=ROOT)),
                    approver=settings.approver, environ=scrubbed_env(environ, orch_config),
                    restart=restart, pending=pending, claims=claim_lock(db), clock=clock,
                    db=db, repo=self_deploy.own_repo(ROOT),
                    look=functools.partial(device_requests.host_for, machines_path, orch_config,
                                           config_dir, state_dir, db),
                    deploys=device_requests.deploys_for(machines_path, orch_path, state_dir, db, raw,
                                                        clock),
                    linear=linear_upload.HttpLinear(key) if key else None,
                    linear_configured=orch_config.linear is not None,
                )
                entries = run_pass(applier, spool_for(settings, orch_config.dashboard.push),
                                   settings.spool_owner)
            except SpoolError as exc:
                health.record_settings_apply(db, ok=False, reason=str(exc), now=clock())
                print(f"settings apply: {exc}", file=sys.stderr)
                return 1
            except OSError as exc:
                health.record_settings_apply(db, ok=False, reason=type(exc).__name__, now=clock())
                print(f"settings apply: {type(exc).__name__}", file=sys.stderr)
                return 1
            except Exception as exc:
                health.record_settings_apply(db, ok=False, reason=type(exc).__name__, now=clock())
                raise
            else:
                failed = [entry for entry in entries if entry.result == FAILED]
                if failed:
                    noun = "request" if len(failed) == 1 else "requests"
                    detail = failed[0].error or "failed"
                    health.record_settings_apply(
                        db, ok=False, reason=f"{len(failed)} {noun} failed: {detail}", now=clock()
                    )
                else:
                    health.record_settings_apply(db, ok=True, now=clock())
            finally:
                _refresh_observed(db, clock())
    for entry in entries:
        print(describe(entry))
    return 1 if failed else 0
