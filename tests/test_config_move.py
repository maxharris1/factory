"""`orch config`: moving an install's settings out of the checkout (lib/config_move.py)."""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import config_home, config_move, live_settings
from lib.config_home import MACHINES, NAMES, ORCH, overlay_of
from lib.config_overlay import digest
from lib.machines_yml import load_machines_yml
from lib.orch_yml import load_orch_yml
from tests.test_live_settings import adopt, narrow, request as pin

ROOT = Path(__file__).resolve().parents[1]
ORCH_TEXT = "# mine\r\npoll_seconds: 30\nprojects:\n  - repo: acme/app   # trailing, no newline"
ORCH_LOCAL = "# host\nprojects:\n  - {repo: acme/app, linear_project_id: p-1}\n"
MACHINES_TEXT = ("# my computers\ndevices:\n  - name: box\n    local: true\n    slot_max: 6\n"
                 "    harnesses: {claude: claude-bot}\n")
MACHINES_LOCAL = "devices:\n  - {name: box, slot_max: 2}\n"
TEMPLATE = "template: true\npoll_seconds: 30\nprojects: []\n"


def git(root: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(root.parent), "GIT_CONFIG_NOSYSTEM": "1",
           **{f"GIT_{who}_{what}": "t@example.test" for who in ("AUTHOR", "COMMITTER")
              for what in ("NAME", "EMAIL")}}
    return subprocess.run(["git", *args], cwd=root, env=env, check=True, text=True,
                          capture_output=True).stdout.strip()


@pytest.fixture
def place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A git checkout with settings and overlays, and an empty home."""
    for name in ("ORCH_NO_LOCAL_OVERLAY", "ORCH_CONFIG", "ORCH_MACHINES", "ORCH_DB"):
        monkeypatch.delenv(name, raising=False)
    root, home = tmp_path / "factory", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (root / ORCH).write_bytes(ORCH_TEXT.encode())
    (root / MACHINES).write_text(MACHINES_TEXT, encoding="utf-8")
    (root / ".gitignore").write_text("*.local.yml\n", encoding="utf-8")
    git(root, "init", "--quiet", "--initial-branch=main")
    git(root, "add", "-A")
    git(root, "commit", "--quiet", "-m", "settings")
    (root / "orch.local.yml").write_text(ORCH_LOCAL, encoding="utf-8")
    (root / "machines.local.yml").write_text(MACHINES_LOCAL, encoding="utf-8")
    return SimpleNamespace(root=root, home=home, folder=home / ".config/factory")


def files(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())
            if path.is_file() and path.name != config_move.LOCK} if folder.is_dir() else {}


def settings(place: SimpleNamespace) -> dict[str, bytes]:
    names = [item for name in NAMES for item in (name, overlay_of(Path(name)).name)]
    return {name: (place.root / name).read_bytes() for name in sorted(names)}


def templates(place: SimpleNamespace) -> None:
    for name in NAMES:
        (place.root / name).write_text(TEMPLATE, encoding="utf-8")
    git(place.root, "commit", "--quiet", "-am", "templates")


def test_move_copies_base_and_overlay_byte_for_byte_and_keeps_the_checkouts(
    place: SimpleNamespace,
) -> None:
    before = settings(place)
    meant = {name: digest(place.root / name) for name in NAMES}

    done = config_move.move(place.root)

    assert len(done) == 2 and all("and its overlay" in line for line in done)
    assert files(place.folder) == before == settings(place)
    assert {name: digest(place.folder / name) for name in NAMES} == meant
    assert config_move.unmoved(place.root) == []
    assert not [path for path in place.folder.iterdir() if path.name.startswith(".move-")]


def test_uncommitted_edits_move_too(place: SimpleNamespace) -> None:
    edited = MACHINES_TEXT.replace("slot_max: 6", "slot_max: 5")
    (place.root / MACHINES).write_text(edited, encoding="utf-8")
    config_move.move(place.root)
    assert (place.folder / MACHINES).read_text(encoding="utf-8") == edited


def test_a_private_file_stays_private(place: SimpleNamespace) -> None:
    (place.root / "orch.local.yml").chmod(0o600)
    config_move.move(place.root)
    assert (place.folder / "orch.local.yml").stat().st_mode & 0o777 == 0o600
    assert (place.folder / ORCH).stat().st_mode == (place.root / ORCH).stat().st_mode


def test_a_second_run_moves_nothing(place: SimpleNamespace) -> None:
    config_move.move(place.root)
    (place.folder / ORCH).write_text("poll_seconds: 60\nprojects: []\n", encoding="utf-8")
    after = files(place.folder)
    assert config_move.move(place.root) == []
    assert files(place.folder) == after


@pytest.mark.parametrize("theirs", ["not: the same\n", ""])
def test_an_overlay_already_there_that_differs_is_never_overwritten(
    place: SimpleNamespace, theirs: str
) -> None:
    place.folder.mkdir(parents=True)
    (place.folder / "orch.local.yml").write_text(theirs, encoding="utf-8")
    with pytest.raises(config_move.MoveError, match="already there and differs"):
        config_move.move(place.root)
    assert files(place.folder) == {"orch.local.yml": theirs.encode()}
    assert config_home.orch_yml(root=place.root) == place.root / ORCH


def test_a_move_interrupted_before_the_base_counts_for_nothing_and_is_repeated(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = settings(place)
    real = os.link

    def dies_at_the_base(source: Path, target: Path) -> None:
        if Path(target).name == ORCH:
            raise KeyboardInterrupt
        real(source, target)

    monkeypatch.setattr(os, "link", dies_at_the_base)
    with pytest.raises(KeyboardInterrupt):
        config_move.move(place.root)
    assert sorted(files(place.folder)) == ["orch.local.yml"], "the overlay goes first"
    assert config_home.orch_yml(root=place.root) == place.root / ORCH

    monkeypatch.setattr(os, "link", real)
    assert len(config_move.move(place.root)) == 2
    assert files(place.folder) == before


def _move_in_child(root: Path, gate, results) -> None:
    gate.wait()
    results.put(config_move.move(root))


def test_two_moves_at_once_do_the_work_once(place: SimpleNamespace) -> None:
    before = settings(place)
    context = multiprocessing.get_context("fork")
    gate, results = context.Barrier(2), context.Queue()
    children = [context.Process(target=_move_in_child, args=(place.root, gate, results))
                for _ in range(2)]
    for child in children:
        child.start()
    said = sorted(len(results.get(timeout=30)) for _ in children)
    for child in children:
        child.join(30)
        assert child.exitcode == 0
    assert said == [0, 2]
    assert files(place.folder) == before


# --- a checkout whose file is already the template ------------------------------------------


def test_a_template_checkout_takes_its_settings_from_the_reflog(place: SimpleNamespace) -> None:
    before = settings(place)
    templates(place)
    (place.root / "later").touch()
    git(place.root, "add", "later")
    git(place.root, "commit", "--quiet", "-m", "later")
    assert len(config_move.move(place.root)) == 2
    assert files(place.folder) == before


def test_a_file_upstream_removed_is_taken_from_the_reflog(place: SimpleNamespace) -> None:
    git(place.root, "rm", "--quiet", ORCH)
    git(place.root, "commit", "--quiet", "-m", "gone")
    config_move.move(place.root)
    assert (place.folder / ORCH).read_bytes() == ORCH_TEXT.encode()


def shipped(tmp_path: Path) -> Path:
    """A checkout holding the files this repository ships."""
    root = tmp_path / "shipped"
    (root / "config").mkdir(parents=True)
    for name in config_move.STARTER.values():
        (root / name).write_bytes((ROOT / name).read_bytes())
    return root


def test_a_fresh_clone_of_templates_never_gets_the_authors_old_settings(
    place: SimpleNamespace, tmp_path: Path
) -> None:
    templates(place)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--quiet", str(place.root), str(clone))
    assert config_move.move(clone) == []
    assert files(place.folder) == {}

    root = shipped(tmp_path)
    written = config_move.init(root)

    assert [path.name for path in written] == list(NAMES)
    for name in NAMES:
        assert (place.folder / name).read_bytes() == (ROOT / config_move.STARTER[name]).read_bytes()
    assert config_move.init(root) == [], "init never overwrites"


def test_the_starters_load_once_filled_in_and_are_refused_before(
    place: SimpleNamespace, tmp_path: Path
) -> None:
    config_move.init(shipped(tmp_path))
    path = place.folder / ORCH
    assert load_machines_yml(place.folder / MACHINES)[0] is not None
    config, findings = load_orch_yml(path)
    assert config is None
    assert {item.message for item in findings if item.severity == "error"} == {
        "trusted_logins still has a REPLACE_WITH_ value",
        "approver_logins still has a REPLACE_WITH_ value",
        "projects[0].repo must be a real repo",
    }
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("REPLACE_WITH_YOUR_GITHUB_LOGIN", "ada")
                    .replace("REPLACE_WITH_OWNER/REPLACE_WITH_REPO", "ada/app"), encoding="utf-8")
    config, findings = load_orch_yml(path)
    assert config is not None and findings == []
    assert list(config.trusted_logins) == ["ada"]


# --- what a move refuses --------------------------------------------------------------------


def test_a_symlinked_checkout_file_is_copied_as_a_plain_file(
    place: SimpleNamespace, tmp_path: Path
) -> None:
    kept = tmp_path / "dotfiles-orch.yml"
    (place.root / ORCH).rename(kept)
    (place.root / ORCH).symlink_to(kept)
    config_move.move(place.root)
    copy = place.folder / ORCH
    assert not copy.is_symlink() and copy.read_bytes() == ORCH_TEXT.encode()
    assert (place.root / ORCH).is_symlink() and kept.read_bytes() == ORCH_TEXT.encode()


@pytest.mark.parametrize("name", [ORCH, "orch.local.yml"])
def test_an_unreadable_file_moves_nothing(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys, name: str
) -> None:
    real = open

    def denied(path, *args, **kwargs):
        if Path(os.fsdecode(path) if isinstance(path, (str, bytes, os.PathLike)) else "") == place.root / name:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr("io.open", denied)
    monkeypatch.setattr("builtins.open", denied)
    monkeypatch.setattr(config_move, "ROOT", place.root)
    monkeypatch.setattr(config_move.move, "__defaults__", (place.root,))
    assert config_move.main(["move"]) == 1
    assert "Permission denied" in capsys.readouterr().err
    assert files(place.folder) == {}


@pytest.mark.parametrize("name, text", [
    (ORCH, "projects: [\n"), (ORCH, "- a list\n"), ("orch.local.yml", "projects: nope\n"),
])
def test_settings_that_do_not_read_stay_where_they_are(
    place: SimpleNamespace, name: str, text: str
) -> None:
    (place.root / name).write_text(text, encoding="utf-8")
    with pytest.raises(config_move.MoveError, match="does not read as settings"):
        config_move.move(place.root)
    assert files(place.folder) == {}


def test_a_copy_that_would_not_mean_the_same_is_not_put_in_place(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = config_home.write_file
    monkeypatch.setattr(config_home, "write_file",
                        lambda path, body, *rest: real(path, body.replace(b"acme/app", b"acme/oth"), *rest))
    with pytest.raises(config_move.MoveError, match="would not mean the same"):
        config_move.move(place.root)
    assert files(place.folder) == {}


# --- the settings page's row in orch.db ------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "orch.db"


def sources(connection: sqlite3.Connection) -> dict[str, dict]:
    return json.loads(connection.execute(f"SELECT sources FROM {live_settings.TABLE}").fetchone()[0])


def test_the_pinned_row_follows_the_file_to_its_new_path(place: SimpleNamespace, db: Path) -> None:
    connection = sqlite3.connect(db, isolation_level=None)
    pin(connection, place.root / MACHINES)

    config_move.move(place.root, db=db)

    new = place.folder / MACHINES
    held = sources(connection)
    assert list(held) == [str(new)] and held[str(new)]["pinned"]
    assert adopt(connection, new)[0].switches["box"].slot_max == 2

    overlay_of(new).write_text("devices:\n  - {name: box, slot_max: 4}\n", encoding="utf-8")
    assert adopt(connection, new)[0].switches["box"].slot_max == 4, "the old file no longer holds it down"
    connection.close()


def test_a_row_without_the_old_file_is_left_alone(place: SimpleNamespace, db: Path, tmp_path: Path) -> None:
    connection = sqlite3.connect(db, isolation_level=None)
    other = tmp_path / MACHINES
    other.write_text(MACHINES_TEXT, encoding="utf-8")
    narrow(connection, other)
    before = sources(connection)
    config_move.move(place.root, db=db)
    assert sources(connection) == before
    connection.close()


def test_a_database_no_poller_has_used_does_not_stop_the_move(place: SimpleNamespace, db: Path) -> None:
    sqlite3.connect(db).close()
    assert len(config_move.move(place.root, db=db)) == 2


def test_a_busy_database_leaves_machines_yml_where_it_was(
    place: SimpleNamespace, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(*_args: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    connection = sqlite3.connect(db, isolation_level=None)
    pin(connection, place.root / MACHINES)
    before = sources(connection)
    monkeypatch.setattr(live_settings, "renamed", busy)
    with pytest.raises(sqlite3.OperationalError):
        config_move.move(place.root, db=db)
    assert config_move.unmoved(place.root) == [MACHINES]
    assert sources(connection) == before
    connection.close()


def test_a_change_saved_while_the_move_waits_for_the_database_moves_too(place: SimpleNamespace, db: Path) -> None:
    connection = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    connection.execute("BEGIN IMMEDIATE")
    mover = threading.Thread(target=config_move.move, args=(place.root,), kwargs={"db": db})
    mover.start()
    while not (place.folder / ORCH).exists():
        time.sleep(0.01)
    time.sleep(0.2)
    changed = "devices:\n  - {name: box, slot_max: 3}\n"
    (place.root / "machines.local.yml").write_text(changed, encoding="utf-8")
    connection.execute("COMMIT")
    connection.close()
    mover.join(30)
    assert (place.folder / "machines.local.yml").read_text(encoding="utf-8") == changed


def test_an_edit_in_the_middle_of_the_copy_stops_it(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def edited(path: Path) -> str | None:
        (place.root / "orch.local.yml").write_text("poll_seconds: 60\n", encoding="utf-8")
        return digest(path)

    monkeypatch.setattr(config_move, "digest", edited)
    with pytest.raises(config_move.MoveError, match="edited meanwhile"):
        config_move.move(place.root)
    assert files(place.folder) == {}


def test_a_failed_placement_hands_nothing_over(
    place: SimpleNamespace, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = sqlite3.connect(db, isolation_level=None)
    pin(connection, place.root / MACHINES)
    before = sources(connection)
    link = os.link

    def full(source: Path, target: Path) -> None:
        if Path(target).name == MACHINES:
            raise OSError(28, "No space left on device")
        link(source, target)

    monkeypatch.setattr(os, "link", full)
    with pytest.raises(OSError, match="No space"):
        config_move.move(place.root, db=db)
    assert sources(connection) == before
    assert config_move.unmoved(place.root) == [MACHINES]
    connection.close()


def test_a_file_a_variable_names_is_neither_moved_nor_started(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert len(config_move.move(place.root, skip=[ORCH])) == 1
    assert sorted(files(place.folder)) == ["machines.local.yml", MACHINES]


def test_only_the_checkouts_owner_moves_or_starts_settings(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: place.root.stat().st_uid + 1)
    for act in (config_move.move, config_move.init):
        with pytest.raises(config_move.MoveError, match="run this as that account"):
            act(place.root)


def test_a_move_waits_while_an_account_it_would_shut_out_runs_this_checkout(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    place.folder.mkdir(parents=True)
    proc = tmp_path / "proc"
    (proc / "41").mkdir(parents=True)
    (proc / "41/status").write_text("Name:\tpython\nGid:\t77 77 77 77\nGroups:\t88 \n", encoding="utf-8")
    uid = (proc / "41").stat().st_uid or 4242
    if not os.geteuid():
        os.chown(proc / "41", uid, -1)
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)

    def seen(argument: str, *open_to: int) -> list[int]:
        monkeypatch.setattr(config_move, "_may_enter", lambda _path, _uid, groups: bool(groups & set(open_to)))
        (proc / "41/cmdline").write_bytes(f"python\0{argument}\0wait\0".encode())
        return config_move._shut_out(place.root, proc)

    assert seen(f"{place.root}/bin/orch") == [uid]
    assert seen(f"{place.root}/bin/orch", 88) == [], "its group may enter"
    assert seen(f"{place.root}/README.md") == [], "reading a file runs nothing"

    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(place.home))
    monkeypatch.delenv("ORCH_NO_LOCAL_OVERLAY", raising=False)
    monkeypatch.setattr(config_move, "_shut_out", lambda _root: [1234])
    with pytest.raises(config_move.MoveError, match="uid 1234"):
        config_move.move(place.root)
    assert files(place.folder) == {}


@pytest.mark.parametrize("mode, uid, groups, may", [
    (0o700, 7, {5}, True), (0o700, 8, {5}, False), (0o710, 8, {5}, True), (0o711, 8, {6}, True),
    (0o701, 8, {5}, False),
])
def test_who_may_enter_a_folder(monkeypatch: pytest.MonkeyPatch, mode: int, uid: int, groups: set[int],
                                may: bool) -> None:
    monkeypatch.setattr(Path, "stat", lambda _path: SimpleNamespace(st_uid=7, st_gid=5, st_mode=mode))
    assert config_move._may_enter(Path("/x"), uid, groups) is may
