"""orch wait and orchestrator handlers."""

from __future__ import annotations

import argparse
import signal
import sqlite3
import sys
import time
from pathlib import Path

from lib import waiter
from lib.wait import WaitError
from lib.commands.common import _Parser, _db_path, _exit_on_term, _quiet_stdout, _retired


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
