"""Seed the QA dashboard lane's database in a scratch root, and prove a reset restores it.

    qa_dashboard_reset.py seed      --root R --lane L --run-id ID
    qa_dashboard_reset.py roundtrip --root R --lane L --run-id ID --out DIR
    qa_dashboard_reset.py reset     --root R --lane L --run-id ID

`seed` builds deploy/qa-dashboard-lane.py's seeded state in a missing or empty R,
claims R for (L, ID) and snapshots it. That seed-time snapshot is the only
baseline: `roundtrip` and `reset` never take another, so a dirty database cannot
become the original.

`roundtrip` sets ticket #4's title to `reset-probe-<ID>`, then restores the
baseline. It reads the title through a fresh dashboard collect before the
change, after it and after the restore, and writes DIR/roundtrip.json only when
the three reads show the seeded, probe and seeded titles and every table's
digest after the restore equals its digest before the change:

    {"lane", "run_id", "ticket", "before_title", "probe_title", "after_title",
     "digest_matched": true, "evidence": <lib.qa_fixture_db.evidence record>}

`reset` restores the baseline and checks ticket #4's title the same way.

Exit 0 when verified. Exit 2 when declined before any write: a production path,
`..`, a path in another lane root, a root that is not a fresh directory, a stale
claim or no baseline. Exit 1 when a readback does not match, or when a refusal
arrives after the probe write.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib import dashboard_cli, qa_fixture_db  # noqa: E402
from lib.qa_fixture_db import FixtureRefused, LaneHandle  # noqa: E402
from lib.qa_storage import check_id  # noqa: E402

DB_NAME = "orch.db"
TICKET = "4"
OUTPUT_NAME = "roundtrip.json"


class Mismatch(Exception):
    pass


def seed(root: Path, lane: str, run_id: str, env: Mapping[str, str]) -> LaneHandle:
    for value, what in ((lane, "lane"), (run_id, "run_id")):
        try:
            check_id(value, what)
        except ValueError as exc:
            raise FixtureRefused(f"no isolation: {exc}") from None
    _fresh(root)
    _outside_lanes(root)
    _lane().seed(root, time.time())
    handle = qa_fixture_db.claim(root, DB_NAME, lane=lane, run_id=run_id, env=env)
    qa_fixture_db.snapshot(handle, env=env)
    return handle


def roundtrip(handle: LaneHandle, out: Path, env: Mapping[str, str]) -> dict[str, object]:
    lane = _lane()
    seeded, probe = lane.TITLES[TICKET], f"reset-probe-{handle.run_id}"
    qa_fixture_db.check(handle, env=env)
    if not qa_fixture_db._baseline(handle)[1]:
        raise FixtureRefused(f"no baseline: lane {handle.lane} run {handle.run_id} has no snapshot")
    _outside_lanes(out)
    _expect("before", _title(handle, lane.REPO), seeded)
    before = qa_fixture_db.aggregate(handle, env=env)
    with qa_fixture_db.open_readwrite(handle, env=env) as conn, conn:
        cursor = conn.execute(
            "UPDATE feeder_items SET title = ? WHERE repo = ? AND issue = ?", (probe, lane.REPO.lower(), TICKET)
        )
    try:
        if cursor.rowcount != 1:
            raise Mismatch(f"probe: changed {cursor.rowcount} rows for ticket #{TICKET}, not 1")
        _expect("probe", _title(handle, lane.REPO), probe)
        qa_fixture_db.restore(handle, env=env)
        _expect("after", _title(handle, lane.REPO), seeded)
        after = qa_fixture_db.aggregate(handle, env=env)
        if after != before:
            raise Mismatch(f"digest: tables {sorted(qa_fixture_db.compare(before, after))} differ after the restore")
        record = {
            "lane": handle.lane,
            "run_id": handle.run_id,
            "ticket": f"{lane.REPO}#{TICKET}",
            "before_title": seeded,
            "probe_title": probe,
            "after_title": seeded,
            "digest_matched": True,
            "evidence": qa_fixture_db.evidence(handle, before, after),
        }
        _write_outside_lanes(out, json.dumps(record, indent=2, sort_keys=True) + "\n")
    except FixtureRefused as exc:
        raise Mismatch(f"refused after the probe write: {exc}") from None
    return record


def reset(handle: LaneHandle, env: Mapping[str, str]) -> None:
    lane = _lane()
    qa_fixture_db.restore(handle, env=env)
    _expect("after", _title(handle, lane.REPO), lane.TITLES[TICKET])


def _fresh(root: Path) -> None:
    try:
        if not stat.S_ISDIR(os.lstat(root).st_mode) or os.listdir(root):
            raise FixtureRefused(f"no isolation: {root} is not an empty directory")
    except FileNotFoundError:
        return
    except OSError as exc:
        raise FixtureRefused(f"no isolation: cannot inspect {root}: {exc.strerror}") from None


def _lane():
    spec = importlib.util.spec_from_file_location("qa_dashboard_lane", ROOT / "deploy" / "qa-dashboard-lane.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _title(handle: LaneHandle, repo: str) -> str | None:
    snapshot = dashboard_cli.collect(
        handle.db,
        now=time.time(),
        log=handle.root / "poller.log",
        evals_dir=handle.root / "evals",
        refresh_seconds=15,
    )
    titles = [t["title"] for t in snapshot["tickets"] if (t["repo"], t["ticket_id"]) == (repo, TICKET)]
    return titles[0] if len(titles) == 1 else None


def _expect(step: str, actual: str | None, expected: str) -> None:
    if actual != expected:
        raise Mismatch(f"{step}: ticket #{TICKET} reads {actual!r}, expected {expected!r}")


def _target(raw: str, env: Mapping[str, str]) -> Path:
    if "\x00" in raw or ".." in Path(raw).parts:
        raise FixtureRefused(f"no isolation: {raw!r} holds NUL or a '..' component")
    path = Path(os.path.abspath(raw))
    qa_fixture_db.check_not_production((path,), env)
    return path


def _outside_lanes(directory: Path) -> None:
    real = Path(os.path.realpath(directory))
    for parent in (real, *real.parents):
        if os.path.lexists(parent / qa_fixture_db.MARKER_NAME):
            raise FixtureRefused(f"no isolation: {directory} is inside lane root {parent}")


def _write_outside_lanes(directory: Path, text: str) -> None:
    _outside_lanes(directory)
    directory.mkdir(parents=True, exist_ok=True)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(OUTPUT_NAME, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    with open(fd, "w", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            raise FixtureRefused(f"no isolation: {directory / OUTPUT_NAME} is not a singly linked regular file")
        handle.truncate()
        handle.write(text)


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("seed", "roundtrip", "reset"):
        command = commands.add_parser(name)
        command.add_argument("--root", required=True)
        command.add_argument("--lane", required=True)
        command.add_argument("--run-id", required=True)
        if name == "roundtrip":
            command.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        root = _target(args.root, env)
        if args.command == "seed":
            seed(root, args.lane, args.run_id, env)
            print(f"seeded {root} for lane {args.lane} run {args.run_id}")
            return 0
        handle = LaneHandle(args.lane, args.run_id, root, root / DB_NAME)
        if args.command == "roundtrip":
            out = _target(args.out, env)
            roundtrip(handle, out, env)
            print(f"roundtrip verified: {out / OUTPUT_NAME}")
        else:
            reset(handle, env)
            print(f"reset verified: {root}")
        return 0
    except FixtureRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except Mismatch as exc:
        print(f"mismatch: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
