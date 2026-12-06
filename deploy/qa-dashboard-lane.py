#!/usr/bin/env python3
import importlib.util
import json
import os
import shutil
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib import dashboard_cli, usage_readings  # noqa: E402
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
ORDER_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_order" / "status.json"
ORDER_POLL_SECONDS = 20
ORDER_PREFIX = "/inbox-order"
REPOS_PACK = ROOT / "tests" / "fixtures" / "dashboard_inbox_repos" / "status.json"
REPOS_PREFIX = "/inbox-repos"
REPOS_EMPTY_PREFIX = "/inbox-repos-empty"
IN_FLIGHT = (("building", "build", "claude", "9000000003"),
             ("review", "review", "codex", "9000000004"),
             ("fixing", "fix", "claude", None))
QA_RUN = {"run_id": "0123456789abcdef" * 2, "runner": "cursor-cloud", "comment_id": "9000000005",
          "evidence_dir": "/srv/qa-evidence-private/qa-lane"}
STALE_CURSOR_USED = 0.64
STALE_CURSOR_AGE_SECONDS = usage_readings.STALE_SECONDS + 3600
STALE_CURSOR_RESET_SECONDS = 4 * 86400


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


def seed_usage(queue: SQLiteJobQueue, now: float) -> None:
    reading = usage_readings.Reading(
        "seven_day",
        STALE_CURSOR_USED,
        int(now + STALE_CURSOR_RESET_SECONDS),
        now - STALE_CURSOR_AGE_SECONDS,
    )
    with queue.connect() as connection:
        usage_readings.store(
            connection,
            harness="cursor",
            bot="cursor-bot",
            device=usage_readings.EXTERNAL_DEVICE,
            job_id="qa-lane-usage",
            readings=[reading],
            account="cursor-default",
            source=usage_readings.SOURCES["cursor"],
        )


def write_weeks(evals: Path, today: date) -> None:
    monday = today - timedelta(days=today.weekday())
    for i, metrics in enumerate(WEEKS):
        week = (monday - timedelta(days=7 * i)).isoformat()
        (evals / f"weekly-{week}.json").write_text(json.dumps({"metrics": metrics}), encoding="utf-8")


def order_poll(snapshot: dict) -> dict:
    tickets = [
        {**row, "urgent": True} if (row["repo"], row["ticket_id"]) == ("acme/app", "1") else row
        for row in snapshot["tickets"]
    ]
    feeder = snapshot["feeder"]
    items = [item for item in feeder["items"] if item["issue"] != "50"]
    fed = len(feeder["items"]) - len(items)
    return {
        **snapshot,
        "tickets": tickets,
        "feeder": {**feeder, "items": items, "eligible": feeder["eligible"] - fed,
                   "waiting_blocked": feeder["waiting_blocked"] - fed},
    }


def repos_empty_poll(snapshot: dict) -> dict:
    tickets = [
        {**row, "wait": None} if str(row.get("repo") or "").casefold() == "acme/app" else row
        for row in snapshot["tickets"]
    ]
    return {**snapshot, "tickets": tickets}


class MountedSite:
    def __init__(self, site: Path, snapshot: dict, prefix: str, poll_seconds: float | None = None, poll_fn=None):
        self.site, self.snapshot, self.prefix = site, snapshot, prefix
        self.poll_seconds, self.poll_fn = poll_seconds, poll_fn
        self.lock = threading.Lock()
        self.timer: threading.Timer | None = None
        self.publish(snapshot)

    def publish(self, snapshot: dict) -> None:
        write_snapshot_pages(self.site, {**snapshot, "generated_at_epoch": time.time()})

    def _poll(self) -> None:
        with self.lock:
            if self.timer is not threading.current_thread():
                return
            self.publish(self.poll_fn(self.snapshot))

    def load(self) -> None:
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            self.publish(self.snapshot)
            if self.poll_fn is not None and self.poll_seconds is not None:
                self.timer = threading.Timer(self.poll_seconds, self._poll)
                self.timer.daemon = True
                self.timer.start()

    def mount(self, http, server) -> None:
        view = _Mounted(server, http.DirSource(http.open_root(self.site)))
        site, prefix = self, self.prefix

        class Handler(server.RequestHandlerClass):
            def _serve(self, *, body: bool) -> None:
                path = urlsplit(self.path).path
                if not path.startswith(f"{prefix}/"):
                    super()._serve(body=body)
                    return
                if path == f"{prefix}/inbox.html" and body:
                    site.load()
                self.path, real = self.path.removeprefix(prefix), self.server
                self.server = view
                try:
                    super()._serve(body=body)
                finally:
                    self.server = real

        server.RequestHandlerClass = Handler


class _Mounted:
    def __init__(self, server, source):
        self.server, self.source = server, source

    def __getattr__(self, name: str):
        return getattr(self.server, name)


def packed(db: Path, evals: Path, pack: Path) -> dict:
    config, job_states, poll_seconds, orch = dashboard_cli.load_config(None, "qa-lane")
    snapshot = dashboard_cli.collect(
        db, now=time.time(), evals_dir=evals, refresh_seconds=config.refresh_seconds,
        job_states=job_states, poll_seconds=poll_seconds, orch=orch,
    )
    return {**snapshot, **json.loads(pack.read_text())}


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
    seed_usage(queue, now)
    for ticket, action, recipient in JOBS:
        request = JobRequest(
            repo=REPO, ticket_id=ticket, action=action,
            recipient=recipient, source_comment_id=f"qa-{ticket}", timeout_seconds=600,
        )
        queue.enqueue(request, dedupe_key=f"qa-lane-{ticket}")
    argv = ["snapshot", "--db", str(db), "--out", str(site), "--evals-dir", str(evals)]
    pack = os.environ.get("QA_LANE_PACK")
    if pack:
        write_snapshot_pages(site, packed(db, evals, Path(pack)))
    elif dashboard_cli.main(argv) != 0:
        return 1
    spec = importlib.util.spec_from_file_location(
        "factory_dashboard_http", ROOT / "deploy" / "factory-dashboard-http.py"
    )
    http = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(http)
    poll = float(os.environ.get("QA_LANE_POLL_SECONDS", ORDER_POLL_SECONDS))
    server = http.make_server("127.0.0.1", port, site)
    MountedSite(run / "inbox-order", packed(db, evals, ORDER_PACK), ORDER_PREFIX, poll, order_poll).mount(http, server)
    repos = packed(db, evals, REPOS_PACK)
    MountedSite(run / "inbox-repos", repos, REPOS_PREFIX).mount(http, server)
    MountedSite(run / "inbox-repos-empty", repos, REPOS_EMPTY_PREFIX, poll, repos_empty_poll).mount(http, server)
    actual_port = server.server_address[1]
    print(f"inbox order: http://127.0.0.1:{actual_port}{ORDER_PREFIX}/inbox.html", flush=True)
    print(f"inbox repos: http://127.0.0.1:{actual_port}{REPOS_PREFIX}/inbox.html", flush=True)
    print(f"inbox repos empty: http://127.0.0.1:{actual_port}{REPOS_EMPTY_PREFIX}/inbox.html", flush=True)
    print(f"ready: http://127.0.0.1:{actual_port}/", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
