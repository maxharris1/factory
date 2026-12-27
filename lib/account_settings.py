"""Account requests for `orch settings apply`.

A spool body `{id, actor, requested_at, target: "account", op, account, ...}`
changes one account in machines.local.yml through lib/settings_apply.py's lock,
backup, replace, restart and audit:

* `set` with `field`, `expect`, `value` sets `max_jobs`, `paused` or
  `signed_in_on` on a declared account. Pause writes `paused: true`; resume
  deletes the line, keeping its comment.
* `add` with `harness`, `max_jobs`, `signed_in_on` appends a new account.
* `remove` with `expect`, the account as shown, deletes a paused account's
  block, keeping its comments as comment lines. An account machines.yml itself
  declares is refused: an overlay cannot take it away.

No change may drop an account, or an account's device, that holds a running
job, and a failed restart never restores a file that would.

A body with `op: "prepare"`, `op: "doctor"` or `op: "signout"` names an
`account` and a `device` instead: prepare and doctor prepare that pair's folder
on the device, signout runs the harness logout there, and each then runs the
doctor, never editing machines.yml.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar, NamedTuple

import yaml

from lib import account_requests
from lib.account_requests import ADD_REFUSED, COMMON_KEYS
from lib.device_pool import RunningPair
from lib.config_overlay import entry_keys
from lib.load import is_strict_int, load_yaml
from lib.machines_yml import (
    ACCOUNT_ID,
    AUTH_MODES,
    ENDPOINT_SCOPES,
    EXTERNAL,
    PLACEMENT_MODES,
    Account,
    MachinesConfig,
    _valid_endpoint_url,
    default_account,
)
from lib.schema import HARNESSES
from lib.settings_apply import (
    REQUESTED_AT,
    SLOT_MAX_LIMIT,
    BadRequest,
    Refused,
    _blocks,
    _changes,
    _flow_parts,
    _is_bool,
    _item,
    _key_lines,
    _render,
    _render_flow_mapping,
    _set_key,
    _yaml_str,
    add_item,
)

ADD_KEYS = ("harness", "max_jobs", "signed_in_on")
ADD_EXTRA_KEYS = ("auth_mode", "endpoint", "endpoint_scope", "placement", "shard_count")
PAIR_OPS = frozenset({
    "prepare", "doctor", "signout", "reset-auth", "smoke-probe", "refresh-gh",
    *account_requests.BROKER_OPS,
})
REQUEST_KEYS = {**account_requests.OPS, **account_requests.BROKER_OPS}


def _is_max_jobs(value: object) -> bool:
    return is_strict_int(value) and 1 <= value <= SLOT_MAX_LIMIT


def _is_max_jobs_expect(value: object) -> bool:
    return value is None or is_strict_int(value)


def _is_devices(value: object) -> bool:
    return (isinstance(value, list) and all(isinstance(item, str) for item in value)
            and len(set(value)) == len(value))


def _as_is(value: object) -> object:
    return value


FIELDS: Mapping[str, tuple[Callable[[object], bool], Callable[[object], bool],
                           Callable[[object], object]]] = MappingProxyType({
    "max_jobs": (_is_max_jobs, _is_max_jobs_expect, _as_is),
    "paused": (_is_bool, _is_bool, _as_is),
    "signed_in_on": (_is_devices, _is_devices, frozenset),
})


@dataclass(frozen=True)
class AccountRequest:
    target: ClassVar[str] = "account"
    device: ClassVar[None] = None
    id: str
    actor: str
    requested_at: str
    op: str
    account: str
    field: str
    expect: object
    value: object


@dataclass(frozen=True)
class PairRequest:
    target: ClassVar[str] = "account"
    value: ClassVar[None] = None
    id: str
    actor: str
    requested_at: str
    op: str
    account: str
    device: str

    @property
    def field(self) -> str:
        return self.op


def parse(data: dict, stem: str) -> AccountRequest | PairRequest:
    op = data.get("op")
    if not isinstance(op, str) or op not in REQUEST_KEYS:
        raise BadRequest("bad-op")
    required = COMMON_KEYS | REQUEST_KEYS[op]
    allowed = required | account_requests.ADD_OPTIONAL_KEYS if op == "add" else required
    if not (required <= set(data) <= allowed):
        raise BadRequest("bad-keys")
    for key in ("id", "actor", "requested_at", "account", "device"):
        if key in data and not isinstance(data[key], str):
            raise BadRequest(f"bad-{key}")
    if data["id"] != stem:
        raise BadRequest("id-not-file-name")
    if REQUESTED_AT.fullmatch(data["requested_at"]) is None:
        raise BadRequest("bad-requested_at")
    if op in PAIR_OPS:
        return PairRequest(**{k: v for k, v in data.items() if k != "target"})
    field, expect, value = OPS[op].request(data)
    if not isinstance(field, str):
        raise BadRequest("bad-field")
    return AccountRequest(id=data["id"], actor=data["actor"], requested_at=data["requested_at"],
                          op=op, account=data["account"], field=field, expect=expect, value=value)


def running_job_blocker(before: Sequence[Account], after: Sequence[Account],
                    pairs: Sequence[RunningPair]) -> str | None:
    kept = {account.id: account for account in after}
    for account in before:
        held = [pair for pair in pairs if pair.account == account.id]
        if not held:
            continue
        if account.id not in kept:
            return f"{account.id} holds {len(held)} running job(s)"
        dropped = account.signed_in_on - kept[account.id].signed_in_on
        busy = sorted(device for device in dropped if any(p.device == device for p in held))
        if busy:
            return f"{account.id} holds a running job on {busy[0]}"
    return None


def edit_account_field(text: str, account: str, key: str, value: object) -> str | None:
    lines = text.splitlines(keepends=True)
    found = _item(lines, "accounts", "id", account)
    if found is None:
        return None
    block, after = found
    if key == "paused" and value is False:
        start, end, _ = block
        if start == end:
            raw = lines[start]
            eol = raw[len(raw.rstrip("\r\n")):]
            flow = _flow_parts(raw.rstrip("\r\n"))
            if flow is not None:
                dash, data, tail = flow
                if key not in data:
                    return None
                data = {k: v for k, v in data.items() if k != key}
                lines[start] = f"{dash}{_render_flow_mapping(data)}{tail}{eol}"
                return "".join(lines)
        keys = _key_lines(lines, block, key)
        if len(keys) != 1 or keys[0][0] == block[0]:
            return None
        line, column = keys[0]
        body = lines[line].rstrip("\r\n")
        comment = re.search(r"[ \t](#.*)$", body)
        if comment is None:
            del lines[line]
        else:
            lines[line] = " " * column + comment[1] + lines[line][len(body):]
        return "".join(lines)
    return _set_key(lines, block, after, key, value)


def _base_entry(machines: Path, account: str) -> dict:
    """The account as machines.yml itself declares it, its overlay left out."""
    try:
        data = load_yaml(machines.read_text(encoding="utf-8"))
        return next(item for item in data["accounts"] if item["id"] == account)
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, StopIteration):
        return {}


def _edit_overlay(text: str, machines: Path, account: str, key: str, value: object) -> str | None:
    if account not in entry_keys(machines, "accounts"):
        return add_item(text, "accounts", [f"id: {_yaml_str(account)}", f"{key}: {_render(value)}"])
    if value is False and _base_entry(machines, account).get(key) is True:
        lines = text.splitlines(keepends=True)
        found = _item(lines, "accounts", "id", account)
        return None if found is None else _set_key(lines, *found, key, value)
    return edit_account_field(text, account, key, value)


def _head(lines: Sequence[str]) -> int | None:
    return next((index for index, line in enumerate(lines)
                 if re.match(r"accounts:(\s|$)", line)), None)


def add_account(text: str, account: Account) -> str | None:
    block = [f"id: {_yaml_str(account.id)}", f"harness: {account.harness}"]
    if account.signed_in_on:
        block.append(f"signed_in_on: {_render(sorted(account.signed_in_on))}")
    if account.max_jobs is not None:
        block.append(f"max_jobs: {account.max_jobs}")
    if account.auth_mode != "oauth":
        block.append(f"auth_mode: {account.auth_mode}")
    if account.endpoint is not None:
        block.append(f"endpoint: {_yaml_str(account.endpoint)}")
    if account.endpoint_scope is not None:
        block.append(f"endpoint_scope: {account.endpoint_scope}")
    if account.placement != "explicit":
        block.append(f"placement: {account.placement}")
    if account.shard_count is not None:
        block.append(f"shard_count: {account.shard_count}")
    return add_item(text, "accounts", block)


def remove_account(text: str, account: str) -> str | None:
    lines = text.splitlines(keepends=True)
    found = _item(lines, "accounts", "id", account)
    if found is None:
        return None
    (start, end, _), _ = found
    only = len(_blocks(lines, "accounts")) == 1
    kept = []
    for line in lines[start:end + 1]:
        body = line.rstrip("\r\n")
        content = body.lstrip(" ")
        comment = re.search(r"[ \t](#.*)$", body)
        if not content or content.startswith("#"):
            kept.append(line)
        elif comment is not None:
            kept.append(" " * (len(body) - len(content)) + comment[1] + line[len(body):])
    lines[start:end + 1] = kept
    if only:
        top = _head(lines)
        body = lines[top].rstrip("\r\n")
        lines[top] = "accounts: []" + body.removeprefix("accounts:") + lines[top][len(body):]
    return "".join(lines)


def _declared(old: MachinesConfig, ident: str) -> Account:
    account = next((item for item in old.accounts if item.id == ident), None)
    if account is None:
        raise Refused("unknown-account")
    if account.harness == EXTERNAL:
        raise Refused("read-only")
    return account


def _check_devices(old: MachinesConfig, harness: str, names: list[str],
                   previous: object) -> None:
    devices = [old.device(name) for name in names]
    if any(device is None for device in devices):
        raise Refused("unknown-device", previous)
    if any(harness not in device.harnesses for device in devices):
        raise Refused("harness-not-on-device", previous)


def _shown(account: Account) -> dict[str, object]:
    return {"harness": account.harness, "max_jobs": account.max_jobs,
            "paused": account.paused, "signed_in_on": sorted(account.signed_in_on)}


Plan = tuple[tuple[Account, ...], object, Callable[[str], str | None]]


def _inline_devices(old: MachinesConfig, account: Account) -> frozenset[str]:
    return frozenset(d.name for d in old.devices if d.account_for(account.harness) == account.id)


def _plan_set(request: AccountRequest, old: MachinesConfig, machines: Path) -> Plan:
    account = _declared(old, request.account)
    if request.field not in FIELDS:
        raise Refused("bad-field")
    value_ok, expect_ok, attr = FIELDS[request.field]
    current = getattr(account, request.field)
    inline = _inline_devices(old, account) if request.field == "signed_in_on" else frozenset()
    effective = (current | inline) if request.field == "signed_in_on" else current
    previous = sorted(effective) if isinstance(effective, frozenset) else effective
    if not value_ok(request.value) or not expect_ok(request.expect):
        raise Refused("bad-value", previous)
    if request.field == "signed_in_on":
        _check_devices(old, account.harness, request.value, previous)
    expected = attr(request.expect)
    if request.field == "signed_in_on":
        if expected != current and expected != effective:
            raise Refused("changed", previous)
        requested_set = attr(request.value)
        dropped_inline = sorted(inline - requested_set)
        if dropped_inline and expected == effective:
            raise Refused(f"primary login on {dropped_inline[0]} cannot be removed here", previous)
        new_yaml_devices = sorted(requested_set - inline)
        new_attr = frozenset(new_yaml_devices)
        if new_attr == current:
            raise Refused("no-change", previous)
        changed = replace(account, signed_in_on=new_attr)
        after = tuple(changed if item.id == account.id else item for item in old.accounts)
        return after, previous, lambda text: _edit_overlay(
            text, machines, request.account, request.field, new_yaml_devices)
    if expected != current:
        raise Refused("changed", previous)
    if attr(request.value) == current:
        raise Refused("no-change", previous)
    changed = replace(account, **{request.field: attr(request.value)})
    after = tuple(changed if item.id == account.id else item for item in old.accounts)
    return after, previous, lambda text: _edit_overlay(
        text, machines, request.account, request.field, request.value)


def _plan_add(request: AccountRequest, old: MachinesConfig, machines: Path) -> Plan:
    if ACCOUNT_ID.fullmatch(request.account) is None:
        raise Refused("bad-id")
    if any(item.id == request.account for item in old.accounts):
        raise Refused("exists")
    harness, max_jobs, devices = (request.value[key] for key in ADD_KEYS)
    if harness not in HARNESSES:
        raise Refused("unknown-harness")
    if harness in ADD_REFUSED:
        raise Refused(ADD_REFUSED[harness])
    if (max_jobs is not None and not _is_max_jobs(max_jobs)) or not _is_devices(devices):
        raise Refused("bad-value")
    auth_mode = request.value.get("auth_mode", "oauth")
    if not isinstance(auth_mode, str) or auth_mode not in AUTH_MODES:
        raise Refused("bad-value")
    endpoint = request.value.get("endpoint")
    if auth_mode == "endpoint":
        if not _valid_endpoint_url(endpoint):
            raise Refused("bad-value")
    elif endpoint is not None:
        raise Refused("bad-value")
    endpoint_scope = request.value.get("endpoint_scope")
    if endpoint_scope is not None and (auth_mode != "endpoint" or endpoint_scope not in ENDPOINT_SCOPES):
        raise Refused("bad-value")
    placement = request.value.get("placement", "explicit")
    if not isinstance(placement, str) or placement not in PLACEMENT_MODES:
        raise Refused("bad-value")
    shard_count = request.value.get("shard_count")
    if placement == "shard":
        if not (is_strict_int(shard_count) and 1 <= shard_count <= SLOT_MAX_LIMIT):
            raise Refused("bad-value")
    elif shard_count is not None:
        raise Refused("bad-value")
    _check_devices(old, harness, devices, None)
    account = Account(
        request.account,
        harness,
        signed_in_on=frozenset(devices),
        max_jobs=max_jobs,
        auth_mode=auth_mode,
        endpoint=endpoint if auth_mode == "endpoint" else None,
        endpoint_scope=endpoint_scope if auth_mode == "endpoint" else None,
        placement=placement,
        shard_count=shard_count if placement == "shard" else None,
    )
    return (*old.accounts, account), None, lambda text: add_account(text, account)


def _plan_remove(request: AccountRequest, old: MachinesConfig, machines: Path) -> Plan:
    account = _declared(old, request.account)
    inline = _inline_devices(old, account)
    previous = _shown(account)
    effective_previous = {**previous, "signed_in_on": sorted(account.signed_in_on | inline)}
    expect = request.expect
    if not isinstance(expect, dict) or set(expect) != set(previous):
        raise Refused("bad-value", effective_previous)
    devices = expect["signed_in_on"]
    normalized = {**expect, "signed_in_on": sorted(devices) if _is_devices(devices) else devices}
    if normalized != previous and normalized != effective_previous:
        raise Refused("changed", effective_previous)
    if not account.paused:
        raise Refused("not-paused", effective_previous)
    if _base_entry(machines, account.id):
        raise Refused(f"{account.id} is in {machines.name}, which the page never edits; "
                      "remove it there in the terminal", effective_previous)
    after = tuple(item for item in old.accounts if item.id != account.id)
    return after, effective_previous, lambda text: remove_account(text, request.account)


class _Op(NamedTuple):
    keys: frozenset[str]
    request: Callable[[dict], tuple[object, object, object]]
    plan: Callable[[AccountRequest, MachinesConfig, Path], Plan]
    overreach: str


OPS: Mapping[str, _Op] = MappingProxyType({
    "set": _Op(account_requests.OPS["set"],
               lambda data: (data["field"], data["expect"], data["value"]),
               _plan_set, "the edit changed more than that field"),
    "add": _Op(account_requests.OPS["add"],
               lambda data: (
                   "add",
                   None,
                   {
                       **{key: data[key] for key in ADD_KEYS},
                       **{key: data[key] for key in ADD_EXTRA_KEYS if key in data},
                   },
               ),
               _plan_add, "the edit changed more than that account"),
    "remove": _Op(account_requests.OPS["remove"],
                  lambda data: ("remove", data["expect"], None),
                  _plan_remove, "the edit changed more than that account"),
})


def plan(request: AccountRequest, old: MachinesConfig, text: str, machines: Path,
         parse_text: Callable[[str, object], MachinesConfig],
         pairs: Callable[[MachinesConfig], list[RunningPair]]) -> tuple[str, object]:
    if request.account in {default_account(harness) for harness in HARNESSES}:
        raise Refused("read-only")
    op = OPS[request.op]
    after, previous, edit = op.plan(request, old, machines)
    reason = running_job_blocker(old.accounts, after, pairs(old))
    if reason is not None:
        raise Refused(reason, previous)
    if request.op == "remove":
        inline = _inline_devices(old, _declared(old, request.account))
        if inline:
            raise Refused(f"primary login on {sorted(inline)[0]} cannot be removed here", previous)
    new_text = edit(text)
    if new_text is None:
        raise Refused("cannot edit the account's block", previous)
    new = parse_text(new_text, previous)
    if (_changes(old, new) != [] or len(new.accounts) != len(after)
            or {item.id: item for item in new.accounts} != {item.id: item for item in after}):
        raise Refused(op.overreach, previous)
    return new_text, previous
