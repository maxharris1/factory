"""A ready is checked for a Proof entry per acceptance criterion (#1032), and a verdict's
body for its heading, criteria, blocking findings and earlier findings (#4123)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from lib.evidence import CriteriaEvidence, Criterion
from lib.evidence.receipt import EvidenceReceipt, to_record as receipt_to_record
from lib.handoff_check import (
    _FINDING_ID,
    DeltaDiagnostic,
    FixDelta,
    HandoffDelta,
    ReceiptContext,
    ReusedReceiptRef,
    _ids,
    body_problems,
    delta_to_record,
    expected_for,
    expected_from_db,
    format_handoff_delta,
    problems,
    validate_handoff_delta,
)
from lib.intent_snapshot import freeze
from lib.queue import Job, JobRequest, SQLiteJobQueue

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


def test_ids_ignores_non_string_objects_and_expected_extracts_fix_findings() -> None:
    assert _ids(["f-1", None, 42, {"id": "f-2"}, "bad", "f-3", "f-1"], _FINDING_ID) == ("f-1", "f-3")
    mixed_findings = {
        "findings": {
            "findings": [
                {"id": "f-1", "text": "Fix auth"},
                {"id": 99, "text": "Non-string id"},
                {"id": None, "text": "Missing id"},
                {"id": "not-an-id", "text": "Malformed id"},
                {"id": "f-3", "text": "Fix retry"},
                {"id": "f-1", "text": "Duplicate"},
                "not-a-dict",
            ]
        }
    }
    expected = expected_for(_job("fix", evidence=mixed_findings), "claude-bot")
    assert expected.fix_findings == ("f-1", "f-3")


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


OLD_HEAD = "b" * 40
COLLIDING_HEAD = HEAD[:7] + "c" * 33
ARTIFACT = b"test_fix PASSED\n1 passed\n"
ARTIFACT_2 = b"test_second PASSED\n1 passed\n"
SIGNED_URL = "https://store.invalid/frame.png?X-Amz-Signature=private-value"
DELTA_CRITERIA = CriteriaEvidence(
    issue_key="4912",
    issue_url=None,
    source="issue",
    source_url=None,
    text="",
    criteria=(Criterion("ac-1", "Fix names finding and proof"), Criterion("ac-2", "Legacy handoffs still parse")),
    cut=None,
    qa_criteria=(),
)
DELTA_INTENT = freeze(DELTA_CRITERIA)
REQ_1, REQ_2 = DELTA_INTENT.requirements


def _receipt(
    *,
    requirement_id: str = REQ_1.id,
    object_key: str = "review/job-31/pytest.txt",
    content: bytes = ARTIFACT,
    tested_head: str = HEAD,
    intent_revision: str = DELTA_INTENT.revision,
    issue_key: str = DELTA_INTENT.issue_key,
    expires_at: int | None = None,
) -> EvidenceReceipt:
    return EvidenceReceipt(
        issue_key=issue_key,
        intent_revision=intent_revision,
        requirement_id=requirement_id,
        tested_head=tested_head,
        claim="Fix names finding and proof",
        observation="test_fix passed",
        environment="Linux, Python 3.12",
        kind="test-result",
        object_key=object_key,
        sha256=hashlib.sha256(content).hexdigest(),
        expires_at=expires_at,
    )


def _delta_comment(payload: dict[str, object], *, head: str = HEAD, intro: str = "Updated fix.") -> str:
    return (
        f"<!-- orch:v1 kind=ready from=claude-bot role=builder head={head} -->\n"
        f"{intro}\n\n## Handoff delta\n```json\n{json.dumps(payload, indent=2)}\n```\n"
    )


def _fix_payload(receipt: EvidenceReceipt, *, reuse: bool = False, **fix_overrides: object) -> dict[str, object]:
    fix: dict[str, object] = {
        "finding": "f-1",
        "change": "Validate receipt digest and head before accepting pass",
        "result": "pass",
        "evidence_revision": receipt.tested_head,
        "receipts": [receipt.object_key],
        **fix_overrides,
    }
    if reuse:
        return {
            "version": 1,
            "fixes": [fix],
            "reused_receipts": [
                {
                    "object_key": receipt.object_key,
                    "sha256": receipt.sha256,
                    "requirement_id": receipt.requirement_id,
                }
            ],
        }
    return {
        "version": 1,
        "fixes": [fix],
        "receipts": [receipt_to_record(receipt)],
    }


def _check_with_context(
    job: Job,
    body: str,
    *,
    receipt_context: ReceiptContext | None = None,
    pull_sha: str = HEAD,
    created_at: str | None = None,
) -> list[str]:
    answers = {
        "repos/owner/repo/issues/comments/1001": {
            "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
            "user": {"login": LOGIN},
            "body": body,
            **({"created_at": created_at} if created_at is not None else {}),
        },
        "repos/owner/repo/pulls/7": {"head": {"sha": pull_sha, "ref": "factory/issue-42"}, "state": "open"},
    }
    return problems(
        expected_for(job, "claude-bot"),
        "1001",
        answers.__getitem__,
        {LOGIN: frozenset({"claude-bot"})},
        receipt_context=receipt_context,
    )


class TestHandoffDeltaAndReceipts:
    def test_valid_fix_delta_with_inline_receipt_round_trips_and_verifies(self) -> None:
        receipt = _receipt()
        delta = HandoffDelta(
            fixes=(
                FixDelta(
                    finding="f-1",
                    change="Check receipt head and digest",
                    result="pass",
                    evidence_revision=HEAD,
                    receipts=(receipt.object_key,),
                ),
            ),
            receipts=(receipt,),
            intent_revision=DELTA_INTENT.revision,
        )
        body = f"{HEADER}\nFixed f-1.\n\n{format_handoff_delta(delta)}"
        objects = {receipt.object_key: ARTIFACT}
        ctx = ReceiptContext(snapshot=DELTA_INTENT, head=HEAD, fetch=objects.get, now=10)

        checked = validate_handoff_delta(
            body,
            snapshot=DELTA_INTENT,
            head=HEAD,
            fetch=objects.get,
            now=10,
            expected_findings=("f-1",),
            require_fix=True,
        )
        assert checked.ok
        assert checked.present and not checked.is_legacy
        assert checked.delta == delta
        assert delta_to_record(delta)["version"] == 1
        assert len(checked.verified_receipts) == 1
        assert checked.verified_receipts[0].status == "verified"
        assert checked.verified_receipts[0].requirement == REQ_1

        job = _job("fix", evidence={"findings": {"findings": [{"id": "f-1", "text": "Bad."}]}})
        assert body_problems(expected_for(job, "claude-bot"), body, receipt_context=ctx) == []
        assert _check_with_context(job, body, receipt_context=ctx) == []

    def test_reused_receipt_resolves_matches_and_survives_criteria_renumbering(self) -> None:
        receipt = _receipt()
        reordered = freeze(
            replace(
                DELTA_CRITERIA,
                criteria=(Criterion("ac-1", REQ_2.outcome), Criterion("ac-2", REQ_1.outcome)),
            )
        )
        body = _delta_comment(_fix_payload(receipt, reuse=True))
        objects = {receipt.object_key: ARTIFACT}

        for lookup in ({receipt.object_key: receipt}, {receipt.object_key: receipt}.get, (receipt,)):
            checked = validate_handoff_delta(
                body,
                snapshot=reordered,
                head=HEAD,
                fetch=objects.get,
                now=10,
                known_receipts=lookup,
                expected_findings=("f-1",),
                require_fix=True,
            )
            assert checked.ok, checked.problems
            assert len(checked.verified_receipts) == 1
            assert checked.verified_receipts[0].requirement == replace(REQ_1, ac="ac-2")
            assert checked.verified_receipts[0].receipt == receipt

    def test_two_receipts_sharing_object_key_for_distinct_requirements_verify(self) -> None:
        r1 = _receipt(requirement_id=REQ_1.id)
        r2 = _receipt(requirement_id=REQ_2.id)
        body = _delta_comment(
            {
                "version": 1,
                "fixes": [
                    {
                        "finding": "f-1",
                        "change": "Fix both requirements",
                        "result": "pass",
                        "evidence_revision": HEAD,
                        "receipts": [r1.object_key],
                    }
                ],
                "reused_receipts": [
                    {"object_key": r1.object_key, "sha256": r1.sha256, "requirement_id": r1.requirement_id},
                    {"object_key": r2.object_key, "sha256": r2.sha256, "requirement_id": r2.requirement_id},
                ],
            }
        )
        checked = validate_handoff_delta(
            body,
            snapshot=DELTA_INTENT,
            head=HEAD,
            fetch={r1.object_key: ARTIFACT}.get,
            now=10,
            known_receipts=(r1, r2),
            require_fix=True,
        )
        assert checked.ok, checked.problems
        assert {v.requirement for v in checked.verified_receipts} == {REQ_1, REQ_2}

    @pytest.mark.parametrize("result_state", ["fail", "blocked", "unverified"])
    def test_non_passing_fix_records_attempt_without_claiming_pass(self, result_state: str) -> None:
        body = _delta_comment(
            {
                "version": 1,
                "fixes": [
                    {
                        "finding": "f-1",
                        "change": "Tried narrowing parser guard",
                        "result": result_state,
                        "evidence_revision": OLD_HEAD,
                    }
                ],
            }
        )
        checked = validate_handoff_delta(
            body,
            snapshot=DELTA_INTENT,
            head=HEAD,
            fetch={}.get,
            now=10,
            expected_findings=("f-1",),
            require_fix=True,
        )
        assert checked.ok, checked.problems
        assert checked.delta is not None
        assert checked.delta.fixes[0].result == result_state
        assert checked.verified_receipts == ()

    @pytest.mark.parametrize("missing_field", ["finding", "change", "result", "evidence_revision"])
    def test_missing_fix_field_produces_actionable_field_diagnostic(self, missing_field: str) -> None:
        receipt = _receipt()
        payload = _fix_payload(receipt)
        del payload["fixes"][0][missing_field]
        body = _delta_comment(payload)

        checked = validate_handoff_delta(
            body, snapshot=DELTA_INTENT, head=HEAD, fetch={receipt.object_key: ARTIFACT}.get, now=10
        )
        assert not checked.ok
        assert any(
            d.field == f"fixes[0].{missing_field}" and d.code == "missing-field" for d in checked.diagnostics
        ), checked.diagnostics

    def test_passing_fix_missing_proof_produces_field_diagnostic(self) -> None:
        body = _delta_comment(
            {
                "version": 1,
                "fixes": [
                    {
                        "finding": "f-1",
                        "change": "Applied fix",
                        "result": "pass",
                        "evidence_revision": HEAD,
                    }
                ],
            }
        )
        checked = validate_handoff_delta(body, snapshot=DELTA_INTENT, head=HEAD, fetch={}.get, now=10)
        assert not checked.ok
        assert any(
            d.field == "fixes[0].receipts" and d.code == "missing-proof" and "f-1" in d.message
            for d in checked.diagnostics
        ), checked.diagnostics

    def test_fix_delta_omitting_expected_finding_reports_missing_finding(self) -> None:
        receipt = _receipt()
        body = _delta_comment(_fix_payload(receipt))
        objects = {receipt.object_key: ARTIFACT}
        ctx = ReceiptContext(snapshot=DELTA_INTENT, head=HEAD, fetch=objects.get, now=10)
        job = _job("fix", evidence=FINDINGS)

        found = body_problems(expected_for(job, "claude-bot"), body, receipt_context=ctx)
        assert any("fixes:" in problem and "f-3" in problem for problem in found), found

    def test_reused_receipt_must_resolve_and_match(self) -> None:
        receipt = _receipt()
        objects = {receipt.object_key: ARTIFACT}
        body = _delta_comment(_fix_payload(receipt, reuse=True))

        unresolved = validate_handoff_delta(
            body, snapshot=DELTA_INTENT, head=HEAD, fetch=objects.get, now=10, known_receipts={}
        )
        assert not unresolved.ok
        assert unresolved.verified_receipts == ()
        assert any(
            d.field == "reused_receipts[0].object_key" and d.code == "unresolved-receipt"
            for d in unresolved.diagnostics
        )
        assert any(
            d.field == "fixes[0].receipts[0]" and d.code == "unverified-pass"
            for d in unresolved.diagnostics
        )

        no_resolver = validate_handoff_delta(
            body, snapshot=DELTA_INTENT, head=HEAD, fetch=objects.get, now=10, known_receipts=None
        )
        assert not no_resolver.ok
        assert any(d.code == "unresolved-receipt" for d in no_resolver.diagnostics)

        for field, bad_value in (
            ("sha256", "0" * 64),
            ("requirement_id", REQ_2.id),
            ("tested_head", OLD_HEAD),
            ("intent_revision", "0" * 16),
            ("issue_key", "9999"),
        ):
            payload = _fix_payload(receipt, reuse=True)
            payload["reused_receipts"][0][field] = bad_value
            mismatched = validate_handoff_delta(
                _delta_comment(payload),
                snapshot=DELTA_INTENT,
                head=HEAD,
                fetch=objects.get,
                now=10,
                known_receipts={receipt.object_key: receipt},
            )
            assert not mismatched.ok
            assert mismatched.verified_receipts == ()
            assert any(
                d.field == f"reused_receipts[0].{field}" and d.code in ("receipt-mismatch", "stale-receipt", "wrong-revision")
                for d in mismatched.diagnostics
            ), (field, mismatched.diagnostics)
            assert any(d.field == "fixes[0].receipts[0]" and d.code == "unverified-pass" for d in mismatched.diagnostics)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("version", 2),
            ("version", True),
            ("object_key", SIGNED_URL),
            ("object_key", "review/../pytest.txt"),
            ("claim", "See " + SIGNED_URL),
            ("observation", "Authorization: Bearer private-value"),
            ("environment", "API_KEY=private-value"),
            ("tested_head", HEAD[:8]),
            ("sha256", "not-a-digest"),
            ("expires_at", True),
            ("kind", "unknown"),
        ],
    )
    def test_malformed_inline_receipt_cannot_claim_pass_and_redacts_secrets(self, field: str, value: object) -> None:
        receipt = _receipt()
        payload = _fix_payload(receipt)
        payload["receipts"][0][field] = value
        body = _delta_comment(payload)

        checked = validate_handoff_delta(
            body, snapshot=DELTA_INTENT, head=HEAD, fetch={receipt.object_key: ARTIFACT}.get, now=10
        )
        assert not checked.ok
        assert checked.verified_receipts == ()
        assert all("private-value" not in d.format() for d in checked.diagnostics)
        assert any(d.field == f"receipts[0].{field}" for d in checked.diagnostics), checked.diagnostics
        expected_fix_code = "unresolved-receipt" if field == "object_key" else "unverified-pass"
        assert any(
            d.field == "fixes[0].receipts[0]" and d.code == expected_fix_code for d in checked.diagnostics
        ), checked.diagnostics

    def test_missing_or_extra_inline_receipt_field_produces_field_diagnostic(self) -> None:
        receipt = _receipt(expires_at=100)
        missing_expiry = _fix_payload(receipt)
        del missing_expiry["receipts"][0]["expires_at"]
        checked = validate_handoff_delta(
            _delta_comment(missing_expiry),
            snapshot=DELTA_INTENT,
            head=HEAD,
            fetch={receipt.object_key: ARTIFACT}.get,
            now=10,
        )
        assert not checked.ok
        assert any(d.field == "receipts[0].expires_at" and d.code == "missing-field" for d in checked.diagnostics)

        extra_url = _fix_payload(receipt)
        extra_url["receipts"][0]["url"] = SIGNED_URL
        checked_extra = validate_handoff_delta(
            _delta_comment(extra_url),
            snapshot=DELTA_INTENT,
            head=HEAD,
            fetch={receipt.object_key: ARTIFACT}.get,
            now=10,
        )
        assert not checked_extra.ok
        assert all("private-value" not in d.format() for d in checked_extra.diagnostics)
        assert any(d.field == "receipts[0].url" and d.code == "invalid-field" for d in checked_extra.diagnostics)

    @pytest.mark.parametrize("reuse", [False, True], ids=["inline", "reused"])
    def test_stale_expired_absent_and_tampered_receipts_cannot_claim_pass(self, reuse: bool) -> None:
        base = _receipt()
        changed_intent = freeze(DELTA_CRITERIA, exclusions=("No edits",))
        cases = [
            ("stale-head", replace(base, tested_head=OLD_HEAD), DELTA_INTENT, {base.object_key: ARTIFACT}, 10, "tested_head", "stale-receipt"),
            ("stale-intent", base, changed_intent, {base.object_key: ARTIFACT}, 10, "intent_revision", "wrong-revision"),
            ("wrong-issue", base, replace(DELTA_INTENT, issue_key="9999"), {base.object_key: ARTIFACT}, 10, "issue_key", "wrong-criterion"),
            ("wrong-req", base, replace(DELTA_INTENT, requirements=(REQ_2,)), {base.object_key: ARTIFACT}, 10, "requirement_id", "wrong-criterion"),
            ("expired-boundary", replace(base, expires_at=10), DELTA_INTENT, {base.object_key: ARTIFACT}, 10, "expires_at", "expired-receipt"),
            ("absent-artifact", base, DELTA_INTENT, {}, 10, "object_key", "absent-artifact"),
            ("digest-mismatch", base, DELTA_INTENT, {base.object_key: b"tampered"}, 10, "sha256", "digest-mismatch"),
        ]
        prefix = "reused_receipts[0]" if reuse else "receipts[0]"
        for label, receipt, snapshot, objects, now, field, code in cases:
            payload = _fix_payload(receipt, reuse=reuse, evidence_revision=HEAD)
            checked = validate_handoff_delta(
                _delta_comment(payload),
                snapshot=snapshot,
                head=HEAD,
                fetch=objects.get,
                now=now,
                known_receipts={receipt.object_key: receipt} if reuse else None,
            )
            assert not checked.ok, label
            assert checked.verified_receipts == (), label
            assert any(d.field == f"{prefix}.{field}" and d.code == code for d in checked.diagnostics), (
                label,
                checked.diagnostics,
            )
            assert any(d.field == "fixes[0].receipts[0]" and d.code == "unverified-pass" for d in checked.diagnostics), (
                label,
                checked.diagnostics,
            )

    def test_problems_catches_short_header_head_prefix_collision_against_pull_sha(self) -> None:
        stale_receipt = _receipt(tested_head=COLLIDING_HEAD)
        body = _delta_comment(_fix_payload(stale_receipt), head=HEAD[:7])
        found = _check_with_context(_job("fix"), body, pull_sha=HEAD)
        assert any("evidence_revision" in item or "tested_head" in item for item in found), found

    def test_expired_receipt_rejected_by_body_problems_using_posted_at(self) -> None:
        expired = _receipt(expires_at=1700000000)
        body = _delta_comment(_fix_payload(expired))
        found = body_problems(expected_for(_job("fix"), "claude-bot"), body, posted_at=1700000000.0)
        assert any("receipts[0].expires_at" in item for item in found), found

    def test_quoted_handoff_delta_is_treated_as_data(self) -> None:
        receipt = _receipt()
        quoted_valid = (
            f"{HEADER}\nQuoting an earlier handoff:\n\n"
            "> ## Handoff delta\n"
            "> ```json\n"
            f"> {json.dumps(_fix_payload(receipt))}\n"
            "> ```\n"
        )
        fenced_valid = (
            f"{HEADER}\nExample:\n\n"
            "````markdown\n"
            "## Handoff delta\n"
            "```json\n"
            f"{json.dumps(_fix_payload(receipt))}\n"
            "```\n"
            "````\n"
        )
        for text in (quoted_valid, fenced_valid):
            legacy = validate_handoff_delta(text)
            assert legacy.ok and legacy.is_legacy and not legacy.present and legacy.delta is None
            required = validate_handoff_delta(text, require_fix=True)
            assert not required.ok
            assert required.diagnostics == (
                DeltaDiagnostic("delta", "missing-delta", "fix handoff is missing a ## Handoff delta section"),
            )

        quoted_malformed = (
            f"{HEADER}\nWhat changed.\n\n"
            "> ## Handoff delta\n"
            "> ```json\n"
            "> {not valid json\n"
            "> ```\n"
        )
        assert body_problems(expected_for(_job("build"), "claude-bot"), quoted_malformed) == []

        real_plus_quoted = (
            f"{HEADER}\nQuoting old delta:\n\n"
            "> ## Handoff delta\n"
            "> ```json\n"
            "> {broken\n"
            "> ```\n\n"
            "## Handoff delta\n"
            "> ```json\n"
            "> {\"version\": 999}\n"
            "> ```\n\n"
            f"```json\n{json.dumps(_fix_payload(receipt))}\n```\n"
        )
        checked = validate_handoff_delta(
            real_plus_quoted, snapshot=DELTA_INTENT, head=HEAD, fetch={receipt.object_key: ARTIFACT}.get, now=10
        )
        assert checked.ok, checked.problems
        assert len(checked.verified_receipts) == 1

    def test_malformed_delta_section_and_duplicate_sections_are_refused(self) -> None:
        receipt = _receipt()
        good_json = json.dumps(_fix_payload(receipt))
        for body in (
            f"{HEADER}\n## Handoff delta\nNo json block here.\n",
            f"{HEADER}\n## Handoff delta\n```json\n{{bad\n```\n",
            f"{HEADER}\n## Handoff delta\n```json\n{{\"version\": 1, \"fixes\": NaN}}\n```\n",
            f"{HEADER}\n## Handoff delta\n```json\n{good_json}\n```\n\n## Handoff delta\n```json\n{good_json}\n```\n",
        ):
            checked = validate_handoff_delta(body, head=HEAD)
            assert not checked.ok
            assert checked.diagnostics[0].field == "delta"
            assert body_problems(expected_for(_job("fix"), "claude-bot"), body)

    def test_valid_legacy_handoffs_still_parse(self) -> None:
        legacy_ready_fix = f"{HEADER}\nWhat changed.\n\n## Proof\n{AC_1}{REST}"
        fix_job = _job("fix", proof=PROOF, evidence=FINDINGS)
        assert body_problems(expected_for(fix_job, "claude-bot"), legacy_ready_fix) == []
        assert _check(fix_job, legacy_ready_fix) == []

        legacy_plan = "<!-- orch:v1 kind=plan from=claude-bot role=builder ac=met round=1/2 -->\nEstimate: 25\n"
        assert body_problems(expected_for(_job("plan"), "claude-bot"), legacy_plan) == []

        legacy_verdict = _verdict("APPROVE", VALID["APPROVE"])
        assert body_problems(expected_for(_review(**CRITERIA), "codex-bot"), legacy_verdict) == []

        legacy_questions = "<!-- orch:v1 kind=questions from=claude-bot role=builder -->\nWhich API?\n"
        assert body_problems(expected_for(fix_job, "claude-bot"), legacy_questions) == []

    def test_fix_fields_reject_secrets_and_links_without_leaking_values(self) -> None:
        receipt = _receipt()
        for field, value in (
            ("finding", "token=private-value"),
            ("change", "See " + SIGNED_URL),
            ("result", "fixed"),
            ("evidence_revision", HEAD[:8]),
        ):
            payload = _fix_payload(receipt, **{field: value})
            checked = validate_handoff_delta(
                _delta_comment(payload),
                snapshot=DELTA_INTENT,
                head=HEAD,
                fetch={receipt.object_key: ARTIFACT}.get,
                now=10,
            )
            assert not checked.ok
            assert all("private-value" not in d.format() for d in checked.diagnostics)
            assert any(d.field == f"fixes[0].{field}" and d.code == "invalid-field" for d in checked.diagnostics)

    def test_verdict_approve_with_stale_receipt_in_delta_is_refused(self) -> None:
        stale = _receipt(tested_head=OLD_HEAD)
        delta_block = format_handoff_delta(HandoffDelta(receipts=(stale,)))
        text = _verdict("APPROVE", f"{VALID['APPROVE']}\n{delta_block}")
        ctx = ReceiptContext(snapshot=DELTA_INTENT, head=HEAD, fetch={stale.object_key: ARTIFACT}.get, now=10)
        found = body_problems(expected_for(_review(**CRITERIA), "codex-bot"), text, receipt_context=ctx)
        assert any("receipts[0].tested_head" in item for item in found), found

    def test_handoff_delta_and_proof_section_coexist_in_either_order(self) -> None:
        receipt = _receipt()
        delta_block = format_handoff_delta(
            HandoffDelta(
                fixes=(
                    FixDelta(
                        finding="f-1",
                        change="Apply fix",
                        result="pass",
                        evidence_revision=HEAD,
                        receipts=(receipt.object_key,),
                    ),
                ),
                receipts=(receipt,),
            )
        )
        proof_block = f"## Proof\n{AC_1}{REST}"
        ctx = ReceiptContext(snapshot=DELTA_INTENT, head=HEAD, fetch={receipt.object_key: ARTIFACT}.get, now=10)
        job = _job("fix", proof=PROOF)
        for body in (
            f"{HEADER}\nFixed.\n\n{proof_block}\n{delta_block}",
            f"{HEADER}\nFixed.\n\n{delta_block}\n{proof_block}",
        ):
            assert body_problems(expected_for(job, "claude-bot"), body, receipt_context=ctx) == []

    def test_repeated_validation_has_no_writes_or_mutations(self, tmp_path: Path) -> None:
        db = tmp_path / "orch.db"
        queue = SQLiteJobQueue(db, clock=time.time)
        job = queue.enqueue(
            JobRequest(
                repo="owner/repo",
                ticket_id="42",
                action="fix",
                recipient="claude",
                source_comment_id="src",
                timeout_seconds=3600,
                detail=json.dumps({"pr_number": "7", "gitBranchName": "factory/issue-42", "evidence": FINDINGS}),
            ),
            dedupe_key="fix-claude",
        )
        with sqlite3.connect(db) as conn:
            before_version = conn.execute("PRAGMA data_version").fetchone()[0]
        before_files = sorted(p.name for p in tmp_path.iterdir())
        before_mtime = db.stat().st_mtime_ns

        r1 = _receipt(object_key="review/job-31/pytest.txt", content=ARTIFACT)
        r2 = _receipt(requirement_id=REQ_2.id, object_key="review/job-31/pytest2.txt", content=ARTIFACT_2)
        payload = {
            "version": 1,
            "fixes": [
                {
                    "finding": "f-1",
                    "change": "Fix f-1",
                    "result": "pass",
                    "evidence_revision": HEAD,
                    "receipts": [r1.object_key],
                },
                {
                    "finding": "f-3",
                    "change": "Fix f-3",
                    "result": "pass",
                    "evidence_revision": HEAD,
                    "receipts": [r2.object_key],
                },
            ],
            "receipts": [receipt_to_record(r1)],
            "reused_receipts": [
                {"object_key": r2.object_key, "sha256": r2.sha256, "requirement_id": r2.requirement_id}
            ],
        }
        body = _delta_comment(payload)
        objects = {r1.object_key: ARTIFACT, r2.object_key: ARTIFACT_2}
        known = {r2.object_key: r2}
        ctx = ReceiptContext(snapshot=DELTA_INTENT, head=HEAD, fetch=objects.get, now=10, known_receipts=known)

        results = []
        body_results = []
        for _ in range(3):
            expected = expected_from_db(db, job.id)
            results.append(
                validate_handoff_delta(
                    body,
                    snapshot=DELTA_INTENT,
                    head=HEAD,
                    fetch=objects.get,
                    now=10,
                    known_receipts=known,
                    expected_findings=expected.fix_findings,
                    require_fix=True,
                )
            )
            body_results.append(body_problems(expected, body, receipt_context=ctx))

        assert results[0].ok
        assert results[0] == results[1] == results[2]
        assert body_results == [[], [], []]
        assert sorted(p.name for p in tmp_path.iterdir()) == before_files
        assert db.stat().st_mtime_ns == before_mtime
        with sqlite3.connect(db) as conn:
            assert conn.execute("PRAGMA data_version").fetchone()[0] == before_version
