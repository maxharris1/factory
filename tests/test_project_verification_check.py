from __future__ import annotations

import sys
import textwrap

import pytest

from lib.project_identity import project_id
from lib.project_manifest import (
    ManifestRepo,
    ProductSource,
    ProjectManifest,
    Tracker,
    Verification,
)
from lib.project_readiness import MISSING, assess
from lib.project_verification_check import (
    CONTROL_OUTAGE,
    DEMONSTRATED,
    NO_NEGATIVE_CONTROL,
    NOT_DISCRIMINATING,
    OUTPUT_LIMIT,
    SETUP_OUTAGE,
    SUBJECT_FAILED,
    VerificationPath,
    demonstrated_for,
    onboarding_step,
    rehearse,
)

PY = sys.executable
NOTES_APP = textwrap.dedent(
    """
    import os, sqlite3, sys
    db = sqlite3.connect("notes.db")
    command = sys.argv[1]
    if command == "reset":
        db.execute("drop table if exists notes")
        db.execute("create table notes (text text not null)")
    elif command == "launch":
        db.execute("select count(*) from notes")
        print("notes up: create-note")
    elif command == "create":
        text = sys.argv[2]
        stored = text[:8] if os.environ.get("NOTES_TRUNCATE") else text
        db.execute("insert into notes (text) values (?)", (stored,))
        print(201, text)
    db.commit()
    """
)
READ_NOTES = (
    "import sqlite3; print('|'.join(r[0] for r in sqlite3.connect('notes.db').execute('select text from notes')))"
)
NOTE = "remember the milk and the eggs"

SHOUT_CLI = textwrap.dedent(
    """
    import os, sys
    text = sys.argv[1]
    out = text.upper() if not os.environ.get("SHOUT_BUG") else text.title()
    with open("shout.txt", "w") as handle:
        handle.write(out)
    """
)
READ_SHOUT = "print(open('shout.txt').read())"


@pytest.fixture
def notes(tmp_path):
    app = tmp_path / "notes_app.py"
    app.write_text(NOTES_APP)
    return VerificationPath(
        project_id=project_id("notes-demo"),
        revision="abc1234",
        feature="create-note",
        upkeep_owner="alice",
        reset=(PY, str(app), "reset"),
        launch=(PY, str(app), "launch"),
        act=(PY, str(app), "create", NOTE),
        read=(PY, "-c", READ_NOTES),
        expect=NOTE,
        exercises=frozenset({"http", "database"}),
        inapplicable=frozenset(),
        negative_control={"NOTES_TRUNCATE": "1"},
    )


@pytest.fixture
def shout(tmp_path):
    cli = tmp_path / "shout.py"
    cli.write_text(SHOUT_CLI)
    return VerificationPath(
        project_id=project_id("shout-cli"),
        revision="def5678",
        feature="shout",
        upkeep_owner="bob",
        launch=(PY, "-c", "import sys; print(sys.version_info[0])"),
        act=(PY, str(cli), "known input"),
        read=(PY, "-c", READ_SHOUT),
        expect="KNOWN INPUT",
        exercises=frozenset({"cli"}),
        inapplicable=frozenset({"browser", "database", "http"}),
        negative_control={"SHOUT_BUG": "1"},
    )


def test_notes_rehearsal_catches_a_truncated_write_that_echoes_correctly(notes):
    receipt = rehearse(notes)

    assert receipt.status == DEMONSTRATED
    assert receipt.demonstrated
    assert receipt.subject.read_stdout == NOTE
    act = receipt.control.steps[-2]
    assert (act.name, act.exit_code) == ("act", 0)
    assert f"201 {NOTE}" in act.stdout
    assert receipt.control.read_stdout == NOTE[:8]
    assert receipt.control.caught_at == "read"


def test_each_run_gets_its_own_cold_workdir(notes):
    first, second = rehearse(notes), rehearse(notes)

    assert first.subject.workdir != first.control.workdir
    assert second.subject.read_stdout == NOTE
    assert [step.name for step in first.subject.steps] == ["reset", "launch", "act", "read"]


def test_receipt_is_keyed_to_project_and_revision_and_bounded(notes):
    long_note = "x" * (OUTPUT_LIMIT * 4)
    receipt = rehearse(VerificationPath(**{**notes.__dict__, "act": (*notes.act[:-1], long_note), "expect": long_note}))

    assert (receipt.project_id, receipt.revision, receipt.feature) == ("notes-demo", "abc1234", "create-note")
    assert receipt.status == DEMONSTRATED
    read = receipt.subject.steps[-1]
    assert len(read.stdout) <= OUTPUT_LIMIT
    assert len(read.stdout_sha256) == 64
    assert demonstrated_for([receipt], "notes-demo", "abc1234")
    assert not demonstrated_for([receipt], "notes-demo", "other99")


def test_cli_fixture_checks_a_known_input_with_browser_and_database_inapplicable(shout):
    receipt = rehearse(shout)

    assert receipt.status == DEMONSTRATED
    assert receipt.control.read_stdout == "Known Input"
    assert receipt.gaps == ()
    assert receipt.inapplicable == ("browser", "database", "http")


def test_another_projects_receipt_never_counts(notes, shout):
    receipt = rehearse(notes)

    assert not demonstrated_for([receipt], "shout-cli", "abc1234")


def test_setup_outage_is_not_readiness(shout):
    receipt = rehearse(VerificationPath(**{**shout.__dict__, "launch": ("/nonexistent/launcher",)}))

    assert receipt.status == SETUP_OUTAGE
    assert not receipt.demonstrated
    assert receipt.control is None
    assert not demonstrated_for([receipt], "shout-cli", "def5678")


def test_control_outage_is_not_discrimination(shout):
    launch = (PY, "-c", "import os, sys; sys.exit(3 if os.environ.get('BROKEN') else 0)")
    receipt = rehearse(VerificationPath(**{**shout.__dict__, "launch": launch, "negative_control": {"BROKEN": "1"}}))

    assert receipt.status == CONTROL_OUTAGE
    assert not receipt.demonstrated


def test_missing_negative_control_never_counts(shout):
    receipt = rehearse(VerificationPath(**{**shout.__dict__, "negative_control": None}))

    assert receipt.status == NO_NEGATIVE_CONTROL
    assert receipt.subject.read_stdout == "KNOWN INPUT"
    assert not demonstrated_for([receipt], "shout-cli", "def5678")


def test_a_control_that_passes_means_the_check_does_not_discriminate(notes):
    receipt = rehearse(VerificationPath(**{**notes.__dict__, "negative_control": {"UNUSED": "1"}}))

    assert receipt.status == NOT_DISCRIMINATING
    assert not receipt.demonstrated


def test_a_failing_subject_is_reported(notes):
    receipt = rehearse(VerificationPath(**{**notes.__dict__, "expect": "something else"}))

    assert receipt.status == SUBJECT_FAILED
    assert receipt.subject.caught_at == "read"


@pytest.mark.parametrize(
    "change, message",
    [
        ({"upkeep_owner": " "}, "upkeep owner"),
        ({"exercises": frozenset({"telepathy"})}, "unknown capability"),
        ({"inapplicable": frozenset({"database"})}, "both exercised and inapplicable"),
        ({"expect": ""}, "expected output"),
        ({"act": ()}, "act"),
    ],
)
def test_path_rejects_an_incomplete_definition(notes, change, message):
    with pytest.raises(ValueError, match=message):
        VerificationPath(**{**notes.__dict__, **change})


def test_onboarding_step_names_check_gaps_and_owner_and_grants_nothing(notes):
    receipt = rehearse(notes)
    step = onboarding_step(receipt)

    assert "create-note" in step
    assert "notes_app.py create" in step
    assert "gaps: browser, cli" in step
    assert "owner: alice" in step
    assert "does not register" in step


def test_rehearsal_never_counts_as_a_live_delivery(notes):
    receipt = rehearse(notes)
    manifest = ProjectManifest(
        version=1,
        project_id=receipt.project_id,
        name=None,
        trusted_ref="main",
        repos=(ManifestRepo(repo="acme/notes", base="main"),),
        product_source=ProductSource(kind="doc", location="docs/product.md"),
        tracker=Tracker(kind="github"),
        intake=None,
        review_owners=("alice",),
        verification=Verification(profile="full-stack"),
        capabilities=(),
    )

    readiness = assess(manifest, [], [receipt.qa_run(f"https://example.test/rehearsal/{n}") for n in range(4)])

    assert readiness.item("pilot").status == MISSING
    assert "manual rehearsal" in readiness.item("pilot").detail
    assert not readiness.promotion.bar_met
