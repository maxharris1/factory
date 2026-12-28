"""orch poll handlers."""

from __future__ import annotations

import functools
import os
import signal
import sqlite3
import sys
import time
import types
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from lib import (
    change_classifier,
    config_home,
    design_contract,
    device_wake,
    disk_wake,
    health,
    linear_webhook,
    orch_settings,
    security_scan,
    usage_readings,
    usage_refresh,
    wait_brief,
    watchdog,
    worktrees,
)
from lib.redact import redact
from lib.dashboard_push import CHILD_ENV, LivePusher, PollPusher, Spawn, poll_pusher_for, push_timer_tick
from lib.device_monitor import DeviceMonitor, read_memory
from lib.design_contract import Resolution
from lib.dispatch.cycle_clock import CycleClock
from lib.dispatcher import Dispatcher, PollCycleFailed, PollLoop, ReviewShipper, ShipError
from lib.feeder import Feeder
from lib.grok_delivery import GrokDeliveryError, wake_delivery
from lib.hold import MergeUpdate
from lib.hook_t7 import T7Hook
from lib.hook_t8 import T8Hook
from lib.intake_live import GitHubIntakeClient, LinearIntakeClient
from lib.machines_yml import MachinesConfig
from lib.config_overlay import overlay_enabled
from lib.orch_yml import (
    ChangeClassifierSettings,
    OrchConfig,
    SecurityScanSettings,
    WaitBriefConfig,
    approvals,
    load_orch_yml,
)
from lib.poll_nudge import FinishedReader, NudgeReader
from lib.poll_source import (
    FedPulls,
    GhCacheExpiries,
    IntakeRisks,
    LabelEventsSeen,
    LivePollSource,
    PollSourceError,
    RequiredGlobs,
    poller_http,
)
from lib.qa_proof_placement import measure_host_capabilities
from lib.queue import QueueError, SQLiteJobQueue
from lib.remote import SshTransport
from lib.settings_apply import SettingsWatcher, settings_watcher_for
from lib.state_backup import BackupError, CycleBackup, backup_every, default_backup_path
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
    pr_diff,
    rebase_scope,
    retarget_delta,
    stack_bounds,
)
from lib.wait import WaitError, open_queue
from lib.write_gate import WriteGate
from lib.commands.common import (
    ROOT,
    StopAtBoundary,
    _Parser,
    _db_path,
    _device_pool,
    _exit_on_term,
    _machines_config,
    _machines_path,
    _pidfile_path,
    _poll_lock,
    _retired,
    _runtime_config,
)

if TYPE_CHECKING:
    from lib.dispatch.types import TrackedTicket
    from lib.role_context import KnowledgeSources


class _AfterPoll:
    def __init__(
        self,
        backup: Callable[[], None],
        pusher: PollPusher | None,
        kick: Callable[[], None] | None = None,
        *,
        briefs: Callable[[], None] | None = None,
        security_scans: Callable[[], None] | None = None,
        change_classifications: Callable[[], None] | None = None,
        settings: Callable[[], None] | None = None,
    ) -> None:
        self.backup = backup
        self.settings = settings
        self.pusher = pusher
        self.kick = kick
        self.briefs = briefs
        self.security_scans = security_scans
        self.change_classifications = change_classifications
        self.cycle_clock: CycleClock | None = None

    def __call__(self) -> None:
        with self._step("backup"):
            self.backup()
        if self.settings is not None:
            with self._step("settings"):
                self.settings()
        if self.pusher is not None:
            with self._step("dashboard-push"):
                self.pusher()
        if self.briefs is not None:
            with self._step("wait-briefs"):
                self.briefs()
        if self.security_scans is not None:
            with self._step("security-scans"):
                self.security_scans()
        if self.change_classifications is not None:
            with self._step("change-classifications"):
                self.change_classifications()
        if self.kick is not None:
            with self._step("self-deploy"):
                self.kick()

    def _step(self, name: str) -> AbstractContextManager[None]:
        return nullcontext() if self.cycle_clock is None else self.cycle_clock.step(name)


def _publish_settings(db_path: Path, orch_path: Path | None, machines_path: Path | None) -> None:
    """The settings files this poller reads, for the sandboxed dashboard server."""
    try:
        config_home.publish(db_path, config_home.orch_yml(orch_path, root=ROOT), _machines_path(machines_path))
    except OSError as exc:
        _log_stderr(f"orch poll: settings not copied for the dashboard ({type(exc).__name__}: {exc})")


def _settings_moved(started: tuple[Path, Path], orch_path: Path | None, machines_path: Path | None) -> bool:
    """The files this process started with are no longer the ones to read."""
    if started == (config_home.orch_yml(orch_path, root=ROOT), _machines_path(machines_path)):
        return False
    _log_stderr("orch poll: the settings files moved; stopping to start on the new ones")
    return True


def _record_settings(db_path: Path, orch_path: Path, started_with: str | None) -> None:
    """Report the settings this poller runs on, for lib/orch_settings.py. An
    edit while it was still reading them leaves it unsure which it has."""
    sure = started_with is not None and orch_settings.fingerprint_of(orch_path) == started_with
    if not sure:
        _log_stderr(f"orch poll: {orch_path} changed while the poller was starting; restart it to be sure "
                    "the change is in use")
    try:
        orch_settings.record_loaded(db_path, started_with if sure and started_with else "", time.time())
    except sqlite3.Error as exc:
        _log_stderr(f"orch poll: settings in use not recorded ({type(exc).__name__}: {exc})")


def _merge_kick(dispatcher: Dispatcher, orch_path: Path | None) -> Callable[[], None]:
    from lib import heal, self_deploy

    return self_deploy.MergeKick(
        lambda: dispatcher.merged_this_poll,
        repo=self_deploy.own_repo(ROOT),
        on_error=lambda exc: dispatcher.record_poll_error(
            "self-deploy", "-", f"kick:{type(exc).__name__}"
        ),
        secret_names=heal._webhook(orch_path).secret_names,
    )


def _log_stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _dashboard_pusher(db_path: Path, orch_path: Path | None) -> tuple[PollPusher | None, float]:
    """The poll loop's dashboard push hook (None when push is not set) and
    its push interval in seconds.

    `_runtime` has already validated the file strictly; this reads only its
    dashboard section. Placeholders elsewhere do not matter here.
    """
    config_path = config_home.orch_yml(orch_path, root=ROOT)
    config, findings = load_orch_yml(config_path, allow_placeholders=True)
    if config is None or any(item.severity == "error" for item in findings):
        return None, 0.0
    push = config.dashboard.push
    # How often a push starts while all is well: the dashboard writer's interval.
    every = (push.every_minutes or 0) * 60
    interval = every if every and not push.live else config.poll_seconds

    pusher = poll_pusher_for(
        push,
        db=db_path,
        orch=orch_path,
        environ=os.environ,
        log=_log_stderr,
        poll_seconds=config.poll_seconds,
        record=lambda ok: health.push_result(db_path, ok, interval=interval, log=_log_stderr),
    )
    return pusher, float(interval)


def _wait_brief_kick(
    db_path: Path,
    orch_path: Path | None,
    *,
    environ: Mapping[str, str] = os.environ,
    spawn: Spawn | None = None,
    log: Callable[[str], None] = _log_stderr,
) -> Callable[[], None] | None:
    return _drain_kick(
        "wait-brief", "wait briefs", lambda config: config.wait_brief, wait_brief,
        db_path, orch_path, environ=environ, spawn=spawn, log=log,
    )


def _security_scan_kicker(
    db_path: Path,
    orch_path: Path | None,
    *,
    environ: Mapping[str, str] = os.environ,
    spawn: Spawn | None = None,
    log: Callable[[str], None] = _log_stderr,
) -> Callable[[], None] | None:
    return _drain_kick(
        "security-scan", "security scans", lambda config: config.security_scan, security_scan,
        db_path, orch_path, environ=environ, spawn=spawn, log=log,
    )


def _change_classifier_kicker(
    db_path: Path,
    orch_path: Path | None,
    *,
    environ: Mapping[str, str] = os.environ,
    spawn: Spawn | None = None,
    log: Callable[[str], None] = _log_stderr,
) -> Callable[[], None] | None:
    return _drain_kick(
        "classify", "change classifications", lambda config: config.change_classifier, change_classifier,
        db_path, orch_path, environ=environ, spawn=spawn, log=log,
    )


def _drain_kick(
    command: str,
    label: str,
    section: Callable[[OrchConfig], WaitBriefConfig | SecurityScanSettings | ChangeClassifierSettings | None],
    module: types.ModuleType,
    db_path: Path,
    orch_path: Path | None,
    *,
    environ: Mapping[str, str],
    spawn: Spawn | None,
    log: Callable[[str], None],
) -> Callable[[], None] | None:
    """A kick that spawns `orch <command> drain` while a row is pending.

    The child gets only CHILD_ENV and the section's key, so the poller's
    overlay opt-out travels as --no-local-overlay instead of in its env."""
    config_path = config_home.orch_yml(orch_path, root=ROOT)
    overlay = overlay_enabled(environ)
    config, findings = load_orch_yml(config_path, allow_placeholders=True, overlay=overlay)
    if config is None or any(item.severity == "error" for item in findings):
        return None
    settings = section(config)
    if settings is None or not module.enabled(settings, environ):
        return None
    names = (*CHILD_ENV, settings.api_key_env)
    pusher = PollPusher(
        [sys.executable, str(ROOT / "bin" / "orch"), command, "drain",
         "--db", str(db_path), "--orch", str(config_path), *(() if overlay else ("--no-local-overlay",))],
        {name: environ[name] for name in names if name in environ},
        0,
        **({} if spawn is None else {"spawn": spawn}),
        log=log,
        label=label,
    )

    def kick() -> None:
        try:
            if module.has_pending(db_path):
                pusher()
        except Exception as exc:
            log(f"{label}: {redact(' '.join(str(exc).split()) or type(exc).__name__)}")

    return kick


def _settings_watcher(
    db_path: Path, orch_path: Path | None, machines_path: Path | None
) -> SettingsWatcher | None:
    config_path = config_home.orch_yml(orch_path, root=ROOT)
    config, findings = load_orch_yml(config_path, allow_placeholders=True)
    if config is None or any(item.severity == "error" for item in findings):
        return None

    return settings_watcher_for(
        config.dashboard.settings,
        config.dashboard.push,
        db=db_path,
        orch=orch_path,
        machines=machines_path,
        environ=os.environ,
        log=_log_stderr,
        linear_key_env=config.linear.api_key_env if config.linear else None,
    )


def _nudge_reader(orch_path: Path | None) -> NudgeReader | None:
    """None under an ssh push: the dashboard and its hints live on another host."""
    config, findings = load_orch_yml(config_home.orch_yml(orch_path, root=ROOT),
                                     allow_placeholders=True)
    if config is None or any(item.severity == "error" for item in findings):
        return None
    settings = config.dashboard.settings
    if settings is None or config.dashboard.push.transport == "ssh":
        return None
    return NudgeReader(Path(settings.spool))


def _migrate_usage(path: Path) -> bool:
    if not path.exists():
        raise BackupError(f"database {path} does not exist")
    return usage_readings.migrate(path, lambda: sqlite3.connect(path, timeout=30))


def _runtime(
    db_path: Path | None,
    orch_path: Path | None,
    *,
    create: bool,
    machines_path: Path | None = None,
) -> tuple[Dispatcher, LivePollSource]:
    # init-db makes the database of an install whose settings are not filled in yet.
    config = _runtime_config(orch_path, allow_placeholders=create)
    if not create and not config.trusted_logins:
        raise ValueError("trusted_logins is required for polling")
    if (
        not create
        and any(project.linear_project_ids for project in config.projects)
        and not config.trusted_linear_users
    ):
        raise ValueError("trusted_linear_users is required for Linear polling")
    if (
        config.driver == "grok"
        and config.grok is None
        and any(project.grok_webhook for project in config.projects)
    ):
        raise ValueError("grok webhook env names are required for polling")
    path = _db_path(db_path)
    queue = (
        SQLiteJobQueue(path, clock=time.time)
        if create
        else open_queue(path)
    )
    trusted: dict[str, dict[str, frozenset[str]]] = {
        "github": dict(config.trusted_logins),
        "linear": dict(config.trusted_linear_users),
    }
    if create and not any(trusted.values()):
        trusted["github"]["init-db"] = frozenset({"init-db"})
    delivery = wake_delivery(config)
    t8 = T8Hook()
    source = LivePollSource(
        config,
        risks=None if create else IntakeRisks(path),
        fed_pulls=None if create else FedPulls(path),
        gh_cache=None if create else GhCacheExpiries(path),
        required_globs=None if create else RequiredGlobs(path),
        label_events_seen=None if create else LabelEventsSeen(path),
        github_http=None if create else poller_http(config, os.environ),
    )
    source.write_gate = WriteGate(
        queue.connect, config, lambda line: print(f"orch poll: {line}", file=sys.stderr, flush=True)
    )
    source.owned = source.write_gate.owns
    devices = None
    machines = None
    if not create:
        machines = _machines_config(machines_path, required=False)
        if machines is not None:
            from lib import self_deploy

            transport = SshTransport()
            repo = self_deploy.own_repo(ROOT)
            devices = DeviceMonitor(
                _device_pool(queue, machines, machines_path, orch=orch_path),
                machines,
                transport,
                machines_path=_machines_path(machines_path),
                memory=functools.partial(read_memory, transport),
                sign_ins=functools.partial(usage_refresh.poll_pass, queue, SshTransport(), repo),
                device_wake=functools.partial(device_wake.announce, queue, repo),
                disk_wake=functools.partial(disk_wake.announce, queue, repo),
                capability_rules=source.host_capabilities,
                measure_capabilities=functools.partial(measure_host_capabilities, queue.connect, SshTransport()),
            )
    feeder = None
    if not create and any(project.intake is not None for project in config.projects):
        feeder = _feeder(config, queue, machines, source)
    classify = False if create else change_classifier.enabled(config.change_classifier, os.environ)
    policy_roots: dict[str, Path] = {}
    if classify:
        from lib import self_deploy

        if own := self_deploy.own_repo(ROOT):
            policy_roots[own] = ROOT
    dispatcher = Dispatcher(
        path,
        queue,
        trusted_logins=trusted,
        review_actions=source.review_actions_by_repo(),
        grok_delivery=delivery,
        projects=config.projects,
        hooks=(T7Hook(), t8),
        devices=devices,
        job_states=config.job_states,
        log=lambda line: print(f"orch poll: {line}", file=sys.stderr, flush=True),
        feeder=feeder,
        update_classifier=_classify_update,
        rebase_classifier=_rebase_check,
        approvals=approvals(config),
        refused_harnesses=config.refused_harnesses,
        ci_logs=source.github.failed_run_logs,
        ci_rerun=source.github.rerun_failed_jobs,
        ci_full_rerun=source.github.rerun_workflow_runs,
        ci_base_checks=source.github.base_checks,
        ci_proof_workflow=source.github.proof_workflow,
        ci_dispatch=source.github.dispatch_workflow,
        ci_runs=source.github.run_jobs,
        ci_job_log=source.github.job_log,
        ci_pool=source.github.list_runners,
        hold_carry=_hold_carry,
        qa_diff=_qa_diff,
        qa_targets=_qa_targets,
        qa_feature_map=source.qa_feature_map,
        moved_head=_moved_head_probe,
        stack_bounds=_stack_bounds_probe,
        retarget_delta=_retarget_delta_probe,
        followup_reader=source.github,
        followup_open_tickets=source.open_linear_tickets,
        wait_briefs=False if create else wait_brief.enabled(config.wait_brief, os.environ),
        security_scans=False if create else security_scan.enabled(config.security_scan, os.environ),
        change_classifications=classify,
        pr_diff=_pr_diff,
        policy_roots=policy_roots,
        write_scope=source.write_scope,
        factory_owner=config.factory_owner,
        knowledge=None if create else _knowledge_sources(config, source, path),
    )
    source.error_sink = dispatcher.record_poll_error
    source.warning_sink = lambda line: print(f"orch poll: {line}", file=sys.stderr, flush=True)
    source.github.warning_sink = source.warn
    source.deferral_sink = dispatcher.record_poll_deferral
    source.terminal_sink = dispatcher.record_terminal
    source.linear_inventory_store = dispatcher.followups.linear_inventory_store()
    if config.linear_webhook is not None:
        source.linear_dirty = linear_webhook.LinearDirtyQueue(path)
        source.active_tickets = dispatcher.active_job_tickets
        source.unpolled_tickets = dispatcher.unpolled_linear_tickets
    t8.shipper = ReviewShipper(dispatcher, source)
    return dispatcher, source


runtime = _runtime


def _knowledge_sources(
    config: OrchConfig, source: LivePollSource, path: Path
) -> Callable[[TrackedTicket], KnowledgeSources | None]:
    """Each ticket's project knowledge: claims in the state DB, the derived index beside it, and
    factory.md at the project's factory_ref as trusted guidance for when the index cannot answer."""
    from lib.knowledge_claims import ClaimScope
    from lib.knowledge_sources import document_entries
    from lib.knowledge_store import KnowledgeStore
    from lib.project_identity import ProjectIdentityRegistry, normalize_repo
    from lib.role_context import KnowledgeSources

    registry = ProjectIdentityRegistry.from_orch_config(config)
    store = KnowledgeStore(path)
    index = path.with_suffix(".knowledge.sqlite")
    projects = {normalize_repo(project.repo): project for project in config.projects}

    def sources(ticket: TrackedTicket) -> KnowledgeSources | None:
        project = projects.get(normalize_repo(ticket.repo))
        if project is None or project.factory_ref is None:
            return None
        trusted = source.trusted_factory_text(project)
        if trusted is None:
            return None
        revision, text = trusted
        binding = registry.resolve_binding(project.repo)
        scope = ClaimScope.for_project(binding.project_id, repo_key=binding.repo_key)
        guidance = document_entries(
            binding.normalized_repo, scope, "factory.md", text, revision=revision, ref=project.factory_ref
        )
        return KnowledgeSources(
            index, store, registry, {binding.normalized_repo: revision}, trusted=tuple(guidance)
        )

    return sources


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


def _pr_diff(repo: str, base: str, head: str) -> str:
    clone = worktrees.fetched_clone(
        worktrees.work_root(None), repo, (head,), worktrees.url_template(None)
    )
    return pr_diff(clone, head, f"refs/remotes/origin/{base}")


def _qa_targets(repo: str, head: str, manifests: tuple[str, ...]) -> tuple[Resolution, ...]:
    clone = worktrees.cached_clone(
        worktrees.work_root(None), repo, (head,), worktrees.url_template(None)
    )
    return tuple(design_contract.resolve_at(clone, head, path) for path in manifests)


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
    github = GitHubIntakeClient(
        runner=source._adapter_runner,
        cleared_variables=config.secret_env_names,
        list_pages=source._gh_list,
    )
    github.issue_takers = config.issue_takers
    return Feeder(
        queue,
        config,
        machines,
        github=github,
        linear=linear,
        factory_for=source.factory_context,
        head=lambda: health.checkout_sha(ROOT),
        log=lambda line: print(f"orch poll: {line}", file=sys.stderr, flush=True),
        fan_out=source.fan_out,
        write_scope=source.write_scope,
    )


def _poll(argv: list[str]) -> int:
    parser = _Parser(prog="orch poll", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--pidfile", type=Path)
    args = parser.parse_args(argv)
    watchdog.arm()  # first: nothing started below may inherit systemd's names
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(line_buffering=True)
    try:
        path = _db_path(args.db)
        signal.signal(signal.SIGTERM, _exit_on_term)
        with _poll_lock(path, _pidfile_path(args.pidfile, path)):
            if (retired := _retired()) is not None:
                print(
                    f"orch poll: this host is retired as the orch host ({retired}); not polling",
                    file=sys.stderr,
                )
                return 79
            started = (config_home.orch_yml(args.orch, root=ROOT), _machines_path(args.machines))
            started_with = orch_settings.fingerprint_of(started[0])
            dispatcher, source = _runtime(
                path,
                args.orch,
                create=False,
                machines_path=args.machines,
            )
            try:
                try:
                    if _migrate_usage(path):
                        print(f"orch poll: migrated usage readings in {path} (#772)", file=sys.stderr)
                except (BackupError, OSError, sqlite3.Error) as exc:
                    print(
                        f"orch poll: usage migration not done ({' '.join(str(exc).split())}); "
                        "readings keep the harness-wide shape",
                        file=sys.stderr,
                    )
                _publish_settings(path, args.orch, args.machines)
                pusher, push_seconds = _dashboard_pusher(path, args.orch)
                after_poll = _AfterPoll(
                    CycleBackup(
                        path,
                        default_backup_path(),
                        lambda *error: dispatcher.record_poll_error(*error),
                        every=backup_every(),
                    ),
                    pusher,
                    _merge_kick(dispatcher, args.orch),
                    briefs=_wait_brief_kick(path, args.orch),
                    security_scans=_security_scan_kicker(path, args.orch),
                    change_classifications=_change_classifier_kicker(path, args.orch),
                    settings=lambda: _publish_settings(path, args.orch, args.machines),
                )
                if args.once:
                    PollLoop(dispatcher, source).run(max_polls=1, after_poll=after_poll)
                else:
                    stopper = StopAtBoundary(due=lambda: _settings_moved(started, args.orch, args.machines))
                    loop = PollLoop(
                        dispatcher, source, sleep=stopper.sleep,
                        nudges=_nudge_reader(args.orch), finished=FinishedReader(path),
                    )
                    # dashboard.push.live: watch orch.db for changes between and
                    # during cycles; stopped on the way out, so a stop starts no push.
                    watcher = pusher if isinstance(pusher, LivePusher) else None
                    if watcher is not None:
                        watcher.start()
                    # Heartbeats (#92): the poller's own row and the per-device
                    # SSH reachability probe, each in its own daemon thread.
                    beats = health.poller_beats(path, args.machines, cycle=loop.cycle_state).start()
                    push_timer = (
                        health._Loop("dashboard-push-timer", push_timer_tick(push_seconds),
                                     lambda: pusher.on_timer(push_seconds), block_signals=False)
                        if pusher is not None else None
                    )
                    if push_timer is not None:
                        push_timer.start()
                    settings_watcher = _settings_watcher(path, args.orch, args.machines)
                    if settings_watcher is not None:
                        settings_watcher.start()
                    _record_settings(path, started[0], started_with)
                    signal.signal(signal.SIGTERM, stopper.on_term)
                    try:
                        loop.run(
                            on_error=lambda exc: dispatcher.record_poll_exception(
                                "poll", "-", exc
                            ),
                            after_poll=after_poll,
                        )
                    finally:
                        if settings_watcher is not None:
                            settings_watcher.stop()
                        if push_timer is not None:
                            push_timer.stop()
                        if watcher is not None:
                            watcher.stop()
                        beats.stop()
            finally:
                close = getattr(source, "close", None)
                if callable(close):
                    close()
    except (
        GrokDeliveryError,
        PollCycleFailed,
        PollSourceError,
        QueueError,
        ShipError,
        WaitError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as exc:
        print(f"orch poll: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
