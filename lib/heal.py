"""Self-heal (issue #107): restart down or stale-code factory components.

`deploy/self-heal.sh once` runs every two minutes (a systemd user timer, or
a loop profile.sh starts, with a cron watchdog) and pipes
`orch health --json` into `orch heal --health-json -`. Nothing here calls
an LLM: `decide` is a pure function of the health report, the saved state,
this host's facts and the time, and each restart runs the component's own
service script with a fixed argv:

* poller: deploy/poller-service.sh restart (which runs deploy/run-poller.sh);
* waiter: deploy/waiter-service.sh <bot> restart;
* Linear listener and tunnel: deploy/linear-webhook-service.sh restart;
* sign-in broker: deploy/signin-broker-service.sh restart;
* QA worker: deploy/qa-worker-service.sh restart;
* cloud dev worker: deploy/cloud-dev-worker-service.sh restart --unless-held.

Self-heal never sends a signal itself. The waiter service stops only its
supervisor and that bot's `orch wait --autostart`, and each job's
`orch job run` runs in its own session, so a restart never stops a job.
The service scripts get this environment minus the Factory webhook and
Linear key variables.

Per component (its health label), in order:

1. Only a component on this device that the registry expects and whose
   service this account owns (an autostart flag in ~/.config/factory:
   poller-autostart, waiter-autostart-<bot>, linear-webhook-autostart,
   signin-broker-autostart, qa-worker-autostart,
   cloud-dev-worker-autostart) is
   considered, so one account never acts on another user's services.
2. A component held stopped (its *.stopped marker) is skipped: self-heal
   never overrides an operator's stop. The cloud dev worker's script checks
   again under its service lock, so a stop made during the pass also holds.
2a. A tunnel down because another owner holds its port on the tunnel host
   (health's "port held by another owner", issue #427) is not restarted:
   a restart cannot win the port. It escalates once when it enters that
   state, then is skipped quietly until it leaves it.
3. A component restarted under SETTLE_SECONDS ago is left to come up.
4. Down: restart. Stale code (its heartbeat names another commit than the
   checkout): restart once idle. The Linear listener is busy while a
   delivery is under REQUEST_DEADLINE_SECONDS old, and the sign-in broker
   while a signout_locks row is under its lease (rechecked as it restarts,
   when heal reserves every machines.yml sign-in pair so that no broker,
   old code or new, admits a sign-in meanwhile), and the QA worker while
   its heartbeat is `active` or orch.db has a running `qa` job or a
   launching or running QA lane (rechecked as it restarts);
   the poller (at its cycle boundary), a waiter (outside a claim) and the
   cloud dev worker (between ticks) stop at a safe point themselves. The
   cloud dev worker does not wait for its remote runs: they persist in
   orch.db and the replacement worker adopts them.
5. Backoff: a successful stale-code restart is a version update. It does
   not use the budget when the component was seen running the commit of
   its previous update; otherwise it counts. Down restarts, failed restart
   commands, and counted updates get at most MAX_ATTEMPTS per
   WINDOW_SECONDS, then are skipped until the oldest leaves the window.
   Components that share one restart command (the Linear listener and
   tunnel) share a spent budget: while one is in backoff, neither restarts.
6. Escalation, once per component per window: the backoff tripped, the
   restart command failed MAX_ATTEMPTS times, or the component flaps
   (FLAP_CHANGES process changes in the window that self-heal did not
   cause). It POSTs a short JSON summary to the Factory webhook (orch.yml
   grok.webhook_url_env); the URL and auth values come from the environment
   and are never logged.

Drain (#219, #309): a waiter running stale code (and not down) is
restarted once it has stopped claiming. Its marker waiter-<bot>.drain,
naming the checkout's commit, makes the waiter stop claiming
(lib/waiter.py); the waiter then writes waiter-<bot>.drain.ack naming the
same commit, from a step that has already decided not to claim, so any
earlier claim has started and been recorded. The restart does not wait for
running jobs: they run in their own session, and the replacement waiter
adopts the remote ones as after a crash. The ack holds across a respawn: a
waiter on the marked commit honours an acknowledged marker too
(lib/waiter.py), so its replacement cannot claim before the restart.
Writing a new marker removes the old ack. A pass that finds a waiter
without an ack waits up to ACK_POLLS * ACK_POLL_SECONDS for it, so a
waiter that acknowledges in that time restarts in the same pass. A drain
longer than
DRAIN_ESCALATE_SECONDS escalates once per window and kills nothing. The
marker and ack of owned waiters no longer draining are removed, and the
waiter's service start removes both.

Each restart and escalation is one line in self-heal.log; a skip, a
deferral or a drain is logged only when a component's decision changes.
State is self-heal.state.json beside it, written atomically.

Recorded decisions (#2330): after saving its state, a pass that is not a dry
run replaces this account's rows in the `self_heal` table of orch.health.db
(health.HEAL_SCHEMA) with one row per component it considered: its decision
(restart, skip, defer, drain, settling or none), a code from HEAL_REASONS,
when a backoff ends (`until`), when a settling component was restarted
(`restarted_at`) and a restart's exit code. Each row also names the login
of the account that published it. It never creates the health file,
and a failed write is one log line; the pass and its state are unchanged.

Published decisions (#2331): the dashboard snapshot reads the table once
(read_decisions) and gives each health component a `heal` value (published):
the decision, its code and reason, `until` and how long ago it was decided.
A component self-heal never restarts is `none`. It is `unknown`, with the
reason, when the table cannot be read, no pass on its device owns its
service, a row fails validation (any bot account can write the file), or
the last pass is older than PUBLISHED_STALE_SECONDS.

`orch heal deploy` (lib/self_deploy.py, #219) is the step before: it moves
the checkout to origin/main, so this pass sees the stale code. `orch heal
devices` (lib/device_deploy.py, #297) then brings each remote device's
factory checkout to the same commit.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pwd
import re
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple, TextIO

from lib import account_doctor, config_home, health
from lib.grok_delivery import OK_STATUSES, GrokDeliveryError, WebhookResult, authorization, send_webhook
from lib.linear_webhook import REQUEST_DEADLINE_SECONDS
from lib.machines_yml import orch_host
from lib.queue import QA_RECIPIENT

ROOT = Path(__file__).resolve().parent.parent

MAX_ATTEMPTS = 3
WINDOW_SECONDS = 30 * 60
SETTLE_SECONDS = 60
FLAP_CHANGES = 3
COMMAND_TIMEOUT = 900
POLLER_STOP_WAIT = "300"
CLOUD_DEV_STOP_WAIT = "300"
LOG_NAME = "self-heal.log"
STATE_NAME = "self-heal.state.json"

POLLER_SERVICE = "poller"
LISTENER_SERVICE = "linear-webhook"
SIGNIN_BROKER_SERVICE = "signin-broker"
QA_WORKER_SERVICE = "qa-worker"
CLOUD_DEV_WORKER_SERVICE = "cloud-dev-worker"
HOST_SERVICES = (POLLER_SERVICE, LISTENER_SERVICE, SIGNIN_BROKER_SERVICE, QA_WORKER_SERVICE,
                 CLOUD_DEV_WORKER_SERVICE)
STOP_WAITS: Mapping[str, Mapping[str, str]] = {
    POLLER_SERVICE: {"ORCH_POLL_STOP_WAIT": POLLER_STOP_WAIT},
    CLOUD_DEV_WORKER_SERVICE: {"ORCH_CLOUD_DEV_WORKER_STOP_WAIT": CLOUD_DEV_STOP_WAIT},
}
# What `cloud-dev-worker-service.sh restart --unless-held` exits with when held.
HELD_EXIT = 3

RESTART = "restart"
SKIP = "skip"
DEFER = "defer"
DRAIN = "drain"
ESCALATE = "escalate"
SIGNIN_HELD = "stale code, a sign-in or sign-out holds a pair"
LISTENER_BUSY = "stale code, busy with a delivery"
QA_BUSY = "stale code, a QA run is active"
HELD_STOPPED = "held stopped"
NOT_RESTARTING = "not restarting: "
SHARED_BACKOFF = "shared with a component in backoff"
DRAINING = "stale code, waiting for the waiter to stop claiming"
DRAIN_ESCALATE_SECONDS = 2 * 60 * 60
ACK_POLLS = 20
ACK_POLL_SECONDS = 0.5

Runner = Callable[[Sequence[str], Mapping[str, str], Path], int]
Poster = Callable[[str, str, bytes, float], WebhookResult]


@dataclass(frozen=True)
class Facts:
    """This host: its device, the services this account owns and holds
    stopped, whether the Linear listener is mid-delivery, whether a
    sign-in or sign-out holds an account pair, whether a QA run or lane
    is active, and the orch DB and machines.yml that say so."""

    device: str
    owned: frozenset[str] = frozenset()
    held: frozenset[str] = frozenset()
    listener_busy: bool = False
    signin_busy: bool = False
    qa_busy: bool = False
    db: Path | None = None
    machines: Path | None = None
    # When each bot's drain marker was written (its mtime).
    drain_since: Mapping[str, float] = field(default_factory=dict)
    # The commit each bot's waiter acknowledged draining for, when its ack
    # matches the marker.
    drain_acked: Mapping[str, str] = field(default_factory=dict)
    account: str | None = None


@dataclass(frozen=True)
class Action:
    kind: str
    label: str
    service: str
    reason: str
    state: str = ""
    attempts: int = 0
    flapping: bool = False


@dataclass
class KeyState:
    attempts: list[float] = field(default_factory=list)
    failures: list[float] = field(default_factory=list)
    changes: list[float] = field(default_factory=list)
    process: list | None = None
    observed_at: float | None = None
    escalated_at: float | None = None
    last: str | None = None
    alerted: str | None = None
    target: str | None = None
    restarted_at: float | None = None


_CODES: dict[str, tuple[str, str]] = {
    "restarted": (RESTART, "restarted"),
    "restart-failed": (RESTART, "restart command failed"),
    "held-stopped": (SKIP, HELD_STOPPED),
    "port-held": (SKIP, "port held by another owner, a restart cannot win it"),
    "backoff": (SKIP, f"{MAX_ATTEMPTS} restarts in {WINDOW_SECONDS // 60}m, backing off"),
    "backoff-shared": (SKIP, f"restart {SHARED_BACKOFF}"),
    "listener-busy": (DEFER, LISTENER_BUSY),
    "signin-held": (DEFER, SIGNIN_HELD),
    "qa-busy": (DEFER, QA_BUSY),
    "draining": (DRAIN, DRAINING),
    "settling": ("settling", "restarted recently, waiting for it to come up"),
    "ok": ("none", "nothing to do"),
}
HEAL_REASONS: dict[str, str] = {code: text for code, (_, text) in _CODES.items()}


class Decision(NamedTuple):
    """One component's row in health.HEAL_TABLE, less the pass time."""

    component: str
    device: str
    bot: str
    service: str
    decision: str
    code: str
    until: float | None = None
    restarted_at: float | None = None
    exit_code: int | None = None


def service_of(component: str, bot: str) -> str | None:
    """The service id that restarts a component, or None (the dashboard
    writer and device probes have none)."""
    if component == health.WAITER:
        return f"waiter:{bot}" if bot in health.OWNING_BOTS else None
    return {
        health.POLLER: POLLER_SERVICE,
        health.LISTENER: LISTENER_SERVICE,
        health.TUNNEL: LISTENER_SERVICE,
        health.SIGNIN_BROKER: SIGNIN_BROKER_SERVICE,
        health.QA_WORKER: QA_WORKER_SERVICE,
        health.CLOUD_DEV_WORKER: CLOUD_DEV_WORKER_SERVICE,
    }.get(component)


def service_argv(service: str, deploy: Path) -> list[str]:
    if service == CLOUD_DEV_WORKER_SERVICE:
        return [str(deploy / "cloud-dev-worker-service.sh"), "restart", "--unless-held"]
    if service in HOST_SERVICES:
        return [str(deploy / f"{service}-service.sh"), "restart"]
    bot = service.split(":", 1)[1]
    return [str(deploy / "waiter-service.sh"), bot, "restart"]


def found_held(service: str, code: int) -> bool:
    """The script left the service as it was: an operator holds it stopped."""
    return service == CLOUD_DEV_WORKER_SERVICE and code == HELD_EXIT


def service_env(service: str, environ: Mapping[str, str]) -> dict[str, str]:
    return {**environ, **STOP_WAITS.get(service, {})}


def service_log(service: str, state_dir: Path) -> Path:
    if service in HOST_SERVICES:
        return state_dir / f"{service}-service.log"
    return state_dir / f"waiter-{service.split(':', 1)[1]}-service.log"


def port_held(item: Mapping) -> bool:
    return item.get("state") == health.DOWN and str(item.get("reason") or "").startswith(health.PORT_HELD)


def _acts_on(item: Mapping, service: str | None, facts: Facts) -> bool:
    return (service is not None and item.get("device") == facts.device
            and bool(item.get("configured", True)) and service in facts.owned)


def _recent(times: Sequence[float], now: float) -> list[float]:
    return [t for t in times if now - t < WINDOW_SECONDS]


def _restarts(key: KeyState) -> list[float]:
    return key.attempts if key.restarted_at is None else [*key.attempts, key.restarted_at]


def observe(report: Mapping, states: dict[str, KeyState], now: float) -> None:
    """Record each component's process (pid, started_at); a change that no
    self-heal restart since the last look explains counts toward flapping.
    A component seen running its pending update target clears it."""
    if not report.get("known"):
        return
    for item in report.get("components") or ():
        landed = states.get(item.get("label"))
        if landed is not None and item.get("version") == landed.target:
            landed.target = None
        if item.get("pid") is None:
            continue
        key = states.setdefault(item["label"], KeyState())
        process = [item["pid"], item.get("started_at")]
        if key.process is not None and key.process != process:
            since = key.observed_at if key.observed_at is not None else now
            if not any(at >= since for at in _restarts(key)):
                key.changes.append(now)
        key.process = process
        key.observed_at = now
        key.changes = _recent(key.changes, now)


def decide(
    report: Mapping, states: Mapping[str, KeyState], facts: Facts, now: float
) -> list[Action]:
    """What to do for each component this account may act on (module rules)."""
    actions: list[Action] = []
    if not report.get("known"):
        return actions
    spent: set[str] = set()
    for item in report.get("components") or ():
        service = service_of(item.get("component", ""), item.get("bot", ""))
        if not _acts_on(item, service, facts):
            continue
        label = item["label"]
        key = states.get(label, KeyState())
        attempts = _recent(key.attempts, now)

        def act(kind: str, reason: str, *, flapping: bool = False) -> Action:
            return Action(kind, label, service, reason, item.get("state", ""),
                          len(attempts), flapping)

        if item.get("state") == health.DOWN:
            need = f"down: {item.get('reason') or 'down'}"
        elif item.get("stale_code"):
            need = f"stale code: running {item.get('version')}, checkout {report.get('code_version')}"
        else:
            need = None
        if service in facts.held:
            if need is not None:
                actions.append(act(SKIP, HELD_STOPPED))
            continue
        if port_held(item):
            if key.alerted != item["reason"]:
                actions.append(act(ESCALATE, item["reason"]))
            actions.append(act(SKIP, f"{NOT_RESTARTING}{item['reason']}"))
            continue
        escalation = _escalation(key, attempts, now, broken=need is not None)
        if escalation is not None:
            actions.append(act(ESCALATE, escalation, flapping=escalation.startswith("flapping")))
        restarts = _restarts(key)
        if need is None or (restarts and now - max(restarts) < SETTLE_SECONDS):
            continue
        if item.get("state") != health.DOWN and service == LISTENER_SERVICE and facts.listener_busy:
            actions.append(act(DEFER, LISTENER_BUSY))
            continue
        if item.get("state") != health.DOWN and service == SIGNIN_BROKER_SERVICE and facts.signin_busy:
            actions.append(act(DEFER, SIGNIN_HELD))
            continue
        if (item.get("state") != health.DOWN and service == QA_WORKER_SERVICE
                and (facts.qa_busy or bool(item.get("active")))):
            actions.append(act(DEFER, QA_BUSY))
            continue
        if item.get("state") != health.DOWN and service.startswith("waiter:"):
            bot = service.split(":", 1)[1]
            acked = bool(report.get("code_version")) and (
                facts.drain_acked.get(bot) == str(report.get("code_version")))
            if not acked:
                actions.append(act(DRAIN, DRAINING))
                since = facts.drain_since.get(bot)
                if (escalation is None and since is not None
                        and now - since >= DRAIN_ESCALATE_SECONDS
                        and (key.escalated_at is None
                             or now - key.escalated_at >= WINDOW_SECONDS)):
                    actions.append(act(ESCALATE, f"draining for {int((now - since) // 60)}m, "
                                                 "waiting for the waiter to stop claiming"))
                continue
        if len(attempts) >= MAX_ATTEMPTS:
            spent.add(service)
            actions.append(act(SKIP, f"backoff: {len(attempts)} restarts in "
                                     f"{WINDOW_SECONDS // 60}m ({need})"))
            continue
        actions.append(act(RESTART, need))
    return [
        replace(a, kind=SKIP, reason=f"backoff: {a.service} {SHARED_BACKOFF} ({a.reason})")
        if a.kind == RESTART and a.service in spent else a
        for a in actions
    ]


def _escalation(key: KeyState, attempts: list[float], now: float, *, broken: bool) -> str | None:
    """Why to escalate now, if at all: once per window; backoff and failing
    restarts only while the component still needs one, flapping always."""
    if key.escalated_at is not None and now - key.escalated_at < WINDOW_SECONDS:
        return None
    if broken and len(attempts) >= MAX_ATTEMPTS:
        return f"backoff: {len(attempts)} restarts in {WINDOW_SECONDS // 60}m"
    failures = _recent(key.failures, now)
    if broken and len(failures) >= MAX_ATTEMPTS:
        return f"restart failing: {len(failures)} failed restarts in {WINDOW_SECONDS // 60}m"
    changes = _recent(key.changes, now)
    if len(changes) >= FLAP_CHANGES:
        return f"flapping: {len(changes)} process changes in {WINDOW_SECONDS // 60}m"
    return None


def _record_restart(key: KeyState, action: Action, version: str, code: int, now: float) -> None:
    key.restarted_at = now
    if code != 0:
        key.failures = _recent(key.failures, now) + [now]
    elif action.state != health.DOWN:
        pending, key.target = key.target, version
        if pending is None:
            return
    key.attempts = _recent(key.attempts, now) + [now]


def count_settings_restart(key: KeyState, code: int, now: float) -> None:
    key.attempts = _recent(key.attempts, now) + [now]
    if code != 0:
        key.failures = _recent(key.failures, now) + [now]
    key.restarted_at = now


def _code(action: Action, exit_code: int | None) -> str:
    if action.kind == RESTART:
        return "restarted" if exit_code == 0 else "restart-failed"
    if action.kind == DRAIN:
        return "draining"
    if action.kind == DEFER:
        return {SIGNIN_HELD: "signin-held", QA_BUSY: "qa-busy"}.get(action.reason, "listener-busy")
    if action.reason == HELD_STOPPED:
        return "held-stopped"
    if action.reason.startswith(NOT_RESTARTING):
        return "port-held"
    return "backoff-shared" if SHARED_BACKOFF in action.reason else "backoff"


def decisions(report: Mapping, actions: Sequence[Action], states: Mapping[str, KeyState],
              facts: Facts, exits: Mapping[str, int], now: float) -> list[Decision]:
    """One row per component `decide` considers: what this pass did with it
    and why. `exits` holds each restarted service's exit code."""
    chosen = {a.label: a for a in actions if a.kind != ESCALATE}
    rows: list[Decision] = []
    for item in report.get("components") or ():
        service = service_of(item.get("component", ""), item.get("bot", ""))
        if not _acts_on(item, service, facts):
            continue
        key = states.get(item["label"], KeyState())
        action = chosen.get(item["label"])
        until = restarted_at = exit_code = None
        if action is None:
            restarts = _restarts(key)
            broken = item.get("state") == health.DOWN or item.get("stale_code")
            settling = bool(broken and restarts) and now - max(restarts) < SETTLE_SECONDS
            code = "settling" if settling else "ok"
            restarted_at = max(restarts) if settling else None
        else:
            code = _code(action, exits.get(service))
            if action.kind == RESTART:
                exit_code = exits.get(service)
            if code == "backoff":
                attempts = sorted(_recent(key.attempts, now))
                until = attempts[len(attempts) - MAX_ATTEMPTS] + WINDOW_SECONDS
        rows.append(Decision(item.get("component", ""), item["device"], item.get("bot", ""),
                             service, _CODES[code][0], code, until, restarted_at, exit_code))
    # A shared restart resumes only once every component on it is out of backoff.
    ends: dict[str, float] = {}
    for row in rows:
        if row.code == "backoff":
            ends[row.service] = max(ends.get(row.service, row.until), row.until)
    return [row._replace(until=ends.get(row.service)) if row.code == "backoff-shared" else row
            for row in rows]


_COLUMNS = (*Decision._fields, "pass_at")
PASS_SECONDS = 120
PUBLISHED_STALE_SECONDS = COMMAND_TIMEOUT + 3 * PASS_SECONDS


def publish(rows: Sequence[Decision], facts: Facts, now: float,
            log: Callable[[str], None]) -> None:
    """Replace this account's rows in the health file's decision table.
    Best effort: never creates the file, never raises."""
    if facts.db is None:
        return
    path = health.health_path(facts.db)
    owned = sorted(facts.owned)
    columns = ", ".join((*_COLUMNS, "account"))
    try:
        if not path.is_file():
            return
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True,
                                     timeout=health.BUSY_SECONDS,
                                     isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(health.HEAL_SCHEMA)
            if "account" not in {name for _, name, *_ in connection.execute(
                    f"PRAGMA table_info({health.HEAL_TABLE})")}:
                connection.execute(f"ALTER TABLE {health.HEAL_TABLE} ADD COLUMN account TEXT")
            connection.execute(
                f"DELETE FROM {health.HEAL_TABLE} WHERE device = ? "
                f"AND (service IN ({', '.join('?' * len(owned))}) OR account = ?)",
                (facts.device, *owned, facts.account))
            connection.executemany(
                f"INSERT INTO {health.HEAL_TABLE} ({columns}) "
                f"VALUES ({', '.join('?' * (len(_COLUMNS) + 1))})",
                [(*row, now, facts.account) for row in rows])
            connection.execute("COMMIT")
        health.share_sidecars(path)
    except (sqlite3.Error, OSError) as exc:
        log(f"decisions not recorded ({type(exc).__name__})")


def read_decisions(db: Path) -> dict[tuple[str, str, str], tuple]:
    """Every recorded decision row in _COLUMNS order, keyed by (component,
    device, bot). Raises sqlite3.Error or OSError; never creates the file."""
    path = health.health_path(db)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                 timeout=health.BUSY_SECONDS)) as connection:
        rows = connection.execute(f"SELECT {', '.join(_COLUMNS)} FROM {health.HEAL_TABLE}")
        return {tuple(row[:3]): tuple(row) for row in rows}


_ACCOUNT = re.compile(r"[A-Za-z0-9._-]{1,32}")


def owners(db: Path, device: str) -> dict[str, str]:
    """The account of the latest pass that recorded each service on device.
    Any bot account can write the file, so a name is for display only.
    Never creates the file; {} when it cannot be read."""
    path = health.health_path(db)
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=health.BUSY_SECONDS)) as connection:
            rows = connection.execute(
                f"SELECT service, account FROM {health.HEAL_TABLE} WHERE device = ? "
                "ORDER BY pass_at", (device,)).fetchall()
    except (sqlite3.Error, OSError):
        return {}
    latest = dict(rows)
    return {service: account for service, account in latest.items()
            if isinstance(account, str) and _ACCOUNT.fullmatch(account)}


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid(row: Sequence, service: str) -> bool:
    _, _, _, row_service, decision, code, until, _, _, pass_at = row
    return (code in _CODES and decision == _CODES[code][0]
            and row_service == service and _number(pass_at)
            and (until is None or _number(until)))


def published(item: Mapping, row: Sequence | None, error: str | None, now: float) -> dict:
    """The snapshot's `heal` value for one health component."""
    service = service_of(item.get("component", ""), item.get("bot", ""))
    if service is None:
        return {"decision": "none", "reason": "self-heal does not restart this component"}
    if error is not None:
        reason = f"self-heal state unreadable: {error}"
    elif row is None:
        reason = f"no self-heal pass on {item.get('device')} owns {service}"
    elif not _valid(row, service):
        reason = "self-heal state unreadable: bad row"
    elif now - row[-1] > PUBLISHED_STALE_SECONDS:
        reason = f"self-heal last reported {health.age_text(now - row[-1])} ago"
    else:
        _, _, _, _, decision, code, until, _, _, pass_at = row
        return {"decision": decision, "code": code, "reason": HEAL_REASONS[code], "until": until,
                "decided_age_seconds": int(max(0, now - pass_at))}
    return {"decision": "unknown", "reason": reason}


# --- state and log ---------------------------------------------------------------------------


def load_state(path: Path, log: Callable[[str], None]) -> dict[str, KeyState]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            label: KeyState(**{k: v for k, v in value.items() if k in KeyState.__dataclass_fields__})
            for label, value in data["keys"].items()
        }
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log(f"state {path.name} unreadable; starting fresh")
        return {}


def save_state(path: Path, states: Mapping[str, KeyState]) -> None:
    body = json.dumps(
        {"keys": {label: vars(key) for label, key in sorted(states.items())}},
        sort_keys=True,
    )
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(body + "\n", encoding="utf-8")
    os.replace(temp, path)


def drain_path(state_dir: Path, bot: str) -> Path:
    """The marker that tells a bot's waiter to stop claiming (lib/waiter.py)."""
    return state_dir / f"waiter-{bot}.drain"


def drain_ack_path(state_dir: Path, bot: str) -> Path:
    """Where the waiter acknowledges the drain, after its last claim."""
    return state_dir / f"waiter-{bot}.drain.ack"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _mark_drain(state_dir: Path, bot: str, version: str) -> None:
    """Write the drain marker naming the checkout's commit; an unchanged
    marker keeps its mtime, which dates the drain, and its ack. A new
    marker drops the old ack first, so only an ack written after it counts."""
    path = drain_path(state_dir, bot)
    if _read(path) == version:
        return
    drain_ack_path(state_dir, bot).unlink(missing_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(version + "\n", encoding="utf-8")
    os.replace(temp, path)


def stamp(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))


# --- running ---------------------------------------------------------------------------------


def run_service(argv: Sequence[str], env: Mapping[str, str], log_path: Path) -> int:
    """Run one service script with its output in its own service log."""
    with open(log_path, "ab") as out:
        try:
            return subprocess.run(list(argv), stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=subprocess.STDOUT, env=dict(env),
                                  timeout=COMMAND_TIMEOUT, check=False).returncode
        except subprocess.TimeoutExpired:
            return 124
        except OSError:
            return 126


@dataclass(frozen=True)
class Webhook:
    """Where an escalation goes: env variable names, never values."""

    url_env: str = "FACTORY_WEBHOOK_URL"
    auth_env: str | None = "FACTORY_WEBHOOK_AUTH"
    key_env: str = "FACTORY_WEBHOOK_KEY"
    config_secret_envs: tuple[str, ...] = ()

    @property
    def secret_names(self) -> tuple[str, ...]:
        names = (self.url_env, self.auth_env, self.key_env, *self.config_secret_envs)
        return tuple(dict.fromkeys(name for name in names if name))


def escalate(
    actions: Sequence[Action],
    *,
    device: str,
    now: float,
    webhook: Webhook,
    environ: Mapping[str, str],
    post: Poster = send_webhook,
) -> str:
    """POST one escalation; the outcome as a log word (never a URL or value)."""
    url = environ.get(webhook.url_env)
    if not url:
        return f"escalation skipped: missing-env:{webhook.url_env}"
    window = int(now // WINDOW_SECONDS * WINDOW_SECONDS)
    body = json.dumps(
        {
            "action": "self-heal",
            "kind": "escalation",
            "logical_key": f"self-heal:{device}:{actions[0].label}:{window}",
            "target_bot": "grok-bot",
            "device": device,
            "components": [
                {"label": a.label, "state": a.state, "reason": a.reason,
                 "attempts": a.attempts, "flapping": a.flapping}
                for a in actions
            ],
            "summary": "; ".join(f"{a.label}: {a.reason}" for a in actions),
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    try:
        result = post(url, authorization(environ, auth_env=webhook.auth_env,
                                         key_env=webhook.key_env), body, 8.0)
    except GrokDeliveryError as exc:
        return f"escalation failed: {exc.detail}"
    except Exception as exc:
        return f"escalation failed: {type(exc).__name__}"
    return "escalated" if result.status in OK_STATUSES else f"escalation failed: HTTP-{result.status}"


def heal(
    report: Mapping,
    *,
    facts: Facts,
    state_dir: Path,
    deploy: Path,
    webhook: Webhook,
    environ: Mapping[str, str],
    now: float,
    run: Runner = run_service,
    post: Poster = send_webhook,
    clock: Callable[[], float] = time.monotonic,
    dry_run: bool = False,
    refresh: Callable[[], Facts] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Action]:
    """One self-heal pass: observe, decide, act, log, save."""
    begun = clock()
    log_path = state_dir / LOG_NAME

    def log(line: str) -> None:
        with open(log_path, "a", encoding="utf-8") as out:
            out.write(f"{stamp(now)} self-heal: {line}\n")

    states = load_state(state_dir / STATE_NAME, log)
    observe(report, states, now)
    actions = decide(report, states, facts, now)
    version = str(report.get("code_version") or "unknown")
    if not dry_run:
        for action in actions:
            if action.kind == DRAIN:
                _mark_drain(state_dir, action.service.split(":", 1)[1], version)
        unacked = {a.service.split(":", 1)[1] for a in actions if a.kind == DRAIN}
        if unacked and refresh is not None:
            for _ in range(ACK_POLLS):
                sleep(ACK_POLL_SECONDS)
                facts = refresh()
                if all(facts.drain_acked.get(bot) == version for bot in unacked):
                    break
            actions = decide(report, states, facts, now)
    child_env = {k: v for k, v in environ.items() if k not in webhook.secret_names}
    done: dict[str, int] = {}
    draining = {a.service.split(":", 1)[1] for a in actions if a.kind == DRAIN}

    def note(action: Action, key: KeyState) -> None:
        line = f"{action.kind} {action.label} ({action.reason})"
        if key.last != line:
            log(line)
        key.last = line

    for index, action in enumerate(actions):
        key = states.setdefault(action.label, KeyState())
        if action.kind in (SKIP, DEFER, DRAIN):
            note(action, key)
            continue
        if action.kind == ESCALATE:
            continue
        if dry_run:
            key.last = None
            log(f"would restart {action.label} ({action.reason})")
            continue
        if (action.service == QA_WORKER_SERVICE and action.state != health.DOWN
                and qa_busy(facts.db)):
            actions[index] = replace(action, kind=DEFER, reason=QA_BUSY)
            note(actions[index], key)
            continue
        if action.service not in done:
            env = service_env(action.service, child_env)
            fenced = action.service == SIGNIN_BROKER_SERVICE and action.state != health.DOWN
            with (signin_fence(facts.db, facts.machines, now + clock() - begun) if fenced
                  else nullcontext(True)) as admitted:
                if not admitted:
                    actions[index] = replace(action, kind=DEFER, reason=SIGNIN_HELD)
                    note(actions[index], key)
                    continue
                started = clock()
                code = run(service_argv(action.service, deploy), env,
                           service_log(action.service, state_dir))
            if found_held(action.service, code):
                actions[index] = replace(action, kind=SKIP, reason=HELD_STOPPED)
                note(actions[index], key)
                continue
            done[action.service] = code
            log(f"restart {action.label} ({action.reason}) exit={code} "
                f"{clock() - started:.1f}s")
        else:
            log(f"restart {action.label} ({action.reason}) with {action.service}")
        key.last = None
        _record_restart(key, action, version, done[action.service], now)
    if report.get("known") and not dry_run:
        for service in facts.owned:
            bot = service.split(":", 1)[1] if service.startswith("waiter:") else None
            if bot is not None and bot not in draining:
                drain_path(state_dir, bot).unlink(missing_ok=True)
                drain_ack_path(state_dir, bot).unlink(missing_ok=True)
    acted = {action.label for action in actions}
    held_port = {item.get("label") for item in report.get("components") or () if port_held(item)}
    for label, key in states.items():
        if label not in acted:
            key.last = None
        if report.get("known") and label not in held_port:
            key.alerted = None
    escalations = [a for a in actions if a.kind == ESCALATE]
    if escalations and not dry_run:
        outcome = escalate(escalations, device=facts.device, now=now, webhook=webhook,
                           environ=environ, post=post)
        for action in escalations:
            key = states.setdefault(action.label, KeyState())
            key.escalated_at = now
            if action.label in held_port and outcome == "escalated":
                key.alerted = action.reason
            log(f"escalate {action.label} ({action.reason}) {outcome}")
    for key in states.values():
        key.attempts = _recent(key.attempts, now)
        key.failures = _recent(key.failures, now)
    save_state(state_dir / STATE_NAME, states)
    if report.get("known") and not dry_run:
        publish(decisions(report, actions, states, facts, done, now), facts, now, log)
    return actions


@contextmanager
def signin_fence(db: Path | None, machines: Path | None, now: float) -> Iterator[bool]:
    """Whether the broker may restart: no sign-in or sign-out holds a
    pair, and the broker admits none until the restart ends. Fails closed."""
    if db is None or not db.is_file():
        yield True
        return
    try:
        with closing(sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            config = health.load_machines(machines)
            pairs = () if config is None else account_doctor.declared_pairs(config)
            fenced = account_doctor.fence_signins(connection, pairs, now)
            connection.execute("COMMIT")
    except sqlite3.Error:
        fenced = False
    try:
        yield fenced
    finally:
        if fenced:
            with suppress(sqlite3.Error), closing(
                    sqlite3.connect(db, timeout=30, isolation_level=None)) as connection:
                account_doctor.unfence_signins(connection)


# --- orch heal -------------------------------------------------------------------------------

USAGE = """\
orch heal --health-json PATH|- [--state DIR] [--deploy DIR] [--config DIR]
          [--machines PATH] [--orch PATH] [--device NAME] [--dry-run]
orch heal deploy [--state DIR] [--checkout DIR] [--machines PATH] [--orch PATH]
                 [--device NAME] [--dry-run]
orch heal devices [--state DIR] [--db PATH] [--checkout DIR] [--machines PATH]
                  [--orch PATH] [--dry-run]
"""


def facts_for(device: str, config_dir: Path, state_dir: Path, db: Path | None,
              now: float, machines: Path | None = None) -> Facts:
    owned = {service for service in HOST_SERVICES if (config_dir / f"{service}-autostart").is_file()}
    held = {service for service in HOST_SERVICES if (state_dir / f"{service}.stopped").exists()}
    drains: dict[str, float] = {}
    acked: dict[str, str] = {}
    for bot in health.OWNING_BOTS:
        if (config_dir / f"waiter-autostart-{bot}").is_file():
            owned.add(f"waiter:{bot}")
            try:
                drains[bot] = drain_path(state_dir, bot).stat().st_mtime
            except OSError:
                pass
            ack = _read(drain_ack_path(state_dir, bot))
            if ack is not None and ack == _read(drain_path(state_dir, bot)):
                acked[bot] = ack
        if (state_dir / f"waiter-{bot}.stopped").exists():
            held.add(f"waiter:{bot}")
    delivery = _read_row(db, "SELECT last_received_at FROM linear_webhook_health WHERE id = 1")
    pair = _read_row(db, f"SELECT 1 FROM {account_doctor.SIGNOUTS} WHERE since > ? LIMIT 1",
                     (now - account_doctor.SIGNOUT_LEASE_SECONDS,))
    return Facts(
        device, frozenset(owned), frozenset(held),
        listener_busy=bool(delivery and delivery[0] is not None
                           and now - float(delivery[0]) < REQUEST_DEADLINE_SECONDS),
        signin_busy=pair is not None,
        qa_busy=qa_busy(db),
        db=db,
        machines=machines,
        drain_since=drains, drain_acked=acked,
        account=_login(),
    )


def _login() -> str | None:
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return None


def qa_busy(db: Path | None) -> bool:
    """Two reads, so an orch.db without qa_lanes still sees a running qa job."""
    return (_read_row(db, "SELECT 1 FROM jobs WHERE recipient = ? AND state = 'running' LIMIT 1",
                      (QA_RECIPIENT,)) is not None
            or _read_row(db, "SELECT 1 FROM qa_lanes WHERE state IN ('launching', 'running') "
                             "LIMIT 1") is not None)


def _read_row(db: Path | None, sql: str, args: Sequence = ()) -> tuple | None:
    if db is None or not db.is_file():
        return None
    try:
        connection = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            return connection.execute(sql, args).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return None


def _webhook(orch_path: Path | None) -> Webhook:
    from lib.orch_yml import load_orch_yml

    path = config_home.orch_yml(orch_path, root=ROOT)
    if not config_home.present(path):
        return Webhook()
    config, _ = load_orch_yml(path, allow_placeholders=True)
    if config is None:
        return Webhook()
    grok = config.grok
    secrets = config.secret_env_names
    if grok is None:
        return Webhook(config_secret_envs=secrets)
    return Webhook(grok.webhook_url_env, grok.webhook_auth_env, grok.webhook_key_env, secrets)


def main(argv: list[str], *, stdin: TextIO | None = None,
         clock: Callable[[], float] = time.time) -> int:
    if argv[:1] == ["deploy"]:
        from lib import self_deploy

        return self_deploy.main(argv[1:], clock=clock)
    if argv[:1] == ["devices"]:
        from lib import device_deploy

        return device_deploy.main(argv[1:], clock=clock)
    parser = argparse.ArgumentParser(prog="orch heal", usage=USAGE)
    parser.add_argument("--health-json", required=True)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--deploy", type=Path, default=ROOT / "deploy")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--device")
    parser.add_argument("--dry-run", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    home = Path.home()
    state_dir = args.state or Path(os.environ.get("ORCH_STATE_DIR") or home / ".local/state/factory")
    config_dir = args.config or home / ".config/factory"
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        if args.health_json == "-":
            text = (stdin if stdin is not None else sys.stdin).read()
        else:
            text = Path(args.health_json).read_text(encoding="utf-8")
        report = json.loads(text)
        if not isinstance(report, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        with open(state_dir / LOG_NAME, "a", encoding="utf-8") as out:
            out.write(f"{stamp(clock())} self-heal: health report unreadable "
                      f"({type(exc).__name__}); nothing done\n")
        return 1
    now = clock()
    db = os.environ.get("ORCH_DB")
    device = args.device or orch_host(health.load_machines(args.machines))
    db_path = Path(db) if db else None
    heal(
        report,
        facts=facts_for(device, config_dir, state_dir, db_path, now, args.machines),
        refresh=lambda: facts_for(device, config_dir, state_dir, db_path, now, args.machines),
        state_dir=state_dir,
        deploy=args.deploy,
        webhook=_webhook(args.orch),
        environ=os.environ,
        now=now,
        dry_run=args.dry_run,
    )
    return 0
