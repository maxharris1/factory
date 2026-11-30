import contextlib
import json
import time
from pathlib import Path

from lib import attention, health
from lib.machines_yml import MachinesConfig
from lib.queue import Job, JobRequest, SQLiteJobQueue

DISK_USAGE_HIGH = "disk-usage-high"
GIB = 2**30


def announce(queue: SQLiteJobQueue, repo: str | None, config: MachinesConfig, now: float) -> Job | None:
    host = health.orch_host(config)
    [root] = health.box_storage(host, (Path("/"),))
    return check(queue, repo, host, now, used_bytes=root.used_bytes, limit=health.disk_alert_bytes())


def check(queue: SQLiteJobQueue, repo: str | None, host: str, now: float, *,
          used_bytes: int | None, limit: int = health.DISK_ALERT_BYTES) -> Job | None:
    if used_bytes is None:
        return None
    key = ("orch", f"disk@{host}", DISK_USAGE_HIGH)
    text = f"/ on {host} holds {used_bytes / GIB:.1f} GiB, over the {limit / GIB:g} GiB alert line"
    job = None
    with contextlib.closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            over = used_bytes > limit
            attention.ensure_table(connection)
            attention.sync(connection, (DISK_USAGE_HIGH,), ("orch",), {key: text} if over else {}, now)
            if over and repo is not None:
                dedupe = f"{DISK_USAGE_HIGH}:{repo.lower()}:{time.strftime('%Y-%m-%d', time.gmtime(now))}"
                job = queue.enqueue_in_transaction(
                    connection, _request(repo, host, dedupe, used_bytes, limit, text), dedupe_key=dedupe)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return job


def _request(repo: str, host: str, dedupe: str, used_bytes: int, limit: int, text: str) -> JobRequest:
    detail = (
        f"{text}. Tell Max once that / on {host} passed the line, and what he could free: "
        "old job worktrees, Docker images and build caches, logs. "
        "Do not delete files, prune Docker or clean worktrees yourself."
    )
    return JobRequest(
        repo=repo,
        ticket_id=f"disk@{host}",
        action="disk-usage-high",
        recipient="grok",
        source_comment_id=dedupe,
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({"host": host, "used_bytes": used_bytes, "limit_bytes": limit, "detail": detail},
                          sort_keys=True),
    )
