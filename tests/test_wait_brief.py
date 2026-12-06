import copy
import dataclasses
import json
import math
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import MappingProxyType

import pytest

from lib.dispatch.schema import StateSchema
from lib.queue import SQLiteJobQueue
from lib.wait_brief import (
    STATUSES,
    Brief,
    Choice,
    Recommendation,
    Rejected,
    parse_brief,
    read_ready_briefs,
    stored_brief,
)

WHY = "question"

BASE = {
    "tldr": "The builder asks which cache to keep.",
    "decision_prompt": "Keep the shared cache or the per-job cache?",
    "why_it_matters": "The per-job cache downloads 300 MB on every run.",
    "recommended": {"kind": "choice", "id": "Shared", "reason": "It is already warm."},
    "choices": [
        {"label": "Shared", "detail": "Keep the shared cache.", "reply_text": "Keep the shared cache.", "is_default": True},
        {"label": "Per job", "detail": "Use a fresh cache.", "reply_text": "Use a per-job cache.", "is_default": False},
    ],
    "action_context": {"question_id": "q1"},
    "confidence": "medium",
}

EXPECTED = Brief(
    tldr="The builder asks which cache to keep.",
    decision_prompt="Keep the shared cache or the per-job cache?",
    why_it_matters="The per-job cache downloads 300 MB on every run.",
    recommended=Recommendation(kind="choice", id="Shared", reason="It is already warm."),
    choices=(
        Choice(label="Shared", detail="Keep the shared cache.", reply_text="Keep the shared cache.", is_default=True),
        Choice(label="Per job", detail="Use a fresh cache.", reply_text="Use a per-job cache.", is_default=False),
    ),
    action_context=MappingProxyType({"question_id": "q1"}),
    confidence="medium",
)

NEUTRAL = Brief(
    tldr="The ticket waits on an outside fix.",
    decision_prompt="Nothing to decide yet.",
    why_it_matters="The ticket resumes when the fix lands.",
    recommended=None,
    choices=(),
    action_context=MappingProxyType({}),
    confidence="low",
)


FIELDS = [
    ("tldr", ["tldr"], 200, True),
    ("decision_prompt", ["decision_prompt"], 240, True),
    ("why_it_matters", ["why_it_matters"], 400, True),
    ("recommended.id", ["recommended", "id"], 60, True),
    ("recommended.reason", ["recommended", "reason"], 300, True),
    ("choices[0].label", ["choices", 0, "label"], 60, True),
    ("choices[0].detail", ["choices", 0, "detail"], 200, False),
    ("choices[0].reply_text", ["choices", 0, "reply_text"], 500, True),
    ("action_context.question_id", ["action_context", "question_id"], 200, False),
]


def read_field(value, path):
    for key in path:
        value = value[key] if isinstance(value, (dict, MappingProxyType, list, tuple)) else getattr(value, key)
    return value


def edited(path, value=None, drop=False):
    doc = copy.deepcopy(BASE)
    *parents, last = path
    target = doc
    for key in parents:
        target = target[key]
    if drop:
        del target[last]
    else:
        target[last] = value
    return json.dumps(doc)


def test_valid_brief_parses_to_its_typed_shape():
    brief = parse_brief(json.dumps(BASE), WHY)

    assert brief == EXPECTED
    assert brief.as_dict() == BASE


@pytest.mark.parametrize(
    ("brief", "why"), [(EXPECTED, WHY), (NEUTRAL, "waiting-external")], ids=["full", "neutral"]
)
def test_as_dict_round_trips_to_an_equal_brief(brief, why):
    assert parse_brief(json.dumps(brief.as_dict()), why) == brief


def test_editing_the_export_leaves_the_brief_and_its_round_trip_unchanged():
    brief = parse_brief(json.dumps(BASE), WHY)

    doc = brief.as_dict()
    doc["tldr"] = "after"
    doc["recommended"]["reason"] = "after"
    del doc["choices"][0]["label"]
    doc["choices"].append(doc["choices"][1])
    doc["action_context"]["question_id"] = "after"

    assert brief == EXPECTED
    assert brief.as_dict() == BASE
    assert parse_brief(json.dumps(brief.as_dict()), WHY) == EXPECTED


def test_brief_is_frozen():
    brief = parse_brief(json.dumps(BASE), WHY)

    with pytest.raises(dataclasses.FrozenInstanceError):
        brief.tldr = "changed"
    with pytest.raises(TypeError):
        brief.action_context["question_id"] = "q2"


def test_unknown_wait_reason_is_a_caller_error():
    with pytest.raises(ValueError):
        parse_brief(json.dumps(BASE), "not-a-reason")


@pytest.mark.parametrize(
    "text",
    [
        "```json\n" + json.dumps(BASE) + "\n```",
        "```\n" + json.dumps(BASE, indent=2) + "\n```",
        "\n\n```json\n" + json.dumps(BASE) + "\n```\n\n",
    ],
    ids=["json-fence", "bare-fence-indented", "blank-lines-around"],
)
def test_one_fence_around_the_json_is_allowed(text):
    assert parse_brief(text, WHY) == EXPECTED


DOC = json.dumps(BASE)
RECOMMENDED = json.dumps(BASE["recommended"])
CHOICE = json.dumps(BASE["choices"][0])


@pytest.mark.parametrize("number", ["1.7976931348623157e308", "-0.0", "5e-324", "1e-400", "9" * 400])
def test_finite_numbers_pass_the_json_gate_but_are_not_strings(number):
    assert parse_brief(DOC.replace('"q1"', number), WHY) == Rejected("wrong-type")


SIX_KEYS = {"_": "a", "a" * 32: "b", "question_id": "q1", "job_id": "j1", "pr": "3450", "why_": ""}


def test_six_valid_action_context_keys_are_accepted():
    doc = {
        **BASE,
        "recommended": {"kind": "action", "id": "answer", "reason": "The fix landed."},
        "choices": [{**choice, "is_default": False} for choice in BASE["choices"]],
        "action_context": SIX_KEYS,
        "confidence": "high",
    }

    brief = parse_brief(json.dumps(doc), WHY)

    assert brief == dataclasses.replace(
        EXPECTED,
        recommended=Recommendation(kind="action", id="answer", reason="The fix landed."),
        choices=tuple(dataclasses.replace(choice, is_default=False) for choice in EXPECTED.choices),
        action_context=MappingProxyType(SIX_KEYS),
        confidence="high",
    )
    assert brief.as_dict() == doc


@pytest.mark.parametrize(
    ("path", "cap"), [(path, cap) for _, path, cap, _ in FIELDS], ids=[row[0] for row in FIELDS]
)
def test_strings_at_their_cap_are_kept_whole(path, cap):
    at_cap = "a" * cap
    doc = json.loads(edited(path, at_cap))
    if path in (["recommended", "id"], ["choices", 0, "label"]):
        doc["recommended"]["id"] = doc["choices"][0]["label"] = at_cap

    brief = parse_brief(json.dumps(doc), WHY)

    assert isinstance(brief, Brief)
    assert read_field(brief, path) == at_cap
    assert read_field(brief.as_dict(), path) == at_cap


def test_optional_strings_may_be_empty():
    doc = copy.deepcopy(BASE)
    doc["choices"][0]["detail"] = ""
    doc["action_context"]["question_id"] = ""

    brief = parse_brief(json.dumps(doc), WHY)

    assert isinstance(brief, Brief)
    assert brief.choices[0].detail == ""
    assert brief.action_context["question_id"] == ""
    assert brief.as_dict() == doc
    assert parse_brief(json.dumps(brief.as_dict()), WHY) == brief


def _strings(value):
    if isinstance(value, str):
        yield value
    elif dataclasses.is_dataclass(value):
        for field in dataclasses.fields(value):
            yield from _strings(getattr(value, field.name))
    elif isinstance(value, MappingProxyType):
        for key, item in value.items():
            yield key
            yield from _strings(item)
    elif isinstance(value, tuple):
        for item in value:
            yield from _strings(item)


def test_every_accepted_string_passes_through_redact(monkeypatch):
    import lib.dashboard

    real_redact = lib.dashboard.redact
    seen: list[str] = []

    def spy(text):
        seen.append(text)
        return real_redact(text)

    monkeypatch.setattr("lib.dashboard.redact", spy)

    for kind, confidence in [("choice", "low"), ("action", "medium"), ("action", "high")]:
        seen.clear()
        doc = copy.deepcopy(BASE)
        doc["recommended"]["kind"] = kind
        if kind == "action":
            doc["recommended"]["id"] = "answer"
            doc["choices"][0]["is_default"] = False
        doc["confidence"] = confidence
        doc["choices"][1]["detail"] = ""
        doc["action_context"]["empty_note"] = ""

        brief = parse_brief(json.dumps(doc), WHY)

        assert isinstance(brief, Brief)
        assert brief.recommended is not None
        assert brief.recommended.kind == kind
        assert brief.confidence == confidence
        assert Counter(seen) == Counter(_strings(brief))


@pytest.mark.parametrize("target", ["choice", "medium"], ids=["kind", "confidence"])
def test_a_literal_redact_changes_outside_its_allowed_set_is_rejected(monkeypatch, target):
    monkeypatch.setattr("lib.dashboard.redact", lambda text: "[redacted]" if text == target else text)

    assert parse_brief(json.dumps(BASE), WHY) == Rejected("wrong-type")


def test_a_context_key_redact_would_change_is_rejected(monkeypatch):
    monkeypatch.setattr("lib.dashboard.redact", lambda text: "[redacted]" if text == "question_id" else text)

    assert parse_brief(json.dumps(BASE), WHY) == Rejected("context-key")


def test_every_string_is_redacted():
    from lib.dashboard import redact

    token = "ghp_" + "A1b2" * 9
    email = "a@b.co"
    url = "https://example.com/secret"
    doc = {
        "tldr": f"Rotate {token} now.",
        "decision_prompt": f"Send to {email}?",
        "why_it_matters": f"Leaked at {url}.",
        "recommended": {"kind": "choice", "id": f"Keep {url}", "reason": f"Matches {email}."},
        "choices": [
            {
                "label": f"Keep {url}",
                "detail": f"Detail {token}",
                "reply_text": f"Reply {email}",
                "is_default": True,
            },
            {
                "label": f"Drop {token}",
                "detail": f"See {url}",
                "reply_text": f"Mail {email} and {url}",
                "is_default": False,
            },
        ],
        "action_context": {"question_id": f"ctx {token}"},
        "confidence": "medium",
    }

    brief = parse_brief(json.dumps(doc), WHY)

    assert isinstance(brief, Brief)
    paths = [
        ["tldr"],
        ["decision_prompt"],
        ["why_it_matters"],
        ["recommended", "id"],
        ["recommended", "reason"],
        ["choices", 0, "label"],
        ["choices", 0, "detail"],
        ["choices", 0, "reply_text"],
        ["choices", 1, "label"],
        ["choices", 1, "detail"],
        ["choices", 1, "reply_text"],
        ["action_context", "question_id"],
    ]
    for path in paths:
        raw = read_field(doc, path)
        parsed = read_field(brief, path)
        assert parsed == redact(raw)
        assert parsed != raw

    exported = json.dumps(brief.as_dict())
    for secret in (token, email, url):
        assert secret not in exported
    assert parse_brief(exported, WHY) == brief


def test_cap_applies_to_the_redacted_text():
    raw_tldr = "Rotate ghp_" + "A1b2" * 60
    assert len(raw_tldr) == 251

    brief = parse_brief(edited(["tldr"], raw_tldr), WHY)

    assert isinstance(brief, Brief)
    assert brief.tldr == "Rotate [redacted-token]"


def test_importing_the_module_does_not_load_the_dashboard():
    subprocess.run(
        [sys.executable, "-c", "import sys, lib.wait_brief; assert 'lib.dashboard' not in sys.modules"],
        cwd=Path(__file__).resolve().parent.parent,
        check=True,
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("Keep the shared cache.", "not-json", id="prose"),
        pytest.param("[" + DOC + "]", "not-json", id="array"),
        pytest.param(DOC + DOC, "not-json", id="two-objects"),
        pytest.param("```json\n```json\n" + DOC + "\n```\n```", "not-json", id="two-nested-fences"),
        pytest.param("```json\n" + DOC, "not-json", id="unclosed-fence"),
        pytest.param("~~~json\n" + DOC + "\n~~~", "not-json", id="tilde-fence"),
        pytest.param("[" * 100_000, "not-json", id="deep-nesting"),
        *(
            pytest.param(DOC.replace('"medium"', literal), "not-json", id=f"literal-{literal}")
            for literal in ("NaN", "Infinity", "-Infinity")
        ),
        pytest.param(
            DOC.replace('"q1"', "[1, NaN]"), "not-json", id="nested-nan"
        ),
        *(
            pytest.param(DOC.replace('"q1"', literal), "not-json", id=f"overflow-{literal}")
            for literal in ("1e400", "-1e400", "[1, 1E+999]")
        ),
        pytest.param('{"tldr": "a", ' + DOC[1:], "duplicate-key", id="duplicate-top-level"),
        pytest.param(
            DOC.replace(RECOMMENDED, '{"kind": "choice", "kind": "action", "id": "shared", "reason": "warm"}'),
            "duplicate-key",
            id="duplicate-in-recommended",
        ),
        pytest.param(
            DOC.replace(CHOICE, '{"label": "A", "label": "B", "detail": "d", "reply_text": "r", "is_default": true}'),
            "duplicate-key",
            id="duplicate-in-choice",
        ),
        pytest.param(
            DOC.replace('{"question_id": "q1"}', '{"question_id": "q1", "question_id": "q2"}'),
            "duplicate-key",
            id="duplicate-in-action-context",
        ),
        pytest.param(edited(["extra"], "x"), "unknown-key", id="unknown-top-level"),
        pytest.param(edited(["recommended", "extra"], "x"), "unknown-key", id="unknown-in-recommended"),
        pytest.param(edited(["choices", 0, "extra"], "x"), "unknown-key", id="unknown-in-choice"),
        pytest.param(edited(["confidence"], drop=True), "missing-key", id="missing-top-level"),
        pytest.param(edited(["recommended", "reason"], drop=True), "missing-key", id="missing-in-recommended"),
        pytest.param(edited(["choices", 1, "is_default"], drop=True), "missing-key", id="missing-in-choice"),
        pytest.param(edited(["recommended"], "shared"), "wrong-type", id="recommended-not-object"),
        pytest.param(edited(["choices"], {"label": "Shared"}), "wrong-type", id="choices-not-array"),
        pytest.param(edited(["choices", 0], "Shared"), "wrong-type", id="choice-not-object"),
        pytest.param(edited(["action_context"], ["q1"]), "wrong-type", id="action-context-not-object"),
        pytest.param(edited(["recommended"], []), "wrong-type", id="recommended-array"),
        pytest.param(edited(["choices", 0], None), "wrong-type", id="choice-null"),
        pytest.param(edited(["choices"], None), "wrong-type", id="choices-null"),
        pytest.param(edited(["action_context"], None), "wrong-type", id="action-context-null"),
        pytest.param(
            edited(["action_context"], [f"k{i}" for i in range(7)]), "wrong-type", id="action-context-long-array"
        ),
        pytest.param(
            edited(["action_context"], {**SIX_KEYS, "seventh": "x"}), "context-size", id="action-context-seven-keys"
        ),
        *(
            pytest.param(edited(["action_context"], {key: "q1"}), "context-key", id=f"context-key-{name}")
            for name, key in [
                ("empty", ""),
                ("uppercase", "Question_id"),
                ("digit", "key1"),
                ("hyphen", "key-1"),
                ("33-chars", "a" * 33),
                ("trailing-newline", "question_id\n"),
                ("non-ascii", "café"),
            ]
        ),
        *(
            pytest.param(edited(path, 1), "wrong-type", id="text-not-string-" + "-".join(map(str, path)))
            for path in [
                ["tldr"],
                ["decision_prompt"],
                ["why_it_matters"],
                ["recommended", "id"],
                ["recommended", "reason"],
                ["choices", 0, "label"],
                ["choices", 0, "detail"],
                ["choices", 0, "reply_text"],
            ]
        ),
        *(
            pytest.param(edited(["action_context", "question_id"], value), "wrong-type", id=f"context-value-{name}")
            for name, value in [("int", 1), ("bool", True), ("null", None), ("array", ["q1"]), ("object", {"nested": "q1"})]
        ),
        *(
            pytest.param(edited(["choices", 0, "is_default"], value), "wrong-type", id=f"is-default-{name}")
            for name, value in [("one", 1), ("zero", 0), ("string", "true"), ("null", None)]
        ),
        *(
            pytest.param(edited(["recommended", "kind"], value), "wrong-type", id=f"kind-{name}")
            for name, value in [("other", "other"), ("int", 1), ("null", None), ("array", ["action"])]
        ),
        *(
            pytest.param(edited(["confidence"], value), "wrong-type", id=f"confidence-{name}")
            for name, value in [("other", "very-high"), ("int", 1), ("null", None), ("object", {"level": "high"})]
        ),
        *(
            pytest.param(edited(path, "a" * (cap + 1)), "oversize", id=f"oversize-{name}")
            for name, path, cap, _required in FIELDS
        ),
        *(
            pytest.param(edited(path, ""), "empty", id=f"empty-{name}")
            for name, path, _cap, required in FIELDS
            if required
        ),
        *(
            pytest.param(edited(path, " \u00a0 "), "empty", id=f"whitespace-{name}")
            for name, path, _cap, _required in FIELDS
        ),
        *(
            pytest.param(edited(["choices", 0, "reply_text"], f"Keep{ch}cache"), "control", id=f"control-{name}")
            for name, ch in [
                ("newline", "\n"),
                ("tab", "\t"),
                ("cr", "\r"),
                ("nul", "\x00"),
                ("bel", "\x07"),
                ("esc", "\x1b"),
                ("del", "\x7f"),
                ("c1-nel", "\x85"),
                ("alm", "\u061c"),
                ("lrm", "\u200e"),
                ("rlm", "\u200f"),
                ("lre", "\u202a"),
                ("rle", "\u202b"),
                ("pdf", "\u202c"),
                ("lro", "\u202d"),
                ("rlo", "\u202e"),
                ("lri", "\u2066"),
                ("rli", "\u2067"),
                ("fsi", "\u2068"),
                ("pdi", "\u2069"),
            ]
        ),
        *(
            pytest.param(edited(path, "line one\nline two"), "control", id=f"control-in-{name}")
            for name, path, _cap, _required in FIELDS
        ),
        pytest.param(edited(["tldr"], "Keep\x07"), "control", id="control-stripped-by-redact"),
        pytest.param(edited(["tldr"], "x" * 189 + " a@b.co"), "oversize", id="oversize-redaction-grows-past-cap"),
    ],
)
def test_rejects(text, reason):
    assert parse_brief(text, WHY) == Rejected(reason)


def option(label, is_default=False):
    return {"label": label, "detail": f"Pick {label}.", "reply_text": f"Go with {label}.", "is_default": is_default}


def action(name):
    return {"kind": "action", "id": name, "reason": "It fits this wait."}


def pick(label):
    return {"kind": "choice", "id": label, "reason": "It is the safe default."}


def brief_text(recommended, choices):
    return json.dumps({**BASE, "recommended": recommended, "choices": choices})


TWO = [option("Shared"), option("Per job")]
FOUR = [option("Shared"), option("Per job"), option("None"), option("Both")]
FIVE = [*FOUR, option("Later")]
URL_LABELS = [option("See https://a.example/one"), option("See https://b.example/two")]
TOKEN_LABELS = [option("Use ghp_" + "A1b2" * 9), option("Use ghp_" + "C3d4" * 9)]


@pytest.mark.parametrize(
    ("recommended", "choices", "why", "reason"),
    [
        pytest.param(action("merge-now"), TWO, "question", "unknown-action", id="unknown-action"),
        pytest.param(action("Answer"), TWO, "question", "unknown-action", id="action-label-not-name"),
        pytest.param(action("requeue"), TWO, "question", "unknown-action", id="lowercased-label-not-name"),
        pytest.param(action("retry"), TWO, "question", "action-not-applicable", id="retry-on-question"),
        pytest.param(action("split"), [], "stuck", "action-not-applicable", id="split-on-stuck"),
        pytest.param(action("answer"), [], "waiting-external", "action-not-applicable", id="answer-on-waiting"),
        pytest.param(action("ok"), [], "plan-size", "action-not-applicable", id="ok-on-plan-size"),
        pytest.param(None, [], "question", "choice-count", id="question-zero-choices"),
        pytest.param(None, [option("Shared")], "question", "choice-count", id="question-one-choice"),
        pytest.param(None, FIVE, "question", "choice-count", id="question-five-choices"),
        pytest.param(None, FIVE, "stuck", "choice-count", id="stuck-five-choices"),
        pytest.param(None, [option("Shared"), option("Shared")], "question", "duplicate-label", id="same-label"),
        pytest.param(None, URL_LABELS, "question", "duplicate-label", id="urls-redact-to-one-label"),
        pytest.param(None, TOKEN_LABELS, "question", "duplicate-label", id="tokens-redact-to-one-label"),
        pytest.param(None, [option("Shared", True), option("Per job")], "question", "defaults", id="neutral-default"),
        pytest.param(
            action("answer"), [option("Shared", True), option("Per job")], "question", "defaults", id="action-default"
        ),
        pytest.param(pick("Shared"), [], "stuck", "defaults", id="choice-without-choices"),
        pytest.param(pick("Shared"), TWO, "question", "defaults", id="choice-without-default"),
        pytest.param(
            pick("Shared"), [option("Shared", True), option("Per job", True)], "question", "defaults", id="two-defaults"
        ),
        pytest.param(
            pick("Per job"), [option("Shared", True), option("Per job")], "question", "defaults", id="names-non-default"
        ),
        pytest.param(
            pick("Nowhere"), [option("Shared", True), option("Per job")], "question", "defaults", id="names-missing"
        ),
        pytest.param(
            pick("shared"), [option("Shared", True), option("Per job")], "question", "defaults", id="case-mismatch"
        ),
    ],
)
def test_rejects_cross_field_rules(recommended, choices, why, reason):
    assert parse_brief(brief_text(recommended, choices), why) == Rejected(reason)


def assert_accepted(text, why):
    brief = parse_brief(text, why)

    assert isinstance(brief, Brief)
    assert brief.as_dict() == json.loads(text)
    assert parse_brief(json.dumps(brief.as_dict()), why) == brief


@pytest.mark.parametrize(
    ("name", "choices", "why"),
    [("retry", [], "stuck"), ("answer", TWO, "question"), ("close", [], "waiting-external")],
    ids=["retry-on-stuck", "answer-on-question", "close-on-waiting-external"],
)
def test_opinionated_brief_recommends_an_applicable_action(name, choices, why):
    assert_accepted(brief_text(action(name), choices), why)


@pytest.mark.parametrize(
    "choices",
    [
        [option("Shared", True), option("Per job")],
        [option("Shared"), option("Per job"), option("None", True), option("Both")],
    ],
    ids=["two", "four"],
)
def test_opinionated_brief_recommends_its_single_default_choice(choices):
    default = next(choice["label"] for choice in choices if choice["is_default"])

    assert_accepted(brief_text(pick(default), choices), "question")


@pytest.mark.parametrize(
    ("choices", "why"),
    [([], "waiting-external"), (TWO, "question"), (FOUR, "question")],
    ids=["zero", "two", "four"],
)
def test_neutral_brief_allows_zero_two_and_four_choices(choices, why):
    assert_accepted(brief_text(None, choices), why)


def _schema_db(tmp_path):
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: 100.0)

    def connect():
        connection = sqlite3.connect(db)
        connection.row_factory = sqlite3.Row
        return connection

    schema = StateSchema(state_path=db, connect=connect)
    schema.initialize()
    schema.initialize()
    return sqlite3.connect(db)


def _insert(connection, *, repo="o/r", ticket_id="1", wait_key="waiting-max|question|902|", status="ready",
            brief_json=None, updated_at=100.0, verb="INSERT"):
    connection.execute(
        f"{verb} INTO wait_briefs (repo, ticket_id, wait_key, status, input_json, brief_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, '{}', ?, ?, ?)",
        (repo, ticket_id, wait_key, status, brief_json, updated_at, updated_at),
    )


def test_state_schema_initialize_creates_wait_briefs_table_idempotently(tmp_path):
    connection = _schema_db(tmp_path)

    columns = {row[1]: row[5] for row in connection.execute("PRAGMA table_info(wait_briefs)")}
    assert set(columns) == {
        "repo", "ticket_id", "wait_key", "status", "input_json", "brief_json",
        "attempts", "detail", "created_at", "updated_at",
    }
    assert sorted((pk, name) for name, pk in columns.items() if pk) == [
        (1, "repo"), (2, "ticket_id"), (3, "wait_key")
    ]
    for number, status in enumerate(sorted(STATUSES)):
        _insert(connection, ticket_id=str(number), status=status)
    assert STATUSES == {"pending", "ready", "rejected", "failed", "stale"}
    with pytest.raises(sqlite3.IntegrityError):
        _insert(connection, ticket_id="bad", status="done")
    assert {row[0] for row in connection.execute("SELECT attempts FROM wait_briefs")} == {0}


def test_wait_briefs_dedupes_by_repo_ticket_and_wait_key(tmp_path):
    connection = _schema_db(tmp_path)

    _insert(connection, verb="INSERT OR IGNORE")
    _insert(connection, verb="INSERT OR IGNORE", status="pending")
    assert connection.execute("SELECT COUNT(*), status FROM wait_briefs").fetchone() == (1, "ready")

    _insert(connection, verb="INSERT OR IGNORE", wait_key="waiting-max|question|903|")
    assert connection.execute("SELECT COUNT(*) FROM wait_briefs").fetchone() == (2,)


def test_stored_brief_round_trips_valid_brief_and_drops_tampered_rows():
    assert stored_brief(DOC, WHY, 1700000000) == {**BASE, "status": "ready", "updated_at": 1700000000.0}


@pytest.mark.parametrize(
    ("brief_json", "why", "updated_at"),
    [
        pytest.param(None, WHY, 1.0, id="null"),
        pytest.param(b"{}", WHY, 1.0, id="bytes"),
        pytest.param("{not json", WHY, 1.0, id="invalid-json"),
        pytest.param(edited(["tldr"], "x" * 201), WHY, 1.0, id="oversize-tldr"),
        pytest.param(brief_text(action("retry"), TWO), WHY, 1.0, id="inapplicable-action"),
        pytest.param(DOC, WHY, math.nan, id="nan"),
        pytest.param(DOC, WHY, math.inf, id="inf"),
        pytest.param(DOC, WHY, "1.0", id="str-time"),
        pytest.param(DOC, WHY, True, id="bool-time"),
        pytest.param(DOC, WHY, None, id="null-time"),
    ],
)
def test_stored_brief_drops_tampered_rows(brief_json, why, updated_at):
    assert stored_brief(brief_json, why, updated_at) is None


def test_read_ready_briefs_is_empty_without_the_table():
    connection = sqlite3.connect(":memory:")

    assert read_ready_briefs(connection, {("o/r", "1"): ("k", WHY)}) == {}
    assert read_ready_briefs(connection, {("o/r", "1"): ("k", WHY)}, tables=set()) == {}


def test_read_ready_briefs_keeps_the_newest_valid_ready_row_per_ticket(tmp_path):
    connection = _schema_db(tmp_path)
    key = "waiting-max|question|902|"
    newer = json.dumps({**BASE, "tldr": "Newer brief."})
    _insert(connection, repo="O/R", wait_key=key, brief_json="{tampered", updated_at=300.0)
    _insert(connection, repo="o/r", wait_key=key, brief_json=newer, updated_at=200.0)
    _insert(connection, repo="o/R", wait_key=key, brief_json=DOC, updated_at=100.0)
    _insert(connection, repo="o/r", ticket_id="2", wait_key="old", brief_json=DOC)
    _insert(connection, repo="o/r", ticket_id="3", wait_key=key, brief_json=DOC, status="pending")

    found = read_ready_briefs(
        connection, {("o/r", "1"): (key, WHY), ("o/r", "2"): (key, WHY), ("o/r", "3"): (key, WHY)}
    )

    assert found == {("o/r", "1"): {**BASE, "tldr": "Newer brief.", "status": "ready", "updated_at": 200.0}}
