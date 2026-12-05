#!/usr/bin/env python3
import importlib.util
import json
import os
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib import dashboard_cli  # noqa: E402
from lib.dashboard import write_snapshot_pages  # noqa: E402
from lib.dispatch.schema import StateSchema  # noqa: E402
from lib.queue import JobRequest, SQLiteJobQueue  # noqa: E402

REPO = "maxharris1/factory"
JOBS = (("1", "build", "claude"), ("2", "review", "codex"), ("3", "plan", "claude"))
TICKETS = (
    ("4", "fixing", 1, None, ("intake", "questions", "building", "review", "fixing")),
    ("5", "merged", 1, None, ("intake", "questions", "building", "review", "ship", "merged")),
    ("6", "stuck", 0, "the build never went green", ("intake", "questions", "building", "stuck")),
)
WEEKS = (
    {"max-interventions": 14, "first-pass-approve-rate": 0.62, "cycle-time-p50-hours": 1.4,
     "cycle-time-p90-hours": 5.25, "productive-cost-usd": 412.37, "wasted-cost-usd": 38.915},
    {"max-interventions": 21, "first-pass-approve-rate": 0.6, "cycle-time-p50-hours": 1.9,
     "cycle-time-p90-hours": 7.1, "productive-cost-usd": 388.004, "wasted-cost-usd": 51.2},
    {"max-interventions": 9, "first-pass-approve-rate": 0.58, "cycle-time-p50-hours": 2.3,
     "cycle-time-p90-hours": 9.8, "productive-cost-usd": 290.5, "wasted-cost-usd": 12.125},
    {"max-interventions": 30, "first-pass-approve-rate": 0.55, "cycle-time-p50-hours": 3.1,
     "cycle-time-p90-hours": 11.4, "productive-cost-usd": 175.06, "wasted-cost-usd": 64.47},
    {"max-interventions": 17, "first-pass-approve-rate": 0.51, "cycle-time-p50-hours": 2.6,
     "cycle-time-p90-hours": 8.2, "productive-cost-usd": 120.0, "wasted-cost-usd": 22.335},
)
IN_FLIGHT = (("building", "build", "claude", "9000000003"),
             ("review", "review", "codex", "9000000004"),
             ("fixing", "fix", "claude", None))
QA_RUN = {"run_id": "0123456789abcdef" * 2, "runner": "cursor-cloud", "comment_id": "9000000005",
          "evidence_dir": "/srv/qa-evidence-private/qa-lane"}


def walked(states: tuple[str, ...], now: float) -> dict[str, float]:
    return {state: now - 50 - 100 * (len(states) - 1 - index) for index, state in enumerate(states)}


def seed_tickets(queue: SQLiteJobQueue, clock: list[float], now: float) -> None:
    StateSchema(state_path=queue.path, connect=queue.connect).initialize()
    with queue.connect() as connection:
        for ticket, state, review_round, stuck_reason, states in TICKETS:
            at = walked(states, now)
            connection.execute(
                "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, 'github', ?)",
                (REPO, ticket, at["intake"]),
            )
            connection.execute(
                "INSERT INTO ticket_state (repo, ticket_id, gate_count, stuck, workflow_state, review_round, "
                "stuck_reason) VALUES (?, ?, 0, ?, ?, ?, ?)",
                (REPO, ticket, int(stuck_reason is not None), state, review_round, stuck_reason),
            )
            connection.executemany(
                "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
                "VALUES (?, ?, ?, ?, ?, 'poller')",
                [(REPO, ticket, before, after, at[after]) for before, after in zip((None, *states), states)],
            )
    at = walked(TICKETS[0][4], now)
    for state, action, recipient, handoff in IN_FLIGHT:
        clock[0] = at[state] + 5
        queue.enqueue(JobRequest(
            repo=REPO, ticket_id="4", action=action, recipient=recipient,
            source_comment_id=f"qa-4-{action}", timeout_seconds=600,
        ), dedupe_key=f"qa-lane-4-{action}")
        job = queue.claim(recipient)
        if handoff is not None:
            clock[0] = at[state] + 80
            queue.finish(job.id, owner=recipient, handoff_comment_id=handoff)
    seed_qa_job(queue, clock, walked(TICKETS[1][4], now)["ship"])
    clock[0] = now


def seed_qa_job(queue: SQLiteJobQueue, clock: list[float], at: float) -> None:
    clock[0] = at + 5
    queue.enqueue(JobRequest(
        repo=REPO, ticket_id="5", action="qa", recipient="qa", source_comment_id="qa-5-qa", timeout_seconds=600,
    ), dedupe_key="qa-lane-5-qa")
    job = queue.claim("qa")
    clock[0] = at + 80
    queue.finish(job.id, owner="qa", handoff_comment_id=QA_RUN["comment_id"])
    with queue.connect() as connection:
        connection.execute(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, scope, runner, arm, job_id, state, result, "
            "comment_id, started_at, finished_at, evidence_dir) "
            "VALUES (?, ?, '5', 'qa-lane-head', 1, 'full', ?, 'primary', ?, 'reported', 'PASS', ?, ?, ?, ?)",
            (QA_RUN["run_id"], REPO, QA_RUN["runner"], job.id, QA_RUN["comment_id"], at + 5, at + 80,
             QA_RUN["evidence_dir"]),
        )


def write_weeks(evals: Path, today: date) -> None:
    monday = today - timedelta(days=today.weekday())
    for i, metrics in enumerate(WEEKS):
        week = (monday - timedelta(days=7 * i)).isoformat()
        (evals / f"weekly-{week}.json").write_text(json.dumps({"metrics": metrics}), encoding="utf-8")


def main() -> int:
    run = Path(os.environ.get("QA_LANE_DIR", "/tmp/factory-qa-lane")) / "run"
    port = int(os.environ.get("QA_LANE_PORT", "8787"))
    shutil.rmtree(run, ignore_errors=True)
    db, site, evals = run / "orch.db", run / "site", run / "evals"
    evals.mkdir(parents=True)
    write_weeks(evals, date.today())
    now = time.time()
    clock = [now]
    queue = SQLiteJobQueue(db, clock=lambda: clock[0])
    seed_tickets(queue, clock, now)
    for ticket, action, recipient in JOBS:
        request = JobRequest(
            repo=REPO, ticket_id=ticket, action=action,
            recipient=recipient, source_comment_id=f"qa-{ticket}", timeout_seconds=600,
        )
        queue.enqueue(request, dedupe_key=f"qa-lane-{ticket}")
    argv = ["snapshot", "--db", str(db), "--out", str(site), "--evals-dir", str(evals)]
    pack = os.environ.get("QA_LANE_PACK")
    if pack:
        config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
        snapshot = dashboard_cli.collect(
            db, now=time.time(), evals_dir=evals, refresh_seconds=config.refresh_seconds,
            job_states=job_states, poll_seconds=poll_seconds, orch=orch,
        )
        write_snapshot_pages(site, {**snapshot, **json.loads(Path(pack).read_text())})
    elif dashboard_cli.main(argv) != 0:
        return 1
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py"
    )
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    server = http.make_server("127.0.0.1", port, site)
    print(f"ready: http://127.0.0.1:{server.server_address[1]}/", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
