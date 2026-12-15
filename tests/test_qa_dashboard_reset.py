import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from lib import dashboard_cli, qa_fixture_db
from scripts import qa_dashboard_reset

REPO = "maxharris1/factory"
SEEDED = "Show the live run on the ticket page"
PROBE = "reset-probe-run-1"

Setup = Callable[[Path, Path, pytest.MonkeyPatch], Path]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    for name in ("ORCH_DB", "ORCH_STATE_DIR", "ORCH_POLL_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return {"HOME": str(tmp_path / "home")}


def lane_args(root: Path) -> list[str]:
    return ["--root", str(root), "--lane", "dashboard", "--run-id", "run-1"]


def fresh_title(root: Path) -> str:
    snapshot = dashboard_cli.collect(
        root / "orch.db", now=time.time(), log=root / "poller.log", evals_dir=root / "evals", refresh_seconds=15
    )
    [title] = [t["title"] for t in snapshot["tickets"] if (t["repo"], t["ticket_id"]) == (REPO, "4")]
    return title


def stored_titles(root: Path, env: dict[str, str]) -> list[dict[str, object]]:
    handle = qa_fixture_db.LaneHandle("dashboard", "run-1", root.resolve(), root.resolve() / "orch.db")
    return qa_fixture_db.rows(handle, "feeder_items", columns=["title"], where={"repo": REPO, "issue": "4"}, env=env)


def test_roundtrip_restores_the_seeded_title_through_fresh_views(tmp_path: Path, env: dict[str, str]) -> None:
    root, out = tmp_path / "lane", tmp_path / "out"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0

    assert qa_dashboard_reset.main(["roundtrip", *lane_args(root), "--out", str(out)], env=env) == 0

    record = json.loads((out / "roundtrip.json").read_text())
    assert (record["before_title"], record["probe_title"], record["after_title"]) == (SEEDED, PROBE, SEEDED)
    assert record["digest_matched"] is True
    qa_fixture_db.check_record(record["evidence"])
    assert record["evidence"]["tables"] and not any(t["changed"] for t in record["evidence"]["tables"].values())
    assert fresh_title(root) == SEEDED
    assert stored_titles(root, env) == [{"title": SEEDED}]

    with sqlite3.connect(root / "orch.db") as conn:
        conn.execute("UPDATE feeder_items SET title = 'out of band' WHERE issue = '4'")
    conn.close()
    assert fresh_title(root) == "out of band"
    assert qa_dashboard_reset.main(["reset", *lane_args(root)], env=env) == 0
    assert fresh_title(root) == SEEDED


def test_roundtrip_fails_when_restore_does_not_restore(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, out = tmp_path / "lane", tmp_path / "out"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0
    monkeypatch.setattr(qa_fixture_db, "restore", lambda handle, *, env=None: None)

    assert qa_dashboard_reset.main(["roundtrip", *lane_args(root), "--out", str(out)], env=env) == 1

    assert not (out / "roundtrip.json").exists()
    assert fresh_title(root) == PROBE


def test_roundtrip_refuses_output_inside_the_lane_root(tmp_path: Path, env: dict[str, str]) -> None:
    root = tmp_path / "lane"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0

    assert qa_dashboard_reset.main(["roundtrip", *lane_args(root), "--out", str(root / "out")], env=env) == 2

    assert not (root / "out").exists()
    assert fresh_title(root) == SEEDED


def test_roundtrip_refuses_output_in_a_home_relative_state_dir(tmp_path: Path, env: dict[str, str]) -> None:
    root, out = tmp_path / "lane", Path(env["HOME"]) / "state" / "qa"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0
    out.mkdir(parents=True)
    (out / "roundtrip.json").write_text("sentinel")

    roundtrip = ["roundtrip", *lane_args(root), "--out", str(out)]
    assert qa_dashboard_reset.main(roundtrip, env={**env, "ORCH_STATE_DIR": "~/state"}) == 2

    assert (out / "roundtrip.json").read_text() == "sentinel"
    assert fresh_title(root) == SEEDED


def test_seed_inside_another_lane_leaves_that_lane_untouched(tmp_path: Path, env: dict[str, str]) -> None:
    root = tmp_path / "lane"
    inner = root / "qa-evidence" / "pilot"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0
    before = sorted(p.relative_to(root) for p in root.rglob("*"))

    assert qa_dashboard_reset.main(["seed", *lane_args(inner)], env=env) == 2

    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    assert fresh_title(root) == SEEDED


def tree(top: Path) -> dict[str, str]:
    state = {}
    for path in sorted(top.rglob("*")):
        rel = str(path.relative_to(top))
        if path.is_symlink():
            state[rel] = "link:" + os.readlink(path)
        elif path.is_file():
            state[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            state[rel] = "dir"
    return state


def reclaim(lane: str, run_id: str) -> Setup:
    def setup(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
        qa_fixture_db.claim(a, "orch.db", lane=lane, run_id=run_id, env=os.environ)
        return a

    return setup


def unclaimed_copy(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    root = a.parent / "copy"
    root.mkdir()
    shutil.copy(a / "orch.db", root / "orch.db")
    return root


def symlink_to_a(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    link = a.parent.parent / "link"
    link.symlink_to(a, target_is_directory=True)
    return link


def parent_of_a(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    return a.parent


def nested_in_a(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    root = a / "nested"
    root.mkdir()
    shutil.copy(a / "orch.db", root / "orch.db")
    shutil.copy(a / qa_fixture_db.MARKER_NAME, root / qa_fixture_db.MARKER_NAME)
    return root


def marker_over_b_db(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    root = a.parent / "forged"
    root.mkdir()
    shutil.copy(a / qa_fixture_db.MARKER_NAME, root / qa_fixture_db.MARKER_NAME)
    (root / "orch.db").symlink_to(b / "orch.db")
    return root


def claimed_without_baseline(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    root = a.parent / "bare"
    root.mkdir()
    shutil.copy(a / "orch.db", root / "orch.db")
    qa_fixture_db.claim(root, "orch.db", lane="dashboard", run_id="run-1", env=os.environ)
    return root


def inherited(name: str, value: Callable[[Path], str]) -> Setup:
    def setup(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
        mp.setenv(name, value(a))
        return a

    return setup


def home_state_is_a(a: Path, b: Path, mp: pytest.MonkeyPatch) -> Path:
    state = Path(os.environ["HOME"]) / ".local" / "state"
    state.mkdir(parents=True)
    (state / "factory").symlink_to(a, target_is_directory=True)
    return a


REFUSALS = {
    "stale-run": (reclaim("dashboard", "run-2"), "stale run handle"),
    "other-lane": (reclaim("other", "run-1"), "stale run handle"),
    "unclaimed-copy": (unclaimed_copy, "missing lane marker"),
    "symlink-to-root": (symlink_to_a, "missing, a symlink or not a directory"),
    "parent-of-root": (parent_of_a, "missing lane marker"),
    "nested-in-root": (nested_in_a, "is inside lane root"),
    "marker-over-another-db": (marker_over_b_db, "database orch.db is not a singly linked regular file"),
    "no-baseline": (claimed_without_baseline, "no baseline"),
    "inherited-orch-db": (inherited("ORCH_DB", lambda a: str(a / "orch.db")), "production target"),
    "inherited-state-dir": (inherited("ORCH_STATE_DIR", str), "production target"),
    "home-state-dir": (home_state_is_a, "production target"),
}


@pytest.mark.parametrize("command", ["roundtrip", "reset"])
@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refuses_before_mutation(
    tmp_path: Path,
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    command: str,
) -> None:
    lanes, out = tmp_path / "lanes", tmp_path / "out"
    a, b = lanes / "a", lanes / "b"
    assert qa_dashboard_reset.main(["seed", *lane_args(a)]) == 0
    assert qa_dashboard_reset.main(["seed", "--root", str(b), "--lane", "other", "--run-id", "run-1"]) == 0
    setup, reason = REFUSALS[case]
    root = setup(a, b, monkeypatch)
    before = tree(lanes)
    capsys.readouterr()

    argv = [command, *lane_args(root)] + (["--out", str(out)] if command == "roundtrip" else [])
    assert qa_dashboard_reset.main(argv) == 2

    assert reason in capsys.readouterr().err
    assert tree(lanes) == before
    assert not out.exists()
    assert fresh_title(a) == fresh_title(b) == SEEDED


@pytest.mark.parametrize("case", ["inherited-orch-db", "inherited-state-dir"])
def test_inherited_location_setup_is_undone_with_the_test(tmp_path: Path, env: dict[str, str], case: str) -> None:
    lanes = tmp_path / "lanes"
    with pytest.MonkeyPatch.context() as mp:
        REFUSALS[case][0](lanes / "a", lanes / "b", mp)
        assert any(name in os.environ for name in ("ORCH_DB", "ORCH_STATE_DIR"))

    assert not any(name in os.environ for name in ("ORCH_DB", "ORCH_STATE_DIR"))


def test_refusal_after_the_probe_write_is_not_a_decline(
    tmp_path: Path, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, out = tmp_path / "lane", tmp_path / "out"
    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 0

    def refuse(handle: qa_fixture_db.LaneHandle, *, env: object = None) -> None:
        raise qa_fixture_db.FixtureRefused("stale run handle: re-claimed mid-run")

    monkeypatch.setattr(qa_fixture_db, "restore", refuse)

    assert qa_dashboard_reset.main(["roundtrip", *lane_args(root), "--out", str(out)], env=env) == 1

    assert not (out / "roundtrip.json").exists()


def non_empty_dir(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "full"
    root.mkdir()
    (root / "keep").write_text("keep")
    return root, {}


def regular_file(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "file"
    root.write_text("keep")
    return root, {}


def symlink_to_empty_dir(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    (tmp_path / "empty").mkdir()
    root = tmp_path / "link"
    root.symlink_to(tmp_path / "empty", target_is_directory=True)
    return root, {}


def default_state_dir(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    return home / ".local" / "state" / "factory" / "lane", {}


def home_relative_state_dir(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    return home / "state" / "lane", {"ORCH_STATE_DIR": "~/state"}


def home_relative_db(tmp_path: Path, home: Path) -> tuple[Path, dict[str, str]]:
    return home / "prod", {"ORCH_DB": "~/prod/orch.db"}


SEED_REFUSALS = {
    "non-empty-dir": (non_empty_dir, "no isolation"),
    "regular-file": (regular_file, "no isolation"),
    "symlink-to-empty-dir": (symlink_to_empty_dir, "no isolation"),
    "default-state-dir": (default_state_dir, "production target"),
    "home-relative-state-dir": (home_relative_state_dir, "production target"),
    "home-relative-db": (home_relative_db, "production target"),
}


@pytest.mark.parametrize("case", sorted(SEED_REFUSALS))
def test_seed_refuses_a_non_empty_or_live_root(
    tmp_path: Path, env: dict[str, str], capsys: pytest.CaptureFixture[str], case: str
) -> None:
    setup, reason = SEED_REFUSALS[case]
    root, extra = setup(tmp_path, Path(env["HOME"]))
    before = tree(tmp_path)

    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env={**env, **extra}) == 2

    assert reason in capsys.readouterr().err
    assert tree(tmp_path) == before
