"""Which orch.yml and machines.yml a program reads (lib/config_home.py)."""

from __future__ import annotations

import os
import pwd
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import config_home
from lib.config_home import MACHINES, NAMES, ORCH, overlay_of

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A checkout holding both files, and a home whose settings folder is empty."""
    for name in ("ORCH_NO_LOCAL_OVERLAY", "ORCH_CONFIG", "ORCH_MACHINES"):
        monkeypatch.delenv(name, raising=False)
    root, home = tmp_path / "factory", tmp_path / "home"
    folder = home / ".config/factory"
    root.mkdir()
    folder.mkdir(parents=True)
    for name in NAMES:
        (root / name).write_text(f"checkout {name}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return SimpleNamespace(root=root, home=home, folder=folder, db=tmp_path / "state/orch.db")


def own(place: SimpleNamespace, name: str) -> Path:
    path = place.folder / name
    path.write_text(f"own {name}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("name", NAMES)
def test_explicit_then_env_then_own_then_checkout(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    def found(explicit: Path | None = None) -> Path:
        return config_home.resolve(name, explicit, root=place.root)

    assert found() == place.root / name
    assert "have not moved" in config_home.where(name, root=place.root)

    mine = own(place, name)
    assert found() == mine
    assert config_home.where(name, root=place.root) == "your own settings"

    variable = config_home.PATH_ENV[name]
    monkeypatch.setenv(variable, "/named/file.yml")
    assert found() == Path("/named/file.yml")
    assert config_home.where(name, root=place.root) == f"named by {variable}"
    assert found(Path("/typed.yml")) == Path("/typed.yml")

    monkeypatch.setenv(variable, "")
    assert found() == mine, "an empty variable names nothing"


def test_each_file_moves_on_its_own(place: SimpleNamespace) -> None:
    mine = own(place, ORCH)
    assert config_home.orch_yml(root=place.root) == mine
    assert config_home.machines_yml(root=place.root) == place.root / MACHINES


def test_the_disable_switch_reads_the_checkout_but_a_named_file_still_wins(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = own(place, ORCH)
    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", "1")
    assert config_home.orch_yml(root=place.root) == place.root / ORCH
    assert "ORCH_NO_LOCAL_OVERLAY is set" in config_home.where(ORCH, root=place.root)
    monkeypatch.setenv("ORCH_CONFIG", str(mine))
    assert config_home.orch_yml(root=place.root) == mine
    monkeypatch.delenv("ORCH_CONFIG")
    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", "0")
    assert config_home.orch_yml(root=place.root) == mine


def test_a_dangling_own_file_is_never_replaced_by_the_checkouts(place: SimpleNamespace) -> None:
    (place.folder / ORCH).symlink_to(place.home / "gone.yml")
    assert config_home.orch_yml(root=place.root) == place.folder / ORCH


def test_another_account_reads_the_owners_folder_not_its_own_home(
    place: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own(place, ORCH)
    owner = tmp_path / "owner"
    (owner / ".config/factory").mkdir(parents=True)
    theirs = owner / ".config/factory" / ORCH
    theirs.write_text("theirs\n", encoding="utf-8")
    uid = os.stat(place.root).st_uid
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    monkeypatch.setattr(pwd, "getpwuid", lambda wanted: {uid: SimpleNamespace(pw_dir=str(owner))}[wanted])

    assert config_home.orch_yml(root=place.root) == theirs

    theirs.unlink()
    assert config_home.orch_yml(root=place.root) == place.root / ORCH


def locked(place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner's folder as another account finds it."""
    lstat = Path.lstat

    def refuse(path: Path) -> os.stat_result:
        if place.folder in path.parents:
            raise PermissionError(13, "Permission denied", str(path))
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", refuse)
    monkeypatch.setattr(os.path, "lexists", lambda path: place.folder not in Path(path).parents)
    monkeypatch.setattr(os, "access", lambda path, mode: place.folder not in (Path(path), *Path(path).parents))


def test_an_account_that_may_not_look_reads_the_checkout_until_the_settings_moved(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    (place.root / ".git").mkdir()
    own(place, ORCH)
    config_home.record(ORCH, place.root)
    locked(place, monkeypatch)
    assert config_home.orch_yml(root=place.root) == place.folder / ORCH, "never the stale checkout file"
    assert "may not read" in config_home.where(ORCH, root=place.root)
    assert config_home.machines_yml(root=place.root) == place.root / MACHINES
    assert config_home.where(MACHINES, root=place.root) == (
        f"this checkout's; this account may not look into {place.folder}")


def test_a_program_with_another_home_finds_the_noted_file_and_a_removed_one_counts_for_nothing(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    (place.root / ".git").mkdir()
    mine = own(place, ORCH)
    config_home.record(ORCH, place.root)
    monkeypatch.setenv("HOME", str(place.home / "isolated"))
    assert config_home.orch_yml(root=place.root) == mine
    mine.unlink()
    assert config_home.orch_yml(root=place.root) == place.root / ORCH


def test_another_accounts_copy_of_a_checkout_does_not_follow_its_note(place: SimpleNamespace) -> None:
    (place.root / ".git").mkdir()
    mine = own(place, ORCH)
    config_home.record(ORCH, place.root)
    note = place.root / ".git" / f"{config_home.RECORD}-{ORCH}"
    mine.unlink()
    other = place.home / "elsewhere.yml"
    other.touch()
    note.write_text(f"{place.root.stat().st_uid} {other}\n", encoding="utf-8")
    assert config_home.orch_yml(root=place.root) == other
    note.write_text(f"{place.root.stat().st_uid + 1} {other}\n", encoding="utf-8")
    assert config_home.orch_yml(root=place.root) == place.root / ORCH


def test_a_worktree_finds_its_clones_note(place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                          tmp_path: Path) -> None:
    (place.root / ".git/worktrees/w").mkdir(parents=True)
    (place.root / ".git/worktrees/w/commondir").write_text("../..\n", encoding="utf-8")
    mine = own(place, ORCH)
    config_home.record(ORCH, place.root)
    tree = tmp_path / "w"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {place.root}/.git/worktrees/w\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(place.home / "isolated"))
    assert config_home.orch_yml(root=tree) == mine
    mine.unlink()
    assert "is gone" in config_home.where(ORCH, root=tree)


def test_a_file_this_account_may_not_look_at_is_not_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def refuse(_path: Path) -> None:
        raise PermissionError(13, "Permission denied")

    assert not config_home.present(tmp_path / "none")
    monkeypatch.setattr(Path, "lstat", refuse)
    assert config_home.present(tmp_path / "none")


def test_the_module_runs_by_itself_for_shell_scripts(place: SimpleNamespace) -> None:
    """deploy/orch-move.sh runs it with any python3, without the venv."""
    mine = own(place, MACHINES)
    done = subprocess.run([sys.executable, "-S", "-m", "lib.config_home", "machines"],
                          cwd=ROOT, capture_output=True, text=True, check=False)
    assert (done.returncode, done.stdout.strip()) == (0, str(mine)), done.stderr


# --- the copies the sandboxed dashboard server reads -----------------------------------------


def publish(place: SimpleNamespace) -> Path:
    place.db.parent.mkdir(exist_ok=True)
    place.db.touch()
    config_home.publish(place.db, config_home.orch_yml(root=place.root),
                        config_home.machines_yml(root=place.root))
    return place.db.parent / "settings"


def hide_home(place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(place.home / "hidden"))


def test_the_server_that_sees_no_home_reads_what_the_poller_published(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in NAMES:
        overlay_of(own(place, name)).write_text(f"own overlay of {name}\n", encoding="utf-8")
    copies = publish(place)
    hide_home(place, monkeypatch)
    for name in NAMES:
        found = config_home.published(name, place.db, root=place.root)
        assert found == copies / name
        assert found.read_text(encoding="utf-8") == f"own {name}\n"
        assert overlay_of(found).read_text(encoding="utf-8") == f"own overlay of {name}\n"
        assert found.stat().st_mode & 0o777 == 0o644


def test_a_stale_copy_follows_the_next_cycle_and_a_removed_overlay_goes(
    place: SimpleNamespace,
) -> None:
    mine = own(place, MACHINES)
    overlay_of(mine).write_text("slots: 1\n", encoding="utf-8")
    copies = publish(place)
    untouched = (copies / ORCH).stat()
    mine.write_text("changed\n", encoding="utf-8")
    overlay_of(mine).unlink()

    publish(place)

    assert (copies / MACHINES).read_text(encoding="utf-8") == "changed\n"
    assert not (copies / "machines.local.yml").exists()
    assert (copies / ORCH).stat().st_ino == untouched.st_ino, "an unchanged file is not rewritten"
    assert sorted(path.name for path in copies.iterdir()) == [MACHINES, ORCH]


def test_only_who_may_read_the_database_may_read_the_copies(place: SimpleNamespace) -> None:
    old = os.umask(0o077)
    try:
        copies = publish(place)
        assert copies.stat().st_mode & 0o777 == 0o700
        place.db.parent.chmod(0o750)
        place.db.chmod(0o640)
        publish(place)
    finally:
        os.umask(old)
    assert copies.stat().st_mode & 0o777 == 0o750
    assert (copies / ORCH).stat().st_mode & 0o777 == 0o640


@pytest.mark.skipif(os.geteuid() != 0, reason="giving a file to another group needs root")
def test_the_databases_group_reads_the_copies(place: SimpleNamespace) -> None:
    place.db.parent.mkdir()
    place.db.touch()
    os.chown(place.db.parent, -1, 4343)
    os.chown(place.db, -1, 4343)
    place.db.parent.chmod(0o2750)
    place.db.chmod(0o640)
    copies = publish(place)
    assert (copies.stat().st_gid, copies.stat().st_mode & 0o7777) == (4343, 0o2750)
    assert ((copies / ORCH).stat().st_gid, (copies / ORCH).stat().st_mode & 0o7777) == (4343, 0o640)


def test_a_group_this_account_is_not_in_gets_no_access_by_mistake(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    copies = publish(place)
    monkeypatch.setattr(os, "chown", refuse)
    config_home._share(copies / ORCH, 0o644, 4343)
    assert (copies / ORCH).stat().st_mode & 0o777 == 0o604


def test_a_symlinked_copies_folder_is_never_written_through(place: SimpleNamespace, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    place.db.parent.mkdir()
    (place.db.parent / "settings").symlink_to(elsewhere)
    assert not publish(place).is_symlink()
    assert list(elsewhere.iterdir()) == []


def test_a_settings_file_that_is_gone_leaves_no_copy(place: SimpleNamespace) -> None:
    copies = publish(place)
    (place.root / MACHINES).unlink()
    publish(place)
    assert not (copies / MACHINES).exists()


def test_with_nothing_published_the_server_reads_the_checkout(place: SimpleNamespace) -> None:
    assert config_home.published(ORCH, place.db, root=place.root) == place.root / ORCH


def test_an_unmoved_install_publishes_the_checkouts_files(place: SimpleNamespace) -> None:
    copies = publish(place)
    assert (copies / ORCH).read_bytes() == (place.root / ORCH).read_bytes()


def test_a_server_that_sees_the_settings_or_is_told_a_file_ignores_the_copy(
    place: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = own(place, ORCH)
    publish(place)
    assert config_home.published(ORCH, place.db, root=place.root) == mine
    monkeypatch.setenv("ORCH_CONFIG", "/named.yml")
    assert config_home.published(ORCH, place.db, root=place.root) == Path("/named.yml")
    monkeypatch.delenv("ORCH_CONFIG")
    monkeypatch.setenv("ORCH_NO_LOCAL_OVERLAY", "1")
    assert config_home.published(ORCH, place.db, root=place.root) == place.root / ORCH


def test_a_failed_write_leaves_the_old_bytes_and_no_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / ORCH
    target.write_bytes(b"old")

    def refuse(*_args: object) -> None:
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        config_home.write_file(target, b"new")
    assert [path.name for path in tmp_path.iterdir()] == [ORCH]
    assert target.read_bytes() == b"old"
