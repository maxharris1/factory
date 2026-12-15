from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from dataclasses import asdict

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
    CHECK_NOT_REPRODUCIBLE,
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


def test_receipt_is_keyed_to_project_and_revision_and_bounded(notes, tmp_path):
    long_note = "x" * (OUTPUT_LIMIT * 4)
    check = _notes_project_check(notes, tmp_path, long_note)
    path = VerificationPath(
        **{**notes.__dict__, "act": (*notes.act[:-1], long_note), "expect": long_note, "check": check}
    )
    receipt = rehearse(path)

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


def _write_ok_path(**change):
    fields = dict(
        project_id=project_id("write-ok"),
        revision="fed4321",
        feature="write",
        upkeep_owner="carol",
        launch=(PY, "-c", "pass"),
        act=("/bin/sh", "-c", "echo ok > result"),
        read=("cat", "result"),
        expect="ok",
        exercises=frozenset({"cli"}),
        inapplicable=frozenset({"browser", "database", "http"}),
        negative_control={"PATH": "/missing-tools"},
    )
    return VerificationPath(**{**fields, **change})


SLOW_READ = (PY, "-c", "import os, time; os.environ.get('SLOW') and time.sleep(5); print('ok')")


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"read": ("/bin/sh", "-c", "cat result")},
        {"read": SLOW_READ, "negative_control": {"SLOW": "1"}},
    ],
    ids=["reader-missing", "reader-not-found-in-shell", "reader-times-out"],
)
def test_an_unavailable_checker_is_an_outage_at_any_step(monkeypatch, change):
    monkeypatch.setattr("lib.project_verification_check.STEP_TIMEOUT", 1)
    receipt = rehearse(_write_ok_path(**change))

    assert receipt.status == CONTROL_OUTAGE
    assert not demonstrated_for([receipt], "write-ok", "fed4321")


def test_an_unavailable_subject_reader_is_a_setup_outage():
    receipt = rehearse(_write_ok_path(read=("/nonexistent/reader",)))

    assert receipt.status == SETUP_OUTAGE


@pytest.mark.parametrize("control", [{}, {"LANG": "C.UTF-8"}], ids=["empty", "no-op"])
def test_an_empty_or_no_op_negative_control_never_counts(tmp_path, control):
    marker = tmp_path / "marker"
    act = ("/bin/sh", "-c", f"if [ -e {marker} ]; then echo flaky > result; else echo ok > result; touch {marker}; fi")
    receipt = rehearse(_write_ok_path(act=act, negative_control=control))

    assert receipt.status == NO_NEGATIVE_CONTROL
    assert receipt.control is None
    assert not demonstrated_for([receipt], "write-ok", "fed4321")


def _long_note_path(notes, **change):
    long_note = "x" * 65536
    return VerificationPath(**{**notes.__dict__, "act": (*notes.act[:-1], long_note), "expect": long_note, **change})


def test_a_large_payload_keeps_the_receipt_and_onboarding_compact(notes, tmp_path):
    receipt = rehearse(_long_note_path(notes, check=_notes_project_check(notes, tmp_path, "x" * 65536)))

    assert receipt.status == DEMONSTRATED
    assert len(json.dumps(asdict(receipt))) < 24 * 1024
    assert len(onboarding_step(receipt)) < 2048
    assert "65536 chars" in json.dumps(asdict(receipt))


def _notes_project_check(notes, tmp_path, note):
    script = tmp_path / "verify_notes.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import subprocess, sys
            app = {notes.reset[1]!r}
            note = "x" * {len(note)}
            for args in (["reset"], ["launch"], ["create", note]):
                subprocess.run([sys.executable, app, *args], check=True)
            got = subprocess.run([sys.executable, "-c", {READ_NOTES!r}], check=True, capture_output=True, text=True)
            sys.exit(got.stdout.rstrip("\\n") != note)
            """
        )
    )
    return (PY, str(script))


def _replay(receipt, workdir, overlay):
    workdir.mkdir()
    env = {"PATH": os.environ["PATH"], **overlay}
    script = " && ".join(receipt.check)
    return subprocess.run(["/bin/sh", "-c", script], cwd=workdir, env=env, capture_output=True).returncode


def _receipt_control_env(receipt):
    return dict(entry.split("=", 1) for entry in receipt.negative_control if "=" in entry)


def _replays_agree(receipt, tmp_path):
    subject = _replay(receipt, tmp_path / "replay-subject", {})
    control = _replay(receipt, tmp_path / "replay-control", _receipt_control_env(receipt))
    return subject == 0 and control != 0


def test_onboarding_check_compares_against_the_expected_output(shout, tmp_path):
    receipt = rehearse(shout)
    step = onboarding_step(receipt)

    assert "KNOWN INPUT" in step
    assert " && ".join(receipt.check) in step
    assert _replays_agree(receipt, tmp_path)


def _shout_long_arg(notes, shout, tmp_path):
    return VerificationPath(**{**shout.__dict__, "act": (*shout.act[:-1], "x" * 65536), "expect": "X" * 65536})


def _notes_with_project_check(notes, shout, tmp_path):
    return _long_note_path(notes, check=_notes_project_check(notes, tmp_path, "x" * 65536))


def _reader_status_matters(notes, shout, tmp_path):
    return _write_ok_path(read=("/bin/sh", "-c", 'cat result; test -z "$BAD"'), negative_control={"BAD": "1"})


def _fixture_control_path(control):
    return _write_ok_path(
        act=("/bin/sh", "-c", 'printf "%s" "${FIXTURE:-ok}" > result'),
        negative_control=control,
    )


def _notes_project_check_long_control(notes, shout, tmp_path):
    return _long_note_path(
        notes,
        check=_notes_project_check(notes, tmp_path, "x" * 65536),
        negative_control={"NOTES_TRUNCATE": "x" * 512},
    )


@pytest.mark.parametrize(
    "build, demonstrated",
    [
        (lambda notes, shout, tmp_path: shout, True),
        (lambda notes, shout, tmp_path: notes, True),
        (_notes_with_project_check, True),
        (_reader_status_matters, True),
        (lambda notes, shout, tmp_path: _fixture_control_path({"FIXTURE": "x" * 504}), True),
        (lambda notes, shout, tmp_path: _fixture_control_path({"FIXTURE": "x" * 505}), False),
        (lambda notes, shout, tmp_path: _fixture_control_path({"FIXTURE": "x" * 512}), False),
        (lambda notes, shout, tmp_path: _fixture_control_path({"A": "1", "FIXTURE": "x" * 512}), False),
        (
            lambda notes, shout, tmp_path: _fixture_control_path(
                {"A": "x" * 500, "B": "y" * 500, "FIXTURE": "z" * 500}
            ),
            False,
        ),
        (_notes_project_check_long_control, False),
        (_shout_long_arg, False),
        (lambda notes, shout, tmp_path: _long_note_path(notes), False),
    ],
    ids=[
        "shout",
        "notes",
        "notes-project-check",
        "reader-status",
        "control-at-limit",
        "control-over-limit",
        "control-512",
        "control-mixed-long",
        "control-total-over-limit",
        "project-check-long-control",
        "shout-long-arg",
        "notes-long-arg",
    ],
)
def test_only_a_check_that_reproduces_the_rehearsal_is_demonstrated(notes, shout, tmp_path, build, demonstrated):
    path = build(notes, shout, tmp_path)
    receipt = rehearse(path)

    assert receipt.demonstrated is demonstrated
    assert len(onboarding_step(receipt)) < 2048
    if demonstrated:
        assert _replays_agree(receipt, tmp_path)
    else:
        assert receipt.status == CHECK_NOT_REPRODUCIBLE
        assert not demonstrated_for([receipt], path.project_id, path.revision)
