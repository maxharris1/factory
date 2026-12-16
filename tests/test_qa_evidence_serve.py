from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path

import pytest

from lib.dashboard_pages.qa_evidence import RunContext, missing_page, run_page
from lib.qa_evidence import (
    MANIFEST_CAP,
    MANIFEST_NAME,
    QaFile,
    QaMissing,
    QaPage,
    QaUnavailable,
    collect,
    confined_file_size,
    open_lane_dir,
    open_run_evidence,
    read_confined_json,
    serve_qa,
)
from tests.test_dispatcher import setup
from lib.qa_storage import BUNDLE_NAME, RESULT_NAME, lane_prefix
from tests.test_qa_evidence import REPO, RUN, TICKET, FakeStorage, _bundle, _file
from tests.test_qa_evidence_page import (
    LANES,
    MISSING,
    PNG,
    Page,
    collect_run,
    expected_links,
    linked_files,
    strip_to_manifests,
)
from tests.test_qa_evidence_recycle import _run

MARK = "outside-marker-3097"
SHOT = ("lane-1", "login", "shot.png")
NO_EVIDENCE = "No evidence captured for this run."
PENDING = "QA is still running; no files yet."
PRUNED = "Evidence pruned for this run."
MANIFESTS_ONLY = "Only manifests remain for this run."
UNSUPPORTED = "Evidence for this run is stored in a layout this page does not open."
TICKET_HREF = f"/ticket.html#t=acme%2Fshop%2312&qa={RUN}"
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


def _row(
    db: sqlite3.Connection, run_id: str, evidence_dir: str | None, pruned_at: float | None = None,
    state: str = "reported",
) -> None:
    _run(db, run_id, None, state=state)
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
        assert result.html == run_page(present, RUN, RunContext("acme/shop", "12", 1, "reported", None))
    assert Page(result.html).links.count(("a", TICKET_HREF)) == 1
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
    assert UNSUPPORTED in shown.text and MISSING not in shown.text
    assert f"Run {run_id}" in shown.text.replace("  ", " ")
    assert [tag for tag, link in shown.links if not link.startswith("/ticket.html#t=")] == []
    assert str(tmp_path) not in page.html and str(tmp_path.resolve()) not in page.html
    assert MARK not in page.html and "login" not in shown.text
    assert not [path for path in paths if MARK in os.fsdecode(path if isinstance(path, (str, bytes)) else "")]


def test_flat_legacy_folder_keeps_the_run_and_names_the_unsupported_layout(
    tmp_path: Path, db: sqlite3.Connection, root: Path
) -> None:
    legacy = collect_run(root / "nested").rename(root / RUN)
    assert legacy.joinpath(*SHOT).is_file()
    _row(db, RUN, str(legacy))

    with serve_qa(_db_path(db), root, RUN, ()) as result:
        assert isinstance(result, QaPage)
    with serve_qa(_db_path(db), root, RUN, SHOT) as lane:
        assert lane == QaMissing("file")

    page = Page(result.html)
    assert "QA run r1 \u00b7 REPORTED on acme/shop#12" in page.text
    assert UNSUPPORTED in page.text and MISSING not in page.text
    assert page.links == [("a", TICKET_HREF)]
    assert str(tmp_path) not in result.html and "login" not in page.text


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


STATUS_CASES = {
    "queued": ("queued", False, PENDING),
    "running": ("running", False, PENDING),
    "finished without evidence": ("reported", False, NO_EVIDENCE),
    "cancelled without evidence": ("cancelled", False, NO_EVIDENCE),
    "bucket deleted without a folder": ("reported", True, NO_EVIDENCE),
}


@pytest.mark.parametrize("parts", [(), SHOT])
@pytest.mark.parametrize("state, pruned, message", STATUS_CASES.values(), ids=STATUS_CASES)
def test_run_status_pages(
    tmp_path: Path, db: sqlite3.Connection, root: Path, parts: tuple[str, ...],
    state: str, pruned: bool, message: str,
) -> None:
    collect_run(root)
    _row(db, RUN, None, 1.0 if pruned else None, state=state)

    with opened_paths() as paths, serve_qa(_db_path(db), root, RUN, parts) as result:
        assert isinstance(result, QaPage)

    page = Page(result.html)
    assert f"QA run r1 \u00b7 {state.upper()} on acme/shop#12" in page.text
    assert message in page.text and f"Run {RUN}" in page.text.replace("  ", " ")
    assert MISSING not in page.text
    assert not {"img", "video"} & set(page.tags)
    assert page.links == [("a", TICKET_HREF)]
    assert "manifest" not in result.html and "login" not in page.text
    assert str(tmp_path) not in result.html and str(root) not in result.html
    assert not [path for path in paths if _touches_evidence(path, root)]


AFTER_SHOT = ("lane-1", "s-1", "after-screenshot.png")


def _closed_ticket_run(root: Path) -> Path:
    result = {"run_id": RUN, "lane": 1, "commit": "c0ffee", "status": "pass", "scenarios": [{"id": "s-1", "result": "pass"}]}
    prefix = lane_prefix(REPO, RUN, 1)
    storage = FakeStorage({
        prefix + RESULT_NAME: json.dumps(result).encode(),
        prefix + BUNDLE_NAME: _bundle(_file("s-1/after-screenshot.png", PNG), _file("pass-test-output.txt", b"ok\n")),
    })
    assert collect(RUN, 1, storage=storage, repo=REPO, ticket=TICKET, root=root) is not None
    return root / "acme" / "shop" / TICKET / RUN


def test_bucket_deleted_run_with_its_local_folder_is_served(db: sqlite3.Connection, root: Path) -> None:
    run = _closed_ticket_run(root)
    assert {"lane-1/result.json", "lane-1/manifest.json"} <= {p.relative_to(run).as_posix() for p in run.rglob("*")}
    _row(db, RUN, str(run), pruned_at=1.0)
    db.execute("UPDATE qa_runs SET result = 'PASS' WHERE run_id = ?", (RUN,))
    db.commit()

    with serve_qa(_db_path(db), root, RUN, ()) as page:
        assert isinstance(page, QaPage)
    with serve_qa(_db_path(db), root, RUN, AFTER_SHOT) as shot:
        assert isinstance(shot, QaFile)
        assert shot.handle.read() == PNG

    assert ("img", "lane-1/s-1/after-screenshot.png") in linked_files(Page(page.html), run)
    assert PRUNED not in page.html


LOCAL_SHAPES: dict[str, tuple[str, Callable[[Path], object], str]] = {
    "manifests only": ("reported", strip_to_manifests, MANIFESTS_ONLY),
    "cancelled, folder gone": ("cancelled", shutil.rmtree, NO_EVIDENCE),
    "cancelled, empty folder": ("cancelled", lambda run: [shutil.rmtree(lane) for lane in list(run.iterdir())], NO_EVIDENCE),
    "reported, folder gone": ("reported", shutil.rmtree, PRUNED),
    "reported, empty folder": ("reported", lambda run: [shutil.rmtree(lane) for lane in list(run.iterdir())], PRUNED),
    "manifests beside a symlinked shot": (
        "reported",
        lambda run: (strip_to_manifests(run), (run / "lane-1" / "shot.png").symlink_to(run / "lane-1" / RESULT_NAME)),
        MANIFESTS_ONLY,
    ),
}


@pytest.mark.parametrize("parts", [(), SHOT])
@pytest.mark.parametrize("state, shape, message", LOCAL_SHAPES.values(), ids=LOCAL_SHAPES)
def test_bucket_deleted_run_notice_follows_the_local_folder(
    db: sqlite3.Connection, root: Path, parts: tuple[str, ...],
    state: str, shape: Callable[[Path], object], message: str,
) -> None:
    run = collect_run(root)
    shape(run)
    _row(db, RUN, str(run), pruned_at=1.0, state=state)

    with serve_qa(_db_path(db), root, RUN, parts) as result:
        assert isinstance(result, QaPage)

    page = Page(result.html)
    assert [line for line in (PRUNED, MANIFESTS_ONLY, NO_EVIDENCE) if line in page.text] == [message]
    assert not {"img", "video"} & set(page.tags)


@pytest.mark.parametrize("pruned_at", [None, 1.0])
@pytest.mark.parametrize("name", [RESULT_NAME, MANIFEST_NAME])
def test_manifests_left_after_recycle_still_stream(
    db: sqlite3.Connection, root: Path, name: str, pruned_at: float | None,
) -> None:
    run = collect_run(root)
    strip_to_manifests(run)
    _row(db, RUN, str(run), pruned_at=pruned_at)

    with serve_qa(_db_path(db), root, RUN, ()) as page:
        assert isinstance(page, QaPage)
    with serve_qa(_db_path(db), root, RUN, ("lane-1", name)) as lane:
        assert isinstance(lane, QaFile)
        assert lane.handle.read() == (run / "lane-1" / name).read_bytes()

    assert MANIFESTS_ONLY in Page(page.html).text


def test_retained_run_with_a_missing_file(db: sqlite3.Connection, root: Path, present: Path) -> None:
    present.joinpath(*SHOT).unlink()

    with serve_qa(_db_path(db), root, RUN, ()) as result:
        assert isinstance(result, QaPage)
    with serve_qa(_db_path(db), root, RUN, SHOT) as lane:
        assert lane == QaMissing("file")

    page = Page(result.html)
    assert "QA run r1 \u00b7 REPORTED on acme/shop#12" in page.text
    assert f"login/shot.png: {MISSING}" in page.text
    assert page.text.count(MISSING) == 1
    assert ("a", TICKET_HREF) in page.links


def test_unknown_run_page_names_the_id_without_links() -> None:
    page = Page(missing_page("<run-9>"))

    assert "QA run <run-9>" in page.text
    assert "it may predate the current database" in page.text
    assert page.links == []
    assert "<run-9>" not in missing_page("<run-9>")


@pytest.mark.parametrize("parts", [(), SHOT])
def test_unknown_run_is_missing_run(db: sqlite3.Connection, root: Path, present: Path, parts: tuple[str, ...]) -> None:
    with opened_paths() as paths, serve_qa(_db_path(db), root, "run-9", parts) as result:
        assert result == QaMissing("run")

    assert not [path for path in paths if _touches_evidence(path, root)]


@pytest.mark.parametrize("run_id", ["..", "a/b", "", "x" * 65])
def test_malformed_run_id_is_missing_run(tmp_path: Path, root: Path, run_id: str) -> None:
    with serve_qa(tmp_path / "absent.db", root, run_id, ()) as result:
        assert result == QaMissing("run")


def _flat_run(root: Path) -> Path:
    flat = root / RUN
    shutil.copytree(collect_run(root / "nested"), flat)
    return flat


@pytest.mark.parametrize("layout", ["nested", "flat"])
def test_run_evidence_reads_manifest_and_sizes_in_both_layouts(root: Path, layout: str) -> None:
    if layout == "nested":
        run, evidence_dir = (folder := collect_run(root)), str(folder)
    else:
        run, evidence_dir = _flat_run(root), None

    with open_run_evidence(root, RUN, evidence_dir) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
        manifest = read_confined_json(lane_fd, MANIFEST_NAME)
        size = confined_file_size(run_fd, SHOT)

    assert manifest == json.loads((run / "lane-1" / MANIFEST_NAME).read_text())
    assert manifest["run_id"] == RUN and manifest["lane"] == 1
    assert size == run.joinpath(*SHOT).stat().st_size


@pytest.mark.parametrize("lane_no", [0, -1, 99, True, "1"])
def test_missing_lane_is_none(root: Path, lane_no: object) -> None:
    with open_run_evidence(root, RUN, str(collect_run(root))) as run_fd, open_lane_dir(run_fd, lane_no) as lane_fd:
        assert lane_fd is None


def _closed(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return True
    return False


def test_run_and_lane_descriptors_close_when_their_blocks_exit(root: Path) -> None:
    with open_run_evidence(root, RUN, str(collect_run(root))) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
        assert run_fd is not None and lane_fd is not None
        assert not _closed(run_fd) and not _closed(lane_fd)

    assert _closed(run_fd) and _closed(lane_fd)


def test_run_and_lane_descriptors_close_when_their_blocks_raise(root: Path) -> None:
    held: list[int] = []
    with pytest.raises(LookupError):
        with open_run_evidence(root, RUN, str(collect_run(root))) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
            held += [run_fd, lane_fd]
            raise LookupError

    assert len(held) == 2 and all(_closed(fd) for fd in held)


@pytest.mark.parametrize("place", REFUSED.values(), ids=REFUSED.keys())
def test_refused_evidence_dir_fails_closed_without_flat_fallback(
    tmp_path: Path, root: Path, place: Callable[[Path, Path], tuple[str, str]]
) -> None:
    run_id, evidence_dir = place(tmp_path, root)
    (root / run_id).mkdir(exist_ok=True)

    with opened_paths() as paths:
        with open_run_evidence(root, run_id, evidence_dir) as run_fd:
            assert run_fd is None

    assert not [path for path in paths if MARK in os.fsdecode(path if isinstance(path, (str, bytes)) else "")]


def test_flat_fallback_refuses_a_symlinked_run_folder(tmp_path: Path, root: Path) -> None:
    (root / RUN).symlink_to(collect_run(tmp_path / MARK), target_is_directory=True)

    with open_run_evidence(root, RUN) as run_fd:
        assert run_fd is None


@pytest.mark.parametrize("run_id", ["..", "../run-7", ""])
def test_malformed_run_id_opens_nothing(root: Path, run_id: str) -> None:
    with open_run_evidence(root, run_id) as run_fd:
        assert run_fd is None


def test_unopenable_root_is_none(tmp_path: Path) -> None:
    with open_run_evidence(tmp_path / "gone", RUN) as run_fd:
        assert run_fd is None


def _write(lane: Path, data: bytes) -> None:
    (lane / MANIFEST_NAME).write_bytes(data)


UNREADABLE: dict[str, Callable[[Path], object]] = {
    "absent": lambda lane: (lane / MANIFEST_NAME).unlink(),
    "symlinked": lambda lane: (
        (lane / MANIFEST_NAME).unlink(),
        (lane / MANIFEST_NAME).symlink_to(lane / "result.json"),
    ),
    "hard-linked": lambda lane: os.link(lane / MANIFEST_NAME, lane / "copy.json"),
    "fifo": lambda lane: ((lane / MANIFEST_NAME).unlink(), os.mkfifo(lane / MANIFEST_NAME)),
    "folder": lambda lane: ((lane / MANIFEST_NAME).unlink(), (lane / MANIFEST_NAME).mkdir()),
    "oversized": lambda lane: _write(lane, b'"' + b"x" * MANIFEST_CAP + b'"'),
    "corrupt": lambda lane: _write(lane, b'{"run_id": "run-7",'),
    "not utf-8": lambda lane: _write(lane, b'"\xff\xfe"'),
    "too deep": lambda lane: _write(lane, b'{"a":' * 100_000 + b"1" + b"}" * 100_000),
}


@pytest.mark.parametrize("damage", UNREADABLE.values(), ids=UNREADABLE.keys())
def test_unreadable_manifest_is_none(root: Path, damage: Callable[[Path], object]) -> None:
    run = collect_run(root)
    damage(run / "lane-1")

    with open_run_evidence(root, RUN, str(run)) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
        assert read_confined_json(lane_fd, MANIFEST_NAME) is None


def test_manifest_at_the_cap_is_read(root: Path) -> None:
    run = collect_run(root)
    _write(run / "lane-1", b'{"k": "' + b"x" * (MANIFEST_CAP - 9) + b'"}')

    with open_run_evidence(root, RUN, str(run)) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
        assert read_confined_json(lane_fd, MANIFEST_NAME) == {"k": "x" * (MANIFEST_CAP - 9)}


@pytest.mark.parametrize("data", [b"[]", b'"x"', b"1", b"null", b"true", b'[{"run_id": "run-7"}]'])
def test_manifest_that_is_not_a_json_object_is_none(root: Path, data: bytes) -> None:
    run = collect_run(root)
    _write(run / "lane-1", data)

    with open_run_evidence(root, RUN, str(run)) as run_fd, open_lane_dir(run_fd, 1) as lane_fd:
        assert read_confined_json(lane_fd, MANIFEST_NAME) is None


@pytest.mark.parametrize("name", ["../lane-1/manifest.json", "..", "", "lane-1/manifest.json", "a\x00b"])
def test_manifest_name_must_be_one_plain_part(root: Path, name: str) -> None:
    with open_run_evidence(root, RUN, str(collect_run(root))) as run_fd:
        assert read_confined_json(run_fd, name) is None


UNSIZABLE = {name: case for name, case in UNSERVABLE.items() if name != "hidden"}


@pytest.mark.parametrize("damage, parts", UNSIZABLE.values(), ids=UNSIZABLE.keys())
def test_unsizable_file_is_none(root: Path, damage: Callable[[Path], object], parts: tuple[str, ...]) -> None:
    run = collect_run(root)
    damage(run)

    with open_run_evidence(root, RUN, str(run)) as run_fd:
        assert confined_file_size(run_fd, parts) is None


_CONFINED_FD_CHECK = """
import os, sys, threading
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from lib.qa_evidence import MANIFEST_NAME, confined_file_size, open_lane_dir, open_run_evidence, read_confined_json

root, run = map(Path, sys.argv[2:4])
fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"

def open_fds():
    return set(os.listdir(fd_dir))

before = open_fds()
for evidence_dir in (str(run), str(root / "elsewhere"), "relative", None):
    with open_run_evidence(root, "run-7", evidence_dir) as run_fd:
        if run_fd is None:
            continue
        for lane_no in (1, 2, 99):
            with open_lane_dir(run_fd, lane_no) as lane_fd:
                if lane_fd is None:
                    continue
                for name in (MANIFEST_NAME, "result.json", "absent.json", "linked.json", "fifo.json", "login"):
                    read_confined_json(lane_fd, name)
                    read_confined_json(lane_fd, name, cap=8)
                    confined_file_size(lane_fd, (name,))
                confined_file_size(lane_fd, ("login", "shot.png"))
                confined_file_size(lane_fd, ("alias", "shot.png"))
with open_run_evidence(root.parent / "gone", "run-7") as run_fd:
    assert run_fd is None
after = open_fds()
assert after == before, (after - before, before - after)
assert threading.active_count() == 1
""".strip()


def test_confined_helpers_release_their_descriptors(root: Path) -> None:
    run = collect_run(root)
    lane = run / "lane-1"
    (lane / "linked.json").symlink_to(lane / MANIFEST_NAME)
    os.mkfifo(lane / "fifo.json")
    (lane / "alias").symlink_to(lane / "login", target_is_directory=True)
    _flat_run(root)

    result = subprocess.run(
        [sys.executable, "-c", _CONFINED_FD_CHECK, str(ROOT), str(root), str(run)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
