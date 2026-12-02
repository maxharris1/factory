"""POST /api/label (#2608): the approver labels an open GitHub blocker that a
waiting feeder item names, with his own session, so the feeder picks it up.
The server runs on loopback against the FakeGitHub of test_dashboard_http,
and the feeder's own intake read goes to that same fake."""

import json
import urllib.request
from pathlib import Path

import pytest

from lib.dashboard import _blocked_by
from lib.github_actions import GhResult
from lib.intake_live import GitHubIntakeClient
from tests import test_feeder
from tests.test_dashboard_http import (  # noqa: F401
    GROK_TOKEN,
    MAX_TOKEN,
    REPO,
    SNAPSHOT,
    WINTER,
    Client,
    FakeGitHub,
    _forge,
    actions_site,
    audit,
    audit_lines,
    fake_github,
    serve_actions,
    server_module,
    site,
)

READY = "factory:ready"
WARY = "maxharris1/wary"
BARE = "maxharris1/bare"
LINEAR = "maxharris1/aut0"
WAITING = "waiting on #7, #8 (status unreadable), #9, #10, #14, AUT-9, maxharris1/wary#3, maxharris1/bare#5"
LABEL_SNAPSHOT = {
    **SNAPSHOT,
    "projects": [
        {"repo": REPO, "ready": {"label": READY, "trusted": ["maxharris1"]}},
        {"repo": WARY, "ready": {"label": READY, "trusted": ["someone-else"]}},
        {"repo": BARE, "ready": {"label": READY, "trusted": ["maxharris1"]}},
        {"repo": LINEAR, "ready": None},
    ],
    "feeder": {"items": [
        {"repo": REPO, "issue": "20", "state": "waiting-blocked",
         "blocked_by": _blocked_by(WAITING, REPO)},
        {"repo": LINEAR, "issue": "AUT-3", "state": "waiting-blocked",
         "blocked_by": _blocked_by("waiting on maxharris1/aut0#2", LINEAR)},
        {"repo": REPO, "issue": "21", "state": "queued"},
    ]},
}


def open_issue(**extra) -> dict:
    return {"state": "open", "labels": [], "events": [], **extra}


@pytest.fixture
def label_client(serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path, monkeypatch):
    (actions_site / "status.json").write_text(json.dumps(LABEL_SNAPSHOT), encoding="utf-8")
    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {READY, "bug"}, WARY: {READY}, BARE: {"bug"}, LINEAR: {READY}}
    fake_github.issues = {
        (REPO, 7): open_issue(title="Blocker", body="Fix lib/x.py."),
        (REPO, 9): open_issue(state="closed"),
        (REPO, 10): open_issue(pull=True),
        (REPO, 14): open_issue(labels=[READY], events=[(READY, "maxharris1")]),
        (WARY, 3): open_issue(),
        (BARE, 5): open_issue(),
        (LINEAR, 2): open_issue(),
    }
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    return client


def label(client: Client, ref: object, op: object = "ready"):
    return client.post("/api/label", {"op": op, "ref": ref})


def audit_line(ref: object, label: str | None, result: str, op: object = "ready") -> dict:
    return {"at": "2026-01-15T20:04:00Z", "login": "maxharris1", "op": op, "ref": ref,
            "label": label, "result": result}


def intake_feeder(tmp_path: Path, fake: FakeGitHub):
    def runner(argv, timeout):
        request = urllib.request.Request(
            f"{fake.base}/{argv[-1]}", headers={"Authorization": f"Bearer {GROK_TOKEN}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return GhResult(0, response.read().decode(), "")

    github = test_feeder.FakeGitHub()
    github.github_intake = GitHubIntakeClient(runner).github_intake
    orch = test_feeder.GITHUB_ORCH.replace("owner/app", REPO)
    feeder, *_ = test_feeder.make_feeder(tmp_path, orch=orch, github=github)

    def candidates() -> list[tuple[str, str | None]]:
        found, _, errors = feeder._candidates(feeder._contexts()[0])
        assert errors == 0
        return [(item.issue.key, item.issue.applied_by) for item in found]

    return candidates


def test_the_approver_labels_an_open_blocker_and_the_feeder_takes_it(
    label_client: Client, fake_github: FakeGitHub, audit: Path, tmp_path: Path
) -> None:
    candidates = intake_feeder(tmp_path, fake_github)
    assert candidates() == [("14", "maxharris1")]

    assert label(label_client, f"{REPO}#7") == (201, {"result": "labelled", "label": READY})

    assert fake_github.label_writes == [(REPO, 7, [READY], "maxharris1")]
    assert candidates() == [("7", "maxharris1"), ("14", "maxharris1")]
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", READY, "labelled")]


def test_the_ref_matches_the_snapshot_casefolded(label_client: Client, fake_github: FakeGitHub) -> None:
    assert label(label_client, "MaxHarris1/Widgets#7")[0] == 201
    assert fake_github.label_writes == [(REPO, 7, [READY], "maxharris1")]


def test_a_label_already_on_the_issue_writes_nothing(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    assert label(label_client, f"{REPO}#14") == (200, {"result": "already", "label": READY})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [audit_line(f"{REPO}#14", READY, "already")]


@pytest.mark.parametrize("ref,status,error,label_name", [
    (f"{REPO}#99", 404, "not-in-snapshot", None),
    (f"{REPO}#8", 404, "not-in-snapshot", None),
    (f"{REPO}#21", 404, "not-in-snapshot", None),
    ("AUT-9", 400, "linear-ref", None),
    (f"{WARY}#3", 403, "not-trusted", READY),
    (f"{REPO}#9", 409, "closed", READY),
    (f"{REPO}#10", 409, "pull-request", READY),
    (f"{BARE}#5", 409, "no-such-label", READY),
    (f"{LINEAR}#2", 409, "no-ready-label", None),
    ("#7", 400, "bad-ref", None),
    (7, 400, "bad-ref", None),
])
def test_each_refusal_writes_nothing_and_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, ref, status, error, label_name
) -> None:
    assert label(label_client, ref) == (status, {"error": error})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [
        audit_line(ref if isinstance(ref, str) else None, label_name, error)]


def test_only_the_ready_op_is_known(label_client: Client, fake_github: FakeGitHub, audit: Path) -> None:
    assert label(label_client, f"{REPO}#7", op="hold") == (400, {"error": "bad-op"})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", None, "bad-op", op="hold")]


@pytest.mark.parametrize("login", ["someone-else", "claude-bot", "maxharris1[bot]"])
def test_a_session_that_is_not_the_approver_writes_nothing(
    label_client: Client, fake_github: FakeGitHub, audit: Path, login: str
) -> None:
    _forge(label_client, login)
    assert label(label_client, f"{REPO}#7") == (403, {"error": "not-approver"})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#7", None, "not-approver"), "login": login}]


def test_a_github_failure_shows_its_status_and_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    del fake_github.issues[(REPO, 7)]
    assert label(label_client, f"{REPO}#7") == (
        502, {"error": "github", "github_status": 404, "hint": server_module.GITHUB_HINT})
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#7", READY, "github"), "github_status": 404}]


def test_a_call_without_a_session_or_csrf_never_reaches_the_handler(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    assert label_client.post("/api/label", {"op": "ready", "ref": f"{REPO}#7"},
                             **{"X-Factory-CSRF": None}) == (403, {"error": "csrf"})
    label_client.cookies.clear()
    assert label(label_client, f"{REPO}#7") == (401, {"error": "no-session"})
    assert fake_github.label_writes == []
    assert not audit.exists() or audit.read_text(encoding="utf-8") == ""


def test_without_the_audit_file_label_is_an_unknown_route(serve_actions, fake_github: FakeGitHub) -> None:
    client = serve_actions()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert label(client, f"{REPO}#7") == (404, {"error": "not-found"})
