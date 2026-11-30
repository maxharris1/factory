import contextlib
import json

from lib import health
from lib.machines_yml import MachinesConfig
from lib.queue import Job, JobRequest, SQLiteJobQueue


def announce(queue: SQLiteJobQueue, repo: str | None, config: MachinesConfig, now: float) -> list[Job]:
    if repo is None:
        return []
    report = health.build_report(health.read_heartbeats(queue.path), now,
                                 expected=health.expected_components(config, None),
                                 uptime=health.read_uptime())
    devices = {c.anchor: c.device for c in report.components}
    outages = [(devices[a.anchor], a) for a in report.attention if a.kind == health.DEVICE_UNREACHABLE]
    with contextlib.closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            jobs = [
                queue.enqueue_in_transaction(connection, _request(repo, device, item),
                                             dedupe_key=_key(repo, device, item))
                for device, item in outages
            ]
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return jobs


def _key(repo: str, device: str, item: health.Attention) -> str:
    return f"device-unreachable:{repo.lower()}:{device}:{int(item.since)}"


def _request(repo: str, device: str, item: health.Attention) -> JobRequest:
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
        source_comment_id=_key(repo, device, item),
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({"device": device, "since": item.since, "reason": item.reason, "detail": text},
                          sort_keys=True),
    )
