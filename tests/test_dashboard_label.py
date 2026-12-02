import hashlib
import json
import urllib.request
from pathlib import Path

import pytest

from lib.dashboard import _blocked_by, _projects, _scrub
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
CASED = "maxharris1/cased"
LINEAR = "maxharris1/aut0"
WAITING = "waiting on #7, #8 (status unreadable), #9, #10, #14, AUT-9, maxharris1/wary#3, maxharris1/bare#5, maxharris1/cased#6"
AUTH_READY = "auth:ready"


def ready(trusted: str = "maxharris1") -> dict:
    return {"label": READY, "label_hash": hashlib.sha256(READY.encode()).hexdigest()[:16],
            "trusted": [trusted]}


LABEL_SNAPSHOT = {
    **SNAPSHOT,
    "projects": [
        {"repo": REPO, "ready": ready()},
        {"repo": WARY, "ready": ready("someone-else")},
        {"repo": BARE, "ready": ready()},
        {"repo": CASED, "ready": ready()},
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
    fake_github.repo_labels = {REPO: {READY, "bug", *(f"area {n}" for n in range(150))},
                               WARY: {READY}, BARE: {"bug"},
                               CASED: {"Factory:Ready"}, LINEAR: {READY}}
    fake_github.issues = {
        (REPO, 7): open_issue(title="Blocker", body="Fix lib/x.py."),
        (REPO, 9): open_issue(state="closed"),
        (REPO, 10): open_issue(pull=True),
        (REPO, 14): open_issue(labels=[READY], events=[(READY, "maxharris1")]),
        (WARY, 3): open_issue(),
        (BARE, 5): open_issue(),
        (CASED, 6): open_issue(),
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


def intake_feeder(tmp_path: Path, fake: FakeGitHub, label_name: str = READY):
    def runner(argv, timeout):
        request = urllib.request.Request(
            f"{fake.base}/{argv[-1]}", headers={"Authorization": f"Bearer {GROK_TOKEN}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return GhResult(0, response.read().decode(), "")

    github = test_feeder.FakeGitHub()
    github.github_intake = GitHubIntakeClient(runner).github_intake
    orch = test_feeder.GITHUB_ORCH.replace("owner/app", REPO).replace(READY, label_name)
    feeder, *_ = test_feeder.make_feeder(tmp_path, orch=orch, github=github)

    def candidates() -> list[tuple[str, str | None]]:
        found, _, errors = feeder._candidates(feeder._contexts()[0])
        assert errors == 0
        return [(item.issue.key, item.issue.applied_by) for item in found]

    candidates.projects = _scrub(_projects(feeder.config, {}, {}, 0.0))  # type: ignore[attr-defined]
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


def test_a_label_the_snapshot_redacts_is_applied_exactly(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path, tmp_path: Path, monkeypatch
) -> None:
    candidates = intake_feeder(tmp_path, fake_github, AUTH_READY)
    projects = candidates.projects  # type: ignore[attr-defined]
    shown = projects[0]["ready"]["label"]
    assert shown != AUTH_READY
    (actions_site / "status.json").write_text(
        json.dumps({**LABEL_SNAPSHOT, "projects": projects}), encoding="utf-8")
    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {"auth:[redacted]", AUTH_READY}}
    fake_github.issues = {(REPO, 7): open_issue(), (REPO, 14): open_issue(labels=[AUTH_READY])}
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"

    assert label(client, f"{REPO}#7") == (201, {"result": "labelled", "label": shown})
    assert label(client, f"{REPO}#7") == (200, {"result": "already", "label": shown})
    assert label(client, f"{REPO}#14") == (200, {"result": "already", "label": shown})

    assert fake_github.label_writes == [(REPO, 7, [AUTH_READY], "maxharris1")]
    assert candidates() == [("7", "maxharris1")]
    assert AUTH_READY not in (actions_site / "status.json").read_text(encoding="utf-8")
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", shown, "labelled"),
                                  audit_line(f"{REPO}#7", shown, "already"),
                                  audit_line(f"{REPO}#14", shown, "already")]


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
    (f"{CASED}#6", 409, "no-such-label", READY),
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


@pytest.mark.parametrize("cut,written", [
    (rf"GET /repos/{REPO}/issues/7", []),
    (rf"POST /repos/{REPO}/issues/7/labels", [READY]),
])
def test_a_github_connection_cut_mid_reply_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, cut: str, written: list[str]
) -> None:
    fake_github.cut = cut
    assert label(label_client, f"{REPO}#7") == (502, {"error": "github", "github_status": 0})
    assert fake_github.issues[(REPO, 7)]["labels"] == written
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#7", READY, "github"), "github_status": 0}]


def test_an_unexpected_failure_in_the_handler_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, monkeypatch
) -> None:
    def broken(status: dict, repo: str):
        raise RuntimeError("snapshot shape")

    monkeypatch.setattr(server_module, "ready_intake", broken)
    with pytest.raises(OSError):
        label(label_client, f"{REPO}#7")
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", None, "internal")]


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


def test_the_ready_label_is_found_past_the_tenth_page_of_repo_labels(
    label_client: Client, fake_github: FakeGitHub, audit: Path, tmp_path: Path
) -> None:
    fake_github.repo_labels[REPO] = {READY, *(f"area {n:04}" for n in range(1000))}
    candidates = intake_feeder(tmp_path, fake_github)

    assert label(label_client, f"{REPO}#7") == (201, {"result": "labelled", "label": READY})

    assert fake_github.label_writes == [(REPO, 7, [READY], "maxharris1")]
    assert ("7", "maxharris1") in candidates()
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", READY, "labelled")]
