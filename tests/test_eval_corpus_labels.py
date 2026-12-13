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


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, T - 2 * DAY, "base", "README.md")
    return repo


def _heads(db: Path, heads: dict[str, str]) -> None:
    with closing(sqlite3.connect(db)) as connection, connection:
        for ticket, sha in heads.items():
            _merged(connection, ticket, sha)


def _branch_head(repo: Path, at: float, message: str, *paths: str) -> str:
    _git(repo, "checkout", "-qb", f"b{int(at)}")
    head = _commit(repo, at, message, *paths)
    _git(repo, "checkout", "-q", "-")
    return head


def test_revert_of_squash_commit_finds_shipped_pr(tmp_path):
    repo = _repo(tmp_path)
    heads = {
        "100": _branch_head(repo, T - 3600, "add widget", "lib/w.py"),
        "110": _branch_head(repo, T - 1800, "add x", "lib/x.py"),
    }
    squash = _commit(repo, T, "#90: feat: add widget (#100)", "lib/w.py")
    _commit(repo, T + 60, "#91: feat: add x (#110)", "lib/x.py")
    _git(repo, "revert", "--no-edit", squash, at=T + DAY)
    _commit(repo, T + DAY + 60, "fix(x): repair x", "lib/x.py")
    db = _snapshot(tmp_path / "orch.db", {"100": T, "110": T + 60}, overruled=("100", "110"))
    _heads(db, heads)
    assert _rows(db, tmp_path / "c.jsonl", "--repo", str(repo)) == {
        "100": ("positive", "revert"),
        "110": ("positive", "regression-fix"),
    }

    with closing(sqlite3.connect(db)) as connection, connection:
        _ship(connection, "100", T, repo="other/repo")
    out = tmp_path / "c.jsonl"
    assert cli.main(["eval-corpus", "export", "--db", str(db), "--out", str(out), "--repo", str(repo)]) == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    assert {row["id"]: row["source"] for row in rows} == {
        f"{REPO}#100": "revert",
        f"{REPO}#110": "regression-fix",
        "other/repo#100": "clean-shipped",
    }


def test_squash_revert_resolves_repo_from_origin_without_branch_objects(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    squash = _commit(repo, T, "#90: feat: add widget (#100)", "lib/w.py")
    _git(repo, "revert", "--no-edit", squash, at=T + DAY)
    db = _snapshot(tmp_path / "orch.db", {"100": T}, overruled=("100",))
    _heads(db, {"100": HEAD})
    with closing(sqlite3.connect(db)) as connection, connection:
        _ship(connection, "250", T - DAY, repo="other/project")
        _ship(connection, "100", T, repo="other/project")
    out = tmp_path / "c.jsonl"
    assert cli.main(["eval-corpus", "export", "--db", str(db), "--out", str(out), "--repo", str(repo)]) == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    assert {row["id"]: (row["label"], row["source"]) for row in rows} == {
        f"{REPO}#100": ("positive", "revert"),
        "other/project#100": ("negative", "clean-shipped"),
        "other/project#250": ("negative", "clean-shipped"),
    }


@pytest.mark.parametrize("tracked", [True, False])
@pytest.mark.parametrize("tips", ["absent", "original", "fork"])
def test_squash_revert_ignores_tickets_of_secondary_remotes(tmp_path, tracked, tips):
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    heads = {"100": _branch_head(repo, T - 3600, "add widget", "lib/w.py") if tips == "original" else HEAD}
    fork_head = _branch_head(repo, T, "fork widget", "lib/f.py") if tips == "fork" else "f" * 40
    squash = _commit(repo, T, "#90: feat: add widget (#100)", "lib/w.py")
    _git(repo, "revert", "--no-edit", squash, at=T + DAY)
    if tracked:
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(repo, "branch", "-u", "origin/main")
    db = _snapshot(tmp_path / "orch.db", {"100": T}, overruled=("100",))
    _heads(db, heads)
    with closing(sqlite3.connect(db)) as connection, connection:
        _ship(connection, "100", T + 3 * 3600, repo="other/factory")
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, merged_head) "
            "VALUES ('other/factory', '100', 'merged', ?)",
            (fork_head,),
        )
        connection.execute(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) "
            "VALUES ('other/factory', '100', '2', 'overruled-finding')"
        )
    out = tmp_path / "c.jsonl"
    until = ["--until", "2026-01-20T00:00:00Z"]
    argv = ["eval-corpus", "export", "--db", str(db), "--out", str(out), "--repo", str(repo), *until]
    expected = {
        f"{REPO}#100": ("positive", "revert"),
        "other/factory#100": ("negative", "overruled-false-positive"),
    }
    for remote in ("", "fork"):
        if remote:
            _git(repo, "remote", "add", remote, "git@github.com:other/factory.git")
        assert cli.main(argv) == 0
        rows = [json.loads(line) for line in out.read_bytes().splitlines()]
        assert {row["id"]: (row["label"], row["source"]) for row in rows} == expected


def test_squash_revert_ignores_single_repo_snapshot_of_another_remote(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    squash = _commit(repo, T, "#90: feat: add widget (#100)", "lib/w.py")
    _git(repo, "revert", "--no-edit", squash, at=T + DAY)
    db = _snapshot(tmp_path / "orch.db", {})
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DELETE FROM ticket_transitions")
        _ship(connection, "100", T, repo="other/factory")
        connection.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at, source) "
            "VALUES ('other/factory', '99', 'building', ?, 'test')",
            (T + 20 * DAY,),
        )
    out = tmp_path / "c.jsonl"
    assert cli.main(["eval-corpus", "export", "--db", str(db), "--out", str(out), "--repo", str(repo)]) == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    assert {row["id"]: (row["label"], row["source"]) for row in rows} == {
        "other/factory#100": ("negative", "clean-shipped"),
    }


def test_explicit_revert_sha_beats_matching_title(tmp_path):
    repo = _repo(tmp_path)
    heads = {
        "101": _commit(repo, T, "Update defaults", "lib/a.py"),
        "102": _commit(repo, T + DAY, "Update defaults", "lib/b.py"),
    }
    _git(repo, "revert", "--no-edit", heads["102"], at=T + 2 * DAY)
    db = _snapshot(tmp_path / "orch.db", {"101": T, "102": T + DAY}, overruled=("101", "102"))
    _heads(db, heads)
    assert _rows(db, tmp_path / "c.jsonl", "--repo", str(repo)) == {
        "101": ("negative", "overruled-false-positive"),
        "102": ("positive", "revert"),
    }


def test_pr_only_revert_resolves_feeder_pr_number(tmp_path):
    repo = _repo(tmp_path)
    heads = {"ABC-123": _commit(repo, T, "ABC-123: change", "lib/a.py")}
    _commit(repo, T + DAY, "Revert PR #103", "lib/a.py")
    db = _snapshot(tmp_path / "orch.db", {"ABC-123": T}, overruled=("ABC-123",))
    _heads(db, heads)
    with closing(sqlite3.connect(db)) as connection, connection:
        _item(connection, "7", "Change a", T - 2 * DAY, ticket="ABC-123")
        connection.execute("UPDATE feeder_items SET pr_number = '103' WHERE ticket_id = 'ABC-123'")
    assert _rows(db, tmp_path / "c.jsonl", "--repo", str(repo)) == {"ABC-123": ("positive", "revert")}


def _git_fix_forward(tmp_path: Path, db: Path) -> list[str]:
    repo = _repo(tmp_path)
    _heads(db, {
        "40": _commit(repo, T, "#40: report", "lib/report.py"),
        "41": _commit(repo, T + DAY, "#41: report again", "lib/report.py"),
    })
    _commit(repo, T + 2 * DAY, "fix(report): correct summary", "lib/report.py")
    return ["--repo", str(repo)]


def _feeder_fix_forward(tmp_path: Path, db: Path) -> list[str]:
    with closing(sqlite3.connect(db)) as connection, connection:
        _item(connection, "140", "Report", T - 2 * DAY, ticket="40")
        _item(connection, "141", "Report again", T - 2 * DAY, ticket="41")
        _item(connection, "142", "fix(report): correct summary", T + 2 * DAY)
        connection.execute("UPDATE feeder_items SET touches = '[\"lib/report.py\"]'")
    return []


@pytest.mark.parametrize("fix_forward", [_git_fix_forward, _feeder_fix_forward])
def test_export_bounds_keep_fix_on_most_recent_ship(tmp_path, fix_forward):
    db = _snapshot(tmp_path / "orch.db", {"40": T, "41": T + DAY})
    args = fix_forward(tmp_path, db)
    out = tmp_path / "c.jsonl"
    assert _rows(db, out, *args, "--until", "2026-01-03T23:59:59Z") == {"41": ("positive", "regression-fix")}
    assert _rows(db, out, *args, "--until", "2026-01-01T23:59:59Z") == {}


def test_overruled_regression_is_positive_before_window_closes(tmp_path, capsys):
    repo = _repo(tmp_path)
    db = _snapshot(tmp_path / "orch.db", {"50": T + DAY}, overruled=("50",))
    _heads(db, {"50": _commit(repo, T + DAY, "#50: report", "lib/report.py")})
    _commit(repo, T + 2 * DAY, "fix(report): correct summary", "lib/report.py")
    out = tmp_path / "c.jsonl"
    until = ("--until", "2026-01-03T23:59:59Z")
    assert _rows(db, out, "--repo", str(repo), *until) == {"50": ("positive", "regression-fix")}
    assert cli.main(["--help"]) == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Regressed tickets, overruled or not, are positive as soon as the regression lands." in help_text
    assert "Clean and overruled tickets with no regression are negative" in help_text
