"""CLI command for `orch cloud-dev-worker` (CDW-05)."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from lib import artifact_store, cloud_dev
from lib.commands.common import _Parser, _db_path, _runtime_config
from lib.factory_md import load_factory_md
from lib.github_actions import TOKEN_VARIABLES
from lib.orch_yml import OrchConfig, Project
from lib.qa_runners import Runner, create_for_host, registered
from lib.qa_storage import S3Storage, Storage
from lib.queue import Job, SQLiteJobQueue


class _GitHubCommentPoster:
    """Posts an `orch:v1` handoff comment to GitHub issue/PR using `gh`."""

    def post_comment(self, job: Job, body: str) -> str:
        detail = json.loads(job.request.detail) if job.request.detail else {}
        target = (
            str(detail["pr_number"])
            if isinstance(detail, dict) and detail.get("pr_number")
            else str(job.request.ticket_id)
        )
        endpoint = f"repos/{job.request.repo}/issues/{target}/comments"
        env = {k: v for k, v in os.environ.items() if k not in TOKEN_VARIABLES}
        proc = subprocess.run(
            ["gh", "api", "-X", "POST", endpoint, "--input", "-"],
            input=json.dumps({"body": body}).encode("utf-8"),
            capture_output=True,
            timeout=60,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gh api POST {endpoint} failed (rc={proc.returncode}): {err}")
        parsed = json.loads(proc.stdout.decode("utf-8"))
        comment_id = parsed.get("id")
        if not comment_id:
            raise RuntimeError(f"gh api POST {endpoint} returned no comment id")
        return str(comment_id)


def _repo_visibility(repo: str) -> artifact_store.ArtifactVisibility:
    env = {k: v for k, v in os.environ.items() if k not in TOKEN_VARIABLES}
    proc = subprocess.run(
        ["gh", "repo", "view", repo, "--json", "isPrivate"],
        capture_output=True,
        timeout=30,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        # Fail safe: default to strict public-repo sanitization if visibility cannot be read.
        return "public"
    try:
        data = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        return "public"
    return "private" if data.get("isPrivate") is True else "public"


def _project_context_lookup(
    config: OrchConfig,
) -> Callable[[str], cloud_dev.CloudRepoContext | None]:
    by_repo: dict[str, Project] = {p.repo.lower(): p for p in config.projects}
    vis_cache: dict[str, artifact_store.ArtifactVisibility] = {}

    def lookup(repo: str) -> cloud_dev.CloudRepoContext | None:
        proj = by_repo.get(repo.lower())
        if proj is None or proj.checkout is None:
            return None
        factory_path = Path(proj.checkout) / "factory.md"
        if not factory_path.is_file():
            return None
        try:
            factory = load_factory_md(factory_path)
        except Exception:
            return None
        key = repo.lower()
        if key not in vis_cache:
            vis_cache[key] = _repo_visibility(proj.repo)
        return cloud_dev.CloudRepoContext(
            factory=factory,
            visibility=vis_cache[key],
            tracker=factory.tickets,
        )

    return lookup


def _load_storage(config: OrchConfig) -> Storage:
    for proj in config.projects:
        if proj.qa_storage is not None:
            return S3Storage.from_env(proj.qa_storage)
    raise RuntimeError("no project in orch.yml configures qa_storage for cloud dev S3 uploads")


def _load_runners() -> dict[str, Runner]:
    # Import built-in runner modules so they register themselves.
    from lib.qa_runners import claude_cloud as _cc  # noqa: F401
    from lib.qa_runners import cursor_cloud as _cur  # noqa: F401

    available: dict[str, Runner] = {}
    for name in cloud_dev.CLOUD_DEV_RUNNERS:
        if name in registered():
            available[name] = create_for_host(name, None)
    return available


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
            queue = SQLiteJobQueue(path, clock=time.time)
            storage = _load_storage(config)
            runners = _load_runners()
            if not runners:
                print("orch cloud-dev-worker: no cloud dev runners registered", file=sys.stderr)
                return 1
            worker = cloud_dev.CloudJobWorker(
                queue,
                storage=storage,
                runners=runners,
                repo_context=_project_context_lookup(config),
                poster=_GitHubCommentPoster(),
                shares_usage_with=dict(config.qa.shares_usage_with),
                max_concurrent=args.max_lanes,
                log=lambda msg: print(msg, file=sys.stderr, flush=True),
            )
            stopping = [False]

            def _stop(_sig: int, _frame: object) -> None:
                stopping[0] = True

            signal.signal(signal.SIGTERM, _stop)
            if args.once:
                worker.tick()
                return 0
            while not stopping[0]:
                worker.tick()
                time.sleep(args.tick_seconds)
            return 0
    except Exception as exc:
        print(f"orch cloud-dev-worker: {exc}", file=sys.stderr)
        return 1
