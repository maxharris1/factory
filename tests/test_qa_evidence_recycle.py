from __future__ import annotations

from contextlib import nullcontext
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import lib.qa_evidence
from lib.orch_yml import QaStorage
from lib.qa_cloud import QaWorker
from lib.qa_evidence import Recycled, record_evidence_dir, recycle, run_dir
from tests.test_dispatcher import setup

REPO = "Acme/Shop"
TICKET = "12"
DAY = 86400.0
NOW = 1_800_000_000.0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = (tmp_path / "evidence").resolve()
    folder.mkdir()
    return folder


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    _dispatcher, queue = setup(tmp_path)
    connection = sqlite3.connect(queue.path)
    yield connection
    connection.close()


def _run(
    db: sqlite3.Connection,
    run_id: str,
    folder: str | Path | None,
    *,
    repo: str = REPO,
    ticket: str = TICKET,
    arm: str = "primary",
    state: str = "reported",
    started_at: float = NOW - DAY,
) -> None:
    db.execute(
        """
        INSERT INTO qa_runs (
            run_id, repo, ticket_id, head, round, scope, runner, arm, job_id,
            state, started_at
        ) VALUES (?, ?, ?, ?, 1, 'full', 'codex', ?, ?, ?, ?)
        """,
        (run_id, repo.lower(), ticket, run_id.ljust(40, "0"), arm, f"job-{run_id}", state, started_at),
    )
    if folder is not None:
        record_evidence_dir(db, run_id, Path(folder))
    db.commit()


def _closed(db: sqlite3.Connection, ticket: str, state: str, at: float, *, repo: str = REPO) -> None:
    db.execute(
        "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)",
        (repo, ticket, state),
    )
    db.execute(
        "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
        "VALUES (?, ?, 'reviewing', ?, ?, 'test')",
        (repo, ticket, state, at),
    )
    db.commit()


def _lane(folder: Path, lane: int, results: dict[str, str], files: list[str]) -> None:
    lane_dir = folder / f"lane-{lane}"
    lane_dir.mkdir(parents=True)
    scenarios = [{"id": sid, "result": result} for sid, result in results.items()]
    (lane_dir / "result.json").write_text(json.dumps({"lane": lane, "scenarios": scenarios}))
    (lane_dir / "manifest.json").write_text("{}")
    for rel in files:
        path = lane_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(rel.encode())


def _remaining(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() or path.is_symlink()
    }


def _snapshot(folder: Path) -> dict[str, tuple[int, int, int]]:
    snap = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            stat = path.lstat()
            snap[path.relative_to(folder).as_posix()] = (stat.st_mode, stat.st_size, stat.st_mtime_ns)
    return snap


SCENARIO_FILES = ["shot.png", "step.jpg", "video.webm", "trace.zip", "console.log", "network.json"]


def _files(*sids: str) -> list[str]:
    return [f"{sid}/{name}" for sid in sids for name in SCENARIO_FILES]


def test_run_dir_is_the_collect_layout(root: Path) -> None:
    assert run_dir(root, REPO, TICKET, "run-1") == root / "Acme" / "Shop" / TICKET / "run-1"


def test_passed_scenario_keeps_screenshots_and_video(db: sqlite3.Connection, root: Path) -> None:
    folder = run_dir(root, REPO, TICKET, "run-1")
    _lane(folder, 1, {"s-a": "verified"}, _files("s-a"))
    _run(db, "run-1", folder)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert _remaining(folder) == {
        "lane-1/result.json",
        "lane-1/manifest.json",
        "lane-1/s-a/shot.png",
        "lane-1/s-a/step.jpg",
        "lane-1/s-a/video.webm",
    }
    prefix = "Acme/Shop/12/run-1/lane-1/s-a/"
    assert sorted(report.deleted) == sorted(prefix + name for name in ("console.log", "network.json", "trace.zip"))
    assert report.skipped == ()


def test_failed_and_needs_human_keep_everything(db: sqlite3.Connection, root: Path) -> None:
    folder = run_dir(root, REPO, TICKET, "run-1")
    results = {"s-f": "failed", "s-h": "needs-human", "s-i": "inconclusive"}
    _lane(folder, 1, results, _files(*results) + ["stray/trace.zip", "lane.log"])
    _run(db, "run-1", folder)
    before = _snapshot(folder)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert report == Recycled(deleted=(), skipped=())
    assert _snapshot(folder) == before


def test_superseded_run_keeps_manifest_and_failed_artifacts(db: sqlite3.Connection, root: Path) -> None:
    old = run_dir(root, REPO, TICKET, "run-1")
    _lane(old, 1, {"s-a": "verified", "s-f": "failed", "s-h": "needs-human"}, _files("s-a", "s-f", "s-h"))
    _lane(old, 2, {"s-b": "verified"}, _files("s-b") + ["lane.log"])
    _run(db, "run-1", old, started_at=NOW - 3 * DAY)
    shootout = run_dir(root, REPO, TICKET, "run-2")
    _lane(shootout, 1, {"s-a": "verified"}, _files("s-a"))
    _run(db, "run-2", shootout, arm="shootout", started_at=NOW - 2 * DAY)
    new = run_dir(root, REPO, TICKET, "run-3")
    _lane(new, 1, {"s-a": "failed"}, _files("s-a"))
    _run(db, "run-3", new, started_at=NOW - DAY)
    new_before = _snapshot(new)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert _remaining(old) == {
        "lane-1/result.json",
        "lane-1/manifest.json",
        "lane-2/result.json",
        "lane-2/manifest.json",
        *(f"lane-1/{rel}" for rel in _files("s-f")),
    }
    assert _remaining(shootout) == {
        "lane-1/result.json",
        "lane-1/manifest.json",
        "lane-1/s-a/shot.png",
        "lane-1/s-a/step.jpg",
        "lane-1/s-a/video.webm",
    }
    assert _snapshot(new) == new_before
    assert report.skipped == ()


def test_running_newer_run_does_not_supersede(db: sqlite3.Connection, root: Path) -> None:
    old = run_dir(root, REPO, TICKET, "run-1")
    _lane(old, 1, {"s-f": "needs-human"}, _files("s-f"))
    _run(db, "run-1", old, started_at=NOW - 3 * DAY)
    _run(db, "run-2", None, state="running", started_at=NOW - DAY)
    before = _snapshot(old)

    recycle(db, root=root, repo=REPO, now=NOW)

    assert _snapshot(old) == before


@pytest.mark.parametrize("state", ["merged", "abandoned"])
@pytest.mark.parametrize("days", [8, 29, 31])
def test_closed_ticket_retention_is_30_days(
    db: sqlite3.Connection, root: Path, state: str, days: int
) -> None:
    folder = run_dir(root, REPO, TICKET, "run-1")
    _lane(folder, 1, {"s-a": "verified", "s-f": "failed"}, _files("s-a", "s-f") + ["lane.log"])
    _lane(folder, 2, {"s-h": "needs-human"}, _files("s-h"))
    _run(db, "run-1", folder, ticket=TICKET)
    _closed(db, TICKET, state, NOW - days * DAY)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    manifests = {
        "lane-1/result.json",
        "lane-1/manifest.json",
        "lane-2/result.json",
        "lane-2/manifest.json",
    }
    if days > 30:
        assert _remaining(folder) == manifests
    else:
        assert _remaining(folder) == manifests | {
            "lane-1/lane.log",
            "lane-1/s-a/shot.png",
            "lane-1/s-a/step.jpg",
            "lane-1/s-a/video.webm",
            *(f"lane-1/{rel}" for rel in _files("s-f")),
            *(f"lane-2/{rel}" for rel in _files("s-h")),
        }
    assert report.skipped == ()


def test_worker_recycle_uses_repo_lifecycle_days(db: sqlite3.Connection, root: Path) -> None:
    other_repo = "Beta/App"
    artifacts = ["s-a/shot.png", "s-a/video.webm", "lane.log"]
    manifests = {"lane-1/result.json", "lane-1/manifest.json"}
    kept_all = manifests | {f"lane-1/{rel}" for rel in artifacts}

    expired_15 = run_dir(root, REPO, "12", "run-15")
    expired_14 = run_dir(root, REPO, "13", "run-14")
    kept_13 = run_dir(root, REPO, "14", "run-13")
    other_15 = run_dir(root, other_repo, "21", "run-other")

    for run_id, folder, repo, ticket, closed_days in (
        ("run-15", expired_15, REPO, "12", 15),
        ("run-14", expired_14, REPO, "13", 14),
        ("run-13", kept_13, REPO, "14", 13),
        ("run-other", other_15, other_repo, "21", 15),
    ):
        _lane(folder, 1, {"s-a": "verified"}, artifacts)
        _run(db, run_id, folder, repo=repo, ticket=ticket)
        _closed(db, ticket, "merged", NOW - closed_days * DAY, repo=repo)

    worker = SimpleNamespace(
        evidence={
            REPO.lower(): QaStorage("bucket", "us-east-1", None, "K", "S", root, lifecycle_days=14),
            other_repo.lower(): QaStorage("bucket", "us-east-1", None, "K", "S", root),
        },
        queue=SimpleNamespace(connect=lambda: nullcontext(db), now=lambda: NOW),
        log=lambda _msg: None,
        _skips_logged=set(),
    )

    QaWorker._recycle(worker)

    assert _remaining(expired_15) == manifests
    assert _remaining(expired_14) == manifests
    assert _remaining(kept_13) == kept_all
    assert _remaining(other_15) == kept_all


@pytest.mark.parametrize("where", ["sibling", "symlink", "dotdot"])
def test_folder_outside_root_is_skipped_and_reported(
    db: sqlite3.Connection, root: Path, tmp_path: Path, where: str
) -> None:
    outside = tmp_path.resolve() / "outside" / "Acme" / "Shop" / TICKET / "run-1"
    _lane(outside, 1, {"s-a": "verified"}, _files("s-a"))
    (tmp_path / "outside" / "private.txt").write_text("private marker")
    inside = run_dir(root, REPO, TICKET, "run-1")
    if where == "sibling":
        folder = str(outside)
    elif where == "symlink":
        inside.parent.mkdir(parents=True)
        inside.symlink_to(outside, target_is_directory=True)
        folder = str(inside)
    else:
        folder = f"{root}/../outside/Acme/Shop/{TICKET}/run-1"
    _run(db, "run-1", folder)
    _closed(db, TICKET, "merged", NOW - 30 * DAY)
    before = _snapshot(tmp_path)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert report.deleted == report.removed == ()
    assert [run_id for run_id, _reason in report.skipped] == ["run-1"]
    assert report.skipped[0][1]
    assert _snapshot(tmp_path) == before


def test_folder_for_another_run_id_is_skipped(db: sqlite3.Connection, root: Path) -> None:
    folder = run_dir(root, REPO, TICKET, "run-9")
    _lane(folder, 1, {"s-a": "verified"}, _files("s-a"))
    _run(db, "run-1", folder)
    before = _snapshot(root)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert [run_id for run_id, _reason in report.skipped] == ["run-1"]
    assert _snapshot(root) == before


def test_symlink_inside_a_run_is_reported_and_left(db: sqlite3.Connection, root: Path, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "trace.zip").write_text("outside trace")
    folder = run_dir(root, REPO, TICKET, "run-1")
    _lane(folder, 1, {"s-a": "verified"}, _files("s-a"))
    (folder / "lane-1" / "s-a" / "link.zip").symlink_to(target / "trace.zip")
    (folder / "lane-1" / "linked").symlink_to(target, target_is_directory=True)
    _run(db, "run-1", folder)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert (folder / "lane-1" / "s-a" / "link.zip").is_symlink()
    assert (folder / "lane-1" / "linked").is_symlink()
    assert (target / "trace.zip").read_text() == "outside trace"
    assert not (folder / "lane-1" / "s-a" / "trace.zip").exists()
    assert sorted(run_id for run_id, _reason in report.skipped) == ["run-1", "run-1"]


def _failed_run(db: sqlite3.Connection, root: Path, run_id: str, ticket: str, started_at: float, size: int) -> Path:
    folder = run_dir(root, REPO, ticket, run_id)
    _lane(folder, 1, {"s-f": "failed"}, [])
    (folder / "lane-1" / "s-f").mkdir()
    (folder / "lane-1" / "s-f" / "video.webm").write_bytes(b"v" * size)
    _run(db, run_id, folder, ticket=ticket, started_at=started_at)
    return folder


def _bytes(folder: Path) -> int:
    return sum(path.lstat().st_size for path in folder.rglob("*") if path.is_file() and not path.is_symlink())


def test_over_budget_deletes_merged_runs_oldest_first(db: sqlite3.Connection, root: Path) -> None:
    open_old = _failed_run(db, root, "o-1", "13", NOW - 9 * DAY, 5000)
    merged = [_failed_run(db, root, f"m-{n}", "12", NOW - (6 - n) * DAY, 1000 * n) for n in (1, 2, 3)]
    open_new = _failed_run(db, root, "o-2", "13", NOW - DAY, 7000)
    _closed(db, "12", "merged", NOW - DAY)
    opened = {folder: _snapshot(folder) for folder in (open_old, open_new)}
    total = sum(_bytes(folder) for folder in [open_old, open_new, *merged])
    budget = total - _bytes(merged[0]) - _bytes(merged[1])

    report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=budget)

    assert report == Recycled(deleted=(), skipped=(), removed=("Acme/Shop/12/m-1", "Acme/Shop/12/m-2"))
    assert [folder.exists() for folder in merged] == [False, False, True]
    assert {folder: _snapshot(folder) for folder in opened} == opened

    report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1)

    assert report == Recycled(deleted=(), skipped=(), removed=("Acme/Shop/12/m-3",))
    assert {folder: _snapshot(folder) for folder in opened} == opened
    assert recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1) == Recycled(deleted=(), skipped=())
    assert db.execute("SELECT COUNT(*) FROM qa_runs WHERE evidence_dir IS NOT NULL").fetchone() == (5,)


@pytest.mark.parametrize("level", ["run", "ticket"])
def test_budget_never_follows_a_link_out(db: sqlite3.Connection, root: Path, tmp_path: Path, level: str) -> None:
    outside = tmp_path.resolve() / "outside"
    _lane(outside / "run-1", 1, {"s-a": "verified"}, _files("s-a"))
    link = run_dir(root, REPO, TICKET, "run-1")
    if level == "run":
        link.parent.mkdir(parents=True)
        link.symlink_to(outside / "run-1", target_is_directory=True)
    else:
        link.parent.parent.mkdir(parents=True)
        link.parent.symlink_to(outside, target_is_directory=True)
    _run(db, "run-1", link, started_at=NOW - 3 * DAY)
    _closed(db, TICKET, "merged", NOW - DAY)
    _failed_run(db, root, "o-1", "13", NOW - DAY, 5000)
    before = _snapshot(outside)

    report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1)

    assert report.deleted == report.removed == ()
    assert [run_id for run_id, _reason in report.skipped] == ["run-1"]
    assert report.skipped[0][1]
    assert _snapshot(outside) == before


def test_missing_run_folder_is_nothing_to_do(db: sqlite3.Connection, root: Path) -> None:
    _run(db, "run-1", run_dir(root, REPO, TICKET, "run-1"))
    _closed(db, TICKET, "merged", NOW - 30 * DAY)

    assert recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1) == Recycled(deleted=(), skipped=())


def _swappable_root(tmp_path: Path) -> tuple[Path, Path, Path]:
    base = tmp_path.resolve()
    root = base / "current" / "evidence"
    for top in ("current", "outside"):
        _lane(run_dir(base / top / "evidence", REPO, TICKET, "run-1"), 1, {"s-1": "verified"}, ["s-1/trace.zip"])
    return base, root, base / "outside"


def _swap_current_for_outside(base: Path) -> None:
    (base / "current").rename(base / "saved")
    (base / "current").symlink_to(base / "outside", target_is_directory=True)


def test_ancestor_swapped_after_checks_does_not_reach_outside(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, root, outside = _swappable_root(tmp_path)
    _run(db, "run-1", run_dir(root, REPO, TICKET, "run-1"))
    outside_before = _snapshot(outside)
    original = lib.qa_evidence._resolve

    def resolve_then_swap(*args: object) -> object:
        parts = original(*args)
        _swap_current_for_outside(base)
        return parts

    monkeypatch.setattr(lib.qa_evidence, "_resolve", resolve_then_swap)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert _snapshot(outside) == outside_before
    assert not (run_dir(base / "saved" / "evidence", REPO, TICKET, "run-1") / "lane-1" / "s-1" / "trace.zip").exists()
    assert report.deleted == ("Acme/Shop/12/run-1/lane-1/s-1/trace.zip",)


def test_ancestor_swapped_before_root_is_opened_skips_every_run(
    db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, root, outside = _swappable_root(tmp_path)
    _run(db, "run-1", run_dir(root, REPO, TICKET, "run-1"))
    outside_before = _snapshot(outside)
    original = os.path.realpath

    def realpath_then_swap(path: object, **kwargs: object) -> str:
        real = original(path, **kwargs)
        if os.fspath(path) == str(root) and not (base / "saved").exists():
            _swap_current_for_outside(base)
        return real

    monkeypatch.setattr(lib.qa_evidence.os.path, "realpath", realpath_then_swap)

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert report.deleted == ()
    assert [run_id for run_id, _reason in report.skipped] == ["run-1"]
    assert "evidence root" in report.skipped[0][1]
    assert _snapshot(outside) == outside_before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_execute_only_ancestor_still_recycles(db: sqlite3.Connection, tmp_path: Path) -> None:
    locked = tmp_path.resolve() / "locked"
    root = locked / "evidence"
    kept = run_dir(root, REPO, TICKET, "run-1")
    _lane(kept, 1, {"s-1": "verified"}, ["s-1/trace.zip"])
    _run(db, "run-1", kept)
    _failed_run(db, root, "m-1", "13", NOW - 3 * DAY, 5000)
    _closed(db, "13", "merged", NOW - DAY)
    locked.chmod(0o111)
    try:
        report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1)
    finally:
        locked.chmod(0o755)

    assert report == Recycled(
        deleted=("Acme/Shop/12/run-1/lane-1/s-1/trace.zip",), skipped=(), removed=("Acme/Shop/13/m-1",)
    )
    assert _remaining(kept) == {"lane-1/result.json", "lane-1/manifest.json"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_partly_removed_run_counts_only_what_is_left(db: sqlite3.Connection, root: Path) -> None:
    older = _failed_run(db, root, "m-1", "12", NOW - 3 * DAY, 10_000)
    newer = _failed_run(db, root, "m-2", "13", NOW - 2 * DAY, 5000)
    _closed(db, "12", "merged", NOW - DAY)
    _closed(db, "13", "merged", NOW - DAY)
    older.parent.chmod(0o500)
    try:
        report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=_bytes(newer))
    finally:
        older.parent.chmod(0o700)

    assert newer.exists()
    assert _bytes(older) == 0
    assert report.removed == ()
    assert [run_id for run_id, _reason in report.skipped] == ["m-1"]
    assert "Permission denied" in report.skipped[0][1]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unremovable_unmeasurable_run_frees_nothing(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    oldest, middle, newest = (
        _failed_run(db, root, f"m-{n}", "12", NOW - (5 - n) * DAY, size)
        for n, size in ((1, 5000), (2, 1000), (3, 5000))
    )
    _closed(db, "12", "merged", NOW - DAY)
    budget = _bytes(oldest)
    real_rmtree = lib.qa_evidence.shutil.rmtree

    def rmtree(path: str, *args: object, **kwargs: object) -> None:
        if path == oldest.name:
            oldest.chmod(0o000)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(lib.qa_evidence.shutil, "rmtree", rmtree)
    try:
        report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=budget)
    finally:
        oldest.chmod(0o700)

    assert report.skipped == (("m-1", "cannot remove evidence folder (Permission denied)"),)
    assert report.removed == ("Acme/Shop/12/m-2", "Acme/Shop/12/m-3")
    assert [middle.exists(), newest.exists()] == [False, False]
    assert _bytes(oldest) <= budget


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unmeasurable_run_is_reported_and_left(db: sqlite3.Connection, root: Path) -> None:
    folder = _failed_run(db, root, "m-1", "12", NOW - 3 * DAY, 1024)
    _closed(db, "12", "merged", NOW - DAY)
    blocked = folder / "blocked"
    blocked.mkdir(mode=0o000)
    try:
        report = recycle(db, root=root, repo=REPO, now=NOW, budget_bytes=1)
    finally:
        blocked.chmod(0o700)

    assert report.removed == ()
    assert report.skipped == (("m-1", "cannot measure evidence folder (Permission denied)"),)
    assert _bytes(folder) > 1024


def test_repeated_scenario_id_leaves_that_lane_alone(db: sqlite3.Connection, root: Path) -> None:
    folder = run_dir(root, REPO, TICKET, "run-1")
    _lane(folder, 1, {"s-1": "failed"}, _files("s-1"))
    scenarios = [{"id": "s-1", "result": "failed"}, {"id": "s-1", "result": "verified"}]
    (folder / "lane-1" / "result.json").write_text(json.dumps({"lane": 1, "scenarios": scenarios}))
    _lane(folder, 2, {"s-2": "verified"}, _files("s-2"))
    _run(db, "run-1", folder)
    lane_1_before = _snapshot(folder / "lane-1")

    report = recycle(db, root=root, repo=REPO, now=NOW)

    assert _snapshot(folder / "lane-1") == lane_1_before
    assert _remaining(folder / "lane-2") == {
        "result.json",
        "manifest.json",
        "s-2/shot.png",
        "s-2/step.jpg",
        "s-2/video.webm",
    }
    assert [run_id for run_id, _reason in report.skipped] == ["run-1"]
    assert "scenario id" in report.skipped[0][1]
    assert "Acme/Shop/12/run-1/lane-1" in report.skipped[0][1]


def test_record_evidence_dir_sets_the_folder_once(db: sqlite3.Connection, root: Path) -> None:
    first = run_dir(root, REPO, TICKET, "run-1")
    _run(db, "run-1", first)
    record_evidence_dir(db, "run-1", root / "elsewhere")

    assert db.execute("SELECT evidence_dir FROM qa_runs WHERE run_id = 'run-1'").fetchall() == [(str(first),)]


def test_run_without_a_folder_is_ignored(db: sqlite3.Connection, root: Path) -> None:
    _run(db, "run-1", None)

    assert recycle(db, root=root, repo=REPO, now=NOW) == Recycled(deleted=(), skipped=())


def test_old_database_gains_the_column(tmp_path: Path) -> None:
    path = tmp_path / "d.db"
    setup(tmp_path)
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE qa_runs DROP COLUMN evidence_dir")
    setup(tmp_path)
    with sqlite3.connect(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(qa_runs)")}
    assert "evidence_dir" in columns


def test_ticket_lower_indexes_serve_recycle_and_sweep_bucket_queries(tmp_path: Path) -> None:
    from lib.dispatch.schema import StateSchema
    from lib.qa_cloud import CLOSED_STATES, OPEN
    from lib.queue import SQLiteJobQueue

    db_path = tmp_path / "orch.db"
    queue = SQLiteJobQueue(db_path, clock=lambda: NOW)
    StateSchema(state_path=db_path, connect=queue.connect).initialize()

    with queue.connect() as connection:
        indexes = {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)",
                ("idx_ticket_state_ticket_lower_repo", "idx_ticket_transitions_ticket_lower_repo"),
            )
        }
        assert set(indexes) == {
            "idx_ticket_state_ticket_lower_repo",
            "idx_ticket_transitions_ticket_lower_repo",
        }
        closed = ", ".join(f"'{state}'" for state in CLOSED_STATES)
        open_lanes = ", ".join(f"'{state}'" for state in OPEN)
        sweep_plan = " | ".join(
            row[3]
            for row in connection.execute(
                f"""
                EXPLAIN QUERY PLAN
                SELECT r.run_id, j.repo FROM qa_runs r JOIN jobs j ON j.id = r.job_id
                WHERE r.repo = ? AND r.bucket_deleted_at IS NULL AND j.state NOT IN ('queued', 'running')
                    AND NOT EXISTS (
                        SELECT 1 FROM qa_lanes l WHERE l.run_id = r.run_id AND l.state IN ({open_lanes})
                    )
                    AND EXISTS (
                        SELECT 1 FROM ticket_state s
                        WHERE lower(s.repo) = r.repo AND s.ticket_id = r.ticket_id
                            AND s.workflow_state IN ({closed})
                    )
                ORDER BY r.started_at, r.rowid LIMIT 5
                """,
                ("acme/app",),
            )
        )
        assert "idx_ticket_state_ticket_lower_repo" in sweep_plan, sweep_plan

        recycle_plan = " | ".join(
            row[3]
            for row in connection.execute(
                f"""
                EXPLAIN QUERY PLAN
                SELECT r.run_id, r.evidence_dir, CASE
                    WHEN EXISTS (
                        SELECT 1 FROM ticket_state s
                        WHERE lower(s.repo) = r.repo AND s.ticket_id = r.ticket_id
                            AND s.workflow_state IN ({closed})
                    ) AND (
                        SELECT max(t.at) FROM ticket_transitions t
                        WHERE lower(t.repo) = r.repo AND t.ticket_id = r.ticket_id
                            AND t.to_state IN ({closed})
                    ) <= :cutoff THEN 'expired'
                    ELSE 'keep' END
                FROM qa_runs r
                WHERE r.repo = :repo AND r.evidence_dir IS NOT NULL
                    AND r.state NOT IN ('queued', 'running')
                ORDER BY r.started_at, r.rowid
                """,
                {"repo": "acme/app", "cutoff": NOW - 30 * DAY},
            )
        )
        assert "idx_ticket_state_ticket_lower_repo" in recycle_plan, recycle_plan
        assert "idx_ticket_transitions_ticket_lower_repo" in recycle_plan, recycle_plan


def test_qa_worker_throttles_idle_recycle_until_interval_or_settle(tmp_path: Path) -> None:
    from lib.qa_cloud import RECYCLE_INTERVAL_SECONDS, QaWorker
    from lib.queue import SQLiteJobQueue

    clock = [1000.0]
    queue = SQLiteJobQueue(tmp_path / "orch.db", clock=lambda: clock[0])
    worker = QaWorker(
        queue=queue,
        factory=lambda repo, ref: None,
        base_commit=lambda repo, ref: "",
        post=lambda repo, ticket, body: "",
        runners={},
        recycle_interval=RECYCLE_INTERVAL_SECONDS,
    )
    calls: list[float] = []
    worker._recycle = lambda: calls.append(clock[0])  # type: ignore[method-assign]

    worker._maybe_recycle()
    assert calls == [1000.0]
    clock[0] = 1000.0 + RECYCLE_INTERVAL_SECONDS - 1.0
    worker._maybe_recycle()
    assert calls == [1000.0]
    clock[0] = 1000.0 + RECYCLE_INTERVAL_SECONDS
    worker._maybe_recycle()
    assert calls == [1000.0, 1000.0 + RECYCLE_INTERVAL_SECONDS]
