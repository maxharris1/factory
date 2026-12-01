"""orch job run handler and the job proof checks it shares with orch job."""

from __future__ import annotations

import os
import sqlite3
from typing import Any

from lib import job_token
from lib.queue import SLOTS_TABLE, QueueError, SQLiteJobQueue


def _proof_refusal(queue: SQLiteJobQueue, job_id: str) -> str | None:
    """Why this process may not write to a running job, or None when it may (#127).

    A running job takes heartbeat, done and job run only from a process
    whose ORCH_JOB_PROOF (lib/job_token.py) matches the claim's token
    (jobs.claim_token_hash) or its autostart run's token (the slot's
    run_token_hash, #96). Only hashes are compared. There is no
    process-tree check: a sandbox in its own PID namespace (Codex) cannot
    see the run, but it inherits the token.
    """
    with queue.connect() as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        slot = (
            connection.execute(
                f"SELECT * FROM {SLOTS_TABLE} WHERE job_id = ?", (job_id,)
            ).fetchone()
            if _has_slots(connection)
            else None
        )
    if row is None:
        raise QueueError(f"unknown job {job_id!r}")
    if row["state"] != "running":
        return None
    # Codex PR #82 r2 F2.4: this path never opens a DevicePool or an
    # initializing queue, so a column may predate this code; it reads as NULL.
    claim_hash = _slot_value(row, "claim_token_hash")
    run_hash = _slot_value(slot, "run_token_hash")
    token = job_token.presented(os.environ)
    if job_token.matches(token, claim_hash) or job_token.matches(token, run_hash):
        return None
    autostart = _slot_value(slot, "autostart_pid")
    if autostart is not None:
        if run_hash is None:
            why = (
                "its claim has no run token (claimed before run tokens, #96, or its "
                "orch job run has not started), so no ORCH_JOB_PROOF can finish it"
            )
        elif token is None:
            why = "this process has no ORCH_JOB_PROOF from that run"
        else:
            why = "the ORCH_JOB_PROOF this process holds is not that run's"
        return (
            f"job {job_id} was claimed by its autostart waiter (pid {autostart}), "
            "whose harness run finishes it; only that run may call orch job done, so a "
            f"bot turn must not run or post for it; {why}. Nothing changed"
        )
    if claim_hash is None and run_hash is None:
        why = (
            "its claim has no token (claimed before claim tokens, #127), "
            "so no ORCH_JOB_PROOF can prove it; T6 ends it"
        )
    elif token is None:
        why = "this process has no ORCH_JOB_PROOF"
    else:
        why = "the ORCH_JOB_PROOF this process holds is not this claim's"
    return (
        f"job {job_id} is running under a claim this process cannot prove; run it "
        f"with ORCH_JOB_PROOF set to the proof orch wait printed; {why}. Nothing changed"
    )


def _slot_value(slot: sqlite3.Row | None, name: str) -> Any:
    """A slot column, or None when there is no slot or the column predates it."""
    if slot is None or name not in slot.keys():
        return None
    return slot[name]


def _has_slots(connection: sqlite3.Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (SLOTS_TABLE,)
        ).fetchone()
        is not None
    )
