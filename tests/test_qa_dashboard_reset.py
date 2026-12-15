import json
import sqlite3
import time
from pathlib import Path

import pytest

from lib import dashboard_cli, qa_fixture_db
from scripts import qa_dashboard_reset

REPO = "maxharris1/factory"
SEEDED = "Show the live run on the ticket page"
PROBE = "reset-probe-run-1"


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


def test_seed_refuses_the_production_state_dir(tmp_path: Path, env: dict[str, str]) -> None:
    root = Path(env["HOME"]) / ".local" / "state" / "factory" / "lane"

    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env=env) == 2

    assert not Path(env["HOME"]).exists()


def test_seed_refuses_a_home_relative_production_db_before_writing(tmp_path: Path, env: dict[str, str]) -> None:
    root = Path(env["HOME"]) / "prod"

    assert qa_dashboard_reset.main(["seed", *lane_args(root)], env={**env, "ORCH_DB": "~/prod/orch.db"}) == 2

    assert not root.exists()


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
