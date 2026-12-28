"""`orch dashboard snapshot` and `orch dashboard push`.

There is no live server on the box: the box only writes the snapshot and,
when configured, pushes it out. Paths:

  --db   else $ORCH_DB (required)
  --log  else $ORCH_POLL_LOG, else poller.log next to the database
  --out  else $ORCH_DASHBOARD_DIR, else dashboard/ next to the database
  --orch else the orch.yml every program reads (only its dashboard, job_states and
         poll_seconds are used)
  --machines else the machines.yml every program reads, when present
  --evals-dir else $ORCH_STATE_DIR/evals, else ~/.local/state/factory/evals

`snapshot` writes status.json, the Mission Control pages (index.html,
the Floor, inbox.html, backlog.html, tickets.html, ticket.html,
report.html, machine.html, accounts.html), tickets.json (a record per
tracked ticket), inbox.json (a packet per ticket waiting on Max) and evals.json (the newest weekly eval reports in the evals
dir, lib/dashboard_evals.py); `push` sends them all and, over ssh, each
settled QA run's evidence folder (lib/qa_evidence_push.py).
`push --status-only` sends status.json alone (the live pushes `orch poll`
starts on every orch.db change); `--last-cycle EPOCH` is when the poller's
last cycle ended, reported as poll health. `--poll-seconds` (30 or 60) is the
running poller's poll_seconds, which `orch poll` passes so poll health's
`cycle_seconds` and thresholds match the interval it actually sleeps; without
it orch.yml's poll_seconds is used (60 when there is no orch.yml). Each push
snapshot first records the `dashboard` heartbeat in orch.health.db
(lib/health.py, #92), at the writer's publication interval, which the
snapshot also carries as `health.publish_seconds`; a heartbeat that cannot be
written is logged and the push goes on.
"""

from __future__ import annotations

import argparse
import math
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from pathlib import Path

from lib import config_home, health
from lib.dashboard import (
    EVALS,
    BuildCache,
    DashboardError,
    collect_snapshot,
    waiter_argv,
    write_snapshot_pages,
)
from lib.dashboard_config import DashboardConfig, REFRESH_MAX, REFRESH_MIN
from lib.dashboard_evals import collect_weekly
from lib.dashboard_push import NoopTransport, SshTransport, run_push, transport_for
from lib.job_state import JobStateConfig
from lib.orch_yml import POLL_SECONDS, POLL_SECONDS_ALLOWED, OrchConfig, load_orch_yml
from lib.qa_evidence_push import STORE_NAME, push_evidence

ROOT = Path(__file__).resolve().parent.parent


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        raise ValueError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="orch dashboard", add_help=True)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    snapshot = commands.add_parser(
        "snapshot", help="write status.json, the pages, tickets.json, inbox.json and evals.json"
    )
    push = commands.add_parser("push", help="snapshot and push when configured")
    for sub in (snapshot, push):
        sub.add_argument("--db", type=Path)
        sub.add_argument("--log", type=Path)
        sub.add_argument("--out", type=Path)
        sub.add_argument("--orch", type=Path)
        sub.add_argument("--machines", type=Path)
        sub.add_argument("--evals-dir", type=Path)
    snapshot.add_argument("--refresh", type=int)
    push.add_argument("--once", action="store_true")
    push.add_argument("--status-only", action="store_true")
    push.add_argument("--last-cycle", type=_epoch)
    push.add_argument("--poll-seconds", type=int, choices=POLL_SECONDS_ALLOWED)
    return parser


def _epoch(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a Unix time in seconds") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a Unix time in seconds")
    return number


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    prog = f"orch dashboard {args.command}"
    if args.command == "snapshot" and args.refresh is not None and not (
        REFRESH_MIN <= args.refresh <= REFRESH_MAX
    ):
        print(f"{prog}: --refresh must be 15 to 30 seconds", file=sys.stderr)
        return 2
    loaded = load_config(args.orch, prog)
    if loaded is None:
        return 1
    config, job_states, poll_seconds, orch = loaded

    if args.command == "push":
        transport = transport_for(config.push)
        # Unconfigured push never resolves paths, opens the database or writes.
        if not isinstance(transport, NoopTransport) and not _paths_ok(args, prog):
            return 2

        cycle = args.poll_seconds if args.poll_seconds is not None else poll_seconds
        # How often this writer publishes (#92): the push loop's interval, or
        # the poller's schedule (a live push publishes every poll cycle).
        every = config.push.every_minutes
        if not args.once:
            publish = config.push.interval_seconds
        elif every and not config.push.live:
            publish = every * 60
        else:
            publish = cycle

        def snapshot() -> tuple[Path, ...]:
            # The writer's heartbeat goes first, so the snapshot shows it.
            health.beat_once(
                _db(args),
                health.DASHBOARD,
                interval=publish,
                machines=args.machines,
                log=_log,
            )
            paths = _snapshot(
                args,
                config,
                None,
                last_cycle_at=args.last_cycle,
                job_states=job_states,
                poll_seconds=cycle,
                orch=orch,
                publish_seconds=publish,
            )
            # Live pushes send status.json alone; the page polls it.
            return paths[:1] if args.status_only else paths

        return run_push(
            transport=transport,
            snapshot=snapshot,
            interval=config.push.interval_seconds,
            once=args.once,
            sleep=time.sleep,
            log=_log,
            evidence=_evidence(args, transport, orch, config.push.qa_budget_gib),
        )

    if not _paths_ok(args, prog):
        return 2
    try:
        paths = _snapshot(
            args, config, args.refresh, job_states=job_states, poll_seconds=poll_seconds,
            orch=orch,
        )
    except (DashboardError, OSError) as exc:
        print(f"{prog}: {' '.join(str(exc).split())}", file=sys.stderr)
        return 1
    print("wrote " + " ".join(str(path) for path in paths))
    return 0


def _evidence(
    args: argparse.Namespace, transport: object, orch: OrchConfig | None, budget_gib: int | None
) -> Callable[[], None] | None:
    roots = {
        project.repo.lower(): project.qa_storage.evidence_root
        for project in (orch.projects if orch is not None else ())
        if project.qa_storage is not None
    }
    if not isinstance(transport, SshTransport) or args.status_only or not roots:
        return None

    def evidence() -> None:
        connection = sqlite3.connect(f"{_db(args).resolve().as_uri()}?mode=ro", uri=True)
        try:
            push_evidence(
                transport,
                connection=connection,
                roots=roots,
                store=_out(args) / STORE_NAME,
                log=_log,
                budget_bytes=None if budget_gib is None else budget_gib * 1024**3,
            )
        finally:
            connection.close()

    return evidence


def _log(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _paths_ok(args: argparse.Namespace, prog: str) -> bool:
    if args.db is None and not os.environ.get("ORCH_DB"):
        print(f"{prog}: pass --db or set ORCH_DB to the dispatcher database", file=sys.stderr)
        return False
    return True


def load_config(
    path: Path | None, prog: str
) -> tuple[DashboardConfig, JobStateConfig, int, OrchConfig | None] | None:
    orch_path = config_home.orch_yml(path, root=ROOT)
    if path is None and not config_home.present(orch_path):
        return DashboardConfig(), JobStateConfig(), POLL_SECONDS, None
    config, findings = load_orch_yml(orch_path, allow_placeholders=True)
    errors = [item for item in findings if item.severity == "error"]
    if config is None or errors:
        for item in errors or findings:
            print(f"{prog}: {item.format(str(orch_path))}", file=sys.stderr)
        return None
    return config.dashboard, config.job_states, config.poll_seconds, config


def _snapshot(
    args: argparse.Namespace,
    config: DashboardConfig,
    refresh: int | None,
    *,
    last_cycle_at: float | None = None,
    job_states: JobStateConfig | None = None,
    poll_seconds: int = POLL_SECONDS,
    orch: OrchConfig | None = None,
    publish_seconds: float | None = None,
) -> tuple[Path, ...]:
    """Every SNAPSHOT_FILES path, status.json first."""
    snapshot = collect(
        _db(args),
        now=time.time(),
        log=args.log,
        machines=args.machines,
        evals_dir=args.evals_dir,
        refresh_seconds=refresh if refresh is not None else config.refresh_seconds,
        last_cycle_at=last_cycle_at,
        job_states=job_states,
        poll_seconds=poll_seconds,
        orch=orch,
        orch_path=config_home.orch_yml(args.orch, root=ROOT),
        publish_seconds=publish_seconds,
    )
    return write_snapshot_pages(_out(args), snapshot)


def collect(
    db: Path,
    *,
    now: float,
    log: Path | None = None,
    machines: Path | None = None,
    evals_dir: Path | None = None,
    refresh_seconds: int,
    last_cycle_at: float | None = None,
    job_states: JobStateConfig | None = None,
    poll_seconds: int = POLL_SECONDS,
    orch: OrchConfig | None = None,
    orch_path: Path | None = None,
    publish_seconds: float | None = None,
    cache: BuildCache | None = None,
) -> dict:
    """A None path takes the default the module docstring names."""
    snapshot = collect_snapshot(
        db,
        poll_log(db, log),
        now=now,
        uptime=health.read_uptime(),
        machines_path=config_home.machines_yml(machines, root=ROOT),
        refresh_seconds=refresh_seconds,
        last_cycle_at=last_cycle_at,
        job_states=job_states,
        poll_seconds=poll_seconds,
        orch=orch,
        orch_path=orch_path,
        publish_seconds=publish_seconds,
        waiters=waiter_argv(),
        cache=cache,
    )
    state = _env_path("ORCH_STATE_DIR") or Path.home() / ".local/state/factory"
    snapshot[EVALS] = collect_weekly(evals_dir if evals_dir is not None else state / "evals", now)
    return snapshot


def poll_log(db: Path, log: Path | None) -> Path:
    return log or _env_path("ORCH_POLL_LOG") or db.parent / "poller.log"


def _db(args: argparse.Namespace) -> Path:
    return args.db if args.db is not None else Path(os.environ["ORCH_DB"])


def _out(args: argparse.Namespace) -> Path:
    return args.out or _env_path("ORCH_DASHBOARD_DIR") or _db(args).parent / "dashboard"


def _env_path(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None
