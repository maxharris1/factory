import copy
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from lib.dispatch.types import Comment
from lib.evidence.criteria import criteria_evidence
from lib.feeder.template import parse_intake
from lib.feeder_gates import parse_gate_lines
from lib.evidence.receipt import EvidenceReceipt, to_record
from lib.followups import (
    followup_addition, followup_issue, followup_marker, slice_sections, split_dependencies, split_issue, split_parts,
)
from lib.handoff import format_header
from lib.handoff_check import HandoffDelta, ReusedReceiptRef, format_handoff_delta
from lib.initiative_acceptance import acceptance_key, intent_revision
from lib.initiative_requirements import Initiative, Outcome, ProofMethod, Slice
from lib.intent_snapshot import freeze
from lib.journeys import qa_tag
from lib.markdown_items import MARKDOWN
from scripts import parent_verification_report as report


def _export(**overrides):
    return {
        "provenance": {
            "schema_version": 1, "source_kind": "synthetic-fixture", "project_id": "notes",
            "repo": "Acme/Notes", "exported_at": "2026-12-01T00:00:00Z",
        },
        "parent_number": 1,
        "issues": [{
            "number": 1, "project_id": "notes", "repo": "acme/notes",
            "comments": [{"created_at": "2026-11-30T23:59:59.123456+00:00"}],
        }],
        **overrides,
    }


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.delenv("ORCH_DB", raising=False)
    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(sqlite3, "connect", blocked)

    def invoke(data, *args, project="notes"):
        path = tmp_path / "private-export.json"
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
        code = report.main(["--export", str(path), "--project", project, *args])
        out, err = capsys.readouterr()
        return code, out, err

    return invoke


def test_valid_export_reports_provenance(run):
    data = _export()
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(canonical).digest().hex(":", 8)
    empty_rev = _intent_revision(1, "")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out) == {
        "provenance": {
            **data["provenance"], "as_of": data["provenance"]["exported_at"], "as_of_excluded": 0,
            "input_digest": digest, "mode": "offline-read-only",
        },
        "trace": {
            "parent": 1,
            "promise": "issue#1",
            "first_gap": 0,
            "first_missing_handoff": {
                "index": 0, "issue": 1, "stage": "intake", "source": "issue#1", "evidence": "missing",
                "gaps": ["no-criteria", "no-depends-on", "no-plan-first", "no-risk"],
            },
            "steps": [
                {
                    "stage": "intake", "issue": 1, "source": "issue#1",
                    "revisions": {"intent": empty_rev}, "role": "ticket", "evidence": "missing",
                    "gaps": ["no-criteria", "no-depends-on", "no-plan-first", "no-risk"],
                },
                {
                    "stage": "split", "issue": 1, "source": "issue#1",
                    "revisions": {"intent": empty_rev}, "role": None, "evidence": "missing",
                    "gaps": ["no-initiative"],
                },
                {
                    "stage": "ready", "issue": 1, "source": "issue#1",
                    "revisions": {"intent": empty_rev}, "role": None, "evidence": "missing",
                    "gaps": ["no-ready"],
                },
                {
                    "stage": "verdict", "issue": 1, "source": "issue#1",
                    "revisions": {"intent": empty_rev}, "role": None, "evidence": "missing",
                    "gaps": ["no-verdict"],
                },
                {
                    "stage": "combined-acceptance", "issue": 1, "source": "issue#1",
                    "revisions": {"intent": empty_rev}, "role": None, "evidence": "missing",
                    "gaps": ["no-initiative"],
                },
            ],
        },
    }
    assert run(json.loads(canonical), "--digest", digest) == (0, out, "")
    data["issues"][0]["comments"][0]["body"] = "Changed"
    assert run(data, "--digest", digest) == (2, "", "refused: digest-mismatch\n")


def test_refuses_as_of_after_export(run):
    data = _export()
    assert run(data, "--as-of", "2026-12-01T00:00:00.000001Z") == (2, "", "refused: as-of-after-export\n")
    for stamp in ("", "2026-12-01", "2026-12-01T00:00:00+01:00"):
        assert run(data, "--as-of", stamp) == (2, "", "refused: invalid-timestamp\n")
    equal = "2026-12-01T00:00:00.000000+00:00"
    code, out, err = run(data, "--as-of", equal)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of"] == equal


def _binding(**overrides):
    return {
        "verdict_comment_id": 304, "finding_id": "f-2", "outcome_id": "visible", "owner_id": "slice-banner-view",
        "proof_id": "banner", "counterexample": "Text overflows on mobile.", **overrides,
    }


def test_as_of_filters_events(run):
    cutoff = "2026-11-30T12:00:00Z"
    boundary = "2026-11-30T12:00:00.000000+00:00"
    late = "2026-11-30T12:00:00.000001+00:00"
    retained = {"created_at": boundary, "closed_at": boundary, "merged_at": boundary}
    binding = _binding(pr=77, initiative_id="checkout-banner", intent_revision="0123456789abcdef", created_at=boundary)
    issue = {
        "number": 1, "created_at": "2026-11-29T12:00:00Z",
        "state": "closed", "reason": "completed", "closed_at": late, "merged_at": late,
        "comments": [retained, {"created_at": late}],
    }
    data = _export(
        issues=[issue, {"number": 2, "created_at": late, "comments": [{"created_at": late}]}],
        followups=[{**binding, "finding_id": "f-3", "observed_at": late}, binding],
        artifacts=[{"object_key": "runs/boundary.txt", "content": "", "observed_at": boundary}],
    )
    original = copy.deepcopy(data)
    filtered, excluded = report.apply_as_of(data, cutoff)
    assert data == original
    assert filtered == {
        **original,
        "issues": [{
            **issue, "state": "open", "reason": None, "closed_at": None, "merged_at": None,
            "comments": [retained],
        }],
        "followups": [binding],
    }
    assert excluded == 5

    code, out, err = run(data)
    assert (code, err) == (0, "")
    provenance = json.loads(out)["provenance"]
    assert provenance["as_of_excluded"] == 0
    code, out, err = run(data, "--as-of", cutoff, "--digest", provenance["input_digest"])
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"] == {**provenance, "as_of": cutoff, "as_of_excluded": 5}


def test_default_cutoff_filters_only_after_validation(run):
    future = {"observed_at": "2026-12-02T00:00:00Z"}
    data = _export(followups=[future])
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of_excluded"] == 1
    future["raw_prompt"] = "hidden"
    assert run(data) == (2, "", "refused: forbidden-field\n")


@pytest.mark.parametrize("raw,reason", [
    (b'{"issues":[],"issues":[]}', "duplicate-field"),
    (b'{"issues":[{"comments":[{"id":1,"id":2}]}]}', "duplicate-field"),
    (b"\xff", "unreadable"), (b"{", "invalid-export"),
])
def test_strict_json(run, raw, reason):
    assert run(raw) == (2, "", f"refused: {reason}\n")


def test_missing_file_does_not_disclose_path(tmp_path, capsys):
    code = report.main(["--export", str(tmp_path / "private-name.json"), "--project", "notes"])
    assert (code, *capsys.readouterr()) == (2, "", "refused: unreadable\n")


@pytest.mark.parametrize("number", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_refuses_nonfinite_numbers(run, number):
    raw = json.dumps(_export(initiative={"observed_at": None})).encode().replace(b"null", number)
    assert run(raw) == (2, "", "refused: invalid-export\n")


@pytest.mark.parametrize("change", [
    {"parent_number": True}, {"parent_number": 0}, {"issues": {}}, {"issues": [1]},
    {"extra": None}, {"provenance": None},
])
def test_invalid_export(run, change):
    assert run(_export(**change)) == (2, "", "refused: invalid-export\n")


def test_issues_required(run):
    data = _export()
    del data["issues"]
    assert run(data) == (2, "", "refused: invalid-export\n")


@pytest.mark.parametrize("change", [
    {"schema_version": 2}, {"schema_version": True}, {"schema_version": 1.0},
    {"extra": 0}, {"source_kind": "live"}, {"source_kind": []},
    {"project_id": "Bad ID"}, {"repo": "../notes"},
])
def test_refuses_bad_provenance(run, change):
    data = _export()
    data["provenance"].update(change)
    reason = "schema-version" if "schema_version" in change else "invalid-export"
    assert run(data) == (2, "", f"refused: {reason}\n")


@pytest.mark.parametrize("stamp", [
    "2026-02-29T00:00:00Z", "2026-12-01T00:00:00.1234567Z", "2026-12-01T00:00:00",
    "2026-12-01T00:00:00+01:00", "2026-12-01 00:00:00Z", None,
])
def test_refuses_bad_timestamp(run, stamp):
    data = _export()
    bad = (2, "", "refused: invalid-timestamp\n")
    data["provenance"]["exported_at"] = stamp
    assert run(data) == bad
    assert run(_export(issues=[{"comments": [{"created_at": stamp}]}])) == bad
    assert run(_export(combined_acceptance={"observed_at": stamp})) == bad


def test_requires_project():
    with pytest.raises(SystemExit) as exc:
        report.main(["--export", "fixture.json"])
    assert exc.value.code == 2


def test_requires_matching_project_before_hygiene(run):
    assert run(_export(issues=[{"author": "someone"}]), project="other") == (2, "", "refused: project-mismatch\n")


@pytest.mark.parametrize("field", [{"project_id": "other"}, {"repo": "acme/books"}, {"repo": None}])
def test_refuses_project_mismatch(run, field):
    assert run(_export(issues=[field])) == (2, "", "refused: project-mismatch\n")
    data = _export(followups=[{"receipts": [field]}])
    assert run(data) == (2, "", "refused: project-mismatch\n")


@pytest.mark.parametrize("name", [
    "prompt", "raw_prompt", "SYSTEM_PROMPT", "user_prompt", "messages", "transcript", "Author",
    "login", "email", "user", "assignee", "assignees", "committer", "actor", "display_name",
])
def test_refuses_forbidden_field(run, name):
    assert run(_export(initiative=[{name: None}])) == (2, "", "refused: forbidden-field\n")


@pytest.mark.parametrize("unsafe", [
    "a@example.org", "https://example.org", "/Users/person/work", "token=hidden", "a" * 32,
    "a" * 41, "A" * 64, "token=" + "a" * 40, "ghp_" + "a" * 40,
])
def test_refuses_unsafe_input(run, unsafe):
    assert run(_export(artifacts=[[unsafe]])) == (2, "", "refused: unsafe-input\n")
    assert run(_export(artifacts=[{unsafe: 0}])) == (2, "", "refused: unsafe-input\n")


@pytest.mark.parametrize("key", ["token", "api_key", "client_secret", "pwd", "credential"])
def test_refuses_structured_secret(run, key):
    assert run(_export(artifacts=[{key: "hidden"}])) == (2, "", "refused: unsafe-input\n")


def test_accepts_raw_commit_hex_in_orch_header(run):
    head = "ab12" * 10
    body = f"<!-- orch:v1 kind=ready from=builder-bot role=builder head={head} -->"
    data = _export(artifacts=[{"object_key": "runs/digest.txt", "content": "ab12" * 16}])
    data["issues"][0]["comments"][0]["body"] = body
    assert report.load_export(json.dumps(data)) == data
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert head not in out


def test_input_hash_exception_does_not_apply_to_output(run):
    data = _export()
    data["provenance"]["repo"] = data["issues"][0]["repo"] = "acme/" + "a" * 40
    assert run(data) == (2, "", "refused: unsafe-output\n")


@pytest.mark.parametrize("unsafe", ["a" * 40, "a" * 64, "/home/person/work", "a@example.org"])
def test_output_gate_refuses_unsafe_text(run, monkeypatch, unsafe):
    monkeypatch.setattr(report, "build_report", lambda export, **_: {"body": unsafe})
    assert run(_export()) == (2, "", "refused: unsafe-output\n")


_ROOT_BODY = """Risk: low
Plan first: yes
Depends on: none
Touches: lib/a.py, lib/b.py
Features: dashboard-session-drawer

## Why

Shoppers abandon checkout when the total surprises them.

## What to build

A checkout banner that shows the total price including tax and shipping before payment.

## Acceptance criteria

- ac-1: The banner appears on checkout.
- ac-2: The banner markup lives in `lib/b.py`.

## Out of scope

- No external services.
"""

_ROOT_PLAN = """<!-- orch:v1 kind=plan from=planner-bot role=planner round=1/3 ac=met -->
## Proposed split

### Banner
Goal: Render the checkout banner.
- ac-1: The banner appears on checkout. (req: visible, proof: banner) [id: req-0123456789ab, owner: review]
- ac-2: qa(dashboard-session-drawer): Open checkout: the banner is on screen. (req: visible, proof: journey) [id: req-0123456789ac, owner: qa]
Touches: lib/a.py
Depends on: none

### Markup
- ac-3: The banner markup lives in `lib/b.py`. (req: markup, proof: file) [id: req-0123456789ad, owner: review]
Depends on: part 1
"""

_CHILD_PLAN = """<!-- orch:v1 kind=plan from=planner-bot role=builder round=1/3 ac=met -->
## Proposed split

### Banner view
- ac-1: The banner appears on checkout. (req: visible, proof: banner) [id: req-0123456789ab, owner: review]
Touches: lib/a.py
Depends on: none

### Banner journey
Goal: Prove the banner in the browser.
- ac-2: qa(dashboard-session-drawer): Open checkout: the banner is on screen. (req: visible, proof: journey) [id: req-0123456789ac, owner: qa]
Touches: lib/a.py
Depends on: part 1
"""


def _snapshot(number: int, body: str, brief: str | None = None):
    comment = None if brief is None else Comment("1", "grok-bot", brief, 0.0)
    evidence = criteria_evidence(
        issue_key=f"#{number}", issue_url=None, brief=comment,
        issue_body=body, pr_body=None, ready_starts_review=False, limit=sys.maxsize, whole=True,
    )
    return freeze(evidence, exclusions=parse_intake(body, ()).out_of_scope)


def _intent_revision(number: int, body: str) -> str:
    return _snapshot(number, body).revision


def _issue_snapshot(issue: dict):
    briefs = [c["body"] for c in issue["comments"] if "kind=brief" in (c.get("body") or "")]
    return _snapshot(issue["number"], issue["body"], briefs[-1] if briefs else None)


_HEAD = "ab12" * 10
_GROUPED_HEAD = "ab12ab12:ab12ab12ab12ab12:ab12ab12ab12ab12"


def _add_ready(
    data: dict, number: int, cid: int, *, created_at: str = "2026-11-29T06:00:00Z", head: str = _HEAD,
    receipts: tuple | None = None, reused: tuple = (), include_qa: bool = False, **overrides,
) -> tuple[EvidenceReceipt, ...]:
    issue = _issue_by_number(data, number)
    if receipts is None:
        snapshot = _issue_snapshot(issue)
        made = []
        for req in snapshot.requirements:
            if not include_qa and (req.owner != "review" or qa_tag(req.outcome) is not None):
                continue
            key, content = f"runs/{number}-{cid}-{req.id}.txt", f"{req.id} passed on {number}"
            data.setdefault("artifacts", []).append({"object_key": key, "content": content})
            made.append(EvidenceReceipt(**{
                "issue_key": f"#{number}", "intent_revision": snapshot.revision, "requirement_id": req.id,
                "tested_head": head, "claim": "Criterion holds.", "observation": "1 passed.",
                "environment": "local", "kind": "test-result", "object_key": key,
                "sha256": hashlib.sha256(content.encode()).hexdigest(), "expires_at": None, **overrides,
            }))
        receipts = tuple(made)
    body = f"<!-- orch:v1 kind=ready from=builder-bot role=builder head={head} -->\nBuilt.\n"
    if receipts or reused:
        body += "\n" + format_handoff_delta(HandoffDelta(receipts=receipts, reused_receipts=reused))
    issue["comments"].append({"id": cid, "created_at": created_at, "body": body})
    return receipts


def _add_verdict(
    data: dict, number: int, cid: int, *, created_at: str | None = "2026-11-29T08:00:00Z",
    verdict="APPROVE", role="reviewer", sender="reviewer-bot", round_="1/3", head=_HEAD, ac="met",
    body="", **metadata,
) -> None:
    fields = {
        "kind": "verdict", "from": sender, "role": role, "round": round_, "head": head, "ac": ac, "verdict": verdict,
    }
    header = format_header({key: value for key, value in fields.items() if value is not None})
    comment = {"id": cid, "body": f"{header}\n{body}\n", **metadata}
    if created_at is not None:
        comment["created_at"] = created_at
    _issue_by_number(data, number)["comments"].append(comment)


def _add_qa(
    data: dict, number: int, cid: int, *, created_at: str | None = "2026-11-29T09:00:00Z",
    head: str = _HEAD, result: str = "PASS", cause: str | None = None,
    scope: str = "targeted", runner: str = "local-docker", arm: str = "primary",
    role: str | None = "qa", sender: str = "qa-bot", body: str = "QA run.", **metadata,
) -> None:
    fields = {
        "kind": "qa", "from": sender, "role": role, "head": head,
        "result": result, "cause": cause, "scope": scope, "runner": runner, "arm": arm,
    }
    header = format_header({key: value for key, value in fields.items() if value is not None})
    comment = {"id": cid, "body": f"{header}\n{body}\n", **metadata}
    if created_at is not None:
        comment["created_at"] = created_at
    _issue_by_number(data, number)["comments"].append(comment)


def _render_children(parent_number: int, parent_body: str, plan_comment_id: str, plan_body: str, first: int):
    parent = parse_intake(parent_body, ())
    parts = split_parts(plan_body)
    ref = f"issue#{parent_number}#comment-{plan_comment_id}"
    return [
        (first + idx - 1, split_issue(
            str(parent_number), ref, plan_comment_id, idx, part, "low",
            tuple(first + dep - 1 for dep in depends), parent.journeys, parent.design_refs,
            goal=parent.goal, out_of_scope=parent.out_of_scope,
            touches=parse_gate_lines(parent_body, "").touches, sections=slice_sections(parent_body),
        )[1])
        for idx, (part, depends) in enumerate(zip(parts, split_dependencies(parts), strict=True), 1)
    ]


def _review_requirement(data: dict, number: int) -> str:
    (req,) = _snapshot(number, _issue_by_number(data, number)["body"]).requirements
    return req.id


def _reuse(data: dict, number: int, cid: int) -> ReusedReceiptRef:
    requirement_id = _review_requirement(data, number)
    key = f"runs/{number}-{cid}-{requirement_id}.txt"
    content = next(item["content"] for item in data["artifacts"] if item["object_key"] == key)
    return ReusedReceiptRef(
        object_key=key, sha256=hashlib.sha256(content.encode()).hexdigest(), requirement_id=requirement_id,
    )


def _nested_split_export(
    root_body: str = _ROOT_BODY,
    *,
    parent_number: int = 1,
    root_plan: str = _ROOT_PLAN,
    child_plan: str = _CHILD_PLAN,
):
    children = _render_children(1, root_body, "10", root_plan, 2)
    grandchildren = _render_children(2, children[0][1], "20", child_plan, 4)
    initiative = {
        "id": "checkout-banner",
        "version": 1,
        "slices": [
            {"id": "slice-banner-view", "ticket": "4"},
            {"id": "slice-banner-journey", "ticket": "5"},
            {"id": "slice-markup", "ticket": "3"},
        ],
        "outcomes": [
            {
                "id": "visible",
                "text": "The banner appears on checkout.",
                "source": "issue#1",
                "owner_id": "slice-banner-view",
                "proof_ids": ["banner", "journey"],
            },
            {
                "id": "markup",
                "text": "The banner markup lives in lib/b.py.",
                "source": "issue#1",
                "owner_id": "slice-markup",
                "proof_ids": ["file"],
            },
        ],
        "proof_methods": [
            {"id": "banner", "method": "unit"},
            {"id": "journey", "method": "qa"},
            {"id": "file", "method": "review"},
        ],
    }
    issues = [
        {"number": 5, "created_at": "2026-11-29T04:00:00Z", "body": grandchildren[1][1], "comments": []},
        {"number": 3, "created_at": "2026-11-29T02:00:00Z", "body": children[1][1], "comments": []},
        {
            "number": 1, "created_at": "2026-11-29T00:00:00Z", "body": root_body,
            "comments": [{"id": "10", "created_at": "2026-11-29T00:30:00Z", "body": root_plan}],
        },
        {"number": 4, "created_at": "2026-11-29T03:00:00Z", "body": grandchildren[0][1], "comments": []},
        {
            "number": 2, "created_at": "2026-11-29T01:00:00Z", "body": children[0][1],
            "comments": [{"id": 20, "created_at": "2026-11-29T01:30:00Z", "body": child_plan}],
        },
        {"number": 99, "created_at": "2026-11-29T05:00:00Z", "body": "Unrelated issue.", "comments": []},
    ]
    data = _export(parent_number=parent_number, issues=issues, initiative=initiative)
    for number in (3, 4, 5):
        _add_ready(data, number, 100 + number)
        _add_verdict(data, number, 300 + number)
        _issue_by_number(data, number)["merged_at"] = "2026-11-29T09:00:00Z"
    data["combined_acceptance"] = {
        "integrated_head": _INTEGRATED,
        "checks": [_combined_check(data, outcome, proof) for outcome, proof in _OBLIGATIONS],
    }
    _add_qa(data, 5, 405)
    return data


_INTEGRATED = "e0f1" * 10
_OBLIGATIONS = (("visible", "banner"), ("visible", "journey"), ("markup", "file"))


def _initiative(raw: dict) -> Initiative:
    return Initiative(
        id=raw["id"],
        version=raw["version"],
        slices=tuple(Slice(**s) for s in raw["slices"]),
        outcomes=tuple(Outcome(**{**o, "proof_ids": tuple(o["proof_ids"])}) for o in raw["outcomes"]),
        proof_methods=tuple(ProofMethod(**p) for p in raw["proof_methods"]),
    )


def _initiative_revision(raw: dict) -> str:
    return bytes.fromhex(_initiative(raw).intent_digest).hex(":", 8)


def _combined_check(
    data: dict, outcome_id: str, proof_id: str, *, passed: bool = True, requirement_id: str | None = None,
    content: str | None = None, **overrides,
) -> dict:
    initiative = _initiative(data["initiative"])
    if requirement_id is None:
        requirement_id = _issue_snapshot(_issue_by_number(data, 1)).requirements[0].id
    key = f"combined/{outcome_id}-{proof_id}-{len(data.get('artifacts', []))}.txt"
    content = content or f"{outcome_id} {proof_id} held at the integrated head"
    data.setdefault("artifacts", []).append({"object_key": key, "content": content})
    receipt = EvidenceReceipt(**{
        "issue_key": acceptance_key(initiative), "intent_revision": intent_revision(initiative),
        "requirement_id": requirement_id, "tested_head": _INTEGRATED, "claim": "Combined journey holds.",
        "observation": "1 passed.", "environment": "local", "kind": "test-result", "object_key": key,
        "sha256": hashlib.sha256(content.encode()).hexdigest(), "expires_at": None, **overrides,
    })
    return {"outcome_id": outcome_id, "proof_id": proof_id, "passed": passed, "receipt": to_record(receipt)}


def _combined_step(data: dict, revisions: dict | None = None, **step) -> dict:
    return {
        "stage": "combined-acceptance", "issue": 1, "source": "issue#1",
        "revisions": revisions or {
            "intent": _issue_snapshot(_issue_by_number(data, 1)).revision,
            "initiative": _initiative_revision(data["initiative"]),
            "head": "e0f1e0f1:e0f1e0f1e0f1e0f1:e0f1e0f1e0f1e0f1",
        },
        "role": None, "evidence": "verified", "gaps": [], **step,
    }


def test_split_trace_replays_nested_promise(run):
    data = _nested_split_export()
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    bodies = {issue["number"]: issue["body"] for issue in data["issues"]}
    init_rev = _initiative_revision(data["initiative"])
    plans = {1: ("10", "planner"), 2: ("20", "builder")}
    expected_steps = []
    for number, source, role in (
        (1, "issue#1", None),
        (2, "issue#1#comment-10", "planner"),
        (3, "issue#1#comment-10", "planner"),
        (4, "issue#2#comment-20", "builder"),
        (5, "issue#2#comment-20", "builder"),
    ):
        intent_rev = _intent_revision(number, bodies[number])
        expected_steps.append({
            "stage": "intake", "issue": number, "source": f"issue#{number}",
            "revisions": {"intent": intent_rev}, "role": "ticket", "evidence": "verified", "gaps": [],
        })
        expected_steps.append({
            "stage": "split", "issue": number, "source": source,
            "revisions": {"intent": intent_rev, "initiative": init_rev}, "role": role,
            "evidence": "verified", "gaps": [],
        })
        if number in plans:
            cid, plan_role = plans[number]
            expected_steps.append({
                "stage": "plan", "issue": number, "source": f"issue#{number}#comment-{cid}",
                "revisions": {"intent": intent_rev}, "role": plan_role, "evidence": "verified", "gaps": [],
            })
        else:
            expected_steps.append({
                "stage": "ready", "issue": number, "source": f"issue#{number}#comment-{100 + number}",
                "revisions": {"intent": intent_rev, "head": _GROUPED_HEAD}, "role": "builder",
                "evidence": "verified", "gaps": [],
            })
            expected_steps.append({
                "stage": "verdict", "issue": number, "source": f"issue#{number}#comment-{300 + number}",
                "revisions": {"intent": intent_rev, "head": _GROUPED_HEAD}, "role": "reviewer",
                "evidence": "verified", "gaps": [],
            })
            if number == 5:
                expected_steps.append({
                    "stage": "qa", "issue": 5, "source": "issue#5#comment-405",
                    "revisions": {"intent": intent_rev, "head": _GROUPED_HEAD}, "role": "qa",
                    "evidence": "verified", "gaps": [],
                })
    expected_steps.append(_combined_step(data))
    assert trace == {
        "parent": 1, "promise": "issue#1", "first_gap": None, "first_missing_handoff": None, "steps": expected_steps,
    }

    child_parent = _nested_split_export(parent_number=2)
    code, out, err = run(child_parent)
    assert (code, err) == (0, "")
    child_trace = json.loads(out)["trace"]
    assert (child_trace["parent"], child_trace["promise"], child_trace["first_gap"]) == (2, "issue#1", None)


def _issue_by_number(data: dict, number: int) -> dict:
    return next(issue for issue in data["issues"] if issue["number"] == number)


def test_metadata_accepts_pr_slice_and_comment_fields(run):
    data = _nested_split_export()
    leaf = _issue_by_number(data, 4)
    leaf.update(pr={"number": 77, "merged_at": "2026-11-30T12:00:01Z"}, slice_id="slice-banner-view")
    leaf["comments"][0].update(pr_number=77, base="cd34" * 10)
    other = _issue_by_number(data, 5)
    other.update(pr=None, slice_id=None)
    other["comments"][0].update(pr_number=None, base=None)

    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of_excluded"] == 0
    filtered, excluded = report.apply_as_of(data, _AS_OF)
    assert _issue_by_number(filtered, 4)["pr"] == {"number": 77, "merged_at": None}
    assert excluded == 1
    code, out, err = run(data, "--as-of", _AS_OF)
    assert (code, err) == (0, "")
    assert json.loads(out)["provenance"]["as_of_excluded"] == 1


@pytest.mark.parametrize("field,value,reason", [
    ("pr", 7, "invalid-export"),
    ("pr", {"number": 7, "extra": 1}, "invalid-export"),
    ("pr", {}, "invalid-export"),
    ("pr", {"number": 0}, "invalid-export"),
    ("pr", {"number": True}, "invalid-export"),
    ("pr", {"number": "7"}, "invalid-export"),
    ("pr", {"number": 7, "merged_at": None}, "invalid-timestamp"),
    ("pr", {"number": 7, "merged_at": "yesterday"}, "invalid-timestamp"),
    ("slice_id", "", "invalid-export"),
    ("slice_id", " ", "invalid-export"),
    ("slice_id", 5, "invalid-export"),
    ("pr_number", 0, "invalid-export"),
    ("pr_number", True, "invalid-export"),
    ("pr_number", "12", "invalid-export"),
    ("base", "main", "invalid-export"),
    ("base", "abc1234", "invalid-export"),
    ("base", "a" * 64, "invalid-export"),
    ("base", "g" * 40, "invalid-export"),
    ("base", 7, "invalid-export"),
    ("base", "A" * 40, "unsafe-input"),
    ("base", "a" * 39, "unsafe-input"),
])
def test_verdict_metadata_refuses_invalid_fields(run, field, value, reason):
    data = _export()
    _add_verdict(data, 1, 301)
    issue = data["issues"][0]
    record = issue if field in ("pr", "slice_id") else issue["comments"][-1]
    record[field] = value
    assert run(data) == (2, "", f"refused: {reason}\n")


def test_split_trace_canonical_comment_sources(run):
    data = _nested_split_export()
    _issue_by_number(data, 1)["comments"][0]["pr_number"] = 66
    _issue_by_number(data, 2)["pr"] = {"number": 70}
    leaf = _issue_by_number(data, 4)
    leaf["pr"] = {"number": 76}
    for comment in leaf["comments"]:
        comment["pr_number"] = 77

    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert [(s["issue"], s["stage"], s["source"]) for s in trace["steps"] if s["stage"] != "intake"] == [
        (1, "split", "issue#1"),
        (1, "plan", "pr#66#comment-10"),
        (2, "split", "pr#66#comment-10"),
        (2, "plan", "issue#2#comment-20"),
        (3, "split", "pr#66#comment-10"),
        (3, "ready", "issue#3#comment-103"),
        (3, "verdict", "issue#3#comment-303"),
        (4, "split", "issue#2#comment-20"),
        (4, "ready", "pr#77#comment-104"),
        (4, "verdict", "pr#77#comment-304"),
        (5, "split", "issue#2#comment-20"),
        (5, "ready", "issue#5#comment-105"),
        (5, "verdict", "issue#5#comment-305"),
        (5, "qa", "issue#5#comment-405"),
        (1, "combined-acceptance", "issue#1"),
    ]


def _mutate_drop_parent_goal(data: dict) -> tuple[str, ...]:
    grandchild = _issue_by_number(data, 5)
    grandchild["body"] = re.sub(r"## Parent goal\n\n.*?\n\n(?=## )", "", grandchild["body"], flags=re.S)
    return ()


def _mutate_wrong_promise_source(data: dict) -> tuple[str, ...]:
    grandchild = _issue_by_number(data, 5)
    grandchild["body"] = grandchild["body"].replace("From #1 ", "From #2 ")
    return ()


def _mutate_remove_root_plan(data: dict) -> tuple[str, ...]:
    _issue_by_number(data, 1)["comments"] = []
    return ()


def _mutate_bad_part_marker(data: dict) -> tuple[str, ...]:
    child = _issue_by_number(data, 3)
    child["body"] = child["body"].replace("part=2 -->", "part=9 -->")
    return ()


def _mutate_wrong_split_order(data: dict) -> tuple[str, ...]:
    child = _issue_by_number(data, 3)
    child["body"] = child["body"].replace("Depends on: #2", "Depends on: none")
    return ()


def _mutate_unclaimed_outcome(data: dict) -> tuple[str, ...]:
    child = _issue_by_number(data, 3)
    child["body"] = child["body"].replace("(req: markup, proof: file)", "")
    return ()


def _mutate_downgraded_proof(data: dict) -> tuple[str, ...]:
    grandchild = _issue_by_number(data, 5)
    grandchild["body"] = grandchild["body"].replace("proof: journey", "")
    return ()


def _mutate_unassigned_outcome(data: dict) -> tuple[str, ...]:
    grandchild = _issue_by_number(data, 4)
    grandchild["body"] = grandchild["body"].replace("(req: visible, proof: banner)", "")
    return ()


def _mutate_unknown_outcome(data: dict) -> tuple[str, ...]:
    child = _issue_by_number(data, 3)
    child["body"] = child["body"].replace("req: markup", "req: markup, mystery")
    return ()


def _mutate_child_after_as_of(data: dict) -> tuple[str, ...]:
    _issue_by_number(data, 3)["created_at"] = "2026-11-30T12:00:01Z"
    return ("--as-of", "2026-11-30T12:00:00Z")


def _mutate_empty_root_criteria(data: dict) -> tuple[str, ...]:
    root = _issue_by_number(data, 1)
    root["body"] = re.sub(r"## Acceptance criteria\n\n.*?\n\n(?=## )", "", root["body"], flags=re.S)
    return ()


@pytest.mark.parametrize("mutate,expected_index,expected_issue,expected_stage,expected_gap", [
    (_mutate_drop_parent_goal, 15, 5, "split", "promise-dropped"),
    (_mutate_wrong_promise_source, 15, 5, "split", "promise-source-mismatch"),
    (_mutate_remove_root_plan, 3, 2, "split", "split-plan-missing"),
    (_mutate_bad_part_marker, 7, 3, "split", "split-part-missing"),
    (_mutate_wrong_split_order, 7, 3, "split", "split-order"),
    (_mutate_unclaimed_outcome, 1, 1, "split", "missing:markup"),
    (_mutate_downgraded_proof, 1, 1, "split", "downgraded:visible"),
    (_mutate_unassigned_outcome, 1, 1, "split", "unassigned:visible"),
    (_mutate_unknown_outcome, 1, 1, "split", "unknown:mystery"),
    (_mutate_child_after_as_of, 1, 1, "split", "missing:markup"),
    (_mutate_empty_root_criteria, 0, 1, "intake", "no-criteria"),
])
def test_split_trace_first_gap(run, mutate, expected_index, expected_issue, expected_stage, expected_gap):
    data = _nested_split_export()
    args = mutate(data)
    code, out, err = run(data, *args)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == expected_index
    step = trace["steps"][expected_index]
    assert (step["issue"], step["stage"], step["evidence"]) == (expected_issue, expected_stage, "missing")
    assert expected_gap in step["gaps"]


_GOAL_ROOT_TEXT = "Shoppers see the total price including tax and shipping before they pay."
_GOAL_ROOT_BODY = _ROOT_BODY.replace(
    "## Why\n\nShoppers abandon checkout when the total surprises them.\n\n", ""
).replace(
    "## What to build\n\nA checkout banner that shows the total price including tax and shipping before payment.",
    f"## Goal\n\n{_GOAL_ROOT_TEXT}",
)
_ROOT_PLAN_INHERITED_GOAL = _ROOT_PLAN.replace("Goal: Render the checkout banner.\n", "")
_GRANDCHILD_PLAN = """<!-- orch:v1 kind=plan from=planner-bot role=builder round=1/3 ac=met -->
## Proposed split

### Banner journey setup
Goal: Load the checkout banner fixture.
- ac-1: qa(dashboard-session-drawer): Open checkout: the banner is on screen. (req: visible, proof: journey) [id: req-0123456789ac, owner: qa]
Touches: lib/a.py
Depends on: none

### Banner journey assertion
Goal: Verify the banner text on checkout.
- ac-2: The banner text includes tax and shipping.
Touches: lib/a.py
Depends on: part 1
"""


def test_split_promise_allows_matching_root_goal_without_parent_goal(run):
    data = _nested_split_export(root_body=_GOAL_ROOT_BODY)
    child2 = _issue_by_number(data, 3)
    assert "## Parent goal" not in child2["body"]
    assert parse_intake(child2["body"], ()).goal == (_GOAL_ROOT_TEXT,)

    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["first_gap"] is None

    child2["body"] = child2["body"].replace(_GOAL_ROOT_TEXT, "A different goal.")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == 7
    assert trace["steps"][7]["gaps"] == ["promise-dropped"]


def _build_inherited_goal_case(case: str) -> dict:
    if case == "ancestor-with-parent-goal":
        data = _nested_split_export(root_body=_GOAL_ROOT_BODY)
        _issue_by_number(data, 5)["body"] = _issue_by_number(data, 5)["body"].replace("From #1 ", "From #2 ")
        return data
    if case == "ancestor-with-matching-goal-and-parent-goal":
        root_plan = _ROOT_PLAN.replace("Goal: Render the checkout banner.", f"Goal: {_GOAL_ROOT_TEXT}")
        data = _nested_split_export(root_body=_GOAL_ROOT_BODY, root_plan=root_plan)
        assert parse_intake(_issue_by_number(data, 2)["body"], ()).goal == (_GOAL_ROOT_TEXT,)
        assert "## Parent goal" in _issue_by_number(data, 2)["body"]
        _issue_by_number(data, 5)["body"] = _issue_by_number(data, 5)["body"].replace("From #1 ", "From #2 ")
        return data
    child_plan = (
        _CHILD_PLAN.replace("Goal: Prove the banner in the browser.", f"Goal: {_GOAL_ROOT_TEXT}")
        if case == "inherited-goal-matching-child-goal"
        else _CHILD_PLAN
    )
    data = _nested_split_export(
        root_body=_GOAL_ROOT_BODY, root_plan=_ROOT_PLAN_INHERITED_GOAL, child_plan=child_plan
    )
    assert "## Parent goal" not in _issue_by_number(data, 2)["body"]
    assert "From #2 (Goal" in _issue_by_number(data, 5)["body"]
    if case == "inherited-goal-great-grandchild":
        issue5 = _issue_by_number(data, 5)
        issue5["comments"] = [{"id": 30, "created_at": "2026-11-29T04:30:00Z", "body": _GRANDCHILD_PLAN}]
        leaves = _render_children(5, issue5["body"], "30", _GRANDCHILD_PLAN, 6)
        assert all("From #2 (Goal):" in body for _, body in leaves)
        for num, body in leaves:
            data["issues"].append({"number": num, "created_at": "2026-11-29T05:00:00Z", "body": body, "comments": []})
            _add_ready(data, num, 100 + num)
            _add_verdict(data, num, 300 + num)
        _add_qa(data, 6, 406)
    elif case == "non-ancestor-sibling-source":
        _issue_by_number(data, 5)["body"] = _issue_by_number(data, 5)["body"].replace("From #2 ", "From #3 ")
    elif case == "ancestor-with-changed-goal":
        _issue_by_number(data, 2)["body"] = _issue_by_number(data, 2)["body"].replace(
            _GOAL_ROOT_TEXT, "A different goal."
        )
    elif case == "ancestor-wrong-label":
        _issue_by_number(data, 5)["body"] = _issue_by_number(data, 5)["body"].replace(
            "From #2 (Goal):", "From #2 (Why):"
        )
    return data


@pytest.mark.parametrize("case,expected_first_gap,expected_step_gaps", [
    ("inherited-goal-grandchild", None, {}),
    ("inherited-goal-matching-child-goal", None, {}),
    ("inherited-goal-great-grandchild", None, {}),
    ("non-ancestor-sibling-source", 15, {15: ["promise-source-mismatch"]}),
    ("ancestor-with-parent-goal", 15, {15: ["promise-source-mismatch"]}),
    ("ancestor-with-matching-goal-and-parent-goal", 15, {15: ["promise-source-mismatch"]}),
    ("ancestor-with-changed-goal", 4, {4: ["promise-dropped"], 15: ["promise-source-mismatch"]}),
    ("ancestor-wrong-label", 15, {15: ["promise-source-mismatch"]}),
])
def test_split_promise_ancestor_goal_carry(run, case, expected_first_gap, expected_step_gaps):
    data = _build_inherited_goal_case(case)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == expected_first_gap
    for index, gaps in expected_step_gaps.items():
        assert trace["steps"][index]["gaps"] == gaps


@pytest.mark.parametrize("issues", [
    [{"number": 1, "body": "Split from #1.\n"}],
    [{"number": 1, "body": "Split from #2.\n"}, {"number": 2, "body": "Split from #1.\n"}],
])
def test_split_cycle_refuses_invalid_export(run, issues):
    assert run(_export(parent_number=1, issues=issues)) == (2, "", "refused: invalid-export\n")


def test_intake_trace_without_initiative(run):
    code, out, err = run(_export())
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == 0
    assert trace["steps"][0]["stage"] == "intake"
    assert {"no-criteria", "no-risk"} <= set(trace["steps"][0]["gaps"])
    assert trace["steps"][1]["stage"] == "split"
    assert trace["steps"][1]["gaps"] == ["no-initiative"]
    assert "initiative" not in trace["steps"][1]["revisions"]

    for bad in (
        {},
        "bad",
        {"id": "x", "version": 0, "slices": [], "outcomes": [], "proof_methods": []},
        {
            "id": "x", "version": 1, "slices": [{"id": "s1", "ticket": "2"}],
            "outcomes": [{"id": "o1", "text": "t", "source": "issue#1", "owner_id": "missing", "proof_ids": ["p1"]}],
            "proof_methods": [{"id": "p1", "method": "unit"}],
        },
        {
            "id": "x", "version": 1, "slices": [{"id": "s1", "ticket": "2"}],
            "outcomes": [{"id": "o1", "text": "t", "source": "issue#1", "owner_id": "s1", "proof_ids": "p1"}],
            "proof_methods": [{"id": "p1", "method": "unit"}],
        },
    ):
        assert run(_export(initiative=bad)) == (2, "", "refused: invalid-export\n")


def _plan_header(ac: str, role: str | None = None, unsat: str | None = None) -> str:
    role_part = f" role={role}" if role else ""
    unsat_part = f" unsat={unsat}" if unsat else ""
    return f"<!-- orch:v1 kind=plan from=planner-bot{role_part} round=1/3 ac={ac}{unsat_part} -->\nPlan.\n"


def test_plan_steps_ordering_gaps_and_as_of(run):
    tied = "2026-11-29T02:30:00Z"
    data = _nested_split_export()
    leaf = _issue_by_number(data, 3)
    leaf["comments"] = [
        {"id": 7, "created_at": "2026-11-29T03:30:00Z", "body": _plan_header("unmet", "planner")},
        {"id": "10", "created_at": tied, "body": _plan_header("unmet", "reviewer", "ac-2")},
        {"id": "8", "created_at": "2026-11-30T12:00:01Z", "body": _plan_header("met")},
        {"id": "9", "created_at": tied, "body": _plan_header("met")},
        {"id": 3, "created_at": tied, "body": "<!-- orch:v1 kind=ready from=builder-bot role=builder head=abc1234 -->"},
        {"id": 4, "created_at": tied, "body": "Not a handoff."},
        {"id": 5, "created_at": tied, "body": "<!-- orch:v1 kind=plan from=planner-bot -->"},
        {"created_at": tied, "body": _plan_header("met")},
        {"id": " ", "created_at": tied, "body": _plan_header("met")},
    ]
    rev = _intent_revision(3, leaf["body"])

    def plan_step(cid, role, gaps):
        return {
            "stage": "plan", "issue": 3, "source": f"issue#3#comment-{cid}", "revisions": {"intent": rev},
            "role": role, "evidence": "missing" if gaps else "verified", "gaps": gaps,
        }

    expected = [
        plan_step("9", None, []),
        plan_step("10", "reviewer", ["unmet:ac-2"]),
        plan_step("7", "planner", ["ac-unmet"]),
    ]
    for args, tail in (((), [plan_step("8", None, [])]), (("--as-of", "2026-11-30T12:00:00Z"), [])):
        code, out, err = run(data, *args)
        assert (code, err) == (0, "")
        trace = json.loads(out)["trace"]
        assert [step["stage"] for step in trace["steps"][6:8]] == ["intake", "split"]
        assert trace["steps"][8:8 + len(expected) + len(tail)] == expected + tail
        after = trace["steps"][8 + len(expected) + len(tail):][:3]
        assert [(step["issue"], step["stage"]) for step in after] == [(3, "ready"), (3, "verdict"), (4, "intake")]
        assert after[1]["gaps"] == ["no-verdict"]
        assert after[0]["gaps"] == [f"missing-receipt:{_review_requirement(data, 3)}"]
        assert (after[0]["evidence"], after[0]["revisions"]["head"]) == ("missing", "abc1234")
        assert trace["first_gap"] == 9


def test_plan_steps_skip_issues_outside_split_tree(run):
    data = _nested_split_export()
    _issue_by_number(data, 99)["comments"] = [{"id": 1, "body": _plan_header("unmet")}]
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert 99 not in {step["issue"] for step in trace["steps"]}
    assert trace["first_gap"] is None


def test_artifact_records_validate_shape_uniqueness_and_as_of(run):
    late = "2026-11-30T23:59:59.999999Z"
    data = _export(artifacts=[
        {"object_key": "runs/empty.txt", "content": ""},
        {"object_key": "runs/late.txt", "content": "later", "observed_at": late},
    ])
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert report._artifact_store(data) == {"runs/empty.txt": b"", "runs/late.txt": b"later"}
    filtered, excluded = report.apply_as_of(data, "2026-11-30T23:59:59.500000Z")
    assert (report._artifact_store(filtered), excluded) == ({"runs/empty.txt": b""}, 1)
    assert report._artifact_store(_export()) == {}


@pytest.mark.parametrize("artifacts", [
    {}, None, "runs/a.txt", ["runs/a.txt"],
    [{"content": "x"}],
    [{"object_key": "", "content": "x"}],
    [{"object_key": " ", "content": "x"}],
    [{"object_key": 1, "content": "x"}],
    [{"object_key": "runs/a.txt"}],
    [{"object_key": "runs/a.txt", "content": 1}],
    [{"object_key": "runs/a.txt", "content": "x", "kind": "test-result"}],
    [{"object_key": "runs/a.txt", "content": "x"}, {"object_key": "runs/a.txt", "content": "y"}],
])
def test_artifact_records_refuse_invalid_shape(run, artifacts):
    assert run(_export(artifacts=artifacts)) == (2, "", "refused: invalid-export\n")


def _receipt_delta(**overrides) -> str:
    receipt = EvidenceReceipt(
        issue_key="7115", intent_revision="0123456789abcdef", requirement_id="req-50db2d6a25bf",
        tested_head="ab12" * 10, claim="Plan steps replay.", observation="3 passed.", environment="local",
        kind="test-result", object_key="runs/proof.txt", sha256="cd34" * 16, expires_at=None,
    )
    body = format_handoff_delta(HandoffDelta(receipts=(receipt,), intent_revision="0123456789abcdef"))
    for field, value in overrides.items():
        body = body.replace(f'"{field}": "{getattr(receipt, field)}"', value)
    return body


def _receipt_export(body: str) -> dict:
    data = _export(artifacts=[{"object_key": "runs/delta.md", "content": body}])
    header = "<!-- orch:v1 kind=ready from=builder-bot role=builder head=abc1234 -->\n"
    data["issues"][0]["comments"][0]["body"] = header + body
    return data


def test_artifact_receipt_object_key_input_gate(run):
    body = _receipt_delta()
    assert '"object_key": "runs/proof.txt"' in body and '"issue_key": "7115"' in body
    data = _receipt_export(body)
    assert report.load_export(json.dumps(data)) == data
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert "ab12" * 10 not in out and "cd34" * 16 not in out


@pytest.mark.parametrize("field", ["object_key", "issue_key"])
@pytest.mark.parametrize("unsafe", [
    "ghp_" + "a" * 40, "token=hidden", "Bearer abcdefghijklmnop", "/Users/person/work",
    "https://example.org", "a@example.org", "a" * 32, "a" * 41, "A" * 64,
])
def test_artifact_receipt_key_still_refuses_unsafe_value(run, field, unsafe):
    body = _receipt_delta(**{field: f'"{field}": "{unsafe}"'})
    assert run(_receipt_export(body)) == (2, "", "refused: unsafe-input\n")


@pytest.mark.parametrize("form", [
    'object_key=secret', '"api_key": "safe"', '"my_object_key": "safe"', '\\"object_key\\": "secret"',
])
def test_artifact_receipt_key_exception_is_json_field_only(run, form):
    assert run(_receipt_export(_receipt_delta(object_key=form))) == (2, "", "refused: unsafe-input\n")


def _followup_export(*, addition=False, items=("1. [follow-up] f-2: Check narrow screens.",), **verdict):
    data = _nested_split_export(parent_number=4)
    data["provenance"]["source_kind"] = "redacted-tracker-export"
    _issue_by_number(data, 4)["comments"].pop()
    _add_verdict(
        data, 4, 304, created_at="2026-11-29T06:30:00Z", verdict="REVISE", ac="unmet", pr_number=77,
        body="- [blocking] f-1: Missing banner.\n\n" + "\n".join(items), **verdict,
    )
    args = ("acme/notes", 77, 1, "pr#77#comment-304", "304", items)
    if addition:
        _issue_by_number(data, 99)["comments"].append({"id": 501, "body": followup_addition(*args)})
    else:
        _, body = followup_issue(*args, risk="low")
        data["issues"].append({"number": 100, "body": body})
    data["followups"] = [_binding()]
    _add_ready(data, 4, 204, created_at="2026-11-29T07:00:00Z", receipts=(), reused=(_reuse(data, 4, 104),))
    _add_verdict(data, 4, 404, round_="2/3", pr_number=77, body="- [closed] f-1")
    return data


def test_followup_replay_full_lifecycle(run):
    data = _followup_export()
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert trace["promise"] == "issue#1"
    steps = trace["steps"]
    assert [(s["issue"], s["stage"]) for s in steps] == [
        (1, "intake"), (1, "split"), (1, "plan"),
        (2, "intake"), (2, "split"), (2, "plan"),
        (3, "intake"), (3, "split"), (3, "ready"), (3, "verdict"),
        (4, "intake"), (4, "split"), (4, "ready"), (4, "verdict"), (4, "followup"), (4, "ready"), (4, "verdict"),
        (5, "intake"), (5, "split"), (5, "ready"), (5, "verdict"), (5, "qa"), (1, "combined-acceptance"),
    ]
    assert steps[14] == {
        "stage": "followup", "issue": 4, "source": "issue#100", "role": "reviewer", "evidence": "verified",
        "gaps": [], "revisions": {
            "intent": _issue_snapshot(_issue_by_number(data, 4)).revision,
            "initiative": _initiative_revision(data["initiative"]),
        },
    }
    assert [s["evidence"] for s in steps if s["stage"] == "ready"] == ["verified", "n/a", "verified", "verified"]
    assert not re.search(r"[0-9a-f]{32,}", out)
    assert "Text overflows" not in out and "Check narrow screens" not in out


@pytest.mark.parametrize("addition", [False, True])
def test_followup_marker_cutoff_and_source(run, addition):
    data = _followup_export(addition=addition)
    marker = _issue_by_number(data, 99)["comments"][0] if addition else _issue_by_number(data, 100)
    marker["created_at"] = "2026-11-30T12:00:01Z"
    _issue_by_number(data, 4)["comments"][1]["body"] += "\n" + followup_marker("304")
    for args, index, source, gaps in [
        (("--as-of", _AS_OF), 14, "pr#77#comment-304", ["followup-unfiled"]),
        ((), None, "issue#99#comment-501" if addition else "issue#100", []),
    ]:
        code, out, err = run(data, *args)
        assert (code, err) == (0, "")
        trace = json.loads(out)["trace"]
        assert trace["first_gap"] == index
        step = trace["steps"][14]
        assert (step["stage"], step["source"], step["gaps"]) == ("followup", source, gaps)


def test_followup_prefers_lower_issue_then_body_over_comment(run):
    data = _followup_export()
    marker = followup_marker("304")
    earlier = _issue_by_number(data, 99)
    earlier.update(body=marker, comments=[{"id": 501, "body": marker}])
    data["issues"].reverse()
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["steps"][14]["source"] == "issue#99"


@pytest.mark.parametrize("issue_pr,record_pr,gaps", [
    (None, None, []), (77, None, []), (77, 77, []), (77, 88, ["followup-unbound:f-2"]),
])
def test_followup_pr_fallback(run, issue_pr, record_pr, gaps):
    data = _followup_export()
    leaf = _issue_by_number(data, 4)
    del leaf["comments"][1]["pr_number"]
    if issue_pr:
        leaf["pr"] = {"number": issue_pr}
    if record_pr:
        data["followups"][0]["pr"] = record_pr
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["steps"][14]["gaps"] == gaps


@pytest.mark.parametrize("records", [
    [], [_binding(observed_at="2026-11-30T12:00:01Z")], [_binding(initiative_id="other")],
    [_binding(owner_id="slice-markup")], [_binding(outcome_id="unknown")], [_binding(proof_id="file")],
    [_binding(intent_revision="stale")], [_binding(verdict_comment_id=404)], [_binding(pr=88)],
])
def test_followup_first_unbound_finding(run, records):
    data = _followup_export()
    data["followups"] = records
    code, out, err = run(data, "--as-of", _AS_OF)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == 14
    step = trace["steps"][14]
    assert (step["stage"], step["evidence"], step["gaps"]) == ("followup", "missing", ["followup-unbound:f-2"])


def test_followup_reports_only_unbound_items(run):
    data = _followup_export(items=(
        "1. [follow-up] **F-2**: Bound.",
        "2. [follow-up] Missing id.",
        "3. [follow-up] f-3: Unbound.",
    ))
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == 14
    assert trace["steps"][14]["gaps"] == ["followup-unbound", "followup-unbound:f-3"]


def test_followup_without_initiative_needs_explicit_revisions(run):
    data = _followup_export()
    del data["initiative"]
    assert run(data) == (2, "", "refused: invalid-export\n")
    data["followups"][0].update(initiative_id="checkout-banner", intent_revision="0123456789abcdef")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["steps"][trace["first_gap"]]["gaps"] == ["no-initiative"]
    assert trace["steps"][14]["gaps"] == ["followup-unbound:f-2"]
    assert "initiative" not in trace["steps"][14]["revisions"]


def test_uncounted_verdict_skips_followup(run):
    data = _followup_export(role="builder")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert "verdict-uncounted" in trace["steps"][trace["first_gap"]]["gaps"]
    assert all(step["stage"] != "followup" for step in trace["steps"])


@pytest.mark.parametrize("records", [
    {}, ["invalid"], [_binding(extra="other")], [{k: v for k, v in _binding().items() if k != "proof_id"}],
    [_binding(finding_id="bad")], [_binding(kind="unknown")], [_binding(pr=0)], [_binding(owner_id=[])],
    [_binding(), _binding(verdict_comment_id="304")], [_binding(verdict_comment_id=999)],
    [_binding(verdict_comment_id=True, pr=77)], [_binding(verdict_comment_id=" ", pr=77)],
])
def test_followup_invalid_export(run, records):
    data = _nested_split_export()
    data["followups"] = records
    assert run(data) == (2, "", "refused: invalid-export\n")


def test_plan_and_ready_receipts_replay_nested_lifecycle(run):
    data = _nested_split_export()
    issue3 = _issue_by_number(data, 3)
    _add_ready(data, 3, 203, created_at="2026-11-29T07:00:00Z", receipts=(), reused=(_reuse(data, 3, 103),))
    _add_ready(data, 99, 199)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert 99 not in {step["issue"] for step in trace["steps"]}
    stages = [(step["issue"], step["stage"]) for step in trace["steps"]]
    assert stages == [
        (1, "intake"), (1, "split"), (1, "plan"),
        (2, "intake"), (2, "split"), (2, "plan"),
        (3, "intake"), (3, "split"), (3, "ready"), (3, "ready"), (3, "verdict"),
        (4, "intake"), (4, "split"), (4, "ready"), (4, "verdict"),
        (5, "intake"), (5, "split"), (5, "ready"), (5, "verdict"), (5, "qa"), (1, "combined-acceptance"),
    ]
    rev3 = _intent_revision(3, issue3["body"])
    ready_steps = [step for step in trace["steps"] if step["stage"] == "ready"]
    assert ready_steps[:2] == [
        {
            "stage": "ready", "issue": 3, "source": "issue#3#comment-103",
            "revisions": {"intent": rev3, "head": _GROUPED_HEAD}, "role": "builder", "evidence": "n/a", "gaps": [],
        },
        {
            "stage": "ready", "issue": 3, "source": "issue#3#comment-203",
            "revisions": {"intent": rev3, "head": _GROUPED_HEAD}, "role": "builder", "evidence": "verified", "gaps": [],
        },
    ]
    assert [step["evidence"] for step in ready_steps[2:]] == ["verified", "verified"]
    assert _HEAD not in out
    assert not re.search(r"[0-9a-f]{32,}", out)


_AS_OF = "2026-11-30T12:00:00Z"
_AS_OF_EPOCH = 1796040000


def _rebuild_ready(data: dict, number: int = 4, **kwargs) -> None:
    issue = _issue_by_number(data, number)
    issue["comments"] = [c for c in issue["comments"] if c["id"] != 100 + number]
    data["artifacts"] = [a for a in data["artifacts"] if not a["object_key"].startswith(f"runs/{number}-")]
    _add_ready(data, number, 100 + number, **kwargs)


def _break_tampered_artifact(data: dict) -> tuple[str, ...]:
    artifact = next(a for a in data["artifacts"] if a["object_key"].startswith("runs/4-"))
    artifact["content"] += " (edited)"
    return ()


def _break_artifact_after_as_of(data: dict) -> tuple[str, ...]:
    next(a for a in data["artifacts"] if a["object_key"].startswith("runs/4-"))["observed_at"] = "2026-11-30T12:00:01Z"
    return ("--as-of", _AS_OF)


def _break_stale_head(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, tested_head="cd56" * 10)
    return ()


def _break_expired(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, expires_at=_AS_OF_EPOCH)
    return ("--as-of", _AS_OF)


def _break_no_receipt(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, receipts=())
    return ()


def _break_unresolved_reuse(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, receipts=(), reused=(
        ReusedReceiptRef(object_key="runs/4-elsewhere.txt", sha256="ef78" * 16, requirement_id=_review_requirement(data, 4)),
    ))
    return ()


def _break_reuse_unverified_round(data: dict) -> tuple[str, ...]:
    _break_tampered_artifact(data)
    _add_ready(data, 4, 204, created_at="2026-11-29T07:00:00Z", receipts=(), reused=(_reuse(data, 4, 104),))
    return ()


def _break_ready_removed(data: dict) -> tuple[str, ...]:
    _issue_by_number(data, 4)["comments"] = []
    return ()


def _break_ready_after_as_of(data: dict) -> tuple[str, ...]:
    _issue_by_number(data, 4)["comments"][0]["created_at"] = "2026-11-30T12:00:01Z"
    return ("--as-of", _AS_OF)


def _break_plan_unmet(data: dict) -> tuple[str, ...]:
    plan = _issue_by_number(data, 2)["comments"][0]
    plan["body"] = plan["body"].replace("ac=met", "ac=unmet unsat=ac-2", 1)
    return ()


def _break_wrong_revision(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, intent_revision="0123456789abcdef")
    return ()


def _break_wrong_criterion(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, requirement_id="req-ffffffffffff")
    return ()


@pytest.mark.parametrize("mutate,index,issue,stage,evidence,gap", [
    (_break_tampered_artifact, 12, 4, "ready", "failed", "digest-mismatch"),
    (_break_artifact_after_as_of, 12, 4, "ready", "missing", "absent-artifact"),
    (_break_stale_head, 12, 4, "ready", "failed", "stale-receipt"),
    (_break_expired, 12, 4, "ready", "failed", "expired-receipt"),
    (_break_no_receipt, 12, 4, "ready", "missing", "missing-receipt:"),
    (_break_unresolved_reuse, 12, 4, "ready", "missing", "unresolved-receipt"),
    (_break_reuse_unverified_round, 13, 4, "ready", "missing", "unresolved-receipt"),
    (_break_ready_removed, 12, 4, "ready", "missing", "no-ready"),
    (_break_ready_after_as_of, 12, 4, "ready", "missing", "no-ready"),
    (_break_plan_unmet, 5, 2, "plan", "missing", "unmet:ac-2"),
    (_break_wrong_revision, 12, 4, "ready", "failed", "wrong-revision"),
    (_break_wrong_criterion, 12, 4, "ready", "failed", "wrong-criterion"),
])
def test_ready_receipt_first_gap(run, mutate, index, issue, stage, evidence, gap):
    data = _nested_split_export()
    args = mutate(data)
    code, out, err = run(data, *args)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] == index
    step = trace["steps"][index]
    assert (step["issue"], step["stage"], step["evidence"]) == (issue, stage, evidence)
    assert any(code == gap or (gap.endswith(":") and code.startswith(gap)) for code in step["gaps"])
    if stage == "ready" and gap != "no-ready":
        assert step["source"].startswith("issue#4#comment-")
        assert step["revisions"]["head"] == _GROUPED_HEAD


def test_ready_receipt_expiry_after_as_of_verifies(run):
    data = _nested_split_export()
    _rebuild_ready(data, expires_at=_AS_OF_EPOCH + 1)
    code, out, err = run(data, "--as-of", _AS_OF)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["first_gap"] is None


_QA_BRIEF = f"""<!-- orch:v1 kind=brief from=grok-bot role=orchestrator -->
### QA journeys
- Verify skill: `verify-factory`
- Base: `{"cd34" * 10}`
- `upload-file`

### QA criteria
- ac-2 [upload-file]: Open checkout: the banner is on screen.
"""


@pytest.mark.parametrize("body,brief", [
    ("## Acceptance criteria\n\n- ac-1: The banner appears on checkout.\n\n## Out of scope\n\n- No external services.\n",
     None),
    ("## Acceptance criteria\n\n- ac-1: The banner appears\n  on checkout.\n", None),
    ("## Acceptance criteria\n\n- ac-1: The banner appears on checkout.\n"
     "- ac-2: qa(upload-file): Open checkout: the banner is on screen.\n", _QA_BRIEF),
], ids=["exclusions", "wrapped-criterion", "qa-plan-brief"])
def test_ready_receipt_verifies_against_dispatch_intent(run, body, brief):
    data = _export()
    issue = data["issues"][0]
    issue["body"] = body
    if brief is not None:
        issue["comments"].append({"id": 50, "created_at": "2026-11-29T05:00:00Z", "body": brief})
    bare = freeze(criteria_evidence(
        issue_key="1", issue_url=None, brief=None, issue_body=body, pr_body=None, ready_starts_review=False,
    ))
    dispatched = _issue_snapshot(issue)
    assert bare.revision != dispatched.revision
    _add_ready(data, 1, 101)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    (ready,) = [step for step in json.loads(out)["trace"]["steps"] if step["stage"] == "ready"]
    assert (ready["evidence"], ready["gaps"]) == ("verified", [])
    assert ready["revisions"]["intent"] == dispatched.revision


@pytest.mark.parametrize("issue_key,overrides,evidence,gap", [
    ("#4", {}, "verified", None),
    ("4", {}, "verified", None),
    ("#5", {}, "failed", "wrong-criterion"),
    ("5", {}, "failed", "wrong-criterion"),
    ("4", {"tested_head": "cd56" * 10}, "failed", "stale-receipt"),
    ("4", {"intent_revision": "0123456789abcdef"}, "failed", "wrong-revision"),
], ids=["dispatch-source-key", "slice-ticket-key", "other-source-key", "other-ticket-key",
        "slice-ticket-stale-head", "slice-ticket-stale-intent"])
def test_ready_receipt_issue_key_matches_dispatch_source(run, issue_key, overrides, evidence, gap):
    data = _nested_split_export()
    _rebuild_ready(data, issue_key=issue_key, **overrides)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    (ready,) = [s for s in json.loads(out)["trace"]["steps"] if s["stage"] == "ready" and s["issue"] == 4]
    assert ready["evidence"] == evidence
    assert ready["gaps"] == (sorted([gap, f"missing-receipt:{_review_requirement(data, 4)}"]) if gap else [])


def test_ready_receipt_frozen_without_exclusions_is_wrong_revision(run):
    data = _nested_split_export()
    issue = _issue_by_number(data, 4)
    assert parse_intake(issue["body"], ()).out_of_scope
    stale = freeze(criteria_evidence(
        issue_key="4", issue_url=None, brief=None, issue_body=issue["body"], pr_body=None, ready_starts_review=False,
    ))
    _rebuild_ready(data, intent_revision=stale.revision)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert (step["issue"], step["stage"], step["evidence"]) == (4, "ready", "failed")
    assert "wrong-revision" in step["gaps"]


def test_ready_receipts_keyed_by_slice_ticket_have_no_gap(run):
    data = _nested_split_export()
    for number in (3, 4):
        _rebuild_ready(data, number, issue_key=str(number))
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["first_gap"] is None


def test_ready_receipt_from_reference_slice_workflow_verifies(run, monkeypatch):
    from tests import test_factory_outcomes as outcomes

    bodies = []

    def recording_split_issue(*args, **kwargs):
        rendered = split_issue(*args, **kwargs)
        bodies.append(rendered[1])
        return rendered

    monkeypatch.setattr(outcomes, "split_issue", recording_split_issue)
    initiative, children = outcomes._split(outcomes.NOTES)
    owner = initiative.slices[0]
    intent = outcomes._intent(outcomes.NOTES, owner, children[0])
    assert intent.issue_key == owner.ticket == "2"
    (req,) = intent.requirements
    content = "1 passed."
    receipt = EvidenceReceipt(
        intent.issue_key, intent.revision, req.id, _HEAD, req.outcome, content, "offline", "test-result",
        "proof/store.txt", hashlib.sha256(content.encode()).hexdigest(), None,
    )
    ready = f"<!-- orch:v1 kind=ready from=builder-bot role=builder head={_HEAD} -->\nBuilt.\n\n"
    ready += format_handoff_delta(HandoffDelta(receipts=(receipt,), intent_revision=intent.revision))
    body = bodies[0].replace(f"https://github.com/{outcomes.NOTES}/issues/1", "issue#1#comment-10")
    data = _export(
        parent_number=2,
        issues=[{"number": 2, "created_at": "2026-11-29T00:00:00Z", "body": body, "comments": [
            {"id": 21, "created_at": "2026-11-29T06:00:00Z", "body": ready},
        ]}],
        artifacts=[{"object_key": "proof/store.txt", "content": content}],
    )
    code, out, err = run(data)
    assert (code, err) == (0, "")
    (step,) = [s for s in json.loads(out)["trace"]["steps"] if s["stage"] == "ready"]
    assert (step["source"], step["revisions"]["intent"]) == ("issue#2#comment-21", intent.revision)
    assert (step["evidence"], step["gaps"]) == ("verified", [])


def test_verdict_replay_multi_round_findings_and_chronological_order(run):
    data = _nested_split_export()
    leaf = _issue_by_number(data, 4)
    leaf.update(pr={"number": 77}, slice_id="slice-banner-view")
    leaf["comments"].pop()
    head = "ef78" * 10
    base = "cd34" * 10
    _add_verdict(data, 4, 404, round_="2/3", head=head[:7], pr_number=77, base=base, body="- [closed] f-1")
    _add_ready(data, 4, 204, created_at="2026-11-29T07:00:00Z", head=head)
    _add_verdict(
        data, 4, 304, created_at="2026-11-29T06:30:00Z", verdict="REVISE", ac="unmet",
        pr_number=77, base=base, body="- [blocking] f-1: Missing banner.",
    )
    _add_verdict(data, 99, 399, verdict="BLOCKED")

    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert 99 not in {step["issue"] for step in trace["steps"]}
    steps = [step for step in trace["steps"] if step["issue"] == 4][2:]
    assert [(s["stage"], s["source"], s["evidence"], s["gaps"]) for s in steps] == [
        ("ready", "issue#4#comment-104", "n/a", []),
        ("verdict", "pr#77#comment-304", "n/a", []),
        ("ready", "issue#4#comment-204", "verified", []),
        ("verdict", "pr#77#comment-404", "verified", []),
    ]
    for step, reviewed in ((steps[1], _GROUPED_HEAD), (steps[3], head[:7])):
        assert step["role"] == "reviewer"
        assert step["revisions"] == {
            "intent": _issue_snapshot(leaf).revision, "head": reviewed, "base": bytes.fromhex(base).hex(":", 8),
        }
    assert not re.search(r"[0-9a-f]{32,}", out)
    assert "Missing banner" not in out


@pytest.mark.parametrize("verdicts,gaps", [
    ([], ["no-verdict"]),
    ([{"verdict": "REVISE", "body": "- [blocking] **f-1**: Missing."}], ["f-1"]),
    ([{"verdict": "REVISE", "body": "- [blocking] f-1\n- [blocking] f-3"},
      {"verdict": "REVISE", "body": "- [closed] f-3\n- [blocking] f-2", "round_": "2/3"}], ["f-1", "f-2"]),
    ([{"body": "- [blocking] ac-1: Missing."}], ["ac-1"]),
    ([{"verdict": "REVISE", "body": "```\n- [blocking] f-1\n```"}], ["verdict-revise"]),
    ([{"verdict": "BLOCKED", "head": None}], ["verdict-blocked"]),
    ([{"round_": None, "body": "- [blocking] f-1"}], ["f-1", "verdict-uncounted"]),
    ([{"role": "builder", "body": "- [blocking] ac-1"}], ["ac-1", "verdict-uncounted"]),
    ([{"sender": None}], ["verdict-uncounted"]),
    ([{"head": "badcafe"}], ["stale-verdict"]),
])
def test_verdict_first_gap(run, verdicts, gaps):
    data = _nested_split_export()
    _issue_by_number(data, 3)["comments"].pop()
    for cid, verdict in enumerate(verdicts, 303):
        _add_verdict(data, 3, cid, **verdict)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert (step["issue"], step["stage"], step["gaps"]) == (3, "verdict", gaps)
    assert step["evidence"] == ("failed" if verdicts else "missing")
    assert step["source"] == (f"issue#3#comment-{302 + len(verdicts)}" if verdicts else "issue#3")
    if verdicts and verdicts[-1].get("head", _HEAD) is None:
        assert "head" not in step["revisions"]


def test_verdict_stale_after_new_ready_until_next_approval(run):
    data = _nested_split_export()
    head = "ef78" * 10
    _add_ready(data, 3, 203, created_at=_AS_OF, head=head)
    _add_verdict(data, 3, 403, created_at="2026-11-30T12:00:01Z", round_="2/3", head=head)

    code, out, err = run(data, "--as-of", _AS_OF)
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert result["provenance"]["as_of_excluded"] == 1
    trace = result["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert (step["source"], step["evidence"], step["gaps"]) == ("issue#3#comment-303", "failed", ["stale-verdict"])
    assert trace["steps"][trace["first_gap"] + 1]["source"] == "issue#3#comment-203"
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["first_gap"] is None


def test_verdict_undated_correction_uses_numeric_order_and_round_base(run):
    data = _nested_split_export()
    base = "cd34" * 10
    _add_verdict(data, 3, 10, created_at=None)
    _add_verdict(data, 3, 9, created_at=None, base=base, verdict="REVISE", body="- [blocking] f-2")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    verdicts = [s for s in trace["steps"] if s["issue"] == 3 and s["stage"] == "verdict"]
    assert [(s["source"], s["evidence"]) for s in verdicts] == [
        ("issue#3#comment-303", "n/a"), ("issue#3#comment-9", "n/a"), ("issue#3#comment-10", "verified"),
    ]
    assert verdicts[-1]["revisions"]["base"] == bytes.fromhex(base).hex(":", 8)


def _lane(result: str, observed: str, *, boot: bool = True) -> dict:
    app = {"id": "checkout", "result": result, "observed": observed}
    if result == "failed":
        app["cause"] = "product"
    return {
        "boot": {"ok": boot, "detail": "booted"}, "fixture": {"ok": True, "detail": "seeded"},
        "artifact": {"ok": True, "detail": "stored"}, "app": app,
    }


def _transition(head_checks: dict, base_checks: dict | None = None, **overrides) -> dict:
    record = {
        "outcome_id": "visible", "proof_id": "banner", "from_step": "store", "to_step": "header",
        "head": _INTEGRATED, "head_checks": head_checks, **overrides,
    }
    if base_checks is not None:
        record.update(base_head="cd34" * 10, base_checks=base_checks)
    return record


def _combined(data: dict) -> dict:
    return data["combined_acceptance"]


def _replace_banner_check(data: dict, **overrides) -> None:
    _combined(data)["checks"][0] = _combined_check(data, "visible", "banner", **overrides)


def _fail_banner(data: dict, *transitions: dict) -> None:
    _combined(data)["checks"][0]["passed"] = False
    _combined(data)["transitions"] = list(transitions)


def _declare_payments(data: dict, *runs: dict) -> None:
    _combined(data)["dependencies"] = [{"outcome_id": "visible", "name": "payments"}]
    _combined(data)["dependency_runs"] = [
        {"outcome_id": "visible", "name": "payments", "head": _INTEGRATED, "live": True, **run} for run in runs
    ]


def _tamper_banner_artifact(data: dict) -> None:
    key = _combined(data)["checks"][0]["receipt"]["object_key"]
    next(a for a in data["artifacts"] if a["object_key"] == key)["content"] += " (edited)"


def _drop_banner_artifact(data: dict) -> None:
    key = _combined(data)["checks"][0]["receipt"]["object_key"]
    data["artifacts"] = [a for a in data["artifacts"] if a["object_key"] != key]


def _late_banner_artifact(data: dict) -> None:
    key = _combined(data)["checks"][0]["receipt"]["object_key"]
    next(a for a in data["artifacts"] if a["object_key"] == key)["observed_at"] = "2026-11-30T12:00:01Z"


_SHOWN, _MISSING = _lane("verified", "Banner shown"), _lane("failed", "Banner missing")
_CONTRADICTION = "contradiction:transition:visible/banner"
_DEPENDENCY_GAPS = ("visible/banner", "visible/journey")


@pytest.mark.parametrize("mutate,args,evidence,gaps", [
    (lambda d: None, (), "verified", []),
    (lambda d: _replace_banner_check(d, expires_at=_AS_OF_EPOCH + 1), ("--as-of", _AS_OF), "verified", []),
    (lambda d: _replace_banner_check(d, requirement_id=_review_requirement(d, 4)), (), "verified", []),
    (lambda d: _replace_banner_check(d, expires_at=_AS_OF_EPOCH), ("--as-of", _AS_OF), "missing",
     ["stale:visible/banner"]),
    (lambda d: _replace_banner_check(d, intent_revision="0" * 16), (), "missing", ["stale:visible/banner"]),
    (lambda d: _replace_banner_check(d, tested_head="cd56" * 10), (), "missing", ["stale:visible/banner"]),
    (lambda d: _replace_banner_check(d, issue_key="4"), (), "missing", ["unverified:visible/banner"]),
    (lambda d: _replace_banner_check(d, requirement_id="req-ffffffffffff"), (), "missing",
     ["unverified:visible/banner"]),
    (_drop_banner_artifact, (), "missing", ["unverified:visible/banner"]),
    (_late_banner_artifact, ("--as-of", _AS_OF), "missing", ["unverified:visible/banner"]),
    (_tamper_banner_artifact, (), "missing", ["unverified:visible/banner"]),
    (lambda d: _fail_banner(d, _transition(_MISSING, _SHOWN)), (), "failed",
     [f"{_CONTRADICTION}:product-defect", "failed:visible/banner"]),
    (lambda d: _fail_banner(d, _transition(_MISSING, _MISSING)), (), "failed",
     [f"{_CONTRADICTION}:pre-existing", "failed:visible/banner"]),
    (lambda d: _fail_banner(d, _transition(_lane("inconclusive", "Banner missing", boot=False), _SHOWN)), (), "failed",
     [f"{_CONTRADICTION}:setup-failure", "failed:visible/banner"]),
    (lambda d: _fail_banner(d, _transition(_MISSING)), (), "failed",
     [f"{_CONTRADICTION}:unknown", "failed:visible/banner"]),
    (lambda d: _fail_banner(d, _transition(_MISSING, _SHOWN, head="cd56" * 10)), (), "failed",
     [f"{_CONTRADICTION}:unattributed", "failed:visible/banner"]),
    (lambda d: _combined(d)["checks"].append(_combined_check(d, "visible", "banner", passed=False)), (), "failed",
     ["conflict:visible/banner", f"{_CONTRADICTION}:unattributed"]),
    (lambda d: _declare_payments(d, {}), (), "verified", []),
    (lambda d: _declare_payments(d, {"live": False}), (), "missing",
     [f"mocked-dependency:{gap}" for gap in _DEPENDENCY_GAPS]),
    (lambda d: _declare_payments(d), (), "missing", [f"unobserved-dependency:{gap}" for gap in _DEPENDENCY_GAPS]),
    (lambda d: _declare_payments(d, {"head": "cd56" * 10}), (), "missing",
     [f"unobserved-dependency:{gap}" for gap in _DEPENDENCY_GAPS]),
    (lambda d: _issue_by_number(d, 3).pop("merged_at"), (), "missing", ["pending:markup/file"]),
    (lambda d: _issue_by_number(d, 3).update(merged_at="2026-11-30T12:00:01Z"), ("--as-of", _AS_OF), "missing",
     ["pending:markup/file"]),
    (lambda d: _combined(d).update(integrated_head=None), (), "missing",
     ["missing:markup/file", "missing:visible/banner", "missing:visible/journey"]),
    (lambda d: _combined(d).update(initiative_id="other-initiative"), (), "missing", ["foreign-initiative"]),
    (lambda d: d.pop("combined_acceptance"), (), "missing", ["no-combined-acceptance"]),
    (lambda d: _combined(d).update(observed_at="2026-11-30T12:00:01Z"), ("--as-of", _AS_OF), "missing",
     ["no-combined-acceptance"]),
    (lambda d: d.pop("initiative"), (), "missing", ["no-initiative"]),
])
def test_combined_acceptance_step_grades_receipts_transitions_and_dependencies(run, mutate, args, evidence, gaps):
    data = _nested_split_export()
    revisions = _combined_step(data)["revisions"]
    mutate(data)
    code, out, err = run(data, *args)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][-1]
    if gaps[:1] in (["no-initiative"], ["no-combined-acceptance"]) or _combined(data)["integrated_head"] is None:
        del revisions["head"]
    if "initiative" not in data:
        del revisions["initiative"]
    assert step == _combined_step(data, revisions, evidence=evidence, gaps=gaps)
    if "initiative" in data:
        assert trace["first_gap"] == (len(trace["steps"]) - 1 if gaps else None)
    assert not re.search(r"[0-9a-f]{32,}", out)
    assert "Banner" not in out and "booted" not in out


def _malformed_lane(data: dict, lane: dict) -> None:
    _fail_banner(data, _transition(lane, _SHOWN))


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(combined_acceptance="bad"),
    lambda d: _combined(d).update(extra=1),
    lambda d: _combined(d).update(checks={}),
    lambda d: _combined(d).update(integrated_head="e0f1" * 5),
    lambda d: _combined(d).update(initiative_id=""),
    lambda d: _combined(d)["checks"][0].pop("receipt"),
    lambda d: _combined(d)["checks"][0].update(passed=1),
    lambda d: _combined(d)["checks"][0]["receipt"].update(version=2),
    lambda d: _combined(d)["checks"][0]["receipt"].update(expires_at="2026-12-01T00:00:00Z"),
    lambda d: _combined(d)["checks"][0]["receipt"].update(expires_at=1.5),
    lambda d: _combined(d)["checks"][0]["receipt"].update(tested_head="abc"),
    lambda d: _combined(d)["checks"][0].update(outcome_id="ghost"),
    lambda d: _combined(d)["checks"][0].update(proof_id="file"),
    lambda d: _malformed_lane(d, {**_MISSING, "app": {**_MISSING["app"], "result": "maybe"}}),
    lambda d: _malformed_lane(d, {**_MISSING, "app": {**_MISSING["app"], "cause": "flaky"}}),
    lambda d: _malformed_lane(d, {**_MISSING, "app": {"result": "failed"}}),
    lambda d: _malformed_lane(d, {**_MISSING, "boot": {"ok": "yes", "detail": "booted"}}),
    lambda d: _malformed_lane(d, {**_MISSING, "extra": {}}),
    lambda d: _fail_banner(d, _transition(_MISSING, _SHOWN, outcome_id="ghost")),
    lambda d: _fail_banner(d, _transition(_MISSING, _SHOWN, head="abc")),
    lambda d: _fail_banner(d, {k: v for k, v in _transition(_MISSING).items() if k != "to_step"}),
    lambda d: _combined(d).update(dependencies=[{"outcome_id": "ghost", "name": "payments"}]),
    lambda d: _combined(d).update(dependencies=[{"outcome_id": "visible", "name": ""}]),
    lambda d: _combined(d).update(
        dependency_runs=[{"outcome_id": "visible", "name": "payments", "head": _INTEGRATED, "live": True}],
    ),
    lambda d: _declare_payments(d, {"live": "yes"}),
    lambda d: _issue_by_number(d, 1).update(state=5),
    lambda d: (d.pop("initiative"), _combined(d)["checks"][0].update(passed="yes")),
    lambda d: (d.pop("initiative"), _combined(d).update(transitions=[{}])),
    lambda d: (_declare_payments(d, {}), _combined(d).pop("dependencies"), d.pop("initiative")),
    lambda d: (_declare_payments(d, {}), _combined(d).pop("dependencies"), _combined(d).update(initiative_id="other")),
    lambda d: _combined(d).update(initiative_id=None),
    lambda d: (d.pop("initiative"), _combined(d).update(initiative_id=None)),
    lambda d: _fail_banner(d, {**_transition(_MISSING, _SHOWN), "base_head": _INTEGRATED}),
    lambda d: _fail_banner(d, {**_transition(_MISSING, _SHOWN), "base_head": None}),
    lambda d: _fail_banner(d, {**_transition(_MISSING), "base_head": "cd34" * 10}),
])
def test_combined_acceptance_refuses_malformed_records(run, mutate):
    data = _nested_split_export()
    mutate(data)
    assert run(data) == (2, "", "refused: invalid-export\n")


def test_qa_steps_replay_results_staleness_and_absence(run):
    data = _nested_split_export()
    issue5 = _issue_by_number(data, 5)
    rev5 = _issue_snapshot(issue5).revision
    issue5["comments"].append({
        "id": 404,
        "created_at": "2026-11-29T08:30:00Z",
        "body": f"<!-- orch:v1 kind=qa head={_HEAD} result=FAIL scope=targeted runner=local-docker -->\n",
    })
    _add_qa(data, 99, 499, result="FAIL", cause="product")
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert 99 not in {s["issue"] for s in trace["steps"]}
    assert [(s["issue"], s["stage"]) for s in trace["steps"][-3:]] == [(5, "verdict"), (5, "qa"), (1, "combined-acceptance")]
    assert trace["steps"][-2] == {
        "stage": "qa",
        "issue": 5,
        "source": "issue#5#comment-405",
        "revisions": {"intent": rev5, "head": _GROUPED_HEAD},
        "role": "qa",
        "evidence": "verified",
        "gaps": [],
    }
    assert not re.search(r"[0-9a-f]{32,}", out)

    fail_data = _nested_split_export()
    _issue_by_number(fail_data, 5)["comments"].pop()
    _add_qa(fail_data, 5, 415, result="FAIL", cause="product", role=None, pr_number=77)
    code, out, err = run(fail_data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert step == {
        "stage": "qa",
        "issue": 5,
        "source": "pr#77#comment-415",
        "revisions": {"intent": rev5, "head": _GROUPED_HEAD},
        "role": "qa",
        "evidence": "failed",
        "gaps": ["qa-cause:product", "qa-fail"],
    }

    for result, expected_gap in (("PARTIAL", "qa-partial"), ("BLOCKED", "qa-blocked")):
        non_pass = _nested_split_export()
        _issue_by_number(non_pass, 5)["comments"].pop()
        _add_qa(non_pass, 5, 425, result=result)
        code, out, err = run(non_pass)
        assert (code, err) == (0, "")
        trace = json.loads(out)["trace"]
        step = trace["steps"][trace["first_gap"]]
        assert (step["issue"], step["stage"], step["evidence"], step["gaps"]) == (5, "qa", "failed", [expected_gap])

    stale_head = "cd34" * 10
    stale_data = _nested_split_export()
    _issue_by_number(stale_data, 5)["comments"].pop()
    _add_qa(stale_data, 5, 435, head=stale_head, result="PASS")
    code, out, err = run(stale_data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert step == {
        "stage": "qa",
        "issue": 5,
        "source": "issue#5#comment-435",
        "revisions": {"intent": rev5, "head": bytes.fromhex(stale_head).hex(":", 8)},
        "role": "qa",
        "evidence": "failed",
        "gaps": ["stale-qa"],
    }

    ordered_data = _nested_split_export()
    _issue_by_number(ordered_data, 5)["comments"].pop()
    _add_qa(ordered_data, 5, 446, created_at="2026-11-29T10:00:00Z", result="PASS")
    _add_qa(ordered_data, 5, 445, created_at="2026-11-29T09:00:00Z", result="FAIL", cause="drift")
    code, out, err = run(ordered_data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    qa_steps = [s for s in trace["steps"] if s["stage"] == "qa"]
    assert [(s["source"], s["evidence"], s["gaps"]) for s in qa_steps] == [
        ("issue#5#comment-445", "n/a", []),
        ("issue#5#comment-446", "verified", []),
    ]
    code, out, err = run(ordered_data, "--as-of", "2026-11-29T09:30:00Z")
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    step = trace["steps"][trace["first_gap"]]
    assert (step["source"], step["evidence"], step["gaps"]) == (
        "issue#5#comment-445",
        "failed",
        ["qa-cause:drift", "qa-fail"],
    )

    absent_data = _nested_split_export()
    _issue_by_number(absent_data, 5)["comments"].pop()
    code, out, err = run(absent_data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert [s["issue"] for s in trace["steps"] if s["stage"] == "qa"] == [5]
    step = trace["steps"][trace["first_gap"]]
    assert step == {
        "stage": "qa",
        "issue": 5,
        "source": "issue#5",
        "revisions": {"intent": rev5},
        "role": "qa",
        "evidence": "missing",
        "gaps": ["no-qa"],
    }

    followup_data = _followup_export()
    _add_qa(followup_data, 4, 604, created_at="2026-11-29T06:15:00Z")
    code, out, err = run(followup_data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert trace["first_gap"] is None
    assert [s["stage"] for s in trace["steps"] if s["issue"] == 4] == [
        "intake", "split", "ready", "verdict", "followup", "ready", "verdict", "qa",
    ]
    qa4 = [s for s in trace["steps"] if s["issue"] == 4 and s["stage"] == "qa"][0]
    assert (qa4["source"], qa4["evidence"], qa4["gaps"]) == ("issue#4#comment-604", "verified", [])


_SLICES = {3: ("slice-markup", 76), 4: ("slice-banner-view", 77), 5: ("slice-banner-journey", 78)}
_FOLLOWUP_ITEMS = ("1. [follow-up] f-2: Check narrow screens.",)


def _merged_slices_export() -> dict:
    data = _nested_split_export()
    data["provenance"]["source_kind"] = "redacted-tracker-export"
    for number, (slice_id, pr) in _SLICES.items():
        issue = _issue_by_number(data, number)
        del issue["merged_at"]
        issue.update(pr={"number": pr, "merged_at": "2026-11-29T09:00:00Z"}, slice_id=slice_id)
    _declare_payments(data, {})
    return data


def _full_lifecycle_export() -> dict:
    data = _merged_slices_export()
    leaf = _issue_by_number(data, 4)
    leaf["comments"] = [c for c in leaf["comments"] if c["id"] != 304]
    _add_verdict(
        data, 4, 304, created_at="2026-11-29T06:30:00Z", verdict="REVISE", ac="unmet", pr_number=77,
        base="cd34" * 10, body="- [blocking] f-1: Missing banner.\n\n" + "\n".join(_FOLLOWUP_ITEMS),
    )
    _, body = followup_issue("acme/notes", 77, 1, "pr#77#comment-304", "304", _FOLLOWUP_ITEMS, risk="low")
    data["issues"].append({"number": 100, "created_at": "2026-11-29T06:45:00Z", "body": body})
    data["followups"] = [_binding()]
    _add_ready(data, 4, 204, created_at="2026-11-29T07:00:00Z", receipts=(), reused=(_reuse(data, 4, 104),))
    _add_verdict(data, 4, 404, round_="2/3", pr_number=77, body="- [closed] f-1")
    _issue_by_number(data, 5)["comments"].pop()
    _add_qa(data, 5, 405, pr_number=78)
    return data


def _lifecycle_qa(data: dict, **qa) -> tuple[str, ...]:
    _issue_by_number(data, 5)["comments"].pop()
    _add_qa(data, 5, 405, pr_number=78, **qa)
    return ()


def _lifecycle_plan_unmet(data: dict) -> tuple[str, ...]:
    plan = _issue_by_number(data, 2)["comments"][0]
    plan["body"] = plan["body"].replace("ac=met", "ac=unmet unsat=ac-2", 1)
    return ()


def _lifecycle_drop_parent_goal(data: dict) -> tuple[str, ...]:
    issue = _issue_by_number(data, 5)
    issue["body"] = re.sub(r"## Parent goal\n\n.*?\n\n", "", issue["body"], count=1, flags=re.S)
    return ()


def _lifecycle_unclaim_markup(data: dict) -> tuple[str, ...]:
    issue = _issue_by_number(data, 3)
    issue["body"] = issue["body"].replace("(req: markup, proof: file)", "")
    return ()


def _lifecycle_drop_criteria(data: dict) -> tuple[str, ...]:
    root = _issue_by_number(data, 1)
    root["body"] = re.sub(r"## Acceptance criteria\n\n.*?\n\n", "", root["body"], count=1, flags=re.S)
    return ()


def _lifecycle_wrong_revision(data: dict) -> tuple[str, ...]:
    _rebuild_ready(data, 3, intent_revision="0123456789abcdef")
    return ()


def _lifecycle_stale_verdict(data: dict) -> tuple[str, ...]:
    issue = _issue_by_number(data, 3)
    issue["comments"] = [c for c in issue["comments"] if c["id"] != 303]
    _add_verdict(data, 3, 303, head="badcafe")
    return ()


def _lifecycle_drop_ready(data: dict) -> tuple[str, ...]:
    issue = _issue_by_number(data, 3)
    issue["comments"] = [c for c in issue["comments"] if c["id"] != 103]
    return ()


def _lifecycle_late_followup(data: dict) -> tuple[str, ...]:
    _issue_by_number(data, 100)["created_at"] = "2026-11-30T12:00:01Z"
    return ("--as-of", _AS_OF)


def _lifecycle_unmerged(data: dict) -> tuple[str, ...]:
    del _issue_by_number(data, 3)["pr"]["merged_at"]
    return ()


def _lifecycle_root(stage: str, gaps: list[str], evidence: str = "missing", issue: int = 1, source: str = "issue#1"):
    return {"issue": issue, "stage": stage, "source": source, "evidence": evidence, "gaps": gaps}


_PAYMENTS = [f"{{}}-dependency:{gap}" for gap in _DEPENDENCY_GAPS]


@pytest.mark.parametrize("mutate,expected", [
    (_lifecycle_drop_criteria, _lifecycle_root("intake", ["no-criteria"])),
    (_lifecycle_drop_parent_goal, _lifecycle_root("split", ["promise-dropped"], issue=5, source="issue#2#comment-20")),
    (_lifecycle_unclaim_markup, _lifecycle_root("split", ["missing:markup"])),
    (_lifecycle_plan_unmet, _lifecycle_root("plan", ["unmet:ac-2"], issue=2, source="issue#2#comment-20")),
    (_lifecycle_drop_ready, _lifecycle_root("ready", ["no-ready"], issue=3, source="issue#3")),
    (_lifecycle_wrong_revision, _lifecycle_root(
        "ready", ["wrong-revision"], "failed", issue=3, source="issue#3#comment-103",
    )),
    (_lifecycle_stale_verdict, _lifecycle_root(
        "verdict", ["stale-verdict"], "failed", issue=3, source="issue#3#comment-303",
    )),
    (_lifecycle_late_followup, _lifecycle_root("followup", ["followup-unfiled"], issue=4, source="pr#77#comment-304")),
    (lambda d: d.pop("followups") and (), _lifecycle_root(
        "followup", ["followup-unbound:f-2"], issue=4, source="issue#100",
    )),
    (lambda d: _issue_by_number(d, 5)["comments"].pop() and (), _lifecycle_root(
        "qa", ["no-qa"], issue=5, source="issue#5",
    )),
    (lambda d: _lifecycle_qa(d, result="FAIL", cause="product"), _lifecycle_root(
        "qa", ["qa-cause:product", "qa-fail"], "failed", issue=5, source="pr#78#comment-405",
    )),
    (lambda d: _lifecycle_qa(d, head="cd34" * 10), _lifecycle_root(
        "qa", ["stale-qa"], "failed", issue=5, source="pr#78#comment-405",
    )),
    (lambda d: _replace_banner_check(d, expires_at=_AS_OF_EPOCH) or ("--as-of", _AS_OF),
     _lifecycle_root("combined-acceptance", ["stale:visible/banner"])),
    (lambda d: _replace_banner_check(d, intent_revision="0" * 16) or (),
     _lifecycle_root("combined-acceptance", ["stale:visible/banner"])),
    (lambda d: _tamper_banner_artifact(d) or (), _lifecycle_root("combined-acceptance", ["unverified:visible/banner"])),
    (lambda d: _fail_banner(d, _transition(_MISSING, _SHOWN)) or (), _lifecycle_root(
        "combined-acceptance", [f"{_CONTRADICTION}:product-defect", "failed:visible/banner"], "failed",
    )),
    (lambda d: _declare_payments(d, {"live": False}) or (),
     _lifecycle_root("combined-acceptance", [gap.format("mocked") for gap in _PAYMENTS])),
    (lambda d: _declare_payments(d) or (),
     _lifecycle_root("combined-acceptance", [gap.format("unobserved") for gap in _PAYMENTS])),
    (_lifecycle_unmerged, _lifecycle_root("combined-acceptance", ["pending:markup/file"])),
    (lambda d: _combined(d).update(initiative_id="other-initiative") or (),
     _lifecycle_root("combined-acceptance", ["foreign-initiative"])),
])
def test_full_lifecycle_replay_through_combined_acceptance(run, mutate, expected):
    data = _full_lifecycle_export()
    code, out, err = run(data)
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert (result["provenance"]["source_kind"], result["provenance"]["mode"]) == (
        "redacted-tracker-export", "offline-read-only",
    )
    trace = result["trace"]
    assert (trace["parent"], trace["promise"], trace["first_gap"], trace["first_missing_handoff"]) == (
        1, "issue#1", None, None,
    )
    revs = {n: _issue_snapshot(_issue_by_number(data, n)).revision for n in (1, 2, 3, 4, 5)}
    init_rev = _initiative_revision(data["initiative"])
    head, base = _GROUPED_HEAD, bytes.fromhex("cd34" * 10).hex(":", 8)

    def step(stage, issue, source, role, extra=None, evidence="verified"):
        revisions = {"intent": revs[issue], **(extra or {})}
        return {
            "stage": stage, "issue": issue, "source": source, "revisions": revisions, "role": role,
            "evidence": evidence, "gaps": [],
        }

    split = {"initiative": init_rev}
    assert trace["steps"] == [
        step("intake", 1, "issue#1", "ticket"),
        step("split", 1, "issue#1", None, split),
        step("plan", 1, "issue#1#comment-10", "planner"),
        step("intake", 2, "issue#2", "ticket"),
        step("split", 2, "issue#1#comment-10", "planner", split),
        step("plan", 2, "issue#2#comment-20", "builder"),
        step("intake", 3, "issue#3", "ticket"),
        step("split", 3, "issue#1#comment-10", "planner", split),
        step("ready", 3, "issue#3#comment-103", "builder", {"head": head}),
        step("verdict", 3, "issue#3#comment-303", "reviewer", {"head": head}),
        step("intake", 4, "issue#4", "ticket"),
        step("split", 4, "issue#2#comment-20", "builder", split),
        step("ready", 4, "issue#4#comment-104", "builder", {"head": head}, "n/a"),
        step("verdict", 4, "pr#77#comment-304", "reviewer", {"head": head, "base": base}, "n/a"),
        step("followup", 4, "issue#100", "reviewer", split),
        step("ready", 4, "issue#4#comment-204", "builder", {"head": head}),
        step("verdict", 4, "pr#77#comment-404", "reviewer", {"head": head}),
        step("intake", 5, "issue#5", "ticket"),
        step("split", 5, "issue#2#comment-20", "builder", split),
        step("ready", 5, "issue#5#comment-105", "builder", {"head": head}),
        step("verdict", 5, "issue#5#comment-305", "reviewer", {"head": head}),
        step("qa", 5, "pr#78#comment-405", "qa", {"head": head}),
        _combined_step(data),
    ]
    assert 99 not in {s["issue"] for s in trace["steps"]}
    report.check_output(out)
    assert not re.search(r"[0-9a-f]{32,}", out)
    assert not any(text in out for text in ("Text overflows", "Check narrow screens", "Missing banner", "1 passed"))

    args = mutate(data)
    code, out, err = run(data, *args)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    handoff = trace["first_missing_handoff"]
    assert trace["first_gap"] == handoff["index"]
    first = trace["steps"][handoff["index"]]
    assert handoff == {
        "index": handoff["index"], "issue": first["issue"], "stage": first["stage"], "source": first["source"],
        "evidence": first["evidence"], "gaps": first["gaps"],
    }
    if mutate is _lifecycle_wrong_revision:
        expected = {**expected, "gaps": [f"missing-receipt:{_review_requirement(data, 3)}", *expected["gaps"]]}
    assert {key: value for key, value in handoff.items() if key != "index"} == expected
    assert not any(s["gaps"] for s in trace["steps"][:handoff["index"]])
    report.check_output(out)
    assert not re.search(r"[0-9a-f]{32,}", out)


def test_full_lifecycle_output_gate_refuses_unsafe_gap(run, monkeypatch):
    data = _full_lifecycle_export()
    outcome = "ab12" * 10
    _combined(data)["dependencies"][0]["outcome_id"] = outcome
    _combined(data)["dependency_runs"][0]["outcome_id"] = outcome
    data["initiative"]["outcomes"][0]["id"] = outcome
    for check in _combined(data)["checks"]:
        if check["outcome_id"] == "visible":
            check["outcome_id"] = outcome
    assert run(data) == (2, "", "refused: unsafe-output\n")

    monkeypatch.setattr(report, "check_output", lambda text: None)
    code, out, err = run(data)
    assert (code, err) == (0, "")
    trace = json.loads(out)["trace"]
    assert (trace["first_missing_handoff"]["stage"], trace["first_missing_handoff"]["gaps"]) == (
        "split", [f"missing:{outcome}", "unknown:visible"],
    )
    assert any(outcome in gap for gap in trace["steps"][-1]["gaps"])


def test_followup_source_uses_earliest_marker_in_either_order(run):
    data = _followup_export(addition=True)
    comments = _issue_by_number(data, 99)["comments"]
    comments.extend([
        {"id": " ", "body": followup_marker("304")},
        {"id": 502, "created_at": _AS_OF, "body": followup_marker("304")},
    ])
    for _ in range(2):
        code, out, err = run(data)
        assert (code, err) == (0, "")
        assert json.loads(out)["trace"]["steps"][14]["source"] == "issue#99#comment-502"
        comments.reverse()


def _green_history() -> dict:
    data = _merged_slices_export()
    _rebuild_ready(data, 5, include_qa=True)
    for number in _SLICES:
        issue = _issue_by_number(data, number)
        issue.update(state="closed", reason="completed", closed_at="2026-11-29T10:00:00Z")
        if number != 5:
            _add_qa(data, number, 400 + number)
    verdict = next(c for c in _issue_by_number(data, 4)["comments"] if c["id"] == 304)
    verdict["body"] += "\n".join(_FOLLOWUP_ITEMS)
    _issue_by_number(data, 99)["comments"].append({"id": 501, "body": followup_marker("304")})
    data["followups"] = [_binding()]
    return data


def _add_recheck(data: dict, *, passed: bool, finding_id: str = "f-2") -> None:
    event = {"verdict_comment_id": 304, "finding_id": finding_id, "change": "checkout", "head": _INTEGRATED}
    observation = "Text fits." if passed else "Text overflows."
    check = _combined_check(
        data, "visible", "banner", claim="Text fits on mobile.", content=observation, observation=observation,
    )
    combined = _combined(data)
    combined.setdefault("exposures", []).append({**event, "event_id": f"exposed-{finding_id}"})
    combined.setdefault("rechecks", []).append({
        **event, "event_id": f"recheck-{finding_id}", "passed": passed, "receipt": check["receipt"],
    })


_REPRODUCED = "contradiction:deferred-finding:visible/banner:f-2:reproduced"
_REGRESSION = [f"{_CONTRADICTION}:product-defect", "failed:visible/banner"]


def _contrast_export(case: str) -> dict:
    data = _green_history()
    _add_recheck(data, passed=case not in ("reproduced", "both"))
    if case == "missing":
        _combined(data)["checks"].pop(0)
    elif case == "mocked":
        _declare_payments(data, {"live": False})
    elif case in ("regression", "both"):
        _replace_banner_check(data, passed=False, content="Banner missing", observation="Banner missing")
        _combined(data)["transitions"] = [_transition(_MISSING, _SHOWN)]
    return data


def test_identical_status_contrast_histories_separate_unverified_failed_and_control(run):
    history = _green_history()
    code, out, err = run(history)
    assert (code, err) == (0, "")
    green = json.loads(out)["trace"]["steps"][:-1]
    assert all(step["evidence"] == "verified" and not step["gaps"] for step in green)
    for number in _SLICES:
        issue = _issue_by_number(history, number)
        assert (issue["state"], issue["reason"]) == ("closed", "completed")
        assert issue["closed_at"] and issue["pr"]["merged_at"]
        bodies = [comment["body"] for comment in issue["comments"]]
        assert any("kind=ready" in body and "## Handoff delta" in body for body in bodies)
        assert any("verdict=APPROVE" in body for body in bodies)
        assert any("result=PASS" in body for body in bodies)
        assert [s["stage"] for s in green if s["issue"] == number] == [
            "intake", "split", "ready", "verdict", *(["followup"] if number == 4 else []), "qa",
        ]

    for case, evidence, gaps in [
        ("reproduced", "failed", [_REPRODUCED]),
        ("regression", "failed", _REGRESSION),
        ("both", "failed", [_REPRODUCED, *_REGRESSION]),
        ("missing", "missing", ["missing:visible/banner"]),
        ("mocked", "missing", [gap.format("mocked") for gap in _PAYMENTS]),
        ("control", "verified", []),
    ]:
        data = _contrast_export(case)
        assert data["issues"] == history["issues"]
        assert data["followups"] == history["followups"]
        code, out, err = run(data)
        assert (code, err) == (0, ""), case
        trace = json.loads(out)["trace"]
        assert trace["steps"] == [*green, _combined_step(data, evidence=evidence, gaps=gaps)], case
        assert trace["first_gap"] == (len(green) if gaps else None)
        expected = {"index": len(green), **_lifecycle_root("combined-acceptance", gaps, evidence)}
        assert trace["first_missing_handoff"] == (expected if gaps else None)
        report.check_output(out)
        assert not re.search(r"[0-9a-f]{32,}", out)
        assert not any(text in out for text in ("Text overflows", "recheck-f-2", "exposed-f-2", "Banner missing"))


def test_conflicting_independent_rechecks_fail_combined_acceptance(run):
    data = _contrast_export("reproduced")
    rechecks = _combined(data)["rechecks"]
    passing = _combined_check(data, "visible", "banner")
    rechecks.append({
        **rechecks[0], "verdict_comment_id": "304", "pr": 77, "event_id": "second",
        "passed": True, "receipt": passing["receipt"],
    })
    code, out, err = run(data)
    assert (code, err) == (0, "")
    gaps = ["contradiction:deferred-finding:visible/banner:f-2:conflict"]
    assert json.loads(out)["trace"]["steps"][-1] == _combined_step(data, evidence="failed", gaps=gaps)


_LATE_EVENT = {"observed_at": "2026-11-30T12:00:01Z"}


@pytest.mark.parametrize("target,change", [
    ("finding", {"kind": "polish"}),
    ("exposure", {"change": "checkout-banner@acceptance"}),
    ("exposure", {"pr": 78}),
    ("receipt", {"expires_at": _AS_OF_EPOCH}),
    ("receipt", {"tested_head": _HEAD}),
    ("receipt", {"issue_key": "4"}),
    ("receipt", {"intent_revision": "0" * 16}),
    ("recheck", {"intent_revision": "stale"}),
    ("artifact", {"content": "edited"}),
    ("exposure", _LATE_EVENT), ("recheck", _LATE_EVENT), ("artifact", _LATE_EVENT),
])
def test_deferred_finding_recheck_boundaries(run, target, change):
    data = _contrast_export("reproduced")
    combined = _combined(data)
    recheck = combined["rechecks"][0]
    receipt = recheck["receipt"]
    records = {
        "finding": data["followups"][0], "exposure": combined["exposures"][0],
        "recheck": recheck, "receipt": receipt,
        "artifact": next(a for a in data["artifacts"] if a["object_key"] == receipt["object_key"]),
    }
    records[target].update(change)
    code, out, err = run(data, "--as-of", _AS_OF)
    assert (code, err) == (0, "")
    result = json.loads(out)
    assert result["provenance"]["as_of_excluded"] == int("observed_at" in change)
    assert result["trace"]["steps"][-1] == _combined_step(data)
    assert result["trace"]["first_missing_handoff"] is None


def test_unexposed_finding_does_not_contradict_combined_acceptance(run):
    data = _contrast_export("reproduced")
    del _combined(data)["exposures"]
    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert json.loads(out)["trace"]["steps"][-1] == _combined_step(data)


@pytest.mark.parametrize("key,change", [
    ("exposures", {"event_id": ""}), ("exposures", {"finding_id": "f-0"}), ("exposures", {"pr": True}),
    ("exposures", {"head": "bad"}), ("exposures", {"change": 2}), ("exposures", {"extra": 1}),
    ("rechecks", {"verdict_comment_id": 0}), ("rechecks", {"verdict_comment_id": " "}),
    ("rechecks", {"intent_revision": None}), ("rechecks", {"initiative_id": []}),
    ("rechecks", {"passed": 1}), ("rechecks", {"receipt": []}), ("rechecks", {"receipt": {"version": 2}}),
])
def test_invalid_finding_events_refused_even_without_matching_initiative(run, key, change):
    data = _contrast_export("control")
    _combined(data)[key][0].update(change)
    _combined(data)["initiative_id"] = "other"
    assert run(data) == (2, "", "refused: invalid-export\n")
    del data["initiative"], data["followups"]
    assert run(data) == (2, "", "refused: invalid-export\n")


def _reordered(value, *, arrays: bool):
    if isinstance(value, dict):
        return {key: _reordered(item, arrays=arrays) for key, item in reversed(value.items())}
    if isinstance(value, list):
        return [_reordered(item, arrays=arrays) for item in (reversed(value) if arrays else value)]
    return value


@pytest.mark.parametrize("case", ["control", "missing", "mocked", "both"])
def test_replay_is_byte_identical_across_repeats_and_input_permutations(run, case):
    data = _contrast_export(case)
    data["followups"].append(_binding(finding_id="f-3"))
    _add_recheck(data, finding_id="f-3", passed=True)
    combined = _combined(data)
    combined["dependencies"].append({"outcome_id": "markup", "name": "templates"})
    combined["dependency_runs"].append({"outcome_id": "markup", "name": "templates", "head": _INTEGRATED, "live": True})
    combined.setdefault("transitions", []).extend([
        _transition(_SHOWN, proof_id="journey"), _transition(_SHOWN, outcome_id="markup", proof_id="file"),
    ])
    _issue_by_number(data, 99)["comments"].append({"id": 502, "body": followup_marker("304")})

    code, out, err = run(data)
    assert (code, err) == (0, "")
    assert run(data) == (0, out, "")
    assert run(_reordered(data, arrays=False)) == (0, out, "")
    code, permuted, err = run(_reordered(data, arrays=True))
    assert (code, err) == (0, "")
    digest = json.loads(out)["provenance"]["input_digest"]
    new_digest = json.loads(permuted)["provenance"]["input_digest"]
    assert new_digest != digest
    assert permuted.replace(new_digest, digest) == out


_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts/parent_verification_report.py"
_DOC = _ROOT / "docs/architecture/parent-verification.md"
_GUIDE = _ROOT / "knowledge-base/EVALUATIONS.md"
_OFFLINE_WRAPPER = """
import runpy, socket, sqlite3, sys

class _BlockedSocket(socket.socket):
    def __init__(self, *args, **kwargs):
        raise AssertionError("offline")

def _blocked_db(*args, **kwargs):
    raise AssertionError("offline")

socket.socket = _BlockedSocket
sqlite3.connect = _blocked_db
script = sys.argv.pop(1)
sys.argv[0] = script
runpy.run_path(script, run_name="__main__")
"""


def _clean_env(home: Path) -> dict[str, str]:
    return {
        **{k: v for k, v in os.environ.items() if k not in ("ORCH_DB", "PYTHONPATH")},
        "HOME": str(home),
    }


def test_cli_subprocess_offline_reads_export(tmp_path, capsys):
    export_path = tmp_path / "export.json"
    export_path.write_text(json.dumps(_full_lifecycle_export()), encoding="utf-8")
    raw = export_path.read_bytes()

    cmd = [sys.executable, "-I", "-c", _OFFLINE_WRAPPER, str(_SCRIPT), "--export", str(export_path), "--project", "notes"]
    proc = subprocess.run(cmd, cwd=tmp_path, env=_clean_env(tmp_path), capture_output=True, text=True)
    assert (proc.returncode, proc.stderr) == (0, "")

    code = report.main(["--export", str(export_path), "--project", "notes"])
    inproc_out, inproc_err = capsys.readouterr()
    assert (code, inproc_err) == (0, "")
    assert proc.stdout == inproc_out

    result = json.loads(proc.stdout)
    assert result["provenance"]["source_kind"] == "redacted-tracker-export"
    assert result["provenance"]["mode"] == "offline-read-only"
    assert result["trace"]["promise"] == "issue#1"
    assert result["trace"]["first_missing_handoff"] is None

    digest = result["provenance"]["input_digest"]
    cutoff = "2026-11-29T06:40:00Z"
    earlier = subprocess.run(
        [*cmd, "--as-of", cutoff, "--digest", digest],
        cwd=tmp_path, env=_clean_env(tmp_path), capture_output=True, text=True,
    )
    assert (earlier.returncode, earlier.stderr) == (0, "")
    earlier_result = json.loads(earlier.stdout)
    assert earlier_result["provenance"]["input_digest"] == digest
    assert earlier_result["provenance"]["as_of"] == cutoff
    assert earlier_result["provenance"]["as_of_excluded"] > 0
    assert earlier_result["trace"]["promise"] == "issue#1"
    assert earlier_result["trace"]["first_missing_handoff"] is not None

    assert export_path.read_bytes() == raw
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == [Path("export.json")]


def test_cli_subprocess_plain_invocation(tmp_path):
    export_path = tmp_path / "export.json"
    export_path.write_text(json.dumps(_full_lifecycle_export()), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "scripts/parent_verification_report.py", "--export", str(export_path), "--project", "notes"],
        cwd=_ROOT, env=_clean_env(tmp_path), capture_output=True, text=True,
    )
    assert (proc.returncode, proc.stderr) == (0, "")
    result = json.loads(proc.stdout)
    assert result["provenance"]["mode"] == "offline-read-only"
    assert result["trace"]["promise"] == "issue#1"
    assert result["trace"]["first_missing_handoff"] is None


@pytest.mark.parametrize("project,mutate,extra_args,reason,injected", [
    ("other-proj", lambda d: None, (), "project-mismatch", "other-proj"),
    ("notes", lambda d: d["issues"][0].update(repo="acme/wrong-repo"), (), "project-mismatch", "acme/wrong-repo"),
    ("notes", lambda d: None, ("--as-of", "2026-12-01T00:00:01Z"), "as-of-after-export", "2026-12-01T00:00:01Z"),
    ("notes", lambda d: None, ("--digest", "0000000000000000:1111111111111111:2222222222222222:3333333333333333"),
     "digest-mismatch", "1111111111111111"),
    ("notes", lambda d: d.update(initiative={"prompt": "secret-prompt-text"}), (), "forbidden-field", "secret-prompt-text"),
    ("notes", lambda d: d["issues"][0].update(author="person-identity"), (), "forbidden-field", "person-identity"),
    ("notes", lambda d: d.update(artifacts=[{"object_key": "k", "content": "/home/alice/private/work"}]),
     (), "unsafe-input", "/home/alice/private/work"),
    ("notes", lambda d: d.update(artifacts=[{"api_token": "top-secret-token"}]), (), "unsafe-input", "top-secret-token"),
    ("notes", None, (), "unreadable", "missing-secret-export.json"),
])
def test_cli_subprocess_refusals(tmp_path, project, mutate, extra_args, reason, injected):
    if mutate is None:
        export_path = tmp_path / injected
    else:
        data = _export()
        mutate(data)
        export_path = tmp_path / "private-export.json"
        export_path.write_text(json.dumps(data), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--export", str(export_path), "--project", project, *extra_args],
        cwd=tmp_path, env=_clean_env(tmp_path), capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr == f"refused: {reason}\n"
    assert str(tmp_path) not in proc.stderr
    assert injected not in proc.stderr


def _markdown_links(page: Path) -> list[str]:
    hrefs: list[str] = []
    for token in MARKDOWN.parse(page.read_text(encoding="utf-8")):
        for inline in token.children or ():
            if inline.type == "link_open":
                href = inline.attrGet("href") or ""
                if href:
                    hrefs.append(href)
    return hrefs


def test_architecture_doc_documents_cli_contract():
    doc = _DOC.read_text(encoding="utf-8")
    script_src = _SCRIPT.read_text(encoding="utf-8")

    reasons = set(re.findall(r'Refused\("([^"]+)"\)', script_src))
    assert reasons
    for reason in sorted(reasons):
        assert f"`{reason}`" in doc, reason

    flags = set(re.findall(r'add_argument\("(--[^"]+)"', script_src))
    assert flags == {"--export", "--project", "--as-of", "--digest"}
    for flag in sorted(flags):
        assert flag in doc, flag

    for key in sorted(report._PROVENANCE):
        assert f"`{key}`" in doc, key
    for field in sorted(report._FORBIDDEN):
        assert f"`{field}`" in doc, field
    for kind in ("synthetic-fixture", "redacted-tracker-export"):
        assert f"`{kind}`" in doc, kind
    for field in ("promise", "first_gap", "first_missing_handoff", "as_of_excluded", "input_digest"):
        assert f"`{field}`" in doc, field
    assert "\n## Out of scope\n" in doc

    hrefs = _markdown_links(_DOC)
    assert hrefs
    for href in hrefs:
        url = urlsplit(href)
        assert not url.scheme and not url.netloc, href
        if not url.path:
            continue
        relative = Path(unquote(url.path))
        target = (_DOC.parent / relative).resolve()
        assert not relative.is_absolute() and target.is_relative_to(_ROOT), href
        assert target.is_file(), href


def test_evaluation_guide_links_parent_verification_doc():
    guide = _GUIDE.read_text(encoding="utf-8")
    sections = dict(section.split("\n", 1) for section in guide.split("\n## ")[1:])
    section = sections["How do we check a frozen parent export?"]
    for rel in (
        "../docs/architecture/parent-verification.md",
        "../scripts/parent_verification_report.py",
        "../tests/test_parent_verification_report.py",
    ):
        assert f"]({rel})" in section, rel
        assert (_GUIDE.parent / rel).resolve().is_file(), rel

    doc_hrefs = _markdown_links(_DOC)
    guide_links = [h for h in doc_hrefs if urlsplit(h).path == "../../knowledge-base/EVALUATIONS.md"]
    assert guide_links
    assert (_DOC.parent / "../../knowledge-base/EVALUATIONS.md").resolve().is_file()
