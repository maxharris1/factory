"""orch poll handlers."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from lib import health, usage_readings, worktrees
from lib.feeder import Feeder
from lib.hold import MergeUpdate
from lib.intake_live import GitHubIntakeClient, LinearIntakeClient
from lib.machines_yml import MachinesConfig
from lib.orch_yml import OrchConfig
from lib.poll_source import LivePollSource
from lib.queue import SQLiteJobQueue
from lib.state_backup import BackupError
from lib.update_check import (
    HeadDiff,
    MovedHead,
    RebaseScope,
    RetargetDelta,
    UpdateClass,
    classify as classify_update,
    head_diff,
    merge_update,
    moved_head_probe,
    rebase_scope,
    retarget_delta,
    stack_bounds,
)
from lib.commands.common import ROOT


def _migrate_usage(path: Path) -> bool:
    if not path.exists():
        raise BackupError(f"database {path} does not exist")
    return usage_readings.migrate(path, lambda: sqlite3.connect(path, timeout=30))


def _classify_update(
    repo: str, base: str, approved: str, head: str, shared_paths: tuple[str, ...] = ()
) -> UpdateClass:
    """#130: the trivial-update check, on the waiter's bare clone of repo."""
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (approved, head), worktrees.url_template(None)
    )
    return classify_update(
        clone, approved, head, f"refs/remotes/origin/{base}", shared_paths
    )


def _rebase_check(repo: str, base: str, last: str, head: str) -> RebaseScope | None:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (last, head), worktrees.url_template(None)
    )
    return rebase_scope(clone, last, head, f"refs/remotes/origin/{base}")


def _qa_diff(repo: str, base: str, since: str | None, head: str) -> HeadDiff:
    heads = (head,) if since is None else (since, head)
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, heads, worktrees.url_template(None)
    )
    return head_diff(clone, since, head, f"refs/remotes/origin/{base}")


def _hold_carry(repo: str, base: str, approved: str, head: str) -> MergeUpdate:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (approved, head), worktrees.url_template(None)
    )
    return merge_update(clone, approved, head, f"refs/remotes/origin/{base}")


def _moved_head_probe(repo: str, base: str, ok: str, head: str) -> MovedHead:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (ok, head), worktrees.url_template(None)
    )
    return moved_head_probe(clone, f"refs/remotes/origin/{base}", ok, head)


def _stack_bounds_probe(repo: str, old_head: str, parent_heads: tuple[str, ...]) -> str:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (old_head, *parent_heads), worktrees.url_template(None)
    )
    return stack_bounds(clone, old_head, parent_heads)


def _retarget_delta_probe(
    repo: str, base: str, onto_from: str, from_head: str, parent_head: str, head: str
) -> RetargetDelta:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None),
        repo,
        (onto_from, from_head, parent_head, head),
        worktrees.url_template(None),
    )
    return retarget_delta(
        clone, onto_from, from_head, parent_head, head, f"refs/remotes/origin/{base}"
    )


def _feeder(
    config: OrchConfig,
    queue: SQLiteJobQueue,
    machines: MachinesConfig | None,
    source: LivePollSource,
) -> Feeder:
    """The backlog feeder (issue #85) for projects with an orch.yml intake."""
    linear = None
    if config.linear is not None:
        linear = LinearIntakeClient(
            source,
            {
                project_id: project.repo
                for project in config.projects
                for project_id in project.linear_project_ids
            },
        )
    return Feeder(
        queue,
        config,
        machines,
        github=GitHubIntakeClient(
            runner=source._adapter_runner,
            cleared_variables=config.secret_env_names,
            list_pages=source._gh_list,
        ),
        linear=linear,
        factory_for=source.factory_context,
        head=lambda: health.checkout_sha(ROOT),
        log=lambda line: print(f"orch poll: {line}", file=sys.stderr, flush=True),
    )
