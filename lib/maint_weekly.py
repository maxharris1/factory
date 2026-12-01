import contextlib
import json
import os
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

from lib import attention
from lib.queue import Job, JobRequest, SQLiteJobQueue

MAINT_WEEKLY_FAILED = "maint-weekly-failed"
FLAG = ("orch", "maint-weekly", MAINT_WEEKLY_FAILED)
SUMMARY = "maint-weekly-last.txt"
Outcome = Literal["shrunk", "skipped", "failed"]
SIZES = ("vhdx_before", "vhdx_after", "used_before", "used_after")


@dataclass(frozen=True)
class Run:
    run_id: str
    outcome: Outcome
    reason: str
    vhdx_before: int | None
    vhdx_after: int | None
    used_before: int | None
    used_after: int | None


def parse_run(data: Mapping) -> Run:
    if not isinstance(data, Mapping):
        raise ValueError("the run is not a JSON object")
    for key in ("run_id", "reason"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"{key} is not a non-empty string")
    if data.get("outcome") not in get_args(Outcome):
        raise ValueError(f"outcome is not one of {', '.join(get_args(Outcome))}")
    for key in SIZES:
        value = data.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{key} is not a byte count")
    return Run(data["run_id"], data["outcome"], " ".join(data["reason"].split()),
               *(data.get(key) for key in SIZES))


def summary_line(run: Run, now: float) -> str:
    def size(value: int | None) -> str:
        return "unknown" if value is None else f"{value / 2**30:.1f} GB"

    return (f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(now))} {run.outcome}: {run.reason}; "
            f"vhdx {size(run.vhdx_before)} -> {size(run.vhdx_after)}; "
            f"WSL used {size(run.used_before)} -> {size(run.used_after)}")


def record(db: Path, run: Run, repo: str | None, now: float) -> Job | None:
    _write(db.parent / SUMMARY, summary_line(run, now) + "\n")
    if run.outcome == "skipped" or (run.outcome == "shrunk" and not db.exists()):
        return None
    if not db.exists():
        raise FileNotFoundError(f"no dispatcher database at {db}")
    queue = SQLiteJobQueue(db, clock=lambda: now)
    job = None
    with contextlib.closing(queue.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if run.outcome == "failed":
                attention.raise_flag(connection, FLAG, run.reason, now)
                if repo is not None:
                    dedupe = f"{MAINT_WEEKLY_FAILED}:{repo.lower()}:{run.run_id}"
                    job = queue.enqueue_in_transaction(connection, _request(repo, run, dedupe), dedupe_key=dedupe)
            elif run.outcome == "shrunk":
                attention.clear_flag(connection, FLAG)
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    return job


def _write(path: Path, text: str) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _request(repo: str, run: Run, dedupe: str) -> JobRequest:
    detail = (
        f"The Sunday WSL VHDX shrink failed: {run.reason}. Tell Max once what failed. "
        "Never run the shrink, wsl --shutdown or the keepalive task by hand."
    )
    return JobRequest(
        repo=repo,
        ticket_id="maint-weekly",
        action="maint-weekly-failed",
        recipient="grok",
        source_comment_id=dedupe,
        timeout_seconds=24 * 60 * 60,
        detail=json.dumps({"run_id": run.run_id, "reason": run.reason, "detail": detail}, sort_keys=True),
    )
