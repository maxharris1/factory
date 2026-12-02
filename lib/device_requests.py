from __future__ import annotations

import calendar
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from lib import health, heal
from lib.dashboard_config import is_approver
from lib.machines_yml import orch_host
from lib.settings_apply import (
    APPLIED,
    FAILED,
    PENDING,
    REFUSED,
    REQUESTED_AT,
    AuditEntry,
    BadRequest,
    _clip,
    restart_service,
    service_name,
)
from lib.wait import OWNING_BOTS

if TYPE_CHECKING:
    from lib.orch_yml import OrchConfig

WAITERS = "waiters"
COMPONENTS = frozenset({*heal.HOST_SERVICES, *(f"waiter:{bot}" for bot in OWNING_BOTS), WAITERS})
KEYS = frozenset({"id", "actor", "requested_at", "target", "device", "component"})
MAX_AGE_SECONDS = 15 * 60


@dataclass(frozen=True)
class RestartRequest:
    id: str
    actor: str
    requested_at: str
    device: str
    component: str


@dataclass(frozen=True)
class Host:
    device: str
    devices: frozenset[str]
    slots: tuple[health.Slot, ...]
    owned: frozenset[str]
    held: frozenset[str]
    busy: Mapping[str, str]
    reach: Callable[[str], str | None]
    state: Path
    db: Path | None = None
    machines: Path | None = None
    owners: Mapping[str, str] = field(default_factory=dict)


class Verdict(StrEnum):
    RESTART = "restart"
    PENDING = "pending"
    HELD = "held"
    BACKOFF = "backoff"
    BUSY = "busy"
    AWAY = "away"


def _asked(requested_at: str) -> float:
    if REQUESTED_AT.fullmatch(requested_at) is None:
        raise ValueError(requested_at)
    return calendar.timegm(time.strptime(requested_at, "%Y-%m-%dT%H:%M:%SZ"))


def parse(data: dict, stem: str) -> RestartRequest:
    if frozenset(data) != KEYS:
        raise BadRequest("bad-keys")
    for key in ("id", "actor", "requested_at", "device", "component"):
        if not isinstance(data[key], str):
            raise BadRequest(f"bad-{key}")
    if data["id"] != stem:
        raise BadRequest("id-not-file-name")
    try:
        _asked(data["requested_at"])
    except ValueError:
        raise BadRequest("bad-requested_at") from None
    if data["component"] not in COMPONENTS:
        raise BadRequest("bad-component")
    return RestartRequest(**{k: v for k, v in data.items() if k != "target"})


def host_for(machines: Path, orch_config: OrchConfig | None, config_dir: Path, state_dir: Path, db: Path,
             now: float) -> Host:
    config = health.load_machines(machines)
    device = orch_host(config)
    facts = heal.facts_for(device, config_dir, state_dir, db, now, machines)
    expected = health.expected_components(config, orch_config)
    try:
        rows = health.read_heartbeats(db)
    except (sqlite3.Error, OSError):
        rows = None
    away = {c.device: c.reason or "no answer"
            for c in health.build_report(rows, now, expected=expected).components
            if c.component == health.DEVICE_PROBE and c.configured and c.device != device
            and health.probe_unanswered(c)}
    busy = {heal.SIGNIN_BROKER_SERVICE: heal.SIGNIN_HELD} if facts.signin_busy else {}
    if facts.listener_busy:
        busy[heal.LISTENER_SERVICE] = heal.LISTENER_BUSY
    return Host(
        device=device,
        devices=frozenset(d.name for d in config.devices) if config is not None else frozenset(),
        slots=expected.slots, owned=facts.owned, held=facts.held, busy=busy,
        reach=lambda name: f"{name} is out of reach: {away[name]}" if name in away else None,
        state=state_dir / heal.STATE_NAME, db=db, machines=machines,
        owners={service: account for service, account in heal.owners(db, device).items()
                if account != facts.account},
    )


def budget_labels_by_service(host: Host, device: str) -> dict[str, tuple[str, ...]]:
    labels: dict[str, list[str]] = {}
    serving: set[str] = set()
    for slot in host.slots:
        service = heal.service_of(slot.component, slot.bot)
        if service is None:
            continue
        labels.setdefault(service, []).extend(
            health.label(slot.component, slot.bot, d) for d in slot.devices)
        if device in slot.devices:
            serving.add(service)
    return {service: tuple(found) for service, found in labels.items() if service in serving}


def _refusal(request: RestartRequest, host: Host, approver: str, now: float) -> str | None:
    if not is_approver(request.actor, approver):
        return "not-approver"
    if request.device not in host.devices:
        return "unknown-device"
    if now - _asked(request.requested_at) > MAX_AGE_SECONDS:
        return "too-old"
    return host.reach(request.device)


def _judge(service: str, labels: tuple[str, ...], host: Host,
           states: Mapping[str, heal.KeyState], now: float) -> tuple[Verdict, str]:
    name = service_name(service)
    if service not in host.owned:
        owner = host.owners.get(service)
        if owner is None:
            return Verdict.PENDING, f"{name} owned by another account (no self-heal pass names it)"
        return Verdict.PENDING, f"{name} owned by {owner}"
    if service in host.held:
        return Verdict.HELD, f"{name} {heal.HELD_STOPPED}"
    attempts = max((len(heal._recent(states[label].attempts, now))
                    for label in labels if label in states), default=0)
    if attempts >= heal.MAX_ATTEMPTS:
        return Verdict.BACKOFF, f"{name} backoff: {attempts} restarts in {heal.WINDOW_SECONDS // 60}m"
    if service in host.busy:
        return Verdict.BUSY, f"{name} {host.busy[service]}"
    return Verdict.RESTART, name


def _outcome(verdicts: list[tuple[Verdict, str]], failures: list[str]) -> tuple[str, str | None]:
    notes = [note for verdict, note in verdicts
             if verdict not in (Verdict.RESTART, Verdict.PENDING)]
    seen = {verdict for verdict, _ in verdicts}
    if failures:
        return FAILED, "; ".join(failures + notes)
    if Verdict.PENDING in seen:
        return PENDING, "; ".join(notes) or None
    if Verdict.RESTART in seen:
        return APPLIED, "; ".join(notes) or None
    return REFUSED, "; ".join(notes)


def apply_restart(request: RestartRequest, *, look: Callable[[float], Host] | None, approver: str,
                  run: heal.Runner, deploy: Path, environ: Mapping[str, str], state_dir: Path,
                  clock: Callable[[], float]) -> AuditEntry:
    now = clock()

    def entry(result: str, error: str | None, restarted: tuple[str, ...] = (),
              pending: tuple[str, ...] = ()) -> AuditEntry:
        return AuditEntry(
            id=request.id, actor=_clip(request.actor), requested_at=request.requested_at,
            applied_at=heal.stamp(now), device=_clip(request.device),
            field=service_name(request.component), previous=None, new=None, result=result,
            error=error, restarted=restarted, pending=pending, target="restart")

    if look is None:
        return entry(REFUSED, "restart-unavailable")
    host = look(now)
    refusal = _refusal(request, host, approver, now)
    if refusal is not None:
        return entry(REFUSED, refusal)
    on = budget_labels_by_service(host, request.device)
    chosen = ([s for s in on if s.startswith("waiter:")] if request.component == WAITERS
              else [s for s in on if s == request.component])
    if not chosen:
        return entry(REFUSED, "no-service")
    states = heal.load_state(host.state, lambda line: print(f"settings apply: {line}",
                                                             file=sys.stderr))
    verdicts: list[tuple[Verdict, str]] = []
    restarted: list[str] = []
    failures: list[str] = []
    for service in chosen:
        at = clock()
        host = look(at)
        away = host.reach(request.device)
        verdict, name = ((Verdict.AWAY, away) if away is not None
                         else _judge(service, on[service], host, states, at))
        if verdict is Verdict.RESTART:
            fence = (heal.signin_fence(host.db, host.machines, at)
                     if service == heal.SIGNIN_BROKER_SERVICE else nullcontext(True))
            with fence as admitted:
                code = restart_service(run, service, deploy, environ, state_dir) if admitted else None
            if code is None:
                verdict, name = Verdict.BUSY, f"{name} {heal.SIGNIN_HELD}"
            else:
                done = clock()
                for label in on[service]:
                    heal.count_settings_restart(states.setdefault(label, heal.KeyState()), code, done)
                heal.save_state(host.state, states)
                restarted.append(name)
                if code != 0:
                    failures.append(f"restart {name} exited {code}")
        verdicts.append((verdict, name))
    result, error = _outcome(verdicts, failures)
    pending = tuple(note for verdict, note in verdicts if verdict is Verdict.PENDING)
    return entry(result, error, tuple(restarted), pending)
