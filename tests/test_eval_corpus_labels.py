import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from lib import cli, epoch
from lib.feeder import store as feeder
from tests.test_dashboard import make_db
from tests.test_post_ship import DAY, HEAD, REPO, _item, _main_fix, _merged, _ship

T = epoch.read("2026-01-01T00:00:00Z")


def _snapshot(path: Path, ships: dict[str, float], overruled: tuple[str, ...] = ()) -> Path:
    make_db(path)
    with closing(sqlite3.connect(path)) as db, db:
        feeder.ensure_tables(db)
        for ticket, at in ships.items():
            _ship(db, ticket, at)
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at, source) "
            "VALUES (?, '99', 'building', ?, 'test')",
            (REPO, T + 20 * DAY),
        )
        db.executemany(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, '1', 'overruled-finding')",
            [(REPO, ticket) for ticket in overruled],
        )
    return path


def _rows(db: Path, out: Path, *args: str) -> dict[str, tuple[str, str]]:
    assert cli.main(["eval-corpus", "export", "--db", str(db), "--out", str(out), *args]) == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    return {row["ticket_id"]: (row["label"], row["source"]) for row in rows}


def test_overruled_clean_ship_is_negative_false_positive(tmp_path):
    db = _snapshot(tmp_path / "orch.db", {"30": T, "31": T}, overruled=("30",))
    assert _rows(db, tmp_path / "c.jsonl") == {
        "30": ("negative", "overruled-false-positive"),
        "31": ("negative", "clean-shipped"),
    }


def test_overruled_ticket_with_open_window_is_not_exported(tmp_path):
    db = _snapshot(tmp_path / "orch.db", {"30": T + 15 * DAY}, overruled=("30",))
    assert _rows(db, tmp_path / "c.jsonl") == {}


def _revert(db: sqlite3.Connection) -> None:
    _item(db, "90", 'Revert "#30: change"', T + DAY)


def _main_break(db: sqlite3.Connection) -> None:
    _merged(db, "30", HEAD)
    _main_fix(db, T + 60, last_head=HEAD)


def _fix(db: sqlite3.Connection) -> None:
    _item(db, "91", "fix: repair #30", T + DAY)


@pytest.mark.parametrize(
    ("regress", "source"), [(_revert, "revert"), (_main_break, "main-fix"), (_fix, "regression-fix")]
)
def test_overruled_regression_stays_positive(tmp_path, regress, source):
    db = _snapshot(tmp_path / "orch.db", {"30": T}, overruled=("30",))
    with closing(sqlite3.connect(db)) as connection, connection:
        regress(connection)
    assert _rows(db, tmp_path / "c.jsonl") == {"30": ("positive", source)}


def _git(repo: Path, *args: str, at: float | None = None) -> str:
    env = dict(os.environ)
    if at is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{int(at)} +0000"
    config = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", "-C", str(repo), *config, *args], capture_output=True, text=True, check=True, env=env
    ).stdout.strip()


def _commit(repo: Path, at: float, message: str, *paths: str) -> str:
    for path in paths:
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"{message}\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message, at=at)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def mined(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, T - DAY, "base", "README.md")
    heads = {
        "20": _commit(repo, T, "#20: add r", "lib/r.py"),
        "21": _commit(repo, T + 60, "#21: change a and b", "lib/a.py", "lib/b.py"),
        "23": _commit(repo, T + 120, "#23: change c", "lib/c.py", "tests/test_c.py"),
    }
    _git(repo, "revert", "--no-edit", heads["20"], at=T + DAY)
    _commit(repo, T + DAY + 60, "fix(c): tests only", "tests/test_c.py", "docs/c.md")
    _commit(repo, T + DAY + 120, "chore(c): not a fix", "lib/c.py")
    heads["22"] = _commit(repo, T + 2 * DAY, "#22: change a again", "lib/a.py")
    _commit(repo, T + 3 * DAY, "fix(a): repair a", "lib/a.py")
    _commit(repo, T + 8 * DAY, "fix: late c fix", "lib/c.py")
    heads["24"] = _commit(repo, T + 15 * DAY, "#24: change d", "lib/d.py")
    _commit(repo, T + 16 * DAY, "Fix: repair d", "lib/d.py")
    ships = {"20": T, "21": T + 60, "22": T + 2 * DAY, "23": T + 120, "24": T + 15 * DAY}
    db = _snapshot(tmp_path / "orch.db", ships, overruled=("21", "24"))
    with closing(sqlite3.connect(db)) as connection, connection:
        for ticket, sha in heads.items():
            _merged(connection, ticket, sha)
    return db, repo


def test_repo_mines_reverts_and_most_recent_overlapping_fix_forward(mined, tmp_path):
    db, repo = mined
    status, head = _git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")
    assert _rows(db, tmp_path / "c.jsonl", "--repo", str(repo)) == {
        "20": ("positive", "revert"),
        "21": ("negative", "overruled-false-positive"),
        "22": ("positive", "regression-fix"),
        "23": ("negative", "clean-shipped"),
        "24": ("positive", "regression-fix"),
    }
    assert (_git(repo, "status", "--porcelain"), _git(repo, "rev-parse", "HEAD")) == (status, head)


def test_without_repo_nothing_is_git_mined(mined, tmp_path):
    db, _ = mined
    assert _rows(db, tmp_path / "c.jsonl") == {
        "20": ("negative", "clean-shipped"),
        "21": ("negative", "overruled-false-positive"),
        "22": ("negative", "clean-shipped"),
        "23": ("negative", "clean-shipped"),
    }


def test_export_round_trips_through_score(mined, tmp_path, capsys):
    db, repo = mined
    corpus = tmp_path / "c.jsonl"
    _rows(db, corpus, "--repo", str(repo))
    predictions = tmp_path / "p.jsonl"
    predictions.write_text(
        "".join(
            json.dumps({"id": f"{REPO}#{ticket}", "flagged": flagged}) + "\n"
            for ticket, flagged in (("20", False), ("21", True), ("22", True), ("23", False))
        ),
        encoding="utf-8",
    )
    argv = ["eval-corpus", "score", "--corpus", str(corpus), "--predictions", str(predictions), "--json"]
    assert cli.main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {key: payload[key] for key in ("tp", "fp", "tn", "fn", "recall", "precision", "f1", "fp_rate")} == {
        "tp": 1,
        "fp": 1,
        "tn": 1,
        "fn": 2,
        "recall": 0.3333,
        "precision": 0.5,
        "f1": 0.4,
        "fp_rate": 0.5,
    }
    assert payload["missing"] == [f"{REPO}#24"]

    corpus.write_text('{"id": "a", "label": "positive", "source": "overruled-hold"}\n', encoding="utf-8")
    assert cli.main(argv) == 1
    assert capsys.readouterr().err.startswith(f"{corpus}:1: source must be one of")
