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
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

from lib import health, qa_exploration, qa_fixture_db, qa_lane_investigation, qa_lane_measure, worktrees
from lib import qa_runners, qa_smoke, verify_upkeep
from lib.brief.qa import LaneKind
from lib.factory_md import QA_RUNNERS, FactoryConfig, QaConfig, load_factory_md
from lib.orch_yml import OrchConfig, Project, resolve_job_timeout
from lib.poll_source import LivePollSource
from lib.linear_upload import HttpLinear
from lib.machines_yml import orch_host
from lib.qa_cloud import QaWorker, _scenario, db_account_reader, latest_machines, recipient_serving, serving_accounts_for
from lib.qa_lane_measure import LaneBinding, LaneMeasurement, LaneProbes, LaneTarget, ScratchOwner
from lib.qa_storage import S3Storage, StorageError, check_id, sweep
from lib.queue import QueueError
from lib.update_check import merge_base
from lib.wait import WaitError, open_queue
from lib.commands.common import (
    _Parser, _db_path, _device_pool, _exit_on_term, _machines_config, _machines_path, _runtime_config,
)

_SCRATCH = Path("/tmp")


def _qa_worker(argv: list[str]) -> int:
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
            worker = _qa_runtime(path, config, args.orch)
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
                    for name, task in (("qa-sweep", worker.sweep_bucket), ("qa-stream", worker.stream_activity)):
                        thread = threading.Thread(
                            target=_until_stopped,
                            args=(task, args.tick_seconds, stop),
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
    except (QueueError, WaitError, OSError, sqlite3.Error, ValueError) as exc:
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


def _measure_lane(args: argparse.Namespace, qa: QaConfig) -> tuple[LaneBinding, LaneMeasurement]:
    probes = _probes()
    root = _SCRATCH / check_id(args.lane, "lane")
    handle = baseline = None
    if (root / "fixture.db").is_file():
        handle = qa_fixture_db.claim(root, "fixture.db", lane=args.lane, run_id=args.run)
        owner = ScratchOwner.read(os.getpid(), handle)
        qa_fixture_db.snapshot(handle)
        baseline = qa_fixture_db.aggregate(handle)
    else:
        started = qa_lane_measure._parse_proc_stat_started(Path("/proc/self/stat").read_bytes())
        owner = ScratchOwner(os.getpid(), started, str(root))
    binding = LaneBinding(args.commit, args.run, args.lane, args.attempt, args.runner, owner, "dispatched")
    with tempfile.TemporaryDirectory(dir=_SCRATCH) as scratch:
        artifacts = Path(scratch) / args.lane
        artifacts.mkdir()
        target = LaneTarget(
            base_url=qa.lane.base_url, handle=handle, artifact_dir=artifacts, env=os.environ, baseline=baseline,
        )
        return binding, qa_lane_measure.measure(binding, target, qa, probes=probes)


def _lane_offer(args: argparse.Namespace) -> tuple[str, dict[str, object] | None]:
    loaded = qa_lane_investigation._read_result(args.folder)
    if isinstance(loaded, qa_lane_investigation.Declined):
        reason = "mandatory result not written" if loaded.reason == "no mandatory result" else loaded.reason
        return reason, None
    result, _ = loaded
    if (
        not isinstance(result, dict) or type(result.get("lane")) is not int
        or result["lane"] != args.lane_no or result.get("run_id") != args.run or result.get("commit") != args.commit
    ):
        return "mandatory result does not match lane", None
    try:
        request = json.loads(args.request)
        kind = request["kind"]
        live = request["live"]
        found = qa_exploration.config(request["exploration"])
        if kind not in get_args(LaneKind) or found is None or not isinstance(live, list):
            return "malformed request", None
        fields = ("id", "criterion", "steps", "passes")
        if any(not isinstance(item[key], str) for item in live for key in fields):
            return "malformed request", None
        scenarios = tuple(_scenario(item) for item in live)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "malformed request", None
    factory, _ = load_factory_md(Path("factory.md"))
    if factory is None or factory.qa is None or factory.qa.exploration is None:
        return "exploration not enabled", None
    qa = factory.qa
    binding, measurement = _measure_lane(args, qa)
    offer = qa_lane_measure.gate_exploration(measurement, binding, found, scenarios, qa, kind=kind)
    if isinstance(offer, qa_exploration.Unavailable):
        decision = offer.reason
    elif not qa_exploration.has_handover_reserve(args.deadline_epoch - time.time(), offer.minutes):
        decision = "too little lane time for the budget and Hand-over"
    else:
        decision = "offered"
    return decision, measurement.receipt()


def _qa_lane_investigate(args: argparse.Namespace) -> int:
    error = None
    try:
        offer, receipt = _lane_offer(args)
    except Exception as exc:
        error = type(exc).__name__
        offer, receipt = f"error: {error}", None
    try:
        folder = args.folder / "exploration"
        folder.mkdir(parents=True, exist_ok=True)
        qa_lane_investigation._write_json(
            folder / "measurement.json", {"offer": offer, "receipt": receipt, "error": error},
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


def _qa_runtime(path: Path, config: OrchConfig, orch_path: Path | None = None) -> QaWorker:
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
    runners = {
        name: qa_runners.create_for_host(name, machines, db_account_reader(queue, machines_now))
        for name in QA_RUNNERS
        if name in qa_runners.registered()
    }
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
        recipient_serving=recipient_serving(machines_now),
        log=lambda line: print(f"orch qa-worker: {line}", file=sys.stderr, flush=True),
        evidence={p.repo.lower(): p.qa_storage for p in config.projects if p.qa_storage},
        linear=HttpLinear(linear_key) if linear_key else None,
        place=(lambda connection, job_id, repo: True) if pool is None else pool.place_qa,
    )


def _qa_base_commit(repo: str, base: str, head: str) -> str:
    clone = worktrees.fetched_clone(worktrees.work_root(None), repo, (head,), worktrees.url_template(None))
    return merge_base(clone, head, f"refs/remotes/origin/{base}")
