from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING

from lib import account_doctor
from lib.device_pool import account_loads
from lib.machines_yml import MachinesConfig
from lib.queue import Job, JobRequest, SQLiteJobQueue

if TYPE_CHECKING:
    from lib.health import Attention


def announce(queue: SQLiteJobQueue, config: MachinesConfig, repo: str | None) -> list[Job]:
    if repo is None:
        return []
    with contextlib.closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            drops = account_doctor.take_unannounced(connection, config)
            loads = account_loads(connection, config, queue.now())
            jobs = [
                queue.enqueue_in_transaction(
                    connection,
                    _request(repo, drop, drop.account in loads.signed_in_on(config, drop.device, drop.harness)),
                    dedupe_key=_key(repo, drop),
                )
                for drop in drops
            ]
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return jobs


def _key(repo: str, drop: account_doctor.Drop) -> str:
    return f"signin-drop:{repo.lower()}:{drop.account}@{drop.device}:{drop.since}"


def _request(repo: str, drop: account_doctor.Drop, takes_jobs: bool) -> JobRequest:
    placed = "Jobs are still placed there." if takes_jobs else "No job is placed there."
    text = (
        f"The {drop.harness} sign-in of account {drop.account} on device {drop.device} dropped. "
        f"The doctor reads: {drop.reading}. {placed} "
        "Ask Max once to sign in from the dashboard Settings page. "
        "When Settings has no Sign in for this account and device, give Max the step in the reading. "
        "Do not run a login, and do not copy a login from another device."
    )
    return JobRequest(
        repo=repo,
        ticket_id=f"{drop.account}@{drop.device}",
        action="account-signin",
        recipient="grok",
        source_comment_id=_key(repo, drop),
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({
            "account": drop.account,
            "device": drop.device,
            "harness": drop.harness,
            "reading": drop.reading,
            "takes_jobs": takes_jobs,
            "link": f"https://github.com/{repo}/blob/HEAD/docs/ACCOUNTS.md#when-a-sign-in-drops",
            "detail": text,
        }, sort_keys=True),
    )


def announce_unreachable(queue: SQLiteJobQueue, repo: str | None, config: MachinesConfig, now: float) -> list[Job]:
    if repo is None:
        return []
    from lib import health  # lib.health imports lib.device_monitor, which imports this module

    report = health.build_report(health.read_heartbeats(queue.path), now,
                                 expected=health.expected_components(config, None),
                                 uptime=health.read_uptime())
    devices = {c.anchor: c.device for c in report.components}
    outages = [(devices[a.anchor], a) for a in report.attention if a.kind == health.DEVICE_UNREACHABLE]
    with contextlib.closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            jobs = [
                queue.enqueue_in_transaction(
                    connection, _unreachable_request(repo, device, item),
                    dedupe_key=_unreachable_key(repo, device, item),
                )
                for device, item in outages
            ]
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return jobs


def _unreachable_key(repo: str, device: str, item: Attention) -> str:
    return f"device-unreachable:{repo.lower()}:{device}:{int(item.since)}"


def _unreachable_request(repo: str, device: str, item: Attention) -> JobRequest:
    text = (
        f"Device {device} has not answered the poller's SSH probe ({item.reason}). "
        f"Ask Max once to fix SSH to {device}. "
        "Do not run ssh, restart sshd, read or copy keys, or change Tailscale."
    )
    return JobRequest(
        repo=repo,
        ticket_id=f"ssh@{device}",
        action="device-unreachable",
        recipient="grok",
        source_comment_id=_unreachable_key(repo, device, item),
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({"device": device, "since": item.since, "reason": item.reason, "detail": text},
                          sort_keys=True),
    )
