"""orch wait and orchestrator handlers."""

from __future__ import annotations

import argparse
import json
import signal
import sqlite3
import sys
import time
from pathlib import Path

from lib import config_home, health, waiter
from lib.device_pool import DevicePool
from lib.orch_yml import approvals, load_approvals, load_orch_yml
from lib.queue import SQLiteJobQueue
from lib.wait import WaitError, open_queue, recipient_for, wait_for_job
from lib.commands.common import (
    ROOT,
    _Parser,
    _db_path,
    _device_pool,
    _exit_on_term,
    _machines_config,
    _quiet_stdout,
    _retired,
)


def _wait(argv: list[str]) -> int:
    if argv and argv[0] == "orchestrator":
        return _wait_orchestrator(argv[1:])
    parser = _Parser(prog="orch wait", add_help=True)
    parser.add_argument("bot")
    parser.add_argument("--db", type=Path)
    parser.add_argument("--machines", type=Path)
    parser.add_argument("--autostart", action="store_true")
    parser.add_argument("--harness-config", type=Path)
    parser.add_argument("--orch", type=Path)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args(argv)
    if not args.autostart and (
        args.harness_config is not None or args.state_dir is not None
    ):
        print("orch wait: --harness-config and --state-dir need --autostart", file=sys.stderr)
        return 2
    try:
        recipient = recipient_for(args.bot)
        harness = (
            waiter.load_harness_command(
                args.harness_config or waiter.default_harness_config(args.bot), args.bot
            )
            if args.autostart
            else None
        )
        queue = open_queue(_db_path(args.db))
        machines = _machines_config(args.machines, required=True)
        assert machines is not None
        pool = _device_pool(queue, machines, args.machines, orch=args.orch)
    except (WaitError, waiter.WaiterError, ValueError) as exc:
        print(f"orch wait: {exc}", file=sys.stderr)
        return 2
    database = _db_path(args.db)
    try:
        # Held for this process's life (the fd is never closed): one
        # autostart waiter per bot, and no plain claim beside it (#80).
        _lock = (
            waiter.hold_waiter_lock(database, args.bot)
            if harness is not None
            else waiter.share_waiter_lock(database, args.bot)
        )
    except (waiter.WaiterError, OSError) as exc:
        print(f"orch wait: {exc}", file=sys.stderr)
        return 2
    if (retired := _retired()) is not None:
        print(
            f"orch wait: this host is retired as the orch host ({retired}); not waiting",
            file=sys.stderr,
        )
        return 79
    # Heartbeats (#92): one waiter row per device this waiter claims on.
    # An autostart waiter marks its rows stopped on exit; a plain wait,
    # which exits by design once it claims, removes them.
    beats = health.Beater(
        database,
        health.WAITER,
        devices=health.waiter_devices(machines, args.bot),
        bot=args.bot,
        on_exit="stop" if harness is not None else "delete",
    )
    if harness is not None:
        with beats:
            return _wait_autostart(args, queue, pool, harness)
    signal.signal(signal.SIGTERM, _exit_on_term)
    try:
        with beats:
            wait_for_job(queue, recipient, sys.stdout, pool=pool, keep_ignored=True)
    except WaitError as exc:
        _quiet_stdout()
        print(f"orch wait: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _wait_orchestrator(argv: list[str]) -> int:
    from lib import orchestrator_pull

    parser = _Parser(prog="orch wait orchestrator", add_help=True)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--claimer", type=str)
    parser.add_argument(
        "--lease-seconds", type=float, default=orchestrator_pull.DEFAULT_LEASE_SECONDS
    )
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--autostart", action="store_true")
    parser.add_argument("--harness-config", type=Path)
    args = parser.parse_args(argv)
    if args.poll_seconds <= 0:
        print("orch wait orchestrator: --poll-seconds must be positive", file=sys.stderr)
        return 2
    if args.harness_config is not None and not args.autostart:
        print("orch wait orchestrator: --harness-config needs --autostart", file=sys.stderr)
        return 2
    try:
        harness = (
            waiter.load_harness_command(
                args.harness_config or waiter.default_harness_config("orchestrator"),
                "orchestrator",
            )
            if args.autostart
            else None
        )
    except waiter.WaiterError as exc:
        print(f"orch wait orchestrator: {exc}", file=sys.stderr)
        return 2
    if (retired := _retired()) is not None:
        print(
            f"orch wait orchestrator: this host is retired as the orch host ({retired}); not waiting",
            file=sys.stderr,
        )
        return 79
    database = _db_path(args.db)
    if harness is not None:
        return _run_orchestrator(args, database, harness)
    signal.signal(signal.SIGTERM, _exit_on_term)
    try:
        orchestrator_pull.wait_for_wake(
            database,
            sys.stdout,
            claimer=args.claimer,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            once=args.once,
            keep_ignored=True,
        )
    except ValueError as exc:
        print(f"orch wait orchestrator: {exc}", file=sys.stderr)
        return 2
    except WaitError as exc:
        _quiet_stdout()
        print(f"orch wait orchestrator: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


def _run_orchestrator(
    args: argparse.Namespace, database: Path, harness: waiter.HarnessCommand
) -> int:
    from lib import orchestrator_pull, orchestrator_runner

    def log(message: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{stamp} orch wait orchestrator: {message}", file=sys.stderr, flush=True)

    stop = waiter.StopFlag()
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop.set)
    try:
        orchestrator_runner.run_wakes(
            database,
            harness.command,
            claimer=args.claimer or orchestrator_pull.default_claimer(),
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            once=args.once,
            stop=stop,
            log=log,
        )
    except ValueError as exc:
        print(f"orch wait orchestrator: {exc}", file=sys.stderr)
        return 2
    except (orchestrator_runner.RunnerError, WaitError, sqlite3.Error) as exc:
        log(str(exc))
        return 1
    return 0


def _orchestrator(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(
            "usage: orch orchestrator (ack | heartbeat | finish) <job-id> --token TOKEN [--db PATH] ...\n"
            "       orch orchestrator stop-action --stop STOP --tickets TICKETS ...",
            file=sys.stderr if not argv else sys.stdout,
        )
        return 0 if argv else 2
    sub, rest = argv[0], argv[1:]
    if sub == "stop-action":
        return _orchestrator_stop_action(rest)
    if sub not in ("ack", "heartbeat", "finish"):
        print(f"orch orchestrator: unknown subcommand {sub!r}", file=sys.stderr)
        return 2
    from lib import orchestrator_pull
    parser = _Parser(prog=f"orch orchestrator {sub}", add_help=True)
    parser.add_argument("job_id")
    parser.add_argument("--token", required=True)
    parser.add_argument("--db", type=Path)
    if sub in ("ack", "heartbeat"):
        parser.add_argument(
            "--lease-seconds", type=float, default=orchestrator_pull.DEFAULT_LEASE_SECONDS
        )
    else:
        parser.add_argument("--result", type=str)
        parser.add_argument("--release", action="store_true")
        parser.add_argument("--harness", type=str)
        parser.add_argument("--repo", type=str, default="")
        parser.add_argument("--tokens-in", type=int)
        parser.add_argument("--tokens-cached", type=int, default=0)
        parser.add_argument("--tokens-out", type=int)
        parser.add_argument("--cost-usd", type=float)
        parser.add_argument("--elapsed-seconds", type=float, default=0.0)
        parser.add_argument("--turns", type=int, default=1)
        parser.add_argument("--exit-code", type=int, default=0)
        parser.add_argument("--exit-reason", type=str, default="done")
    args = parser.parse_args(rest)
    database = _db_path(args.db)
    try:
        if sub == "ack":
            ok = orchestrator_pull.ack_wake(
                database, args.job_id, lease_token=args.token, lease_seconds=args.lease_seconds
            )
        elif sub == "heartbeat":
            ok = orchestrator_pull.heartbeat_wake(
                database, args.job_id, lease_token=args.token, lease_seconds=args.lease_seconds
            )
        else:
            usage = None
            if (
                args.harness is not None
                or args.tokens_in is not None
                or args.tokens_out is not None
                or args.cost_usd is not None
            ):
                usage = orchestrator_pull.OrchestratorUsage(
                    harness=args.harness or "orchestrator",
                    repo=args.repo,
                    tokens_in=args.tokens_in,
                    tokens_cached=args.tokens_cached,
                    tokens_out=args.tokens_out,
                    cost_usd=args.cost_usd,
                    elapsed_seconds=args.elapsed_seconds,
                    turns=args.turns,
                    exit_code=args.exit_code,
                    exit_reason=args.exit_reason,
                )
            ok = orchestrator_pull.finish_wake(
                database,
                args.job_id,
                lease_token=args.token,
                result=args.result,
                release=args.release,
                usage=usage,
            )
    except ValueError as exc:
        print(f"orch orchestrator {sub}: {exc}", file=sys.stderr)
        return 2
    except WaitError as exc:
        print(f"orch orchestrator {sub}: {exc}", file=sys.stderr)
        return 1
    if not ok:
        print(
            f"orch orchestrator {sub}: lease not active or token mismatch for {args.job_id}",
            file=sys.stderr,
        )
        return 1
    return 0


def _orchestrator_stop_action(argv: list[str]) -> int:
    from lib.orchestrate import OrchestrateError, decide_stop_action

    parser = _Parser(prog="orch orchestrator stop-action", add_help=True)
    parser.add_argument("--stop", required=True)
    parser.add_argument("--tickets", required=True)
    parser.add_argument("--retries", type=int, default=0)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--repeat-for", default=None)
    parser.add_argument("--github-app-enabled", action="store_true")
    parser.add_argument("--adds-round", action="store_true")
    parser.add_argument("--survived-replan", action="store_true")
    parser.add_argument("--trusted-sender", action="append", default=[])
    parser.add_argument("--approver-sender", action="append", default=[])
    parser.add_argument("--max-sender", action="append", default=[])
    parser.add_argument("--held-intent", default=None)
    parser.add_argument("--request-origin", default=None)
    parser.add_argument("--held-head", default=None)
    parser.add_argument("--target-head", default=None)
    parser.add_argument("--request-text", default=None)
    args = parser.parse_args(argv)
    try:
        decision = decide_stop_action(
            stop=args.stop,
            tickets=args.tickets,
            retries=args.retries,
            max_retries=args.max_retries,
            repeat_for=args.repeat_for,
            github_app_enabled=args.github_app_enabled,
            adds_round=args.adds_round,
            survived_replan=args.survived_replan,
            trusted_senders=args.trusted_sender,
            approver_senders=args.approver_sender,
            max_senders=args.max_sender,
            held_intent=args.held_intent,
            request_origin=args.request_origin,
            held_head=args.held_head,
            target_head=args.target_head,
            request_text=args.request_text,
        )
    except (OrchestrateError, ValueError) as exc:
        print(f"orch orchestrator stop-action: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(decision.as_dict(), sort_keys=True))
    return 0


def _wait_autostart(
    args: argparse.Namespace,
    queue: SQLiteJobQueue,
    pool: DevicePool,
    harness: waiter.HarnessCommand,
) -> int:
    """Claim, start the bot's harness under `orch job run`, wait again (#80)."""
    orch_path = config_home.orch_yml(args.orch, root=ROOT)
    machines_path = config_home.machines_yml(args.machines, root=ROOT)
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item.message for item in findings if item.severity == "error"]
    note = None
    if config is None or errors:
        config = None
        note = f"{orch_path}: {errors[0] if errors else 'not loaded'}"

    def log(message: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{stamp} orch wait {args.bot}: {message}", file=sys.stderr, flush=True)

    if note is not None:
        log(f"factory.md context is off: {note}")
    if config is not None:
        policy = approvals(config)
    else:
        policy, approval_findings = load_approvals(orch_path)
        if policy is None:
            print(
                f"orch wait: {orch_path}: approval settings: {approval_findings[0].message}",
                file=sys.stderr,
            )
            return 2
    try:
        run = waiter.Waiter(
            bot=args.bot,
            queue=queue,
            pool=pool,
            harness=harness,
            context=waiter.GhContextSource(config, note=note),
            state_dir=args.state_dir or waiter.default_state_dir(args.bot),
            db=_db_path(args.db),
            machines=machines_path,
            log=log,
            approvals=policy,
            drain=waiter.drain_marker(args.bot),
            orch_yml=orch_path,
            home=Path.home(),
            sweep_cleanup=True,
            settings_moved=lambda: (orch_path, machines_path) != (
                config_home.orch_yml(args.orch, root=ROOT), config_home.machines_yml(args.machines, root=ROOT)),
        )
    except (WaitError, waiter.WaiterError) as exc:
        print(f"orch wait: {exc}", file=sys.stderr)
        return 2
    stop = waiter.StopFlag()
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stop.set)
    try:
        return run.serve(stop)
    except WaitError as exc:
        log(str(exc))
        return 1
