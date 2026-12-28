import hashlib
import json
import sqlite3
import urllib.request
from pathlib import Path

import pytest

from lib import feeder as feeder_module
from lib import project_rules
from lib.dashboard import _blocked_by, _projects, _scrub, collect_snapshot, snapshot_text
from lib.factory_md import HoldConfig, parse_factory_md
from lib.feeder_gates import Progress, RefStatus, blocker_waits, github_ref, parse_gate_lines
from lib.github_actions import GhResult, GitHubReviewActions
from lib.hold import decide as decide_hold
from lib.intake_live import GitHubIntakeClient
from lib.orch_yml import OrchConfig, Project
from lib.pr_title import SOURCES_TABLE
from lib.project_rules import FactoryRead, Hold
from lib.queue import SQLiteJobQueue, ensure_ticket_state_table, rank
from tests import test_feeder
from tests.test_dashboard_http import (  # noqa: F401
    CANARY,
    GITHUB_CREDENTIAL,
    GROK_TOKEN,
    IDENTITIES,
    LOG_LINE,
    MAX_TOKEN,
    REPO,
    SNAPSHOT,
    WINTER,
    Client,
    FakeGitHub,
    FakeGitHubHandler,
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
HOLD = "factory:hold"
URGENT = "urgent"
WARY = "maxharris1/wary"
BARE = "maxharris1/bare"
CASED = "maxharris1/cased"
LINEAR = "maxharris1/aut0"
NO_HOLD = "maxharris1/no-hold"
UNKNOWN_TRACKER = "maxharris1/unknown"
WAITING = "waiting on #7, #8 (status unreadable), #9, #10, #14, AUT-9, maxharris1/wary#3, maxharris1/bare#5, maxharris1/cased#6"
AUTH_READY = "auth:ready"
AUTH_HOLD = "auth:hold"


def ready(trusted: str = "maxharris1") -> dict:
    return {"label": READY, "label_hash": hashlib.sha256(READY.encode()).hexdigest()[:16],
            "trusted": [trusted]}


def hold_spec(label: str = HOLD, approver: str = "maxharris1") -> dict:
    return {
        "label": label,
        "label_hash": hashlib.sha256(label.casefold().encode()).hexdigest()[:16],
        "approver": approver,
        "approver_hash": hashlib.sha256(approver.casefold().encode()).hexdigest()[:16],
    }


LABEL_SNAPSHOT = {
    **SNAPSHOT,
    "projects": [
        {"repo": REPO, "tracker": "github", "ready": ready(), "hold": hold_spec()},
        {"repo": WARY, "tracker": "github", "ready": ready("someone-else"), "hold": hold_spec(approver="someone-else")},
        {"repo": BARE, "tracker": "github", "ready": ready(), "hold": hold_spec()},
        {"repo": CASED, "tracker": "github", "ready": ready(), "hold": hold_spec(approver="MaxHarris1")},
        {"repo": LINEAR, "tracker": "linear", "ready": None, "hold": None},
        {"repo": NO_HOLD, "tracker": "github", "ready": None, "hold": None},
        {"repo": UNKNOWN_TRACKER, "tracker": "unknown", "ready": None, "hold": None},
    ],
    "tickets": [
        {"repo": REPO, "ticket_id": "12", "source": "#12", "pr": "34", "tracker": "github", "state": "awaiting-ok"},
        {"repo": REPO, "ticket_id": "13", "source": "#13", "pr": "35", "tracker": "github", "state": "building"},
        {"repo": REPO, "ticket_id": "15", "source": "#15", "pr": "36", "tracker": "github", "state": "building"},
        {"repo": WARY, "ticket_id": "1", "source": "#1", "pr": "41", "tracker": "github", "state": "building"},
        {"repo": BARE, "ticket_id": "1", "source": "#1", "pr": "42", "tracker": "github", "state": "building"},
        {"repo": CASED, "ticket_id": "1", "source": "#1", "pr": "43", "tracker": "github", "state": "building"},
        {"repo": NO_HOLD, "ticket_id": "1", "source": "#1", "pr": "44", "tracker": "github", "state": "building"},
        {"repo": LINEAR, "ticket_id": "AUT-8", "source": "AUT-8", "pr": "56", "tracker": "linear", "state": "building"},
        {"repo": REPO, "ticket_id": "16", "source": "#16", "pr": "57", "tracker": "other", "state": "building"},
    ],
    "feeder": {"items": [
        {"repo": REPO, "issue": "20", "state": "waiting-blocked",
         "blocked_by": _blocked_by(WAITING, REPO)},
        {"repo": REPO, "issue": "22", "state": "waiting-capacity"},
        {"repo": REPO, "issue": "23", "state": "waiting-blocked"},
        {"repo": REPO, "issue": "24", "state": "waiting-blocked"},
        {"repo": REPO, "issue": "25", "state": "waiting-capacity"},
        {"repo": BARE, "issue": "26", "state": "waiting-capacity"},
        {"repo": LINEAR, "issue": "27", "state": "waiting-capacity"},
        {"repo": UNKNOWN_TRACKER, "issue": "28", "state": "waiting-capacity"},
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
    fake_github.repo_labels = {
        REPO: {READY, HOLD, URGENT, "bug", *(f"area {n}" for n in range(150))},
        WARY: {READY, HOLD},
        BARE: {"bug"},
        CASED: {"Factory:Ready", "Factory:Hold"},
        LINEAR: {READY, URGENT},
        NO_HOLD: {READY},
        UNKNOWN_TRACKER: {URGENT},
    }
    fake_github.issues = {
        (REPO, 7): open_issue(title="Blocker", body="Fix lib/x.py."),
        (REPO, 9): open_issue(state="closed"),
        (REPO, 10): open_issue(pull=True),
        (REPO, 14): open_issue(labels=[READY], events=[(READY, "maxharris1")]),
        (REPO, 20): open_issue(title="Blocked item", body="Blocked by: #7"),
        (REPO, 22): open_issue(title="Capacity item", body="Independent work."),
        (REPO, 23): open_issue(state="closed"),
        (REPO, 24): open_issue(pull=True),
        (REPO, 25): open_issue(labels=[URGENT]),
        (REPO, 34): open_issue(pull=True),
        (REPO, 35): open_issue(state="closed", pull=True),
        (REPO, 36): open_issue(),
        (WARY, 3): open_issue(),
        (WARY, 41): open_issue(pull=True),
        (BARE, 5): open_issue(),
        (BARE, 26): open_issue(),
        (BARE, 42): open_issue(pull=True),
        (CASED, 6): open_issue(),
        (CASED, 43): open_issue(pull=True),
        (NO_HOLD, 44): open_issue(pull=True),
        (LINEAR, 2): open_issue(),
        (LINEAR, 27): open_issue(),
        (LINEAR, 56): open_issue(pull=True),
        (UNKNOWN_TRACKER, 28): open_issue(),
        (REPO, 57): open_issue(pull=True),
    }
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    return client


def label(client: Client, ref: object, op: object = "ready"):
    return client.post("/api/label", {"op": op, "ref": ref})


def label_state(client: Client, ref: object):
    return client.post("/api/label/state", {"ref": ref})


def audit_line(ref: object, label: str | None, result: str, op: object = "ready") -> dict:
    return {"at": "2026-01-15T20:04:00Z", "login": "maxharris1", "op": op, "ref": ref,
            "label": label, "result": result}


def _gh_runner(fake: FakeGitHub):
    def runner(argv, timeout):
        request = urllib.request.Request(
            f"{fake.base}/{argv[-1]}", headers={"Authorization": f"Bearer {GROK_TOKEN}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return GhResult(0, response.read().decode(), "")

    return runner


def intake_feeder(tmp_path: Path, fake: FakeGitHub, label_name: str = READY):
    github = test_feeder.FakeGitHub()
    github.github_intake = GitHubIntakeClient(_gh_runner(fake)).github_intake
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


def test_an_unknown_op_is_refused(label_client: Client, fake_github: FakeGitHub, audit: Path) -> None:
    assert label(label_client, f"{REPO}#7", op="bogus") == (400, {"error": "bad-op"})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [audit_line(f"{REPO}#7", None, "bad-op", op="bogus")]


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
        502, {"error": "github", "github_status": 404, "hint": server_module.GITHUB_HINT, "sent": False})
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#7", READY, "github"), "github_status": 404}]


@pytest.mark.parametrize("cut,written,unsent", [
    (rf"GET /repos/{REPO}/issues/7", [], {"sent": False}),
    (rf"GET /repos/{REPO}/labels.*", [], {"sent": False}),
    (rf"POST /repos/{REPO}/issues/7/labels", [READY], {}),
])
def test_a_github_connection_cut_mid_reply_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, cut: str, written: list[str], unsent: dict
) -> None:
    fake_github.cut = cut
    assert label(label_client, f"{REPO}#7") == (502, {"error": "github", "github_status": 200, **unsent})
    assert fake_github.issues[(REPO, 7)]["labels"] == written
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#7", READY, "github"), "github_status": 200}]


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


@pytest.mark.parametrize("number", [20, 22], ids=["waiting-blocked", "waiting-capacity"])
def test_urgent_labels_waiting_github_feeder_item_and_repeat_is_already(
    label_client: Client, fake_github: FakeGitHub, audit: Path, number: int
) -> None:
    assert server_module.URGENT_LABEL in feeder_module.URGENT_LABELS
    ref = f"{REPO}#{number}"
    assert label(label_client, ref, op="urgent") == (201, {"result": "labelled", "label": URGENT})
    assert label(label_client, ref, op="urgent") == (200, {"result": "already", "label": URGENT})
    assert fake_github.label_writes == [(REPO, number, [URGENT], "maxharris1")]
    assert audit_lines(audit) == [
        audit_line(ref, URGENT, "labelled", op="urgent"),
        audit_line(ref, URGENT, "already", op="urgent"),
    ]


def test_urgent_raises_queue_rank_without_clearing_blocker_gates(
    label_client: Client, fake_github: FakeGitHub, tmp_path: Path
) -> None:
    for number in (20, 22):
        fake_github.issues[(REPO, number)]["labels"] = [READY]
        fake_github.issues[(REPO, number)]["events"] = [(READY, "maxharris1")]

    github = test_feeder.FakeGitHub()
    github.github_intake = GitHubIntakeClient(_gh_runner(fake_github)).github_intake
    orch = test_feeder.GITHUB_ORCH.replace("owner/app", REPO)
    feeder, *_ = test_feeder.make_feeder(tmp_path, orch=orch, github=github)

    def read_candidates():
        found, _, errors = feeder._candidates(feeder._contexts()[0])
        assert errors == 0
        return {item.issue.key: item.issue for item in found}

    before = read_candidates()
    assert not before["20"].urgent and not before["22"].urgent
    statuses = {github_ref(REPO, 7): RefStatus(Progress.OPEN)}
    waits_before = blocker_waits(
        {github_ref(REPO, key): parse_gate_lines(issue.body, REPO) for key, issue in before.items()},
        statuses,
    )
    assert github_ref(REPO, 20) in waits_before

    assert label(label_client, f"{REPO}#20", op="urgent") == (201, {"result": "labelled", "label": URGENT})

    after = read_candidates()
    assert after["20"].urgent and not after["22"].urgent
    rank_20 = rank(tier=None, urgent=after["20"].urgent, resume=False, bug=False, unblocks=0)
    rank_22 = rank(tier=None, urgent=after["22"].urgent, resume=False, bug=False, unblocks=0)
    assert rank_20 < rank_22
    waits_after = blocker_waits(
        {github_ref(REPO, key): parse_gate_lines(issue.body, REPO) for key, issue in after.items()},
        statuses,
    )
    assert waits_after == waits_before


@pytest.mark.parametrize("ref,status,error,label_name", [
    (f"{REPO}#99", 404, "not-in-snapshot", None),
    (f"{REPO}#21", 404, "not-in-snapshot", None),
    ("AUT-3", 400, "linear-ref", None),
    (f"{LINEAR}#27", 409, "linear-ticket", None),
    (f"{UNKNOWN_TRACKER}#28", 409, "not-github", None),
    (f"{REPO}#23", 409, "closed", URGENT),
    (f"{REPO}#24", 409, "pull-request", URGENT),
    (f"{BARE}#26", 409, "no-such-label", URGENT),
    ("#20", 400, "bad-ref", None),
])
def test_urgent_refusals_write_nothing_and_are_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, ref, status, error, label_name
) -> None:
    assert label(label_client, ref, op="urgent") == (status, {"error": error})
    assert fake_github.label_writes == []
    assert fake_github.label_removals == []
    assert audit_lines(audit) == [audit_line(ref, label_name, error, op="urgent")]


def test_urgent_refuses_non_approver(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    _forge(label_client, "someone-else")
    assert label(label_client, f"{REPO}#20", op="urgent") == (403, {"error": "not-approver"})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#20", None, "not-approver", op="urgent"), "login": "someone-else"}]


def test_hold_and_release_drive_hold_decide_and_label_state(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    review_actions = GitHubReviewActions(runner=_gh_runner(fake_github))
    config = HoldConfig(label=HOLD, approver="maxharris1", paths=())

    def decide_pr():
        return decide_hold(
            config,
            labels=tuple(fake_github.issues[(REPO, 34)]["labels"]),
            changed_files=(),
            label_events=review_actions.label_events(REPO, "34"),
            comments=(),
            approver_allowed=True,
            covers=lambda sha: True,
            factory_md_trust_changed=False,
        )

    assert not decide_pr().blocks
    assert label_state(label_client, f"{REPO}#34") == (200, {"on": False, "label": HOLD})

    assert label(label_client, f"{REPO}#34", op="hold") == (201, {"result": "labelled", "label": HOLD})
    assert fake_github.label_writes == [(REPO, 34, [HOLD], "maxharris1")]
    assert label_state(label_client, f"{REPO}#34") == (200, {"on": True, "label": HOLD})
    held = decide_pr()
    assert held.blocks and "label" in held.reasons

    assert label(label_client, f"{REPO}#34", op="hold") == (200, {"result": "already", "label": HOLD})
    assert len(fake_github.label_writes) == 1

    assert label(label_client, f"{REPO}#34", op="release") == (200, {"result": "removed", "label": HOLD})
    assert fake_github.label_removals == [(REPO, 34, HOLD, "maxharris1")]
    assert label_state(label_client, f"{REPO}#34") == (200, {"on": False, "label": HOLD})
    released = decide_pr()
    assert not released.blocks and released.cleared == "label-removed"

    assert label(label_client, f"{REPO}#34", op="release") == (200, {"result": "already", "label": HOLD})
    assert len(fake_github.label_removals) == 1

    assert audit_lines(audit) == [
        audit_line(f"{REPO}#34", HOLD, "labelled", op="hold"),
        audit_line(f"{REPO}#34", HOLD, "already", op="hold"),
        audit_line(f"{REPO}#34", HOLD, "removed", op="release"),
        audit_line(f"{REPO}#34", HOLD, "already", op="release"),
    ]


def test_redacted_hold_label_works_across_hold_state_and_release(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path, monkeypatch
) -> None:
    orch = OrchConfig(poll_seconds=60, projects=(Project(REPO, factory_ref="main"),))
    rule = {"tickets": "github", "ship": "merge", "rounds_low": 1, "rounds_high": 3, "reason": None, "read_at": 0.0}
    projects = _scrub(_projects(orch, {REPO.lower(): rule}, {REPO.lower(): Hold(AUTH_HOLD, "maxharris1")}, 0.0))
    shown = projects[0]["hold"]["label"]
    assert shown != AUTH_HOLD
    (actions_site / "status.json").write_text(
        json.dumps({**LABEL_SNAPSHOT, "projects": projects}), encoding="utf-8")
    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {"auth:[redacted]", AUTH_HOLD}}
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"

    assert label_state(client, f"{REPO}#34") == (200, {"on": False, "label": shown})
    assert label(client, f"{REPO}#34", op="hold") == (201, {"result": "labelled", "label": shown})
    assert label_state(client, f"{REPO}#34") == (200, {"on": True, "label": shown})
    assert label(client, f"{REPO}#34", op="release") == (200, {"result": "removed", "label": shown})
    assert label_state(client, f"{REPO}#34") == (200, {"on": False, "label": shown})

    assert fake_github.label_writes == [(REPO, 34, [AUTH_HOLD], "maxharris1")]
    assert fake_github.label_removals == [(REPO, 34, AUTH_HOLD, "maxharris1")]
    assert AUTH_HOLD not in (actions_site / "status.json").read_text(encoding="utf-8")
    assert AUTH_HOLD not in audit.read_text(encoding="utf-8")
    assert audit_lines(audit) == [
        audit_line(f"{REPO}#34", shown, "labelled", op="hold"),
        audit_line(f"{REPO}#34", shown, "removed", op="release"),
    ]


def test_casefolded_hold_approver_and_label_match_hold_decide(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    assert label_state(label_client, f"{CASED}#43") == (200, {"on": False, "label": HOLD})
    assert label(label_client, f"{CASED}#43", op="hold") == (201, {"result": "labelled", "label": HOLD})
    assert label_state(label_client, f"{CASED}#43") == (200, {"on": True, "label": HOLD})
    assert label(label_client, f"{CASED}#43", op="release") == (200, {"result": "removed", "label": HOLD})
    assert fake_github.label_writes == [(CASED, 43, ["Factory:Hold"], "maxharris1")]
    assert fake_github.label_removals == [(CASED, 43, "Factory:Hold", "maxharris1")]
    assert audit_lines(audit) == [
        audit_line(f"{CASED}#43", HOLD, "labelled", op="hold"),
        audit_line(f"{CASED}#43", HOLD, "removed", op="release"),
    ]


def test_release_treats_concurrent_404_on_delete_as_already(
    label_client: Client, fake_github: FakeGitHub, audit: Path, monkeypatch
) -> None:
    fake_github.issues[(REPO, 34)]["labels"] = [HOLD]
    original = FakeGitHubHandler._issue_json

    def race(self, repo: str, number: int, issue: dict) -> dict:
        found = original(self, repo, number, issue)
        if (repo, number) == (REPO, 34):
            issue["labels"].clear()
        return found

    monkeypatch.setattr(FakeGitHubHandler, "_issue_json", race)
    assert label(label_client, f"{REPO}#34", op="release") == (200, {"result": "already", "label": HOLD})
    assert fake_github.label_removals == []
    assert any(call.startswith(f"DELETE /repos/{REPO}/issues/34/labels/") for call in fake_github.calls)
    assert audit_lines(audit) == [audit_line(f"{REPO}#34", HOLD, "already", op="release")]


@pytest.mark.parametrize("op", ["hold", "release"])
@pytest.mark.parametrize("ref,status,error,label_name", [
    (f"{NO_HOLD}#44", 409, "no-hold-rule", None),
    ("AUT-8", 400, "linear-ref", None),
    (f"{LINEAR}#56", 409, "linear-ticket", None),
    (f"{REPO}#57", 409, "not-github", None),
    (f"{REPO}#35", 409, "closed", HOLD),
    (f"{REPO}#36", 409, "not-pull-request", HOLD),
    (f"{WARY}#41", 403, "not-hold-approver", HOLD),
    (f"{REPO}#999", 404, "not-in-snapshot", None),
])
def test_hold_and_release_refusals_write_nothing_and_are_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path, op, ref, status, error, label_name
) -> None:
    assert label(label_client, ref, op=op) == (status, {"error": error})
    assert fake_github.label_writes == []
    assert fake_github.label_removals == []
    assert audit_lines(audit) == [audit_line(ref, label_name, error, op=op)]


@pytest.mark.parametrize("op", ["hold", "release"])
def test_hold_and_release_refuse_non_approver(
    label_client: Client, fake_github: FakeGitHub, audit: Path, op: str
) -> None:
    _forge(label_client, "someone-else")
    assert label(label_client, f"{REPO}#34", op=op) == (403, {"error": "not-approver"})
    assert fake_github.label_writes == []
    assert fake_github.label_removals == []
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#34", None, "not-approver", op=op), "login": "someone-else"}]


def test_hold_refuses_when_repo_lacks_hold_label(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    assert label(label_client, f"{BARE}#42", op="hold") == (409, {"error": "no-such-label"})
    assert fake_github.label_writes == []
    assert audit_lines(audit) == [audit_line(f"{BARE}#42", HOLD, "no-such-label", op="hold")]


def test_release_on_absent_label_writes_nothing_and_skips_repo_labels(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    fake_github.calls.clear()
    assert label(label_client, f"{BARE}#42", op="release") == (200, {"result": "already", "label": HOLD})
    assert fake_github.label_removals == []
    assert not any(call.startswith("DELETE ") or "/labels" in call for call in fake_github.calls)
    assert audit_lines(audit) == [audit_line(f"{BARE}#42", HOLD, "already", op="release")]


def test_label_state_works_without_audit_and_writes_no_audit(
    serve_actions, fake_github: FakeGitHub, actions_site: Path
) -> None:
    (actions_site / "status.json").write_text(json.dumps(LABEL_SNAPSHOT), encoding="utf-8")
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions()
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    assert label_state(client, f"{REPO}#34") == (200, {"on": False, "label": HOLD})
    fake_github.issues[(REPO, 34)]["labels"].append(HOLD)
    assert label_state(client, f"{REPO}#34") == (200, {"on": True, "label": HOLD})


@pytest.mark.parametrize("ref,status,error", [
    ("#34", 400, "bad-ref"),
    ("AUT-8", 400, "linear-ref"),
    (f"{REPO}#999", 404, "not-in-snapshot"),
    (f"{LINEAR}#56", 409, "linear-ticket"),
    (f"{REPO}#57", 409, "not-github"),
    (f"{NO_HOLD}#44", 409, "no-hold-rule"),
    (f"{WARY}#41", 403, "not-hold-approver"),
    (f"{REPO}#35", 409, "closed"),
    (f"{REPO}#36", 409, "not-pull-request"),
])
def test_label_state_refusals_write_no_audit(
    label_client: Client, audit: Path, ref, status, error
) -> None:
    assert label_state(label_client, ref) == (status, {"error": error})
    assert not audit.exists() or audit.read_text(encoding="utf-8") == ""


def test_label_state_auth_csrf_non_approver_and_github_401(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    assert label_client.post("/api/label/state", {"ref": f"{REPO}#34"},
                             **{"X-Factory-CSRF": None}) == (403, {"error": "csrf"})
    _forge(label_client, "someone-else")
    assert label_state(label_client, f"{REPO}#34") == (403, {"error": "not-approver"})
    assert label_client.sign_in(fake_github, MAX_TOKEN) == "signed-in"
    fake_github.fail = 401
    assert label_state(label_client, f"{REPO}#34") == (
        502, {"error": "github", "github_status": 401, "retry": True, "sent": False})
    fake_github.fail = None
    assert label_client.session()["signed_in"] is True
    assert label_state(label_client, f"{REPO}#34")[0] == 200
    assert not audit.exists() or audit.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("op,ref,shown", [
    ("urgent", f"{REPO}#20", URGENT),
    ("hold", f"{REPO}#34", HOLD),
    ("release", f"{REPO}#34", HOLD),
])
def test_github_401_keeps_the_session_and_is_audited_for_new_ops(
    label_client: Client, fake_github: FakeGitHub, audit: Path, op: str, ref: str, shown: str
) -> None:
    fake_github.fail = 401
    assert label(label_client, ref, op=op) == (
        502, {"error": "github", "github_status": 401, "retry": True, "sent": False})
    fake_github.fail = None
    assert label_client.session()["signed_in"] is True
    assert audit_lines(audit) == [{**audit_line(ref, shown, "github", op=op), "github_status": 401}]


def test_cut_reply_on_delete_is_audited(
    label_client: Client, fake_github: FakeGitHub, audit: Path
) -> None:
    fake_github.issues[(REPO, 34)]["labels"] = [HOLD]
    fake_github.cut = rf"DELETE /repos/{REPO}/issues/34/labels/.*"
    assert label(label_client, f"{REPO}#34", op="release") == (502, {"error": "github", "github_status": 200})
    assert audit_lines(audit) == [{**audit_line(f"{REPO}#34", HOLD, "github", op="release"), "github_status": 200}]


def test_label_routes_keep_audit_permissions_compact_and_leak_no_credentials(
    label_client: Client, fake_github: FakeGitHub, audit: Path, capsys
) -> None:
    session = label_client.server.actions.session
    assert label(label_client, f"{REPO}#20", op="urgent")[0] == 201
    assert label_state(label_client, f"{REPO}#34")[0] == 200
    assert label(label_client, f"{REPO}#34", op="hold")[0] == 201
    assert label(label_client, f"{REPO}#34", op="release")[0] == 200
    fake_github.fail = 403
    assert label(label_client, f"{REPO}#34", op="hold")[0] == 502
    assert label_state(label_client, f"{REPO}#34")[0] == 502
    fake_github.fail = None

    assert audit.stat().st_mode & 0o777 == 0o600
    raw_audit = audit.read_text(encoding="utf-8")
    assert all(" " not in line for line in raw_audit.splitlines())

    secrets_list = (MAX_TOKEN, session.session_id, session.csrf, CANARY, "LEAKCANARY")
    for _, headers, body in label_client.seen:
        exposed = body.decode("utf-8", errors="replace") + "".join(f"{k}: {v}\n" for k, v in headers)
        for secret in (MAX_TOKEN, CANARY, "LEAKCANARY"):
            assert secret not in exposed
        assert not GITHUB_CREDENTIAL.search(exposed)
    for secret in secrets_list:
        assert secret not in raw_audit
    assert not GITHUB_CREDENTIAL.search(raw_audit)

    log = capsys.readouterr().err
    for secret in secrets_list:
        assert secret not in log
    assert not GITHUB_CREDENTIAL.search(log)
    lines = log.splitlines()
    assert lines and all(LOG_LINE.fullmatch(line) for line in lines), lines


REDACTED_APPROVER = "alex-platform-engineering-team-2019"
REDACTED_APPROVER_TOKEN = "gho_LEAKCANARYalexPlatformEngTok3n0000000"


def _factory_md_with_hold(approver: str, label_name: str = HOLD) -> str:
    return (
        "---\n"
        "base_branch: main\n"
        "tickets: github\n"
        "builder:\n"
        "  harness: claude\n"
        "reviewer:\n"
        "  harness: codex\n"
        "review:\n"
        "  rounds:\n"
        "    low: 1\n"
        "    high: 3\n"
        "  verify: none\n"
        "ship: merge\n"
        "skills: []\n"
        "hold:\n"
        f"  label: {label_name}\n"
        f"  approver: {approver}\n"
        "---\n"
    )


def _real_hold_snapshot(tmp_path: Path, approver: str, label_name: str = HOLD) -> tuple[dict, str]:
    db = tmp_path / "orch.db"
    SQLiteJobQueue(db, clock=lambda: 100.0)
    config, findings = parse_factory_md(_factory_md_with_hold(approver, label_name))
    assert config is not None and not findings
    with sqlite3.connect(db) as connection:
        ensure_ticket_state_table(connection)
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tracked_tickets (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                tracker TEXT NOT NULL,
                tracked_at REAL NOT NULL,
                PRIMARY KEY (repo, ticket_id)
            )
            """
        )
        connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {SOURCES_TABLE} (
                repo TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                source TEXT NOT NULL,
                pr_number TEXT,
                titled_at REAL,
                PRIMARY KEY (repo, ticket_id)
            )
            """
        )
        connection.execute(
            "INSERT INTO tracked_tickets (repo, ticket_id, tracker, tracked_at) VALUES (?, ?, ?, ?)",
            (REPO, "12", "github", 100.0),
        )
        connection.execute(
            "INSERT INTO ticket_state (repo, ticket_id, workflow_state) VALUES (?, ?, ?)",
            (REPO, "12", "awaiting-ok"),
        )
        connection.execute(
            f"INSERT INTO {SOURCES_TABLE} (repo, ticket_id, source, pr_number, titled_at) VALUES (?, ?, ?, ?, ?)",
            (REPO, "12", "#12", "34", 100.0),
        )
        project_rules.ensure_table(connection)
        project_rules.record_reads(connection, [FactoryRead(REPO, config, None)], 100.0)
    log = tmp_path / "poller.log"
    log.write_text("", encoding="utf-8")
    orch = OrchConfig(poll_seconds=60, projects=(Project(REPO, factory_ref="main"),))
    snapshot = collect_snapshot(db, log, now=112.0, orch=orch)
    return snapshot, snapshot_text(snapshot, "status.json")


@pytest.mark.parametrize(
    ("others", "status"),
    [(["maxharris1", "alice"], 201), (["bob", "alice"], 403), ("maxharris1", 409), (["not-a-hash"], 409)],
)
def test_the_hold_button_accepts_every_login_that_may_clear_the_hold(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path, monkeypatch, others, status: int,
) -> None:
    hashes = [
        login if login == "not-a-hash" else hashlib.sha256(login.encode()).hexdigest()[:16] for login in others
    ] if isinstance(others, list) else others
    snapshot = {**LABEL_SNAPSHOT, "projects": [{
        "repo": REPO, "tracker": "github", "ready": None,
        "hold": {**hold_spec(approver="alice"), "approver_hashes": hashes},
    }]}
    (actions_site / "status.json").write_text(json.dumps(snapshot), encoding="utf-8")
    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {HOLD}}
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"

    assert label(client, f"{REPO}#34", op="hold")[0] == status


@pytest.mark.parametrize(
    "factory_approver",
    [REDACTED_APPROVER, "Alex-Platform-Engineering-Team-2019"],
    ids=["exact", "mixed-case"],
)
def test_redacted_hold_approver_works_across_state_hold_and_release(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path,
    tmp_path: Path, monkeypatch, factory_approver: str,
) -> None:
    snapshot, raw_status = _real_hold_snapshot(tmp_path, factory_approver)
    assert snapshot["projects"][0]["hold"]["approver"] == "[redacted]"
    assert factory_approver.lower() not in raw_status.lower()
    (actions_site / "status.json").write_text(raw_status, encoding="utf-8")

    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    monkeypatch.setitem(
        IDENTITIES, REDACTED_APPROVER_TOKEN, (200, {"login": REDACTED_APPROVER, "type": "User"})
    )
    fake_github.repo_labels = {REPO: {HOLD}}
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions(approver=REDACTED_APPROVER, audit=audit)
    assert client.sign_in(fake_github, REDACTED_APPROVER_TOKEN) == "signed-in"

    review_actions = GitHubReviewActions(runner=_gh_runner(fake_github))
    config = HoldConfig(label=HOLD, approver=factory_approver, paths=())

    def decide_pr():
        return decide_hold(
            config,
            labels=tuple(fake_github.issues[(REPO, 34)]["labels"]),
            changed_files=(),
            label_events=review_actions.label_events(REPO, "34"),
            comments=(),
            approver_allowed=True,
            covers=lambda sha: True,
            factory_md_trust_changed=False,
        )

    assert not decide_pr().blocks
    assert label_state(client, f"{REPO}#34") == (200, {"on": False, "label": HOLD})

    assert label(client, f"{REPO}#34", op="hold") == (201, {"result": "labelled", "label": HOLD})
    assert fake_github.label_writes == [(REPO, 34, [HOLD], REDACTED_APPROVER)]
    assert label_state(client, f"{REPO}#34") == (200, {"on": True, "label": HOLD})
    held = decide_pr()
    assert held.blocks and "label" in held.reasons

    assert label(client, f"{REPO}#34", op="release") == (200, {"result": "removed", "label": HOLD})
    assert fake_github.label_removals == [(REPO, 34, HOLD, REDACTED_APPROVER)]
    assert label_state(client, f"{REPO}#34") == (200, {"on": False, "label": HOLD})
    released = decide_pr()
    assert not released.blocks and released.cleared == "label-removed"

    assert audit_lines(audit) == [
        {**audit_line(f"{REPO}#34", HOLD, "labelled", op="hold"), "login": REDACTED_APPROVER},
        {**audit_line(f"{REPO}#34", HOLD, "removed", op="release"), "login": REDACTED_APPROVER},
    ]


def test_other_approver_refused_against_redacted_hold_approver(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path,
    tmp_path: Path, monkeypatch,
) -> None:
    snapshot, raw_status = _real_hold_snapshot(tmp_path, REDACTED_APPROVER)
    assert snapshot["projects"][0]["hold"]["approver"] == "[redacted]"
    (actions_site / "status.json").write_text(raw_status, encoding="utf-8")

    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {HOLD}}
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions(approver="maxharris1", audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"

    assert label_state(client, f"{REPO}#34") == (403, {"error": "not-hold-approver"})
    assert label(client, f"{REPO}#34", op="hold") == (403, {"error": "not-hold-approver"})
    assert label(client, f"{REPO}#34", op="release") == (403, {"error": "not-hold-approver"})
    assert fake_github.label_writes == []
    assert fake_github.label_removals == []
    assert audit_lines(audit) == [
        audit_line(f"{REPO}#34", HOLD, "not-hold-approver", op="hold"),
        audit_line(f"{REPO}#34", HOLD, "not-hold-approver", op="release"),
    ]


@pytest.mark.parametrize(
    "bad_hold",
    [
        {
            "label": HOLD,
            "label_hash": hashlib.sha256(HOLD.casefold().encode()).hexdigest()[:16],
            "approver": "maxharris1",
        },
        {
            "label": HOLD,
            "label_hash": hashlib.sha256(HOLD.casefold().encode()).hexdigest()[:16],
            "approver": "maxharris1",
            "approver_hash": "not-hex",
        },
        {
            "label": HOLD,
            "label_hash": hashlib.sha256(HOLD.casefold().encode()).hexdigest()[:16],
            "approver": "maxharris1",
            "approver_hash": "abcd",
        },
        {
            "label": HOLD,
            "label_hash": hashlib.sha256(HOLD.casefold().encode()).hexdigest()[:16],
            "approver": "maxharris1",
            "approver_hash": None,
        },
    ],
    ids=["missing", "non-hex", "short", "null"],
)
def test_hold_missing_or_malformed_approver_hash_is_no_hold_rule(
    serve_actions, fake_github: FakeGitHub, actions_site: Path, audit: Path,
    monkeypatch, bad_hold: dict,
) -> None:
    bad_snapshot = {
        **LABEL_SNAPSHOT,
        "projects": [{"repo": REPO, "tracker": "github", "ready": None, "hold": bad_hold}],
    }
    (actions_site / "status.json").write_text(json.dumps(bad_snapshot), encoding="utf-8")
    monkeypatch.setattr(server_module, "clock", lambda: WINTER)
    fake_github.repo_labels = {REPO: {HOLD}}
    fake_github.issues = {(REPO, 34): open_issue(pull=True)}
    client = serve_actions(audit=audit)
    assert client.sign_in(fake_github, MAX_TOKEN) == "signed-in"

    assert label_state(client, f"{REPO}#34") == (409, {"error": "no-hold-rule"})
    assert label(client, f"{REPO}#34", op="hold") == (409, {"error": "no-hold-rule"})
    assert label(client, f"{REPO}#34", op="release") == (409, {"error": "no-hold-rule"})
    assert fake_github.label_writes == []
    assert fake_github.label_removals == []
    assert audit_lines(audit) == [
        audit_line(f"{REPO}#34", None, "no-hold-rule", op="hold"),
        audit_line(f"{REPO}#34", None, "no-hold-rule", op="release"),
    ]
