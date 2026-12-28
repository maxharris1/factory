"""A waiter says once, at its start, that its account can read the gh profile
an approver may use. It never opens the profile and never refuses a job."""

from __future__ import annotations

import builtins
import io
import os
from pathlib import Path

import pytest

from lib import harness_env
from lib.harness_env import readable_gh_profile
from lib.orch_yml import Approvals
from lib.waiter import HarnessCommand, Waiter, WaiterError
from tests.test_waiter import MACHINES, FakeContext, FakeSpawn, enqueue, local_pool, make_queue

NOT_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")


def gh_profile(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "hosts.yml").write_text("fake\n", encoding="utf-8")
    return path


def started(tmp_path: Path, approvals: Approvals | None, environ: dict[str, str]) -> tuple[Waiter, list[str]]:
    db, queue = make_queue(tmp_path)
    enqueue(queue, "a")
    enqueue(queue, "b")
    lines: list[str] = []
    waiter = Waiter(
        bot="claude-bot",
        queue=queue,
        pool=local_pool(queue, MACHINES),
        harness=HarnessCommand(bot="claude-bot", command=("fake-harness",)),
        context=FakeContext(),
        state_dir=tmp_path / "state",
        db=db,
        machines=MACHINES,
        orch=("python3", "/factory/bin/orch"),
        spawn=FakeSpawn(),
        log=lines.append,
        environ={"PATH": "/usr/bin", "HOME": str(tmp_path / "home"), **environ},
        approvals=approvals,
    )
    waiter.step()
    waiter.step()
    assert waiter.spawn.calls
    return waiter, [line for line in lines if line.startswith("warning: ")]


@pytest.mark.parametrize("link", [None, "profile", "file"])
def test_a_readable_configured_profile_warns_once_and_the_job_starts(
    tmp_path: Path, link: str | None
) -> None:
    real = gh_profile(tmp_path / "owner" / "gh")
    profile = tmp_path / "gh-approver" if link else real
    if link == "profile":
        profile.symlink_to(real, target_is_directory=True)
    elif link == "file":
        profile.mkdir()
        (profile / "hosts.yml").symlink_to(real / "hosts.yml")

    _, warnings = started(tmp_path, Approvals(gh_config_dir=profile), {})

    assert len(warnings) == 1
    assert f"the approver gh profile {profile} is readable" in warnings[0]


def test_the_switch_does_not_change_the_warning(tmp_path: Path) -> None:
    profile = gh_profile(tmp_path / "owner" / "gh")
    approvals = Approvals(app_trust=True, logins=frozenset({"owner"}), gh_config_dir=profile)
    _, warnings = started(tmp_path, approvals, {})
    assert len(warnings) == 1


@NOT_ROOT
@pytest.mark.parametrize("closed", ["file", "directory"])
@pytest.mark.parametrize("linked", [False, True])
def test_an_unreadable_profile_gives_no_warning(tmp_path: Path, closed: str, linked: bool) -> None:
    real = gh_profile(tmp_path / "owner" / "gh")
    profile = real
    if linked:
        profile = tmp_path / "gh-approver"
        profile.symlink_to(real, target_is_directory=True)
    target = real / "hosts.yml" if closed == "file" else real
    target.chmod(0)
    try:
        _, warnings = started(tmp_path, Approvals(gh_config_dir=profile), {})
    finally:
        target.chmod(0o700)
    assert warnings == []


def test_a_missing_profile_gives_no_warning(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "gone")
    for profile in (tmp_path / "gone", tmp_path / "empty", dangling, Path("/x\0y")):
        assert readable_gh_profile({}, Approvals(gh_config_dir=profile)) is None
    _, warnings = started(tmp_path, Approvals(), {})
    assert warnings == []


@pytest.mark.parametrize("names", [("HOME",), ("XDG_CONFIG_HOME", "HOME"), ("GH_CONFIG_DIR", "XDG_CONFIG_HOME", "HOME")])
def test_with_no_configured_profile_the_one_gh_would_pick_is_checked(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    values = {"HOME": tmp_path / "h", "XDG_CONFIG_HOME": tmp_path / "x", "GH_CONFIG_DIR": tmp_path / "g"}
    folders = {"HOME": tmp_path / "h/.config/gh", "XDG_CONFIG_HOME": tmp_path / "x/gh", "GH_CONFIG_DIR": tmp_path / "g"}
    for name in names:
        gh_profile(folders[name])

    _, warnings = started(tmp_path, Approvals(), {name: str(values[name]) for name in names})

    assert len(warnings) == 1
    assert str(folders[names[0]] / "hosts.yml") in warnings[0]
    assert "cannot tell whose login that is" in warnings[0]
    assert "the approver gh profile" not in warnings[0]


def test_a_configured_profile_is_checked_instead_of_the_bots_own(tmp_path: Path) -> None:
    gh_profile(tmp_path / "home" / ".config" / "gh")
    _, warnings = started(tmp_path, Approvals(gh_config_dir=tmp_path / "gone"), {})
    assert warnings == []


def test_an_operating_system_error_stops_no_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = gh_profile(tmp_path / "owner" / "gh")
    real = os.access

    def failing(path, *args, **kwargs):
        if str(path).startswith(str(profile)):
            raise OSError("stale file handle")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "access", failing)
    _, warnings = started(tmp_path, Approvals(gh_config_dir=profile), {})
    assert warnings == []


def test_the_check_opens_nothing_in_the_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = gh_profile(tmp_path / "owner" / "gh")
    opened: list[str] = []
    for module, name in ((builtins, "open"), (io, "open"), (os, "open")):
        monkeypatch.setattr(module, name, lambda path, *args, **kwargs: opened.append(str(path)))
    found = readable_gh_profile({}, Approvals(gh_config_dir=profile))
    monkeypatch.undo()
    assert found is not None
    assert opened == []


def test_the_refusal_switch_covers_only_a_configured_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert harness_env.REFUSE_READABLE_PROFILE is False
    monkeypatch.setattr(harness_env, "REFUSE_READABLE_PROFILE", True)
    own = gh_profile(tmp_path / "home" / ".config" / "gh")
    (tmp_path / "a").mkdir()
    _, warnings = started(tmp_path / "a", Approvals(), {"HOME": str(tmp_path / "home")})
    assert len(warnings) == 1
    (tmp_path / "b").mkdir()
    with pytest.raises(WaiterError, match="is readable"):
        started(tmp_path / "b", Approvals(gh_config_dir=own), {})
