"""CLI command for `orch cloud-dev-worker` (CDW-05)."""

from __future__ import annotations

import fcntl
import os
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue

from lib import artifact_store, cloud_bundle, cloud_dev, health, qa_runners
from lib.commands.common import (
    _Parser,
    _db_path,
    _machines_config,
    _machines_path,
    _runtime_config,
)
from lib.factory_md import FactoryConfig
from lib.linear_upload import HttpLinear, LinearClient
from lib.machines_yml import orch_host
from lib.orch_yml import OrchConfig, Project
from lib.poll.errors import FactoryVersionError
from lib.poll_source import LivePollSource
from lib.qa_runners import AccountState
from lib.qa_runners import claude_cloud as _claude_cloud  # noqa: F401
from lib.qa_runners import cursor_cloud as _cursor_cloud  # noqa: F401
from lib.qa_cloud import db_account_reader, latest_machines
from lib.qa_storage import S3Storage, Storage
from lib.queue import Job, SQLiteJobQueue
from lib.wait import open_queue
from lib.write_gate import WriteGate


class _TrackerCommentPoster:
    """Idempotently posts `orch:v1` handoff comments to GitHub or Linear."""

    def __init__(
        self,
        *,
        github_actions: Mapping[str, object],
        linear: LinearClient | None = None,
        tracker_for: Callable[[str], str],
    ) -> None:
        self._github_actions = {k.lower(): v for k, v in github_actions.items()}
        self._linear = linear
        self._tracker_for = tracker_for

    def post_comment(self, job: Job, body: str, *, marker: str) -> str:
        tracker = self._tracker_for(job.request.repo)
        pr_target = cloud_dev.pr_target_from_job(job)
        full_body = f"{body.rstrip()}\n\n{marker}\n" if marker not in body else body
        if tracker == "linear" and pr_target is None:
            if self._linear is None:
                raise RuntimeError(
                    f"linear client not configured for {job.request.repo}#{job.request.ticket_id}"
                )
            issue_uuid = self._linear.issue_id(str(job.request.ticket_id))
            existing = self._linear.find_comment(issue_uuid, marker)
            if existing is not None:
                return str(existing)
            return str(self._linear.comment(issue_uuid, full_body))

        actions = self._github_actions.get(job.request.repo.lower())
        if actions is None:
            raise RuntimeError(f"no GitHub actions client configured for {job.request.repo!r}")
        target_str = pr_target or cloud_dev.issue_target_from_job(job, "github")
        if not target_str.isdigit():
            raise RuntimeError(
                f"invalid GitHub issue/PR target {target_str!r} for {job.request.repo}#{job.request.ticket_id}"
            )
        return str(
            actions.post_issue_comment_once(  # type: ignore[attr-defined]
                job.request.repo, int(target_str), full_body, marker
            )
        )


def _project_context_lookup(
    config: OrchConfig,
    source: LivePollSource,
    *,
    visibility_probe: Callable[[str], artifact_store.ArtifactVisibility] = cloud_dev.repo_visibility,
) -> Callable[[str], cloud_dev.CloudRepoContext | None]:
    projects: dict[str, Project] = {p.repo.lower(): p for p in config.projects}
    vis_cache: dict[str, artifact_store.ArtifactVisibility] = {}
    last: dict[str, FactoryConfig] = {}

    def lookup(repo: str) -> cloud_dev.CloudRepoContext | None:
        project = projects.get(repo.lower())
        if project is None or project.factory_ref is None:
            return None
        try:
            factory, held = source._factory_at(project.repo, project.factory_ref), False
            last[repo.lower()] = factory
        except FactoryVersionError:
            # A held repo starts no new job, and one that runs here may finish.
            if (known := last.get(repo.lower())) is None:
                return None
            factory, held = known, True
        except Exception:
            return None
        key = repo.lower()
        if key not in vis_cache:
            vis_cache[key] = visibility_probe(project.repo)
        return cloud_dev.CloudRepoContext(
            factory=factory,
            visibility=vis_cache[key],
            tracker=factory.tickets,
            held=held,
        )

    return lookup


def _storage_lookup(
    config: OrchConfig,
    *,
    factory: Callable[[object], Storage] = S3Storage.from_entry,
) -> Callable[[str], Storage]:
    projects: dict[str, Project] = {p.repo.lower(): p for p in config.projects}
    cache: dict[str, Storage] = {}

    def lookup(repo: str) -> Storage:
        key = repo.lower()
        if key in cache:
            return cache[key]
        project = projects.get(key)
        if project is None or project.qa_storage is None:
            raise ValueError(f"{repo} has no projects[].qa_storage in orch.yml")
        store = factory(project.qa_storage)
        cache[key] = store
        return store

    return lookup


def _load_runners(queue: SQLiteJobQueue) -> dict[str, qa_runners.Runner]:
    machines = _machines_config(None, required=False)
    machines_now = latest_machines(_machines_path(None), machines)
    read = db_account_reader(queue, machines_now)

    def accounts(names: Sequence[str], project: str | None = None) -> Mapping[str, AccountState]:
        # A forecast refusal is a UsageLimit, which would back this runner off for every repo.
        return read(names)

    return {
        name: qa_runners.create_for_host(name, machines, accounts)
        for name in cloud_dev.CLOUD_DEV_RUNNERS
        if name in qa_runners.registered()
    }


def _build_worker(
    path: Path,
    config: OrchConfig,
    *,
    max_lanes: int,
    log: Callable[[str], None],
) -> cloud_dev.CloudJobWorker:
    queue = open_queue(path)
    source = LivePollSource(config)
    context_fn = _project_context_lookup(config, source)
    storage_fn = _storage_lookup(config)
    runners = _load_runners(queue)
    if not runners:
        raise RuntimeError("no cloud dev runners registered")
    linear_key = os.environ.get(config.linear.api_key_env) if config.linear else None
    linear_client: LinearClient | None = HttpLinear(linear_key) if linear_key else None
    poster = _TrackerCommentPoster(
        github_actions=source.review_actions_by_repo(),
        linear=linear_client,
        tracker_for=lambda repo: (
            ctx.tracker if (ctx := context_fn(repo)) is not None else "github"
        ),
    )

    def publisher_for(tracker: str) -> artifact_store.ArtifactPublisher:
        if tracker == "linear":
            return artifact_store.select_publisher("linear", linear=linear_client)
        return artifact_store.select_publisher(tracker)

    gate = WriteGate(queue.connect, config, log, pull_body=lambda repo, number: source.github.pull_body(repo, number))
    return cloud_dev.CloudJobWorker(
        queue,
        storage=storage_fn,
        runners=runners,
        repo_context=context_fn,
        poster=poster,
        may_write=lambda job: gate.ticket(job.request.repo, job.request.ticket_id, letting_go=True),
        database_fault=gate.database_fault,
        publisher_for=publisher_for,
        supported_actions=("plan", "build", "fix"),
        bundle_finalizer=cloud_bundle.CloudBundleFinalizer(
            ensure_pr=partial(
                cloud_bundle.ensure_github_pr,
                owners={p.repo.lower(): config.factory_owner for p in config.projects
                        if p.shared_repo and config.factory_owner is not None},
            ),
        ),
        shares_usage_with=dict(config.qa.shares_usage_with),
        max_concurrent=max_lanes,
        log=log,
    )


def _cloud_dev_worker(argv: list[str]) -> int:
    parser = _Parser(prog="orch cloud-dev-worker", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--tick-seconds", type=int, default=15)
    parser.add_argument("--max-lanes", type=int, default=cloud_dev.DEFAULT_MAX_CONCURRENT)
    args = parser.parse_args(argv)
    if args.tick_seconds < 1 or args.max_lanes < 1:
        print("orch cloud-dev-worker: --tick-seconds and --max-lanes must be >= 1", file=sys.stderr)
        return 2
    try:
        path = _db_path(args.db)
        config = _runtime_config(args.orch)
        with open(path.with_name(f"{path.name}.cloud-dev-worker.lock"), "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(
                    "orch cloud-dev-worker: another cloud dev worker holds this database",
                    file=sys.stderr,
                )
                return 1
            worker = _build_worker(
                path,
                config,
                max_lanes=args.max_lanes,
                log=lambda msg: print(f"orch cloud-dev-worker: {msg}", file=sys.stderr, flush=True),
            )
            # SimpleQueue.put is reentrant. The supervisor can send SIGTERM twice in a
            # row, and a nested threading.Event.set would deadlock the tick.
            stops: SimpleQueue[int] = SimpleQueue()
            signal.signal(signal.SIGTERM, lambda signum, _frame: stops.put(signum))
            if args.once:
                worker.tick(once=True)
                return 0
            machines = health.load_machines(None)
            with health.Beater(path, health.CLOUD_DEV_WORKER, devices=[orch_host(machines)],
                               store=health.HealthStore(path, devices=health.known_devices(machines))) as beater:
                beater.beat_now()
                while stops.empty():
                    try:
                        worker.tick()
                    except Exception as exc:
                        print(
                            f"orch cloud-dev-worker: tick error: {type(exc).__name__}: {exc}",
                            file=sys.stderr,
                            flush=True,
                        )
                    try:
                        stops.get(timeout=args.tick_seconds)
                    except Empty:
                        continue
                    break
            return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"orch cloud-dev-worker: {exc}", file=sys.stderr)
        return 1
