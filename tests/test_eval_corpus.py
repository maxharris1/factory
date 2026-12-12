import json
from pathlib import Path

import pytest

from lib import cli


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
    assert cli.main(["eval-corpus", "export"]) == 2
    assert "expected subcommand: score" in capsys.readouterr().err
