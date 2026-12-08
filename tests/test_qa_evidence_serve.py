from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import pytest

from lib.dashboard_pages.qa_evidence import run_page
from lib.qa_evidence import QaFile, QaMissing, QaPage, QaUnavailable, serve_qa
from tests.test_dispatcher import setup
from tests.test_qa_evidence import RUN
from tests.test_qa_evidence_page import LANES, MISSING, PNG, Page, collect_run, expected_links, linked_files
from tests.test_qa_evidence_recycle import _run

MARK = "outside-marker-3097"
SHOT = ("lane-1", "login", "shot.png")
NO_EVIDENCE = "No evidence captured for this run."
PRUNED = "Evidence pruned for this run."
_watching: list[list[object]] = []


def _record(event: str, args: tuple[object, ...]) -> None:
    if _watching and event in ("open", "os.scandir"):
        _watching[-1].append(args[0])


@cache
def _install_hook() -> None:
    sys.addaudithook(_record)


@contextmanager
def opened_paths() -> Iterator[list[object]]:
    _install_hook()
    paths: list[object] = []
    _watching.append(paths)
    try:
        yield paths
    finally:
        _watching.pop()


def _touches_evidence(path: object, root: Path) -> bool:
    shown = os.fsdecode(path) if isinstance(path, (str, bytes)) else None
    return shown is None or not os.path.isabs(shown) or Path(shown).is_relative_to(root)


ROOT = Path(__file__).resolve().parent.parent
_SINGLE_THREADED_FD_CHECK = """
import os, sys, threading
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from lib.qa_evidence import QaFile, QaMissing, QaPage, QaUnavailable, serve_qa

tmp_path, db_path, root = map(Path, sys.argv[2:5])
run_id, *shot = sys.argv[5:]
shot = tuple(shot)
fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"

def open_fds():
    return set(os.listdir(fd_dir))

requests = [
    (db_path, root, run_id, (), QaPage),
    (db_path, root, run_id, shot, QaFile),
    (db_path, root, "run-9", (), QaMissing),
    (db_path, root, run_id, ("lane-1", "login", "absent.png"), QaMissing),
    (tmp_path / "absent.db", root, run_id, (), QaUnavailable),
    (db_path, tmp_path / "gone", run_id, (), QaUnavailable),
]
for *request, variant in requests:
    before = open_fds()
    with serve_qa(*request) as result:
        assert isinstance(result, variant), (request, result)
    after = open_fds()
    assert after == before, (request, after - before, before - after)

before = open_fds()
try:
    with serve_qa(db_path, root, run_id, shot) as result:
        assert isinstance(result, QaFile), result
        raise RuntimeError("caller failed mid-send")
except RuntimeError as exc:
    assert str(exc) == "caller failed mid-send"
else:
    raise AssertionError("expected RuntimeError")
after = open_fds()
assert after == before, (after - before, before - after)
assert threading.active_count() == 1
""".strip()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = (tmp_path / "evidence").resolve()
    folder.mkdir()
    return folder


@pytest.fixture
def db(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    _dispatcher, queue = setup(tmp_path)
    connection = sqlite3.connect(queue.path)
    yield connection
    connection.close()


def _db_path(db: sqlite3.Connection) -> Path:
    return Path(db.execute("PRAGMA database_list").fetchone()[2])


def _row(db: sqlite3.Connection, run_id: str, evidence_dir: str | None, pruned_at: float | None = None) -> None:
    _run(db, run_id, None)
    db.execute(
        "UPDATE qa_runs SET evidence_dir = ?, bucket_deleted_at = ? WHERE run_id = ?",
        (evidence_dir, pruned_at, run_id),
    )
    db.commit()


@pytest.fixture
def present(db: sqlite3.Connection, root: Path) -> Path:
    run = collect_run(root)
    _row(db, RUN, str(run))
    return run


def test_present_page_is_run_page_without_index_html(db: sqlite3.Connection, root: Path, present: Path) -> None:
    with serve_qa(_db_path(db), root, RUN, ()) as result:
        assert isinstance(result, QaPage)
        assert result.html == run_page(present, RUN)
    assert linked_files(Page(result.html), present) == expected_links(LANES)
    assert not list(root.rglob("index.html"))


def test_present_lane_file_streams_its_bytes(db: sqlite3.Connection, root: Path, present: Path) -> None:
    with serve_qa(_db_path(db), root, RUN, SHOT) as result:
        assert isinstance(result, QaFile)
        assert result.size == len(PNG)
        assert result.handle.read() == PNG
    assert result.handle.closed


def _symlink_file(run: Path) -> None:
    shot = run.joinpath(*SHOT)
    shot.unlink()
    shot.symlink_to(run / "lane-1" / "login" / "flow.webm")


UNSERVABLE: dict[str, tuple[Callable[[Path], object], tuple[str, ...]]] = {
    "symlinked file": (_symlink_file, SHOT),
    "hard-linked file": (lambda run: os.link(run.joinpath(*SHOT), run / "lane-1" / "copy.png"), SHOT),
    "fifo": (lambda run: (run.joinpath(*SHOT).unlink(), os.mkfifo(run.joinpath(*SHOT))), SHOT),
    "symlinked middle folder": (
        lambda run: (run / "lane-1" / "alias").symlink_to(run / "lane-1" / "login", target_is_directory=True),
        ("lane-1", "alias", "shot.png"),
    ),
    "absent file": (lambda run: None, ("lane-1", "login", "absent.png")),
    "folder named as the file": (lambda run: None, ("lane-1", "login")),
    "dot dot": (lambda run: None, ("lane-1", "..", "lane-1", "login", "shot.png")),
    "hidden": (lambda run: (run / "lane-1" / ".hidden").write_bytes(PNG), ("lane-1", ".hidden")),
    "empty part": (lambda run: None, ("lane-1", "", "login", "shot.png")),
    "slash in part": (lambda run: None, ("lane-1", "login/shot.png")),
    "backslash in part": (lambda run: None, ("lane-1", "login\\shot.png")),
    "nul in part": (lambda run: None, ("lane-1", "login", "shot.png\x00")),
    "not a lane": (lambda run: (run / "notes").mkdir(), ("notes", "login", "shot.png")),
    "single part": (lambda run: None, ("lane-1",)),
}


@pytest.mark.parametrize("damage, parts", UNSERVABLE.values(), ids=UNSERVABLE.keys())
def test_unservable_lane_file_is_missing(
    db: sqlite3.Connection, root: Path, present: Path, damage: Callable[[Path], object], parts: tuple[str, ...]
) -> None:
    damage(present)

    with serve_qa(_db_path(db), root, RUN, parts) as result:
        assert result == QaMissing("file")


def _another_run_id(tmp_path: Path, root: Path) -> tuple[str, str]:
    run = collect_run(root)
    marked = run.parent.rename(run.parent.with_name(MARK)) / RUN
    return "run-8", str(marked)


def _through_symlink(tmp_path: Path, root: Path) -> tuple[str, str]:
    collect_run(tmp_path / MARK)
    (root / "acme").symlink_to(tmp_path / MARK / "acme", target_is_directory=True)
    return RUN, str(root / "acme" / "shop" / "787" / RUN)


REFUSED: dict[str, Callable[[Path, Path], tuple[str, str]]] = {
    "outside the root": lambda tmp_path, root: (RUN, str(collect_run(tmp_path.resolve() / MARK))),
    "relative": lambda tmp_path, root: (RUN, collect_run(tmp_path / MARK).relative_to(tmp_path).as_posix()),
    "through a symlink": _through_symlink,
    "with dot dot": lambda tmp_path, root: (
        RUN, f"{root}/../{collect_run(tmp_path.resolve() / MARK).relative_to(tmp_path.resolve())}"
    ),
    "wrong depth": lambda tmp_path, root: (RUN, str(collect_run(root / MARK))),
    "another run id": _another_run_id,
}


@pytest.mark.parametrize("place", REFUSED.values(), ids=REFUSED.keys())
def test_refused_evidence_dir_never_opens_it(
    tmp_path: Path, db: sqlite3.Connection, root: Path, place: Callable[[Path, Path], tuple[str, str]]
) -> None:
    run_id, evidence_dir = place(tmp_path, root)
    _row(db, run_id, evidence_dir)

    with opened_paths() as paths:
        with serve_qa(_db_path(db), root, run_id, ()) as page:
            assert isinstance(page, QaPage)
        with serve_qa(_db_path(db), root, run_id, SHOT) as lane:
            assert lane == QaMissing("file")

    shown = Page(page.html)
    assert shown.text.count(MISSING) == 1
    assert shown.links == []
    assert str(tmp_path) not in page.html and str(tmp_path.resolve()) not in page.html
    assert MARK not in page.html and "login" not in shown.text
    assert not [path for path in paths if MARK in os.fsdecode(path if isinstance(path, (str, bytes)) else "")]


@pytest.mark.parametrize("parts", [(), SHOT])
def test_database_unavailable(tmp_path: Path, root: Path, parts: tuple[str, ...]) -> None:
    tableless = tmp_path / "tableless.db"
    with sqlite3.connect(tableless) as connection:
        connection.execute("CREATE TABLE other (x)")
    connection.close()

    for db_path in (tmp_path / "absent.db", tableless):
        with serve_qa(db_path, root, RUN, parts) as result:
            assert result == QaUnavailable("database")


def test_root_unavailable(tmp_path: Path, db: sqlite3.Connection, present: Path) -> None:
    with serve_qa(_db_path(db), tmp_path / "gone", RUN, ()) as result:
        assert result == QaUnavailable("root")


def _linked_root(tmp_path: Path, root: Path) -> Path:
    (tmp_path / "root-link").symlink_to(root, target_is_directory=True)
    return tmp_path / "root-link"


def _under_linked_parent(tmp_path: Path, root: Path) -> Path:
    (tmp_path / "parent-link").symlink_to(root.parent, target_is_directory=True)
    return tmp_path / "parent-link" / root.name


_UNSAFE_ROOTS = {
    "linked": _linked_root,
    "under a linked parent": _under_linked_parent,
    "with dot dot": lambda tmp_path, root: root / ".." / root.name,
    "relative": lambda tmp_path, root: Path(os.path.relpath(root)),
}


@pytest.mark.parametrize("parts", [(), SHOT])
@pytest.mark.parametrize("configured", _UNSAFE_ROOTS.values(), ids=_UNSAFE_ROOTS)
def test_configured_root_is_opened_without_following_links(
    tmp_path: Path,
    db: sqlite3.Connection,
    root: Path,
    present: Path,
    configured: Callable[[Path, Path], Path],
    parts: tuple[str, ...],
) -> None:
    evidence_root = configured(tmp_path, root)

    with opened_paths() as paths, serve_qa(_db_path(db), evidence_root, RUN, parts) as result:
        assert result == QaUnavailable("root")

    walked = [os.fsdecode(path) for path in paths if isinstance(path, (str, bytes)) and not os.path.isabs(path)]
    assert walked == _up_to_first_link(evidence_root)[: len(walked)]
    assert not [path for path in paths if path not in walked and _touches_evidence(path, root)]


def _up_to_first_link(configured: Path) -> list[str]:
    parts = list(configured.parts[1:])
    for depth in range(len(parts)):
        if Path(configured.anchor, *parts[: depth + 1]).is_symlink():
            return parts[: depth + 1]
    return []


def test_lookup_is_read_only(db: sqlite3.Connection, root: Path, present: Path) -> None:
    db_path = _db_path(db)
    before = (db_path.read_bytes(), db_path.stat().st_mtime_ns)

    with serve_qa(db_path, root, RUN, ()) as result:
        assert isinstance(result, QaPage)

    assert (db_path.read_bytes(), db_path.stat().st_mtime_ns) == before


def test_every_variant_releases_its_descriptors(
    tmp_path: Path, db: sqlite3.Connection, root: Path, present: Path
) -> None:
    db_path = _db_path(db)
    db.close()
    result = subprocess.run(
        [sys.executable, "-c", _SINGLE_THREADED_FD_CHECK, str(ROOT), str(tmp_path), str(db_path), str(root), RUN, *SHOT],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


@pytest.mark.parametrize("parts", [(), SHOT])
@pytest.mark.parametrize("pruned, message", [(False, NO_EVIDENCE), (True, PRUNED)], ids=["null", "pruned"])
def test_run_status_pages(
    tmp_path: Path, db: sqlite3.Connection, root: Path, parts: tuple[str, ...], pruned: bool, message: str
) -> None:
    run = collect_run(root)
    _row(db, RUN, str(run) if pruned else None, 1.0 if pruned else None)

    with opened_paths() as paths, serve_qa(_db_path(db), root, RUN, parts) as result:
        assert isinstance(result, QaPage)

    page = Page(result.html)
    assert page.body_text == message
    assert MISSING not in page.text
    assert not {"img", "video", "a"} & set(page.tags)
    assert str(tmp_path) not in result.html and str(root) not in result.html
    assert not [path for path in paths if _touches_evidence(path, root)]


@pytest.mark.parametrize("parts", [(), SHOT])
def test_unknown_run_is_missing_run(db: sqlite3.Connection, root: Path, present: Path, parts: tuple[str, ...]) -> None:
    with opened_paths() as paths, serve_qa(_db_path(db), root, "run-9", parts) as result:
        assert result == QaMissing("run")

    assert not [path for path in paths if _touches_evidence(path, root)]


@pytest.mark.parametrize("run_id", ["..", "a/b", "", "x" * 65])
def test_malformed_run_id_is_missing_run(tmp_path: Path, root: Path, run_id: str) -> None:
    with serve_qa(tmp_path / "absent.db", root, run_id, ()) as result:
        assert result == QaMissing("run")
