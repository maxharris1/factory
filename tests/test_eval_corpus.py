import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from lib import cli, epoch, eval_report
from lib.feeder import store as feeder
from lib.redact import redact
from tests.test_dashboard import add_job, make_db
from tests.test_post_ship import DAY, HEAD, REPO, _item, _main_fix, _merged, _ship


def _write(path: Path, rows: list) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _corpus_row(id_: str, label: str) -> dict:
    source = "revert" if label == "positive" else "clean-shipped"
    return {"id": id_, "label": label, "source": source, "files": [], "summary": ""}


@pytest.fixture
def scored(tmp_path):
    corpus = [_corpus_row(f"p{i}", "positive") for i in range(4)]
    corpus += [_corpus_row(f"n{i}", "negative") for i in range(6)]
    predictions = [{"id": f"p{i}", "flagged": True} for i in range(3)]
    predictions += [{"id": "n0", "flagged": True, "category": "risk", "reason": "x"}]
    predictions += [{"id": f"n{i}", "flagged": False} for i in range(1, 6)]
    predictions += [{"id": "ghost", "flagged": True}]
    return (
        str(_write(tmp_path / "corpus.jsonl", corpus)),
        str(_write(tmp_path / "predictions.jsonl", predictions)),
    )


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(["eval-corpus", "score", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def test_score_json_has_exact_counts_ratios_and_ids(capsys, scored):
    corpus, predictions = scored
    code, out, err = _run(capsys, "--corpus", corpus, "--predictions", predictions, "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "total": 10,
        "tp": 3,
        "fp": 1,
        "tn": 5,
        "fn": 1,
        "recall": 0.75,
        "precision": 0.75,
        "f1": 0.75,
        "fp_rate": 0.1667,
        "missing": ["p3"],
        "extra": ["ghost"],
        "thresholds": {"min_recall": None, "max_fp_rate": None},
        "passed": True,
    }


def test_score_text_lists_every_metric(capsys, scored):
    corpus, predictions = scored
    code, out, _ = _run(capsys, "--corpus", corpus, "--predictions", predictions)
    assert code == 0
    assert out.splitlines() == [
        "total: 10",
        "tp: 3",
        "fp: 1",
        "tn: 5",
        "fn: 1",
        "recall: 0.7500",
        "precision: 0.7500",
        "f1: 0.7500",
        "fp_rate: 0.1667",
        "missing: p3",
        "extra: ghost",
    ]


def test_zero_denominators_are_null_and_na(capsys, tmp_path):
    corpus = str(_write(tmp_path / "c.jsonl", [_corpus_row("n0", "negative")]))
    predictions = str(_write(tmp_path / "p.jsonl", []))
    code, out, _ = _run(capsys, "--corpus", corpus, "--predictions", predictions, "--json")
    payload = json.loads(out)
    assert code == 0
    assert (payload["tn"], payload["missing"]) == (1, ["n0"])
    assert [payload[k] for k in ("recall", "precision", "f1", "fp_rate")] == [None, None, None, 0.0]
    _, text, _ = _run(capsys, "--corpus", corpus, "--predictions", predictions)
    assert "recall: n/a" in text and "f1: n/a" in text and "extra: none" in text


@pytest.mark.parametrize(
    ("gates", "code", "message"),
    [
        (("--min-recall", "0.75", "--max-fp-rate", "0.1667"), 0, None),
        (("--min-recall", "0.8"), 2, "recall 0.7500 is below --min-recall 0.8"),
        (("--max-fp-rate", "0.1"), 2, "fp_rate 0.1667 is above --max-fp-rate 0.1"),
    ],
)
def test_gates_set_the_exit_code(capsys, scored, gates, code, message):
    corpus, predictions = scored
    got, out, err = _run(capsys, "--corpus", corpus, "--predictions", predictions, "--json", *gates)
    assert got == code
    assert json.loads(out)["passed"] is (code == 0)
    assert err == ("" if message is None else message + "\n")


def test_undefined_gated_ratio_fails(capsys, tmp_path):
    corpus = str(_write(tmp_path / "c.jsonl", [_corpus_row("n0", "negative")]))
    predictions = str(_write(tmp_path / "p.jsonl", [{"id": "n0", "flagged": False}]))
    code, _, err = _run(capsys, "--corpus", corpus, "--predictions", predictions, "--min-recall", "0")
    assert code == 2
    assert "recall n/a is below --min-recall 0.0" in err


@pytest.mark.parametrize("flag", ["--min-recall", "--max-fp-rate"])
@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("nan", "must be a finite number: 'nan'"),
        ("inf", "must be a finite number: 'inf'"),
        ("-inf", "must be a finite number: '-inf'"),
        ("abc", "invalid float value: 'abc'"),
    ],
)
def test_bad_threshold_is_a_usage_error(capsys, scored, flag, value, reason):
    code, out, err = _run(capsys, "--corpus", scored[0], "--predictions", scored[1], f"{flag}={value}", "--json")
    assert code == 2
    assert out == ""
    assert f"argument {flag}: {reason}" in err


@pytest.mark.parametrize(
    ("which", "lines", "line", "reason"),
    [
        ("corpus", ['{"id": "a", "label": "positive", "source": "revert"}', "{oops"], 2, "bad JSON"),
        ("corpus", ["[1, 2]"], 1, "not a JSON object"),
        ("corpus", ['{"label": "positive", "source": "revert"}'], 1, "missing or non-string id"),
        ("corpus", ['{"id": 7, "label": "positive", "source": "revert"}'], 1, "missing or non-string id"),
        ("corpus", ['{"id": "a", "label": "maybe", "source": "revert"}'], 1, "label must be one of"),
        ("corpus", ['{"id": "a", "label": "negative", "source": "nope"}'], 1, "source must be one of"),
        ("corpus", ['{"id": "a", "label": "negative"}'], 1, "source must be one of"),
        (
            "corpus",
            ['{"id": "a", "label": "negative", "source": "clean-shipped"}'] * 2,
            2,
            "duplicate id 'a'",
        ),
        ("predictions", ['{"id": "a", "flagged": "yes"}'], 1, "flagged must be true or false"),
        ("predictions", ['{"id": "a"}'], 1, "flagged must be true or false"),
        ("predictions", ['{"id": "a", "flagged": true}', "", '{"id": "b", "flagged": true}'], 2, "bad JSON"),
        ("predictions", ['{"id": "a", "flagged": true}', '{"id": "a", "flagged": false}'], 2, "duplicate id"),
        ("predictions", ['{"id": "a", "flagged": true, "reason": NaN}'], 1, "bad JSON"),
        ("predictions", ['{"id": "a", "flagged": true, "score": Infinity}'], 1, "bad JSON"),
        ("corpus", ['{"id": "a", "label": "positive", "source": "revert", "w": -Infinity}'], 1, "bad JSON"),
        ("predictions", ["[" * 100_000 + "]" * 100_000], 1, "bad JSON"),
        ("predictions", ['{"id": "\\ud800", "flagged": true}'], 1, "id is not valid Unicode"),
        ("corpus", ['{"id": "\\udc00", "label": "positive", "source": "revert"}'], 1, "id is not valid Unicode"),
        ("corpus", ['{"id": "a", "label": [], "source": "revert"}'], 1, "label must be one of"),
        ("corpus", ['{"id": "a", "label": {}, "source": "revert"}'], 1, "label must be one of"),
        ("corpus", ['{"id": "a", "label": "positive", "source": []}'], 1, "source must be one of"),
        ("corpus", ['{"id": "a", "label": "positive", "source": {"k": 1}}'], 1, "source must be one of"),
    ],
)
def test_malformed_jsonl_exits_1_naming_path_and_line(capsys, tmp_path, which, lines, line, reason):
    files = {
        "corpus": tmp_path / "c.jsonl",
        "predictions": tmp_path / "p.jsonl",
    }
    _write(files["corpus"], [_corpus_row("a", "positive")])
    _write(files["predictions"], [{"id": "a", "flagged": True}])
    files[which].write_text("\n".join(lines) + "\n", encoding="utf-8")
    code, out, err = _run(
        capsys, "--corpus", str(files["corpus"]), "--predictions", str(files["predictions"]), "--json"
    )
    assert (code, out) == (1, "")
    assert err.startswith(f"{files[which]}:{line}: {reason}")


def test_invalid_utf8_names_its_line(capsys, tmp_path):
    corpus = str(_write(tmp_path / "c.jsonl", [_corpus_row("a", "positive"), _corpus_row("b", "negative")]))
    predictions = tmp_path / "p.jsonl"
    predictions.write_bytes(b'{"id": "a", "flagged": true}\n{"id": "b", "flagged": false, "reason": "\xff"}\n')
    code, out, err = _run(capsys, "--corpus", corpus, "--predictions", str(predictions))
    assert (code, out) == (1, "")
    assert err.startswith(f"{predictions}:2: not UTF-8")


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85"])
def test_unicode_line_breaks_inside_strings_stay_in_one_record(capsys, tmp_path, separator):
    corpus = tmp_path / "c.jsonl"
    corpus.write_text(
        f'{{"id": "a", "label": "positive", "source": "revert", "summary": "x{separator}y"}}\n',
        encoding="utf-8",
    )
    predictions = tmp_path / "p.jsonl"
    predictions.write_text(f'{{"id": "a", "flagged": true, "reason": "ok{separator}yes"}}\n', encoding="utf-8")
    code, out, err = _run(capsys, "--corpus", str(corpus), "--predictions", str(predictions), "--json")
    assert (code, err) == (0, "")
    assert json.loads(out)["tp"] == 1


def test_carriage_return_whitespace_stays_in_one_record(capsys, tmp_path):
    corpus = tmp_path / "c.jsonl"
    corpus.write_bytes(b'{"id": "a",\r"label": "positive", "source": "revert"}\r\n')
    predictions = tmp_path / "p.jsonl"
    predictions.write_bytes(b'{"id": "a",\r"flagged": true}\r\n')
    code, out, err = _run(capsys, "--corpus", str(corpus), "--predictions", str(predictions), "--json")
    assert (code, err) == (0, "")
    assert json.loads(out)["tp"] == 1


def test_trailing_blank_lines_are_allowed(capsys, tmp_path):
    corpus = tmp_path / "c.jsonl"
    corpus.write_text(json.dumps(_corpus_row("a", "positive")) + "\n\n\n", encoding="utf-8")
    predictions = str(_write(tmp_path / "p.jsonl", [{"id": "a", "flagged": True}]))
    code, out, _ = _run(capsys, "--corpus", str(corpus), "--predictions", predictions)
    assert code == 0
    assert "recall: 1.0000" in out


def test_unreadable_file_exits_1(capsys, tmp_path):
    predictions = str(_write(tmp_path / "p.jsonl", []))
    code, out, err = _run(capsys, "--corpus", str(tmp_path / "absent.jsonl"), "--predictions", predictions)
    assert (code, out) == (1, "")
    assert err.startswith(f"{tmp_path / 'absent.jsonl'}: ")


def test_unknown_subcommand_is_a_usage_error(capsys):
    assert cli.main(["eval-corpus", "unknown"]) == 2
    assert "expected subcommand: score, export or cohort" in capsys.readouterr().err


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "orch #1.db"
    make_db(path)
    ship_at = epoch.read("2026-01-01T00:00:00Z")
    with closing(sqlite3.connect(path)) as db, db:
        feeder.ensure_tables(db)
        for ticket in ("15", "11", "14", "12", "13"):
            _ship(db, ticket, ship_at, repo=REPO.upper())
        _ship(db, "15", ship_at + DAY)
        _ship(db, "16", ship_at + 1)
        _ship(db, "10", ship_at - 1)
        _ship(db, "17", ship_at + 6 * DAY)
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, to_state, at, source) "
            "VALUES (?, '18', 'building', ?, 'test')",
            (REPO, ship_at + 7 * DAY),
        )
        _merged(db, "12", HEAD.upper())
        _merged(db, "13", "invalid-head")
        _item(db, "90", 'Revert "#11: change"', ship_at + DAY)
        _main_fix(db, ship_at + 60, last_head=HEAD, title="Main broke after #11")
        _item(db, "91", "fix: repair #12 and #13", ship_at + DAY)
        title = "Contact dev@example.org with ghp_" + "x" * 24
        _item(db, "92", title, ship_at - DAY, ticket="12")
        db.executemany(
            "INSERT INTO review_events (repo, ticket_id, comment_id, outcome) VALUES (?, ?, '1', ?)",
            [(REPO, t, "overruled-finding") for t in ("13", "14", "17", "18")]
            + [(REPO, "15", "approved")],
        )
    return path


def _export(db, out, *args):
    return cli.main(["eval-corpus", "export", "--db", str(db), "--out", str(out), *args])


def test_export_orders_one_record_per_shipment_and_prioritizes_positive_sources(snapshot, tmp_path):
    out = tmp_path / "corpus.jsonl"
    assert _export(snapshot, out, "--since", "2026-01-01T00:00:00Z") == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    assert [(row["ticket_id"], row["label"], row["source"]) for row in rows] == [
        ("11", "positive", "revert"),
        ("12", "positive", "main-fix"),
        ("13", "positive", "regression-fix"),
        ("14", "negative", "overruled-false-positive"),
        ("15", "negative", "clean-shipped"),
    ]
    assert rows[2]["head"] is None
    assert rows[4]["summary"] == ""
    assert out.read_bytes() == b"".join(
        (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode() for row in rows
    )


@pytest.mark.parametrize(
    ("until", "expected"),
    [
        ("2026-01-06T23:59:59Z", ["11", "12", "13"]),
        ("2026-01-07T23:59:59Z", ["10", "11", "12", "13"]),
        ("2026-01-08T00:00:01Z", ["10", "11", "12", "13", "14", "15", "16"]),
    ],
)
def test_export_until_bounds_shipments_and_closes_clean_windows(snapshot, tmp_path, until, expected):
    out = tmp_path / "corpus.jsonl"
    assert _export(snapshot, out, "--until", until) == 0
    rows = [json.loads(line) for line in out.read_bytes().splitlines()]
    assert [row["ticket_id"] for row in rows] == expected


def test_export_is_repeatable_read_only_and_redacts_summary_but_keeps_hex_head(snapshot, tmp_path):
    snapshot.chmod(0o444)
    before = snapshot.read_bytes()
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    assert _export(snapshot, first) == _export(snapshot, second) == 0
    assert snapshot.read_bytes() == before
    assert first.read_bytes() == second.read_bytes()
    rows = [json.loads(line) for line in first.read_bytes().splitlines()]
    assert next(row for row in rows if row["ticket_id"] == "12") == {
        "id": f"{REPO}#12",
        "repo": REPO,
        "ticket_id": "12",
        "head": HEAD.upper(),
        "label": "positive",
        "source": "main-fix",
        "files": [],
        "summary": "Contact [redacted-email] with [redacted-token]",
    }


def test_export_missing_optional_tables_writes_empty_corpus(tmp_path):
    db, out = tmp_path / "minimal.db", tmp_path / "corpus.jsonl"
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);
            INSERT INTO ticket_transitions VALUES (1, 'a/b', '1', 'merged', 1), (2, 'a/b', '2', 'building', 900000);
        """)
    assert _export(db, out) == 0
    assert out.read_bytes() == b""


def test_export_rejects_output_alias_of_database(snapshot, tmp_path):
    before = snapshot.read_bytes()
    alias = tmp_path / "alias"
    alias.hardlink_to(snapshot)
    assert _export(snapshot, alias) == 1
    assert snapshot.read_bytes() == before


def test_export_rejects_bad_time_and_missing_database(snapshot, tmp_path, capsys):
    out = tmp_path / "corpus.jsonl"
    assert _export(snapshot, out, "--since", "yesterday") == 1
    assert "--since" in capsys.readouterr().err
    missing = tmp_path / "missing.db"
    assert _export(missing, out) == 1
    assert str(missing) in capsys.readouterr().err
    assert not missing.exists() and not out.exists()


def _git(repo: Path, *args: str) -> str:
    config = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", "-C", str(repo), *config, *args], capture_output=True, text=True, check=True
    ).stdout


def test_export_with_repo_fills_files_and_missing_summary_without_touching_git(snapshot, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in ("z.py", "a/b.py", "ops@example.org.txt", "old.py"):
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "mv", "old.py", "new.py")
    for name in ("z.py", "a/b.py", "ops@example.org.txt"):
        (repo / name).write_text("y\n")
    _git(repo, "commit", "-qam", "Contact dev@example.org about #14")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    with closing(sqlite3.connect(snapshot)) as db, db:
        _merged(db, "14", sha.upper())
        _merged(db, "11", "f" * 40)
    status = _git(repo, "status", "--porcelain")

    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    assert _export(snapshot, first, "--repo", str(repo)) == _export(snapshot, second, "--repo", str(repo)) == 0
    assert first.read_bytes() == second.read_bytes()
    assert _git(repo, "status", "--porcelain") == status
    assert _git(repo, "rev-parse", "HEAD").strip() == sha

    rows = {row["ticket_id"]: row for row in map(json.loads, first.read_bytes().splitlines())}
    assert rows["14"]["files"] == ["[redacted-email]", "a/b.py", "new.py", "old.py", "z.py"]
    assert rows["14"]["summary"] == "Contact [redacted-email] about #14"
    assert (rows["11"]["files"], rows["11"]["summary"]) == ([], "")
    assert (rows["12"]["files"], rows["12"]["summary"]) == ([], "Contact [redacted-email] with [redacted-token]")
    assert rows["13"]["files"] == []


def test_export_with_repo_lists_real_paths_git_would_quote(snapshot, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    names = (
        "café.txt", "test@example.org", "z.md", 'say "hi"\t.txt', "back\\slash.txt", "two\nlines.txt",
        "a\rb.txt", "a\nb.txt", "c\r\nd.txt", "test@\rexample.org",
    )
    for name in names:
        (repo / name).write_text("x\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Ajouter café")
    sha = _git(repo, "rev-parse", "HEAD").strip()
    with closing(sqlite3.connect(snapshot)) as db, db:
        _merged(db, "14", sha)

    out = tmp_path / "corpus.jsonl"
    assert _export(snapshot, out, "--repo", str(repo)) == 0
    rows = {row["ticket_id"]: row for row in map(json.loads, out.read_bytes().splitlines())}
    assert rows["14"]["files"] == sorted(map(redact, names))
    assert rows["14"]["files"][:4] == ["[redacted-email]", "[redacted-email]", "a\nb.txt", "ab.txt"]
    assert rows["14"]["summary"] == "Ajouter café"


COHORT_FIXTURE = Path(__file__).parent / "fixtures" / "eval_cohort" / "split_and_revert.json"
SHIP = epoch.read("2026-01-01T00:00:00Z")
CUTOFF = "2026-01-09T00:00:00Z"


@pytest.fixture
def cohort_snapshot(tmp_path):
    path = tmp_path / "cohort.db"
    make_db(path)
    with closing(sqlite3.connect(path)) as db, db:
        feeder.ensure_tables(db)
        for ticket, at in (("20", SHIP), ("31", SHIP), ("32", SHIP + 1), ("33", SHIP + 5 * DAY), ("34", SHIP + 3 * DAY)):
            _ship(db, ticket, at)
            _item(db, ticket, f"#{ticket}: change for dev@example.org", at - 2 * DAY, ticket=ticket)
        _ship(db, "30", SHIP)
        _item(db, "30", "Split parent", SHIP - 3 * DAY, ticket="30")
        db.execute("UPDATE feeder_items SET state = 'split-parent' WHERE issue = '30'")
        db.execute("UPDATE feeder_items SET bug = 1, risk = 'medium' WHERE issue = '32'")
        _merged(db, "20", HEAD)
        _item(db, "90", 'Revert "#20: change"', SHIP + DAY)
        _item(db, "91", 'Revert "#34: change"', SHIP + 9 * DAY)
        _item(db, "92", "Tidy the docs index", SHIP + 7.5 * DAY)
        add_job(db, "j1", repo=REPO, ticket_id="20", state="done", created_at=SHIP - DAY)
        add_job(db, "j2", action="fix", repo=REPO, ticket_id="20", state="done", created_at=SHIP + DAY)
        db.executemany(
            "INSERT INTO job_exposure (job_id, model, cli_version, brief_sha256, skill_paths, host, "
            "factory_revision, recorded_at, skills_lock_sha, brief_template_hash) "
            "VALUES (?, 'm', '1.0', 'b', '[]', 'h', ?, ?, ?, ?)",
            [
                ("j1", "1f05a0da589bd2fe1de0247a6b6f2e7caa01f91f", SHIP - DAY, "a" * 40, "b" * 64),
                ("j2", "c" * 40, SHIP + DAY, "d" * 40, "ghp_" + "x" * 36),
            ],
        )
        db.executemany(
            "INSERT INTO qa_runs (run_id, repo, ticket_id, head, round, job_id, scope, runner, arm, state, result, "
            "started_at, finished_at) VALUES (?, ?, '20', ?, 1, 'j1', 'full', 'r', 'primary', ?, ?, ?, ?)",
            [
                ("q1", REPO, "1" * 40, "reported", "PARTIAL", SHIP - 7200, SHIP - 3600),
                ("q2", REPO, "2" * 40, "running", None, SHIP - 3000, None),
                ("q3", REPO, HEAD, "reported", "PASS", SHIP + 60, SHIP + 3600),
            ],
        )
    return path


def _cohort(db, out, *args):
    return cli.main(["eval-corpus", "cohort", "--db", str(db), "--out", str(out), *args])


def test_cohort_freezes_the_redacted_split_and_revert_fixture(cohort_snapshot, tmp_path):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    before = cohort_snapshot.read_bytes()
    args = ("--since", "2026-01-01T00:00:00Z", "--until", "2026-01-08T00:00:00Z", "--cutoff", CUTOFF)
    assert _cohort(cohort_snapshot, first, *args) == _cohort(cohort_snapshot, second, *args) == 0
    assert cohort_snapshot.read_bytes() == before
    assert first.read_bytes() == second.read_bytes() == COHORT_FIXTURE.read_bytes()
    text = first.read_text()
    assert "example.org" not in text and "ghp_" not in text


@pytest.fixture
def mixed_snapshot(tmp_path):
    path = tmp_path / "mixed.db"
    make_db(path)
    sibling = "other/project"
    with closing(sqlite3.connect(path)) as db, db:
        feeder.ensure_tables(db)
        for ticket in ("20", "21", "22"):
            _ship(db, ticket, SHIP)
        _ship(db, "20", SHIP, repo=sibling)
        _item(db, "20", "Private author text", SHIP - DAY, ticket="20")
        for i, role, at, repo in (
            (4, "fix", SHIP, REPO),
            (3, "review", SHIP - 10, REPO),
            (2, "build", SHIP - 10, REPO),
            (1, "plan", SHIP - 30, REPO),
            (5, "review", SHIP + 1, REPO),
            (6, "build", SHIP - 40, sibling),
        ):
            job = f"{i:032x}"
            add_job(db, job, repo=repo, ticket_id="20", action=role, created_at=at - 2, state="done")
            db.execute(
                "INSERT INTO job_exposure (job_id, harness, model, cli_version, brief_sha256, skill_paths, host, "
                "factory_revision, recorded_at, skills_lock_sha, brief_template_hash) "
                "VALUES (?, 'codex', ?, '1', 'private-brief', '/home/operator', 'private-host', ?, ?, ?, ?)",
                (job, f"model-{i}", str(i) * 40, at, f"a{i}" * 32, f"b{i}" * 32),
            )
        add_job(
            db, "7" * 32, repo=REPO, ticket_id="21", action="build", created_at=SHIP - 2, state="failed",
            detail='{"routing":{"builder":"claude","builder_model":"inferred"}}',
        )
        add_job(db, "8" * 32, repo=REPO, ticket_id="21", action="build", created_at=SHIP - 1, state="done")
        db.execute("UPDATE jobs SET attempt = 2 WHERE id = ?", ("8" * 32,))
        add_job(db, "9" * 32, repo=REPO, ticket_id="21", action="review", created_at=SHIP + 1)
    return path


def test_cohort_attempts_preserve_each_recorded_version_and_retry(mixed_snapshot, tmp_path):
    rows = _records(mixed_snapshot, tmp_path / "attempts.json", "--attempts-for", REPO)
    assert rows["20"]["attempts"] == [
        {
            "role": role, "job_id": f"{i:032x}", "attempt": 1,
            "harness": "codex", "model": f"model-{i}", "factory_revision": str(i) * 40,
            "skills_lock_sha": f"a{i}" * 32, "brief_template_hash": f"b{i}" * 32,
        }
        for i, role in enumerate(("plan", "build", "review", "fix"), 1)
    ]
    assert rows["21"]["attempts"] == [
        {
            "role": "build", "job_id": job, "attempt": number,
            "harness": "unknown", "model": "unknown", "factory_revision": "unknown",
            "skills_lock_sha": "unknown", "brief_template_hash": "unknown",
        }
        for number, job in enumerate(("7" * 32, "8" * 32), 1)
    ]
    assert rows["22"]["attempts"] == []


def test_cohort_attempts_count_unknowns_and_repeat_for_one_repo(mixed_snapshot, tmp_path):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    args = ("--attempts-for", REPO.upper(), "--since", "2026-01-01T00:00:00Z", "--cutoff", CUTOFF)
    assert _cohort(mixed_snapshot, first, *args) == _cohort(mixed_snapshot, second, *args) == 0
    assert first.read_bytes() == second.read_bytes()
    frozen = json.loads(first.read_text())
    assert [row["id"] for row in frozen["records"]] == [f"{REPO}#{n}" for n in (20, 21, 22)]
    assert [row["role"] for row in frozen["records"][0]["attempts"]] == ["plan", "build", "review", "fix"]
    assert frozen["exposure_coverage"] == {
        "total_tickets": 3, "unknown_tickets": 2, "total_attempts": 6, "unknown_attempts": 2,
    }


def test_cohort_attempts_allowlist_fields_without_writing_snapshot(mixed_snapshot, tmp_path):
    with closing(sqlite3.connect(mixed_snapshot)) as db, db:
        db.execute("UPDATE jobs SET recipient = 'operator-42', detail = 'Private brief text'")
        db.execute("UPDATE feeder_items SET risk = 'Private risk text'")
        db.execute("UPDATE job_exposure SET harness = 'operator-42', model = '/home/operator/model', "
                   "brief_template_hash = 'Private template text' WHERE model = 'model-1'")
        db.execute("UPDATE job_exposure SET model = 'dev@example.org' WHERE model = 'model-2'")
        db.execute("UPDATE jobs SET id = 'operator-42' WHERE id = ?", ("7" * 32,))
    before = mixed_snapshot.read_bytes()
    files = set(tmp_path.iterdir())
    out = tmp_path / "attempts.json"
    rows = _records(mixed_snapshot, out, "--attempts-for", REPO)
    assert mixed_snapshot.read_bytes() == before
    assert set(tmp_path.iterdir()) == files | {out}
    assert rows["20"]["risk"] == "unknown"
    plan = rows["20"]["attempts"][0]
    assert plan["harness"] == plan["model"] == plan["brief_template_hash"] == "unknown"
    text = out.read_text()
    assert json.loads(text)["exposure_coverage"]["unknown_attempts"] == 4
    for forbidden in ("operator", "/home", "private", "example.org", "recipient", "skill_paths", "brief_sha256", "detail"):
        assert forbidden not in text.lower()


def test_cohort_attempts_require_a_single_repo_and_a_standalone_snapshot(mixed_snapshot, tmp_path, capsys):
    out = tmp_path / "attempts.json"
    assert _cohort(mixed_snapshot, out, "--attempts-for", "/home/operator/repo") == 1
    assert "OWNER/REPO" in capsys.readouterr().err
    with closing(sqlite3.connect(mixed_snapshot)) as db:
        _ship(db, "23", SHIP)
        db.commit()
        assert _cohort(mixed_snapshot, out, "--attempts-for", REPO) == 1
        assert "WAL" in capsys.readouterr().err
    assert not out.exists()


def test_cohort_attempts_keep_only_dated_legacy_measurements(tmp_path):
    db, out = tmp_path / "legacy.db", tmp_path / "cohort.json"
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.executescript("""
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);
            INSERT INTO ticket_transitions VALUES (1, 'a/b', '1', 'merged', 10);
            CREATE TABLE jobs (id, repo, ticket_id, action, created_at, recipient);
            INSERT INTO jobs VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'a/b', '1', 'plan', 1, 'claude');
            CREATE TABLE job_exposure (job_id, recorded_at, model, factory_revision);
            INSERT INTO job_exposure SELECT id, 2, 'claude-opus-5-5[1m]', 'abcdef0' FROM jobs;
        """)
    before = db.read_bytes()
    [attempt] = _records(db, out, "--attempts-for", "a/b")["1"]["attempts"]
    assert db.read_bytes() == before
    assert attempt == {
        "role": "plan", "job_id": "a" * 32, "attempt": "unknown",
        "harness": "unknown", "model": "claude-opus-5-5[1m]", "factory_revision": "abcdef0",
        "skills_lock_sha": "unknown", "brief_template_hash": "unknown",
    }
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("ALTER TABLE job_exposure DROP COLUMN recorded_at")
    [undated] = _records(db, out, "--attempts-for", "a/b")["1"]["attempts"]
    assert undated == {**attempt, "model": "unknown", "factory_revision": "unknown"}


def test_outcome_work_takes_no_delivery_from_an_administrative_closure(cohort_snapshot, tmp_path):
    out = tmp_path / "cohort.json"
    assert _cohort(cohort_snapshot, out, "--cutoff", CUTOFF) == 0
    work = eval_report.build_metrics(cohort_snapshot).outcome_work

    assert sum(group["delivered"] for group in work["groups"]) == len(json.loads(out.read_text())["records"])
    assert next(row for row in work["outcomes"] if row["id"] == f"{REPO}#30")["status"] != "delivered"


def test_cohort_ignores_evidence_after_the_cutoff(cohort_snapshot, tmp_path):
    out = tmp_path / "cohort.json"
    labels = {}
    for cutoff in (CUTOFF, "2026-01-12T00:00:00Z"):
        assert _cohort(cohort_snapshot, out, "--cutoff", cutoff) == 0
        labels[cutoff] = {row["ticket_id"]: (row["label"], row["source"]) for row in json.loads(out.read_text())["records"]}
    assert labels[CUTOFF]["34"] == ("unknown", "immature")
    assert labels["2026-01-12T00:00:00Z"]["34"] == ("positive", "revert")
    assert labels[CUTOFF]["33"] == ("unknown", "immature")


def test_cohort_without_outcome_tables_labels_every_ship_missing(tmp_path):
    db, out = tmp_path / "minimal.db", tmp_path / "cohort.json"
    with closing(sqlite3.connect(db)) as connection:
        connection.executescript("""
            CREATE TABLE ticket_transitions (id INTEGER PRIMARY KEY, repo, ticket_id, to_state, at);
            INSERT INTO ticket_transitions VALUES (1, 'a/b', '1', 'merged', 1), (2, 'a/b', '2', 'building', 900000);
        """)
    assert _cohort(db, out) == 0
    [record] = json.loads(out.read_text())["records"]
    assert (record["id"], record["label"], record["source"], record["risk"]) == ("a/b#1", "unknown", "missing", "unknown")


def test_cohort_rejects_a_cutoff_before_until(cohort_snapshot, tmp_path, capsys):
    out = tmp_path / "cohort.json"
    assert _cohort(cohort_snapshot, out, "--until", CUTOFF, "--cutoff", "2026-01-02T00:00:00Z") == 1
    assert "--cutoff must not be before --until" in capsys.readouterr().err
    assert not out.exists()


def _records(db, out, *args):
    assert _cohort(db, out, *args) == 0
    return {row["ticket_id"]: row for row in json.loads(out.read_text())["records"]}


def test_the_recorded_cutoff_reproduces_the_default_cohort(cohort_snapshot, tmp_path):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "40", epoch.read("2026-01-14T00:00:00Z") + 0.75)
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    assert _cohort(cohort_snapshot, first) == 0
    frozen = json.loads(first.read_text())
    assert "40" in {row["ticket_id"] for row in frozen["records"]}
    assert _cohort(cohort_snapshot, second, "--cutoff", frozen["cutoff"]) == 0
    assert second.read_bytes() == first.read_bytes()


def test_an_outcome_table_without_post_ship_observation_stays_missing(tmp_path):
    db, out = tmp_path / "state.db", tmp_path / "cohort.json"
    make_db(db)
    with closing(sqlite3.connect(db)) as connection, connection:
        _ship(connection, "50", SHIP)
    record = _records(db, out, "--cutoff", CUTOFF)["50"]
    assert (record["label"], record["source"]) == ("unknown", "missing")


def test_later_facts_do_not_change_inputs_at_an_earlier_cutoff(cohort_snapshot, tmp_path):
    aut0 = "aut0-code/aut0"
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, '14', NULL, 'handed-off', ?, 'test')",
            (aut0, SHIP + DAY),
        )
        _ship(db, "35", SHIP + 5 * DAY)
        _item(db, "35", "#35: change", SHIP + 4 * DAY, ticket="35")
    before = _records(cohort_snapshot, tmp_path / "before.json", "--cutoff", CUTOFF)
    frozen = json.loads((tmp_path / "before.json").read_text())
    assert any("handed-off" in rule for rule in frozen["inclusion"])
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute(
            "INSERT INTO ticket_transitions (repo, ticket_id, from_state, to_state, at, source) "
            "VALUES (?, '14', 'handed-off', 'merged', ?, 'test')",
            (aut0, SHIP + 12 * DAY),
        )
        db.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state, merged_head) VALUES (?, '14', 'merged', ?)",
            (aut0, HEAD),
        )
        db.execute("UPDATE feeder_items SET bug = 1, seen_at = ? WHERE issue = '35'", (SHIP + 10 * DAY,))
    after = _records(cohort_snapshot, tmp_path / "after.json", "--cutoff", CUTOFF)
    assert before["14"]["revision"] is None
    assert before["35"]["work_type"] == "feature"
    assert after["35"]["work_type"] == after["35"]["risk"] == "unknown"
    after["35"] |= {"work_type": "feature", "risk": "low"}
    for ticket in ("31", "32"):
        assert _label(before, ticket) == ("negative", "clean-shipped")
        assert _label(after, ticket) == ("unknown", "undated")
        after[ticket] |= {"label": "negative", "source": "clean-shipped"}
    assert after == before


def test_an_undated_recorded_regression_cannot_settle_a_historical_outcome(cohort_snapshot, tmp_path):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "36", SHIP + 6 * DAY)
        _item(db, "36", "#36: change", SHIP + 4 * DAY, ticket="36")
    before = _records(cohort_snapshot, tmp_path / "before.json", "--cutoff", CUTOFF)
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER)")
        db.executemany("INSERT INTO shipped_outcomes VALUES (?, ?, 1)", [(REPO, "36"), (REPO, "31")])
    after = _records(cohort_snapshot, tmp_path / "after.json", "--cutoff", CUTOFF)
    assert (before["36"]["label"], before["36"]["source"]) == ("unknown", "immature")
    assert (after["36"]["label"], after["36"]["source"]) == ("unknown", "immature")
    assert (after["31"]["label"], after["31"]["source"]) == ("unknown", "undated")


def test_a_dated_recorded_regression_settles_once_known(cohort_snapshot, tmp_path):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute("CREATE TABLE shipped_outcomes (repo TEXT, ticket_id TEXT, revert INTEGER, recorded_at REAL)")
        db.executemany(
            "INSERT INTO shipped_outcomes VALUES (?, ?, 1, ?)",
            [(REPO, "31", SHIP + 2 * DAY), (REPO, "32", SHIP + 10 * DAY)],
        )
    rows = _records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF)
    assert (rows["31"]["label"], rows["31"]["source"]) == ("positive", "revert")
    assert (rows["32"]["label"], rows["32"]["source"]) == ("negative", "clean-shipped")


def test_cohort_of_a_snapshot_without_transitions_is_empty(tmp_path):
    db, out = tmp_path / "empty.db", tmp_path / "cohort.json"
    make_db(db)
    assert _cohort(db, out) == 0
    frozen = json.loads(out.read_text())
    assert (frozen["cutoff"], frozen["records"]) == (None, [])


def test_a_clean_label_needs_its_project_observed_by_the_cutoff(cohort_snapshot, tmp_path):
    clean = _records(cohort_snapshot, tmp_path / "clean.json", "--cutoff", CUTOFF)
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute("DELETE FROM feeder_items WHERE issue = '92'")
        _item(db, "93", "Other project chore", SHIP + 7.5 * DAY, repo="other/project")
    rows = _records(cohort_snapshot, tmp_path / "missing.json", "--cutoff", CUTOFF)
    for ticket in ("31", "32"):
        assert (clean[ticket]["label"], clean[ticket]["source"]) == ("negative", "clean-shipped")
        assert (rows[ticket]["label"], rows[ticket]["source"]) == ("unknown", "missing")


def _label(rows, ticket):
    return rows[ticket]["label"], rows[ticket]["source"]


@pytest.mark.parametrize(
    ("seen", "expected"), [(SHIP + 2 * DAY, ("positive", "regression-fix")), (SHIP + 9 * DAY, ("unknown", "undated"))]
)
def test_a_follow_up_settles_only_with_its_version_known_by_the_cutoff(cohort_snapshot, tmp_path, seen, expected):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "37", SHIP + 6 * DAY)
        _item(db, "72", "investigate #37", SHIP + 7 * DAY, bug=1)
        _ship(db, "38", SHIP)
        _item(db, "73", "investigate #38", SHIP + DAY, bug=1)
        db.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '72'", (SHIP + 10 * DAY,))
        db.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '73'", (seen,))
    rows = _records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF)
    assert _label(rows, "38") == expected
    assert _label(rows, "37") == ("unknown", "immature")


@pytest.mark.parametrize(
    ("seen", "expected"), [(SHIP + 2 * DAY, ("positive", "regression-fix")), (SHIP + 9 * DAY, ("unknown", "undated"))]
)
def test_an_overlapping_fix_settles_only_with_rows_known_by_the_cutoff(cohort_snapshot, tmp_path, seen, expected):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "39", SHIP)
        _item(db, "39", "#39: change", SHIP - 2 * DAY, ticket="39")
        _item(db, "74", "fix: crash on load", SHIP + DAY)
        db.execute("UPDATE feeder_items SET touches = '[\"lib/a.py\"]' WHERE issue IN ('39', '74')")
        db.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '74'", (seen,))
    assert _label(_records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF), "39") == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [(f"red at `{HEAD}`", ("positive", "main-fix")), ("red at `" + "0" * 40 + "`", ("unknown", "undated"))],
)
def test_a_main_fix_settles_only_on_the_head_it_was_filed_for(cohort_snapshot, tmp_path, body, expected):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        db.execute("UPDATE ticket_state SET ticket_id = '31' WHERE ticket_id = '20'")
        _main_fix(db, SHIP + DAY / 2, last_head=HEAD, body=body)
    assert _label(_records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF), "31") == expected


@pytest.mark.parametrize("later_touches", ['["lib/x.py"]', '["lib/y.py"]'])
def test_an_overlap_is_attributed_only_from_rows_known_by_the_cutoff(cohort_snapshot, tmp_path, later_touches):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        for ticket, at in (("11", SHIP), ("12", SHIP + DAY / 4)):
            _ship(db, ticket, at)
            _item(db, ticket, f"#{ticket}: change", SHIP - 2 * DAY, ticket=ticket)
        _item(db, "75", "fix: stop the crash", SHIP + DAY)
        db.execute("UPDATE feeder_items SET touches = '[\"lib/x.py\"]' WHERE issue IN ('11', '75')")
        db.execute(
            "UPDATE feeder_items SET touches = ?, seen_at = ? WHERE issue = '12'", (later_touches, SHIP + 10 * DAY)
        )
    rows = _records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF)
    assert _label(rows, "11") == _label(rows, "12") == ("unknown", "undated")


@pytest.mark.parametrize("later_bug", [0, 1])
def test_a_follow_up_is_classified_only_from_its_version_known_by_the_cutoff(cohort_snapshot, tmp_path, later_bug):
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "7", SHIP)
        _item(db, "76", "investigate #7", SHIP + DAY, bug=later_bug)
        db.execute("UPDATE feeder_items SET seen_at = ? WHERE issue = '76'", (SHIP + 10 * DAY,))
    rows = _records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF)
    assert _label(rows, "7") == ("unknown", "undated")


@pytest.mark.parametrize("later_title", ["investigate #7", "investigate"])
def test_a_follow_up_title_seen_after_the_cutoff_leaves_a_shipment_unknown(cohort_snapshot, tmp_path, later_title):
    other = "other/project"
    with closing(sqlite3.connect(cohort_snapshot)) as db, db:
        _ship(db, "7", SHIP)
        _item(db, "76", later_title, SHIP + DAY)
        db.execute("UPDATE feeder_items SET first_seen_at = ?, seen_at = ? WHERE issue = '76'", (SHIP + 10 * DAY,) * 2)
        _ship(db, "38", SHIP)
        _item(db, "73", "investigate #38", SHIP + DAY, bug=1)
        _ship(db, "6", SHIP - 7 * DAY)
        _ship(db, "8", SHIP, repo=other)
        _item(db, "94", "Other project chore", SHIP + 7.5 * DAY, repo=other)
    rows = _records(cohort_snapshot, tmp_path / "cohort.json", "--cutoff", CUTOFF)
    assert _label(rows, "7") == ("unknown", "undated")
    assert _label(rows, "38") == ("positive", "regression-fix")
    assert _label(rows, "6") == ("negative", "clean-shipped")
    assert rows["8"]["id"] == f"{other}#8" and _label(rows, "8") == ("negative", "clean-shipped")
