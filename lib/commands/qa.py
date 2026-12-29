"""orch qa handlers."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

from lib import health, qa_cloud, qa_exploration, qa_fixture_db, qa_lane_investigation, qa_lane_measure, worktrees
from lib import qa_runners, qa_smoke, verify_upkeep
from lib.brief.qa import LaneKind, Scenario
from lib.factory_md import QA_RUNNERS, FactoryConfig, QaConfig, load_factory_md
from lib.orch_yml import OrchConfig, Project, resolve_job_timeout
from lib.poll_source import LivePollSource
from lib.linear_upload import HttpLinear
from lib.machines_yml import orch_host
from lib.qa_charter import Probe
from lib.qa_cloud import QaWorker, _scenario, db_account_reader, latest_machines, recipient_serving, serving_accounts_for
from lib.qa_lane_investigation import Declined, Investigated, InvestigationRequest, ProbeRunner
from lib.qa_lane_measure import DeadlineExceeded, LaneBinding, LaneProbes, LaneTarget, ScratchOwner
from lib.qa_runners import cursor_cloud
from lib.qa_storage import S3Storage, StorageError, check_id, sweep
from lib.queue import QueueError
from lib.update_check import merge_base
from lib.wait import WaitError, open_queue
from lib.write_gate import WriteGate
from lib.commands.common import (
    _Parser, _db_path, _device_pool, _exit_on_term, _machines_config, _machines_path, _runtime_config,
)

if TYPE_CHECKING:
    from lib.qa_runners.grok_cli import PersonalCliSource

_SCRATCH = Path("/tmp")
_SELECTION = qa_lane_investigation._SELECTION
_REAL_MONOTONIC = time.monotonic


def run_trusted_qa_worker(argv: list[str], *, personal_cli: PersonalCliSource) -> int:
    """Run ``orch qa-worker`` with the personal Cursor transport of the host's own launcher.

    See docs/qa-cursor-subscription.md, "Trusted host worker startup".
    """
    from lib.qa_runners.grok_cli import PersonalCliSource

    if type(personal_cli) is not PersonalCliSource:
        print("orch qa-worker: personal_cli must be a PersonalCliSource", file=sys.stderr)
        return 1
    return _qa_worker(argv, personal_cli=personal_cli)


def _qa_worker(argv: list[str], *, personal_cli: PersonalCliSource | None = None) -> int:
    parser = _Parser(prog="orch qa-worker", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--tick-seconds", type=int, default=15)
    args = parser.parse_args(argv)
    try:
        path = _db_path(args.db)
        config = _runtime_config(args.orch)
        with open(path.with_name(f"{path.name}.qa-worker.lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("orch qa-worker: another qa worker holds this database", file=sys.stderr)
                return 1
            worker = _qa_runtime(path, config, args.orch, personal_cli=personal_cli)
            machines = health.load_machines(None)
            signal.signal(signal.SIGTERM, _exit_on_term)
            with health.Beater(path, health.QA_WORKER, devices=[orch_host(machines)],
                               store=health.HealthStore(path, devices=health.known_devices(machines)),
                               active=worker.has_active_work) as beater:
                if args.once:
                    beater.beat_now()
                    worker.tick()
                    worker.stream_activity()
                    worker.sweep_bucket()
                    return 0
                stop = threading.Event()
                threads: list[threading.Thread] = []
                try:
                    for name, task, seconds in (
                        ("qa-sweep", worker.sweep_bucket, args.tick_seconds),
                        ("qa-stream", worker.stream_activity, args.tick_seconds),
                        ("qa-telemetry", worker.poll_followers, qa_cloud.TELEMETRY_POLL_INTERVAL),
                    ):
                        thread = threading.Thread(
                            target=_until_stopped,
                            args=(task, seconds, stop),
                            name=name,
                            daemon=True,
                        )
                        thread.start()
                        threads.append(thread)
                    while True:
                        worker.tick()
                        time.sleep(args.tick_seconds)
                finally:
                    stop.set()
                    for thread in threads:
                        thread.join(timeout=5)
    except (QueueError, WaitError, qa_runners.LaunchFailed, OSError, sqlite3.Error, ValueError) as exc:
        print(f"orch qa-worker: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def _until_stopped(task: Callable[[], None], seconds: int, stop: threading.Event) -> None:
    while not stop.is_set():
        task()
        stop.wait(seconds)


def _qa(argv: list[str]) -> int:
    parser = _Parser(prog="orch qa", add_help=True, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    smoke = commands.add_parser("smoke", allow_abbrev=False)
    smoke.add_argument("--repo", required=True)
    smoke.add_argument("--runner", required=True)
    smoke.add_argument("--orch", type=Path)
    smoke.add_argument("--probe-project", type=Path, metavar="CHECKOUT",
                       help="probe the committed HEAD offline in the configured local-docker image")
    lane = commands.add_parser("lane-investigate", allow_abbrev=False)
    lane.add_argument("--run", required=True)
    lane.add_argument("--lane", required=True)
    lane.add_argument("--lane-no", type=int, required=True)
    lane.add_argument("--attempt", type=int, required=True)
    lane.add_argument("--runner", required=True)
    lane.add_argument("--commit", required=True)
    lane.add_argument("--folder", type=Path, required=True)
    lane.add_argument("--deadline-epoch", type=float, required=True)
    lane.add_argument("--request", required=True)
    sweeper = commands.add_parser("sweep", allow_abbrev=False)
    sweeper.add_argument("--repo", required=True)
    sweeper.add_argument("--orch", type=Path)
    sweeper.add_argument("--dry-run", action="store_true")
    request = commands.add_parser("upkeep-request", allow_abbrev=False)
    request.add_argument("--repo", required=True)
    request.add_argument("--occurrence", required=True)
    request.add_argument("--orch", type=Path)
    show = commands.add_parser("upkeep-show", allow_abbrev=False)
    show.add_argument("pass_id")
    complete = commands.add_parser("upkeep-complete", allow_abbrev=False)
    complete.add_argument("pass_id")
    complete.add_argument("--result", choices=("clean", "blocked", "changed"), required=True)
    complete.add_argument("--report", required=True)
    complete.add_argument("--correction-pr", type=int)
    for command in (request, show, complete):
        command.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    if args.command == "lane-investigate":
        return _qa_lane_investigate(args)
    if args.command.startswith("upkeep-"):
        return _qa_upkeep(args)
    if args.command == "sweep":
        return _qa_sweep(args)
    try:
        config = _runtime_config(args.orch)
        machines = _machines_config(None, required=False)
    except ValueError as exc:
        if args.probe_project is not None:
            print("first issue: project: check orch.yml and machines.yml", file=sys.stderr)
            return 1
        print(f"orch qa smoke: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    checks = qa_smoke.run(config, args.repo, args.runner, machines, probe_project=args.probe_project)
    for check in checks:
        print(check.line())
    first = next((check for check in checks if not check.ok), None)
    if args.probe_project is not None and first:
        print(f"first issue: {first.name}: {first.detail}")
    return int(first is not None)


def _probes() -> LaneProbes:
    return LaneProbes()


def _remaining_ms(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining * 1000


@dataclass
class _PageSelection:
    page: Any
    url: str
    deadline: float

    def _timeout(self) -> float:
        if qa_lane_measure.loopback_origin(self.page.url) != qa_lane_measure.loopback_origin(self.url):
            raise ValueError("selection left the lane origin")
        return _remaining_ms(self.deadline)

    def select(self, row: str) -> None:
        selector = f'[data-qa-row={json.dumps(row, ensure_ascii=False)}]'
        self.page.click(selector, no_wait_after=True, timeout=self._timeout())

    def wait_settled(self, deadline: float) -> None:
        self.page.wait_for_load_state("networkidle", timeout=_remaining_ms(deadline))

    def refresh(self) -> None:
        response = self.page.reload(timeout=self._timeout())
        if problem := qa_lane_measure._lane_document_problem(self.url, self.page, response):
            raise ValueError(problem)

    def snapshot(self) -> tuple[str, str]:
        selected = self.page.get_attribute(
            '[data-qa-row][aria-selected="true"]', "data-qa-row", timeout=self._timeout(),
        )
        shown = self.page.get_attribute("[data-qa-detail]", "data-qa-detail", timeout=self._timeout())
        return selected, shown


def _selection_runner(probes: LaneProbes, url: str) -> ProbeRunner:
    def run(_probe: Probe, folder: Path, deadline: float) -> qa_exploration.Observation:
        try:
            with probes.open_page() as page:
                response = page.goto(url, timeout=_remaining_ms(deadline))
                if problem := qa_lane_measure._lane_document_problem(url, page, response):
                    raise ValueError(problem)
                first, second = page.locator("body").evaluate(
                    "body => Array.from(body.querySelectorAll('[data-qa-row]')).slice(0, 2).map(r => r.dataset.qaRow)",
                    timeout=_remaining_ms(deadline),
                )
                if not first or not second or first == second:
                    raise ValueError("selection requires two distinct rows")
                return qa_lane_investigation.drive_selection_rapid_switch(
                    _PageSelection(page, url, deadline), first, second, exploration_dir=folder, deadline=deadline,
                )
        except DeadlineExceeded:
            raise
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError from exc
            raise

    return run


@contextmanager
def _deadline_guard(deadline: float, clock: Callable[[], float]) -> Iterator[None]:
    remaining = deadline - clock()
    if remaining <= 0:
        raise DeadlineExceeded("lane investigation deadline exceeded")
    if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "setitimer"):
        yield
        return
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer, previous_interval = signal.getitimer(signal.ITIMER_REAL)
    started = _REAL_MONOTONIC()

    def _expired(_signum: int, _frame: Any) -> None:
        raise DeadlineExceeded("lane investigation deadline exceeded")

    signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer > 0:
            elapsed = _REAL_MONOTONIC() - started
            signal.setitimer(signal.ITIMER_REAL, max(previous_timer - elapsed, 1e-6), previous_interval)


def _check_deadline(deadline: float, clock: Callable[[], float]) -> None:
    if clock() >= deadline:
        raise DeadlineExceeded("lane investigation deadline exceeded")


def _investigate_lane(
    args: argparse.Namespace,
    qa: QaConfig,
    found: qa_exploration.Config,
    scenarios: tuple[Scenario, ...],
    kind: LaneKind,
    *,
    lane_deadline: float,
    command_deadline: float,
) -> tuple[Investigated | Declined, dict[str, object] | None]:
    def clock() -> float:
        return time.monotonic()

    try:
        with _deadline_guard(command_deadline, clock):
            probes = _probes()
            root = _SCRATCH / check_id(args.lane, "lane")
            handle = baseline = None
            if (root / "fixture.db").is_file():
                _check_deadline(command_deadline, clock)
                handle = qa_fixture_db.claim(root, "fixture.db", lane=args.lane, run_id=args.run)
                owner = ScratchOwner.read(os.getpid(), handle)
                _check_deadline(command_deadline, clock)
                qa_fixture_db.snapshot(handle)
                _check_deadline(command_deadline, clock)
                baseline = qa_fixture_db.aggregate(handle)
            else:
                started = qa_lane_measure._parse_proc_stat_started(Path("/proc/self/stat").read_bytes())
                owner = ScratchOwner(os.getpid(), started, str(root))
            _check_deadline(command_deadline, clock)
            binding = LaneBinding(args.commit, args.run, args.lane, args.attempt, args.runner, owner, "dispatched")
            with tempfile.TemporaryDirectory(dir=_SCRATCH) as scratch:
                artifacts = Path(scratch) / args.lane
                artifacts.mkdir()
                target = LaneTarget(
                    base_url=qa.lane.base_url, handle=handle, artifact_dir=artifacts, env=os.environ, baseline=baseline,
                )
                measurement = qa_lane_measure.measure(
                    binding, target, qa, probes=probes, deadline=command_deadline, clock=clock,
                )
                _check_deadline(command_deadline, clock)
                request = InvestigationRequest(
                    lane_no=args.lane_no, kind=kind, binding=binding, measurement=measurement, qa=qa, exploration=found,
                    scenarios=scenarios, work_dir=args.folder, target=target, url=qa.lane.base_url,
                    requested=qa_lane_investigation.POST_BOOT_PROBES,
                    lane_deadline=lane_deadline, command_deadline=command_deadline,
                )
                runners = {_SELECTION: _selection_runner(probes, request.url)}
                return qa_lane_investigation.investigate(request, runners, clock=clock), measurement.receipt()
    except DeadlineExceeded:
        return Declined("too little lane time for the budget and Hand-over"), None


def _lane_offer(args: argparse.Namespace) -> tuple[Investigated | Declined, dict[str, object] | None]:
    loaded = qa_lane_investigation._read_result(args.folder)
    if isinstance(loaded, Declined):
        reason = "mandatory result not written" if loaded.reason == "no mandatory result" else loaded.reason
        return Declined(reason), None
    result, _ = loaded
    if (
        not isinstance(result, dict) or type(result.get("lane")) is not int
        or result["lane"] != args.lane_no or result.get("run_id") != args.run or result.get("commit") != args.commit
    ):
        return Declined("mandatory result does not match lane"), None
    try:
        request = json.loads(args.request)
        kind = request["kind"]
        live = request["live"]
        found = qa_exploration.config(request["exploration"])
        if kind not in get_args(LaneKind) or found is None or not isinstance(live, list):
            return Declined("malformed request"), None
        fields = ("id", "criterion", "steps", "passes")
        if any(not isinstance(item[key], str) for item in live for key in fields):
            return Declined("malformed request"), None
        scenarios = tuple(_scenario(item) for item in live)
    except (ValueError, KeyError, TypeError, AttributeError):
        return Declined("malformed request"), None
    factory, _ = load_factory_md(Path("factory.md"))
    if factory is None or factory.qa is None or factory.qa.exploration is None:
        return Declined("exploration not enabled"), None
    now_wall = time.time()
    now_mono = time.monotonic()
    remaining = args.deadline_epoch - now_wall
    if not qa_exploration.has_handover_reserve(remaining, found.minutes):
        return Declined("too little lane time for the budget and Hand-over"), None
    lane_deadline = now_mono + remaining
    reserve_deadline = lane_deadline - qa_exploration.HANDOVER_MARGIN_MINUTES * 60
    command_deadline = min(now_mono + found.minutes * 60, reserve_deadline)
    return _investigate_lane(
        args, factory.qa, found, scenarios, kind, lane_deadline=lane_deadline, command_deadline=command_deadline,
    )


def _qa_lane_investigate(args: argparse.Namespace) -> int:
    error = None
    investigation = None
    try:
        outcome, receipt = _lane_offer(args)
        if isinstance(outcome, Declined):
            offer = outcome.reason
        else:
            offer = "offered"
            record = outcome.exploration
            investigation = {
                "actions": outcome.actions,
                "stopped": record.reason if isinstance(record, qa_exploration.Refused) else record.stopped,
                "reset_verified": outcome.reset.verified,
                "artifacts_intact": outcome.artifacts is not None and outcome.artifacts.intact,
            }
    except Exception as exc:
        error = type(exc).__name__
        offer, receipt = f"error: {error}", None
    try:
        folder = args.folder / "exploration"
        folder.mkdir(parents=True, exist_ok=True)
        qa_lane_investigation._write_json(
            folder / "measurement.json",
            {"offer": offer, "receipt": receipt, "error": error, "investigation": investigation},
        )
    except OSError as exc:
        offer = f"error: {type(exc).__name__}"
    print("lane-investigate: " + (offer if offer == "offered" else f"declined: {offer}"))
    return 0


def _qa_project(config: OrchConfig, repo: str) -> Project:
    for project in config.projects:
        if project.repo.lower() == repo.lower():
            return project
    raise ValueError(f"{repo} is not a project in orch.yml")


def _qa_upkeep(args: argparse.Namespace) -> int:
    try:
        queue = open_queue(_db_path(args.db))
        if args.command == "upkeep-request":
            config = _runtime_config(args.orch)
            project = _qa_project(config, args.repo)
            item = verify_upkeep.request_pass(
                queue, project, args.occurrence, lambda: _upkeep_scope(config, project),
                timeout_seconds=resolve_job_timeout(config, project.repo) * 60,
            )
        elif args.command == "upkeep-complete":
            item = verify_upkeep.complete_pass(
                queue, args.pass_id, args.result, args.report, args.correction_pr,
            )
        else:
            item = verify_upkeep.get_pass(queue, args.pass_id)
    except (OSError, RuntimeError, sqlite3.Error, ValueError, WaitError) as exc:
        print(f"orch qa {args.command}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print(json.dumps(asdict(item)))
    return 0


def _upkeep_scope(config: OrchConfig, project: Project) -> tuple[str, str]:
    with LivePollSource(config) as source:
        scope = source.upkeep_scope(project)
        if scope is None:
            raise ValueError(f"{project.repo} factory.md has no qa.verify skill")
        return scope.revision, scope.skill_dir


def _qa_sweep(args: argparse.Namespace) -> int:
    try:
        config = _runtime_config(args.orch)
        project = _qa_project(config, args.repo)
        entry = project.qa_storage
        if entry is None:
            raise ValueError(f"{args.repo} has no projects[].qa_storage in orch.yml")
        cutoff = datetime.now(timezone.utc) - timedelta(days=entry.lifecycle_days)
        old = sweep(S3Storage.from_entry(entry), project.repo, cutoff, dry_run=args.dry_run)
    except (ValueError, StorageError) as exc:
        print(f"orch qa sweep: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    verb = "would delete" if args.dry_run else "deleted"
    for key in old:
        print(f"{verb} {key}")
    name = project.repo.split("/")[-1]
    outcome = "would be deleted" if args.dry_run else "deleted"
    print(f"{len(old)} objects under qa/{name}/ older than {entry.lifecycle_days} days {outcome}")
    return 0


def _qa_runtime(
    path: Path, config: OrchConfig, orch_path: Path | None = None, *, personal_cli: PersonalCliSource | None = None
) -> QaWorker:
    source = LivePollSource(config)
    queue = open_queue(path)
    machines = _machines_config(None, required=False)
    pool = None if machines is None else _device_pool(queue, machines, None, orch=orch_path)
    projects = {project.repo.lower(): project for project in config.projects}
    actions = source.review_actions_by_repo()

    def factory(repo: str) -> FactoryConfig:
        project = projects[repo.lower()]
        if project.factory_ref is None:
            raise ValueError(f"{repo} has no projects[].factory_ref in orch.yml")
        return source._factory_at(project.repo, project.factory_ref)

    def post(repo: str, pr: int, body: str, marker: str) -> str:
        return actions[repo.lower()].post_issue_comment_once(repo, pr, body, marker)

    def storage(repo: str) -> S3Storage:
        entry = projects[repo.lower()].qa_storage
        if entry is None:
            raise ValueError(f"{repo} has no projects[].qa_storage in orch.yml")
        return S3Storage.from_entry(entry)

    linear_key = os.environ.get(config.linear.api_key_env) if config.linear else None
    machines_now = latest_machines(_machines_path(None), machines)
    accounts = db_account_reader(queue, machines_now)
    runners = {
        name: qa_runners.create_for_host(name, machines, accounts)
        for name in QA_RUNNERS
        if name in qa_runners.registered()
    }
    if personal_cli is not None:
        runners[cursor_cloud.RUNNER_NAME] = cursor_cloud.create_for_worker(accounts, personal_cli=personal_cli)
    cursor = runners.get(cursor_cloud.RUNNER_NAME)
    if isinstance(cursor, cursor_cloud.CursorCloudRunner):
        try:
            status = cursor.transport_status()
            line = f"cursor transport={status.transport} state={status.state}"
            if status.first_missing_proof:
                line += f" step={status.first_missing_proof} reason={status.refusal_code}"
        except Exception:
            line = "cursor transport=unknown state=unknown"
        print(f"orch qa-worker: {line}", file=sys.stderr, flush=True)

    def log(line: str) -> None:
        print(f"orch qa-worker: {line}", file=sys.stderr, flush=True)

    return QaWorker(
        queue,
        runners=runners,
        factory=factory,
        base_commit=_qa_base_commit,
        post=post,
        storage=storage,
        head=lambda repo, pr: actions[repo.lower()].pull_head(repo, str(pr)),
        max_cloud_lanes=config.qa.max_cloud_lanes,
        shares_usage_with=config.qa.shares_usage_with,
        serving=serving_accounts_for(runners),
        pool_machines=machines_now,
        recipient_serving=recipient_serving(machines_now),
        log=log,
        gate=WriteGate(queue.connect, config, log, pull_body=lambda repo, number: source.github.pull_body(repo, number)),
        evidence={p.repo.lower(): p.qa_storage for p in config.projects if p.qa_storage},
        linear=HttpLinear(linear_key) if linear_key else None,
        place=(lambda connection, job_id, repo: True) if pool is None else pool.place_qa,
    )


def _qa_base_commit(repo: str, base: str, head: str) -> str:
    clone = worktrees.fetched_clone(worktrees.work_root(None), repo, (head,), worktrees.url_template(None))
    return merge_base(clone, head, f"refs/remotes/origin/{base}")
