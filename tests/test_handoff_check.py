"""A ready is checked for a Proof entry per acceptance criterion (#1032), and a verdict's
body for its heading, criteria, blocking findings and earlier findings (#4123)."""

from __future__ import annotations

import json

import pytest

from lib.handoff_check import body_problems, expected_for, problems
from lib.queue import Job, JobRequest

HEAD = "a" * 40
LOGIN = "builder-login"
PROOF = [
    {"id": "ac-1", "kind": "review", "journeys": []},
    {"id": "ac-2", "kind": "review", "journeys": []},
    {"id": "ac-3", "kind": "qa", "journeys": ["search"]},
]
HEADER = f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={HEAD} -->"
AC_1 = "- ac-1 (review): `pytest -q tests/test_a.py`\n  ```\n  2 passed\n  ```\n"
REST = (
    "- ac-2 (review): `pytest -q tests/test_b.py`\n  ```\n  1 passed\n  ```\n"
    "- ac-3 (qa): `verify run search`\n  ```\n  search PASS\n  ```\n"
)


def _job(action: str = "build", *, recipient: str = "claude", head: str | None = None, **extra: object) -> Job:
    detail = {"pr_number": "7", "gitBranchName": "factory/issue-42", **extra}
    request = JobRequest(
        repo="owner/repo", ticket_id="42", action=action, recipient=recipient,
        source_comment_id="src", timeout_seconds=3600, head=head, detail=json.dumps(detail),
    )
    return Job("job1", "key", request, "running", 0.0, 0.0, None, None)


def _check(
    job: Job, body: str, created_at: str | None = None, *, pr_title: str | None = None, bot: str = "claude-bot"
) -> list[str]:
    pull: dict[str, object] = {"head": {"sha": HEAD, "ref": "factory/issue-42"}, "state": "open"}
    if pr_title is not None:
        pull["title"] = pr_title
    answers = {
        "repos/owner/repo/issues/comments/1001": {
            "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
            "user": {"login": LOGIN},
            "body": body,
            **({"created_at": created_at} if created_at is not None else {}),
        },
        "repos/owner/repo/pulls/7": pull,
    }
    return problems(expected_for(job, bot), "1001", answers.__getitem__, {LOGIN: frozenset({bot})})


@pytest.mark.parametrize("action", ["build", "fix"])
def test_a_ready_missing_proof_entries_names_them(action: str) -> None:
    body = f"{HEADER}\nWhat changed.\n\n## Proof\n{AC_1}"
    assert "ready has no Proof entry for ac-2, ac-3" in _check(_job(action, proof=PROOF), body)


def test_a_ready_with_every_proof_entry_passes() -> None:
    body = f"{HEADER}\nWhat changed.\n\n## Proof\n{AC_1}{REST}"
    assert _check(_job(proof=PROOF), body) == []


def test_a_ready_with_valid_factory_pr_title_passes() -> None:
    assert _check(_job(), f"{HEADER}\nWhat changed.\n", pr_title="#42: feat(handoff): validate PR title") == []


@pytest.mark.parametrize(
    "bad_title",
    [
        "",
        "feat(handoff): missing issue prefix",
        "#42: badtype(handoff): unknown type",
    ],
)
def test_a_ready_with_invalid_factory_pr_title_is_refused(bad_title: str) -> None:
    found = _check(_job(), f"{HEADER}\nWhat changed.\n", pr_title=bad_title)
    assert len(found) == 1
    assert "PR #7 title" in found[0]


def test_a_job_without_proof_in_its_detail_asks_for_none() -> None:
    assert _check(_job(), f"{HEADER}\nWhat changed.\n") == []


LIVE = "## Verify, live\n- qa-1 (ac-1): Open the case. Pass: it opens.\n"
LIVE_JOBS = {
    "plan": ("plan", f"<!-- orch:v1 kind=plan from=claude-bot role=builder ac=met round=1/2 -->\nEstimate: 40\n\n{LIVE}"),
    "ready": ("build", f"{HEADER}\nWhat changed.\n\n{LIVE}"),
}


@pytest.mark.parametrize("kind", ["plan", "ready"])
def test_a_live_section_is_accepted_before_the_cutoff(kind: str) -> None:
    action, body = LIVE_JOBS[kind]
    assert _check(_job(action), body, "2026-12-14T23:59:59Z") == []


@pytest.mark.parametrize("kind", ["plan", "ready"])
def test_a_live_section_is_refused_from_the_cutoff_naming_features(kind: str) -> None:
    action, body = LIVE_JOBS[kind]
    found = _check(_job(action), body, "2026-12-15T00:00:00Z")
    assert len(found) == 1
    assert "Features:" in found[0]


@pytest.mark.parametrize("kind", ["plan", "ready"])
def test_an_inline_triple_backtick_span_before_the_live_section_is_still_refused(kind: str) -> None:
    action, body = LIVE_JOBS[kind]
    body = body.replace("## Verify, live", "```npm test```\n\n## Verify, live")
    found = _check(_job(action), body, "2026-12-15T00:00:00Z")
    assert len(found) == 1
    assert "Features:" in found[0]


@pytest.mark.parametrize("kind", ["plan", "ready"])
@pytest.mark.parametrize(
    ("section", "line", "reason"),
    [
        ("I booted a scratch lane.\n", "I booted a scratch lane.",
         "not a `- ` entry or an indented line continuing one"),
        ("- **ac-1, desktop.** The card renders.\n", "- **ac-1, desktop.** The card renders.",
         "not a scenario, regression lane or not-live entry"),
        ("- qa-1 (ac-1): Open the card.\n", "- qa-1 (ac-1): Open the card.", "qa-1 has no Pass: line"),
    ],
)
def test_a_live_section_that_does_not_parse_is_refused(kind: str, section: str, line: str, reason: str) -> None:
    action, body = LIVE_JOBS[kind]
    body = body.replace(LIVE, f"## Verify, live\n{section}")
    found = _check(_job(action), body, "2026-12-14T23:59:59Z")
    assert len(found) == 1
    assert line in found[0]
    assert reason in found[0]


def test_a_ready_whose_fenced_output_starts_at_column_zero_passes() -> None:
    body = (
        f"{HEADER}\nWhat changed.\n\n## Proof\n"
        "- ac-1 (review): `pytest -q tests/test_a.py`\n  ```\n..\n2 passed in 0.01s\n  ```\n"
        "- ac-2 (review): `pytest -q tests/test_b.py`\n  ```\n.\n1 passed in 0.01s\n  ```\n"
        "- ac-3 (qa): `verify run search`\n  ```\nsearch PASS\n  ```\n"
    )
    assert _check(_job(proof=PROOF), body) == []


def test_a_ready_with_valid_factory_pr_title_passes() -> None:
    assert _check(_job(), f"{HEADER}\nWhat changed.\n", pr_title="#42: feat(handoff): validate PR title") == []


@pytest.mark.parametrize(
    "bad_title",
    [
        "",
        "feat(handoff): missing issue prefix",
        "#42: badtype(handoff): unknown type",
    ],
)
def test_a_ready_with_invalid_factory_pr_title_is_refused(bad_title: str) -> None:
    found = _check(_job(), f"{HEADER}\nWhat changed.\n", pr_title=bad_title)
    assert len(found) == 1
    assert "PR #7 title" in found[0]


CRITERIA = {"criteria": {"criteria": [{"id": "ac-1", "text": "One."}, {"id": "ac-2", "text": "Two."}]}}
FINDINGS = {"findings": {"findings": [{"id": "f-1", "text": "Bad."}, {"id": "f-3", "text": "Worse."}]}}


def _review(round_text: str = "1/3", **evidence: object) -> Job:
    return _job("review", recipient="codex", head=HEAD, round=round_text, evidence=evidence)


def _verdict(verdict: str, body: str, *, round_text: str = "1/3", ac: str = "met") -> str:
    return (
        f"<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round={round_text} head={HEAD} "
        f"ac={ac} verdict={verdict} risk=low -->\n{body}"
    )


ROWS = "- ac-1: met. Owner: review. Tested.\n- ac-2: met. Owner: review. Tested.\n"
BLOCKING = "1. [blocking] f-1. Rule: tests first. lib/x.py:1. Fails.\n"
VALID = {
    "APPROVE": f"**Review round 1 of 3: APPROVE**\n\n{ROWS}",
    "REVISE": f"**Review round 1 of 3: REVISE** (Codex Bot, gpt high)\n\n{ROWS}\n{BLOCKING}",
    "BLOCKED": f"## Review round 1/3: BLOCKED\n\n{ROWS}\nNeed repo access.\n",
}


def test_expected_carries_the_prior_findings_of_a_review_job() -> None:
    expected = expected_for(_review("2/3", **CRITERIA, **FINDINGS), "codex-bot")
    assert (expected.criteria, expected.prior_findings) == (("ac-1", "ac-2"), ("f-1", "f-3"))


@pytest.mark.parametrize(
    "job",
    [
        _job("build", evidence=FINDINGS),
        _job("plan", evidence=FINDINGS),
        _job("review", recipient="codex", head=HEAD, round="1/3", source="qa-evidence", evidence=FINDINGS),
        _job(
            "review", recipient="codex", head=HEAD, round="2/3", evidence=FINDINGS, kind="update",
            last_reviewed_head="b" * 40, update_merge=HEAD, update_commits=[HEAD],
        ),
    ],
    ids=["build", "plan", "qa-evidence", "update-check"],
)
def test_expected_carries_no_prior_findings_off_a_fix_check(job: Job) -> None:
    bot = "codex-bot" if job.request.recipient == "codex" else "claude-bot"
    assert expected_for(job, bot).prior_findings == ()


@pytest.mark.parametrize("verdict", sorted(VALID))
def test_a_well_formed_verdict_passes(verdict: str) -> None:
    text = _verdict(verdict, VALID[verdict], ac="met" if verdict == "APPROVE" else "unmet")
    expected = expected_for(_review(**CRITERIA), "codex-bot")
    assert body_problems(expected, text) == []
    assert _check(_review(**CRITERIA), text, bot="codex-bot") == []


@pytest.mark.parametrize(
    ("verdict", "body", "problem"),
    [
        ("APPROVE", ROWS, "verdict body has no `**Review round N of CAP: APPROVE**` line"),
        ("APPROVE", f"```\n**Review round 1 of 3: APPROVE**\n```\n{ROWS}", "has no `**Review round"),
        ("APPROVE", f"> **Review round 1 of 3: APPROVE**\n\n{ROWS}", "has no `**Review round"),
        ("APPROVE", f"- **Review round 1 of 3: APPROVE**\n{ROWS}", "has no `**Review round"),
        ("APPROVE", VALID["REVISE"].replace(BLOCKING, ""), "verdict body says REVISE, not verdict=APPROVE"),
        ("APPROVE", VALID["APPROVE"].replace("- ac-2", "- ac-20"), "verdict names no ac-2"),
        ("APPROVE", VALID["APPROVE"].replace("- ac-2", "- Also ac-2"), "verdict names no ac-2"),
        ("APPROVE", VALID["APPROVE"].replace("- ac-2", "> - ac-2"), "verdict names no ac-2"),
        ("REVISE", VALID["REVISE"].replace(BLOCKING, "1. [minor] f-1. Nit.\n"), "verdict=REVISE lists no `[blocking]`"),
        ("REVISE", VALID["REVISE"].replace(BLOCKING, f"```\n{BLOCKING}```\n"), "verdict=REVISE lists no `[blocking]`"),
    ],
    ids=[
        "no-heading", "heading-in-code", "heading-in-quote", "heading-in-list", "heading-disagrees",
        "ac-20-is-not-ac-2", "ac-mid-sentence", "ac-in-quote", "revise-minor-only", "revise-blocking-in-code",
    ],
)
def test_a_malformed_verdict_is_refused(verdict: str, body: str, problem: str) -> None:
    text = _verdict(verdict, body, ac="met" if verdict == "APPROVE" else "unmet")
    found = body_problems(expected_for(_review(**CRITERIA), "codex-bot"), text)
    assert len(found) == 1 and problem in found[0], found
    assert _check(_review(**CRITERIA), text, bot="codex-bot") == found


def test_a_criteria_table_names_each_criterion() -> None:
    table = "| Criterion | State |\n| --- | --- |\n| **ac-1** | met |\n| ac-2 | met |\n"
    text = _verdict("APPROVE", f"**Review round 1 of 3: APPROVE**\n\n{table}")
    assert body_problems(expected_for(_review(**CRITERIA), "codex-bot"), text) == []


ROUND_2 = "**Review round 2 of 3: {verdict}**\n\n"


@pytest.mark.parametrize(
    ("verdict", "items"),
    [
        ("REVISE", "1. [blocking] f-1. Rule: r. Still fails.\n2. [blocking] f-3. Rule: r. Still fails.\n"),
        ("APPROVE", "1. [closed] f-1. Fixed.\n2. [closed] **f-3**. Fixed.\n"),
        ("REVISE", "1. [closed] f-1. Fixed.\n2. [blocking] f-3. Rule: r. Still fails.\n"),
    ],
    ids=["carried-open", "closed", "mixed"],
)
def test_a_fix_check_that_accounts_for_each_prior_finding_passes(verdict: str, items: str) -> None:
    text = _verdict(verdict, ROUND_2.format(verdict=verdict) + items, round_text="2/3")
    assert body_problems(expected_for(_review("2/3", **FINDINGS), "codex-bot"), text) == []


@pytest.mark.parametrize(
    "items",
    [
        "1. [closed] f-1. Fixed.\n",
        "1. [closed] f-1. Fixed.\n\nf-3 is fixed too.\n",
        "1. [closed] f-1. Fixed.\n\n> 1. [closed] f-3. Fixed.\n",
        "1. [closed] f-1. Fixed.\n\n```\n1. [closed] f-3. Fixed.\n```\n",
        "1. [closed] f-1. Fixed.\n2. [minor] f-3. Nit.\n",
        "1. [closed] f-1. Fixed.\n2. [closed] f-30. Fixed.\n",
    ],
    ids=["omitted", "prose-only", "quoted", "fenced", "minor", "f-30-is-not-f-3"],
)
def test_a_fix_check_that_drops_a_prior_finding_is_refused(items: str) -> None:
    text = _verdict("APPROVE", ROUND_2.format(verdict="APPROVE") + items, round_text="2/3")
    found = body_problems(expected_for(_review("2/3", **FINDINGS), "codex-bot"), text)
    assert found == [
        "verdict drops earlier finding f-3: carry each as `[blocking] f-<n>` or close it as `[closed] f-<n>`"
    ]
