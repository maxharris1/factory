from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from lib import proof
from lib.evidence.criteria import numbered
from lib.evidence.scenarios import from_plan
from lib.factory_md import parse_factory_context
from lib.feeder import parse_intake
from lib.feeder.template import _brief, parse_brief_design_refs
from lib.feeder_gates import parse_gate_lines
from lib.followups import SplitPart, slice_sections, split_issue
from lib.journeys import FeatureJourney, FeatureMap, Journey, QaPlan, qa_plan
from lib.load import split_front_matter
from lib.pstack_pin import ROOT, SKILL_DIRS, install_skills, load_pin, verify_pin
from lib.split_coverage import claims_from_child
from lib.ticket_check import TicketPreview, preview_ticket
from tests.test_feeder import BASE_SHA, issue

SKILL_ROOT = ROOT / "skills" / "factory" / "feed-ticket"
SKILL_MD = SKILL_ROOT / "SKILL.md"
MAX_BYTES = 18000


def _markdown_blocks(text: str) -> list[str]:
    return [match.group(1) for match in re.finditer(r"```markdown\n(.*?)```", text, flags=re.DOTALL)]


def test_feed_ticket_skill_frontmatter_and_size() -> None:
    raw_bytes = SKILL_MD.read_bytes()
    assert len(raw_bytes) <= MAX_BYTES, f"SKILL.md is {len(raw_bytes)} bytes, limit is {MAX_BYTES}"
    text = raw_bytes.decode("utf-8")
    assert "\u2014" not in text
    raw_front, body = split_front_matter(text)
    front = yaml.safe_load(raw_front)
    assert front["name"] == "feed-ticket"
    assert isinstance(front["description"], str) and front["description"].strip()
    assert body.strip()


def test_feed_ticket_skill_is_pinned_and_installable(tmp_path: Path) -> None:
    assert verify_pin(ROOT) == []
    factory_hashes = load_pin(ROOT).factory_hashes()
    expected = hashlib.sha256(SKILL_MD.read_bytes()).hexdigest()
    assert factory_hashes.get("feed-ticket/SKILL.md") == expected

    home = tmp_path / "home"
    assert install_skills(ROOT, home, "local") == []
    for rel in SKILL_DIRS:
        link = home / rel / "feed-ticket"
        assert link.is_symlink()
        assert link.resolve() == SKILL_ROOT.resolve()


def test_feed_ticket_skill_documents_intake_contract() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "Risk:",
        "risk:high",
        "Plan first:",
        "Depends on:",
        "Touches:",
        "Type:",
        "feature",
        "bug-fix",
        "refactoring",
        "perf-issue",
        "Target branch:",
        "Features:",
        "new:",
        "qa.verify",
        "Blocked by:",
        "Conflicts with:",
        "## Goal",
        "## Context & Anchors",
        "## Acceptance criteria",
        "## Out of scope",
        "qa:",
        "qa(",
        "ops:",
        "ac-1",
        "SF-5",
        "PR #",
        "400",
        "250",
        "1.6",
        "plan:light",
        "plan:full",
        "gh issue create",
        "GH_TOKEN",
        "factory:ready",
        "linear_state",
        "linear_assignees",
    ):
        assert token in text, f"missing contract token: {token}"


def test_examples_pass_intake_and_name_real_paths() -> None:
    ui, _, bug, _, _ = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))
    for example in (ui, bug):
        intake = parse_intake(example, ())
        gates = parse_gate_lines(example, "owner/repo")
        assert not intake.defects and not intake.warnings
        assert intake.risk == "low" and intake.plan_first is False
        assert intake.depends_on == "none" and not gates.blocked_by and not gates.conflicts_with
        assert len(intake.criteria) == 2 and intake.out_of_scope
        assert gates.touches and all((ROOT / path).is_file() for path in gates.touches)
        for heading in ("Goal", "Context & Anchors", "Acceptance criteria", "Out of scope"):
            assert f"## {heading}" in example
    assert "## Design & UX Specification" in ui and "## Design" not in bug
    small = parse_intake(bug, ())
    assert small.ticket_type == "bug-fix" and not small.qa_criteria and not small.design_refs


def test_mixed_example_gives_every_criterion_one_claim_and_standalone_examples_none() -> None:
    ui, mixed, bug, unavailable, _ = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))
    intake = parse_intake(mixed, ())
    assert not intake.defects and not intake.warnings and intake.plan_first is True
    assert all((ROOT / path).is_file() for path in parse_gate_lines(mixed, "owner/repo").touches)
    assert len(intake.qa_criteria) == 2
    assert [claim.label for claim in claims_from_child("mixed", mixed)] == ["ac-1", "ac-2", "ac-3", "ac-4"]
    assert claims_from_child("ui", ui) == claims_from_child("bug", bug) == ()

    unavail_intake = parse_intake(unavailable, ())
    assert not unavail_intake.defects and not unavail_intake.warnings and unavail_intake.assumed_environment
    assert all((ROOT / path).is_file() for path in parse_gate_lines(unavailable, "owner/repo").touches)
    assert len(unavail_intake.qa_criteria) == 1
    assert [claim.label for claim in claims_from_child("unavailable", unavailable)] == ["ac-1", "ac-2", "ac-3"]


def test_phone_example_retains_its_reference_and_both_pass_tests_in_the_brief() -> None:
    example = _markdown_blocks(SKILL_MD.read_text(encoding="utf-8"))[0]
    intake = parse_intake(example, ())
    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    assert context and context.config.qa and context.config.qa.verify, findings
    verify = context.config.qa.verify
    assert len(intake.journeys) == len(intake.design_refs) == 1
    assert (ROOT / intake.design_refs[0]).is_file()
    feature = intake.journeys[0].id
    assert (ROOT / "skills" / "factory" / verify / "features" / f"{feature}.md").is_file()
    plan = qa_plan(verify, BASE_SHA, intake.journeys, ((c.id, c.text) for c in numbered(example)))
    brief = _brief(
        issue(7, body=example, template=False), context, number=501, branch="factory/issue-7",
        base="main", risk="low", state="building", visible=False, template=intake, qa=plan,
    )
    assert parse_brief_design_refs(brief) == intake.design_refs
    rendered = QaPlan.parse(brief)
    assert rendered and rendered == plan
    scroll, targets = from_plan(rendered).scenarios
    assert [scroll.passes, targets.passes] == [c.text for c in intake.qa_criteria]
    assert "390x844" in scroll.passes and "stationary" in scroll.passes
    assert "390x844" in targets.passes and "44 CSS px" in targets.passes


def test_feed_ticket_skill_documents_first_principles_workflow() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in (
        "Interactive mode",
        "Autonomous mode",
        "Repo-blind",
        "Greenfield",
        "Phase 0",
        "Phase 1",
        "Phase 2",
        "Phase 3",
        "Phase 4",
        "Executive alignment brief",
        "Design & UX Specification",
        "Design ref:",
        "Fidelity rule",
        "State matrix",
        "QA self-containment rule",
        "20,000",
        "Pre-slice",
        "Preserve the whole outcome",
        "Maximize independent work",
        "dependency graph",
        "Check cycles",
        "QA owner",
        "Assign proof before filing",
        "inaccessible",
        "trusted account",
        "No minimum length",
    ):
        assert token in text, f"missing workflow token: {token}"
    assert "2,500" not in text


def _ticket_with_criteria(criteria: list[str], extra_headers: str = "") -> str:
    bullets = "\n".join(f"- {item}" for item in criteria)
    return (
        "Risk: low\n"
        "Plan first: no\n"
        "Depends on: none\n"
        "Touches: lib/app.py\n"
        f"{extra_headers}\n"
        "## Goal\n"
        "Verify criterion routing.\n\n"
        "## Acceptance criteria\n"
        f"{bullets}\n\n"
        "## Out of scope\n"
        "- Unrelated harnesses.\n"
    )


def test_feed_ticket_skill_documents_auto_ops_routing() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "- Untagged items go to the reviewer." not in text
    for token in (
        "no-criteria",
        "Manually",
        "By hand",
        "Install",
        "Restart",
        "Reboot",
        "Rotate",
        "on the box",
        "Max",
        "operator",
        "runs",
        "installs",
        "restarts",
        "sets",
        "rotates",
        "deploys",
    ):
        assert token in text, f"missing auto-ops contract token: {token}"
    assert re.search(
        r"\b(?:Install|Restart|Reboot|Rotate)(?:\s*[/|,]\s*(?:Install|Restart|Reboot|Rotate)){3}\s+the\b",
        text,
        flags=re.IGNORECASE,
    )
    assert re.search(r"qa:.*precedence.*ops", text, flags=re.IGNORECASE)
    assert re.search(r"observable outcomes?.*imperatives?", text, flags=re.IGNORECASE)


def test_feeder_auto_ops_routing_contract() -> None:
    auto_ops_items = (
        "Install the new skill into every harness directory without errors.",
        "Restart the worker daemon after upgrade.",
        "Reboot the host after patching.",
        "Rotate the signing key after cutover.",
        "Manually remove the stale lockfile.",
        "By hand verify the launchd plist.",
        "Confirm the socket exists on the box.",
        "Max runs the migration script.",
        "Verify the operator restarts the service.",
        "Confirm an operator deploys the bundle.",
    )
    for item in auto_ops_items:
        intake = parse_intake(_ticket_with_criteria([item]), ())
        assert intake.criteria == (), f"expected auto-ops for {item!r}"
        assert intake.ops_criteria == (item,), f"expected ops_criteria for {item!r}"
        assert [defect.code for defect in intake.defects] == ["no-criteria"]

    outcome = "The new skill installs into every harness directory without errors."
    outcome_intake = parse_intake(_ticket_with_criteria([outcome]), ())
    assert outcome_intake.criteria == (outcome,)
    assert outcome_intake.ops_criteria == ()
    assert outcome_intake.defects == ()

    qa_item = "qa: Install the new skill on the box and verify it loads."
    qa_intake = parse_intake(
        _ticket_with_criteria([qa_item], extra_headers="Features: skill-install\n"),
        (),
    )
    assert qa_intake.criteria == (qa_item,)
    assert qa_intake.ops_criteria == ()
    assert len(qa_intake.qa_criteria) == 1
    assert qa_intake.defects == ()


_QUEUED_LIVE = (
    "qa(dashboard-ticket-run): Sign in, open the live job and send `Check the cap.` "
    "Before delivering it, the queued `li.rv-steer` shows `qa-approver`."
)
_REJECTED_LIVE = (
    "qa(dashboard-qa-lane): Sign in, open the live job, send `Second.` and reject it. "
    "The `li.rv-steer` shows `rejected`."
)
_JOURNEY_FEATURES = ("dashboard-ticket-run", "dashboard-qa-lane")


def _comparison_example() -> tuple[str, str]:
    text = SKILL_MD.read_text(encoding="utf-8")
    corrected = _markdown_blocks(text)[4]
    [prerequisite] = re.findall(r"^- (Seed a stable queued .+)$", text, flags=re.MULTILINE)
    return corrected, prerequisite


def _preview(body: str) -> tuple[TicketPreview, dict[str, str], str]:
    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    assert context, findings
    verify_dir = f"skills/factory/{context.config.qa.verify}"
    feature_map = FeatureMap(
        verify=context.config.qa.verify,
        skill_dir=verify_dir,
        journeys=tuple(FeatureJourney(j, f"{verify_dir}/features/{j}.md") for j in _JOURNEY_FEATURES),
    )
    preview = preview_ticket(body, repo="maxharris1/factory", factory=context.config, feature_map=feature_map)
    intake = parse_intake(body, ())
    plan = qa_plan(context.config.qa.verify, BASE_SHA, intake.journeys, ((c.id, c.text) for c in numbered(body)))
    brief = _brief(
        issue(7, body=body, template=False), context, number=501, branch="factory/issue-7",
        base="main", risk="low", state="building", visible=False, template=intake, qa=plan,
    )
    live = {s.criterion: s.passes for s in from_plan(QaPlan.parse(brief)).scenarios}
    return preview, live, brief


def _live_for(body: str, req: str, live: dict[str, str]) -> list[str]:
    claims = claims_from_child("draft", body)
    return [re.sub(r"\s*\(req: [^)]*\)", "", live[c.label]) for c in claims if c.outcome_id == req and c.label in live]


def test_comparison_example_reaches_the_queued_state_a_clean_first_draft_missed() -> None:
    corrected, _ = _comparison_example()
    assert all((ROOT / path).is_file() for path in parse_gate_lines(corrected, "owner/repo").touches)
    first = corrected.replace("Features: dashboard-ticket-run", "Features: dashboard-qa-lane").replace(
        _QUEUED_LIVE, _REJECTED_LIVE
    )
    assert first != corrected

    for draft in (first, corrected):
        preview, _, _ = _preview(draft)
        assert preview.ok and not preview.warnings
        assert [(c.id, c.owner, c.qa_gate_status) for c in preview.criteria] == [
            ("ac-1", "qa", "covered"), ("ac-2", "review", "not-applicable"), ("ac-3", "review", "not-applicable"),
        ]

    _, first_live, _ = _preview(first)
    [first_pass] = _live_for(first, "queued-author", first_live)
    assert "queued" not in first_pass and "rejected" in first_pass

    _, live, _ = _preview(corrected)
    [corrected_pass] = _live_for(corrected, "queued-author", live)
    assert "queued" in corrected_pass and "qa-approver" in corrected_pass

    claims = {c.label: c for c in claims_from_child("corrected", corrected)}
    assert (claims["ac-1"].outcome_id, claims["ac-1"].proof_ids) == ("queued-author", ("live-queued",))
    assert (claims["ac-2"].outcome_id, claims["ac-2"].proof_ids) == ("queued-author", ("page-queued",))
    review_check = next(line for line in corrected.splitlines() if "proof: page-queued" in line)
    observation = ("queued", "`li.rv-steer`", "shows `qa-approver`")
    assert all(part in corrected_pass and part in review_check for part in observation)
    goal = corrected.split("## Goal\n", 1)[1].split("\n\n", 1)[0]
    assert "queued" in goal and "long login" not in goal and "ellipsis" not in corrected

    criteria = parse_intake(corrected, ()).criteria
    parts = (SplitPart("Queued label", criteria[:2], 80, ()), SplitPart("Spool", criteria[2:], 40, ()))
    children = [
        split_issue("5990", "https://example.test/plan", "77", n, part, "low", (), (Journey("dashboard-ticket-run"),))[1]
        for n, part in enumerate(parts, start=1)
    ]
    kept = sorted((c.outcome_id, c.proof_ids) for child in children for c in claims_from_child("child", child))
    assert kept == sorted((c.outcome_id, c.proof_ids) for c in claims.values())


def test_comparison_example_names_the_seed_before_a_rejection_only_journey() -> None:
    corrected, prerequisite = _comparison_example()
    assert "queued" in prerequisite and "`dashboard-ticket-run`" in prerequisite
    [seeder] = re.findall(r"`([^`]+\.py)`", prerequisite)
    assert (ROOT / seeder).is_file()

    seeded = corrected.replace("## Acceptance criteria", f"## Assumed environment\n- {prerequisite}\n\n## Acceptance criteria")
    preview, live, _ = _preview(seeded)
    assert preview.ok and not preview.warnings
    assert preview.assumed_environment == (prerequisite,)
    assert [c.id for c in preview.covered_criteria] == ["ac-1"]
    [live_pass] = _live_for(seeded, "queued-author", live)
    assert "queued" in live_pass


def test_comparison_example_keeps_the_persistence_check_review_owned_and_the_worksheet_out() -> None:
    corrected, _ = _comparison_example()
    preview, live, brief = _preview(corrected)
    persistence = next(c for c in preview.criteria if "spool" in c.text)
    assert (persistence.id, persistence.owner, persistence.qa_gate_status) == ("ac-3", "review", "not-applicable")
    assert list(live) == ["ac-1"]
    assert proof.to_detail(proof.required(brief, corrected)) == [
        {"id": "ac-1", "kind": "qa", "journeys": ["dashboard-ticket-run"]},
        {"id": "ac-2", "kind": "review", "journeys": []},
        {"id": "ac-3", "kind": "review", "journeys": []},
    ]
    for worksheet in ("state, action and observation", "lane_pass_tests", "Compare mixed claims"):
        assert worksheet not in corrected and worksheet not in brief


_PREREQUISITES = (
    "review: `tests/test_notice.py` renders a notice body from its template. (req: notice, proof: unit-notice)",
    "review: `tests/test_batch.py` groups notices per recipient. (req: batch, proof: unit-batch)",
)
_ORDINARY = "Retention policy changes."


def _shared_limit_example() -> tuple[str, str]:
    [block] = re.findall(r"```text\n(.*?)```", SKILL_MD.read_text(encoding="utf-8"), flags=re.DOTALL)
    [integrating] = re.findall(r"^- (review: .+)$", block, flags=re.MULTILINE)
    [limit] = re.findall(r"^## Out of scope\n- (.+)$", block, flags=re.MULTILINE)
    return integrating, limit


def _parent(criteria: tuple[str, ...], excluded: tuple[str, ...]) -> str:
    return (
        "Risk: low\nPlan first: yes\nDepends on: none\n"
        "Touches: lib/notice.py, tests/test_notice.py, lib/batch.py, tests/test_batch.py, lib/digest.py, tests/test_digest.py\n\n"
        "## Goal\nA reader gets one daily digest of their notices.\n\n"
        "## Acceptance criteria\n" + "".join(f"- {c}\n" for c in criteria) + "\n"
        "## Out of scope\n" + "".join(f"- {item}\n" for item in excluded)
    )


def _split(parent_body: str, issue_number: str, groups: tuple[tuple[int, ...], ...]) -> list[str]:
    from lib.dispatch.plan import _child_contract_defect, _ParentContract

    parent = parse_intake(parent_body, ())
    gates = parse_gate_lines(parent_body, "owner/repo")
    contract = _ParentContract(parent.goal, parent.out_of_scope, frozenset(gates.touches), slice_sections(parent_body), frozenset())
    bodies = []
    for number, group in enumerate(groups, start=1):
        criteria = tuple(parent.criteria[i] for i in group)
        part = SplitPart(f"Part {number}", criteria, 40, tuple(range(1, number)))
        _, body = split_issue(
            issue_number, "https://example.test/plan", "9", number, part, "low", tuple(range(1, number)),
            goal=parent.goal, out_of_scope=parent.out_of_scope, touches=gates.touches,
            sections=slice_sections(parent_body),
        )
        assert _child_contract_defect(contract, number, part, parse_intake(body, ()), body, "owner/repo") is None
        bodies.append(body)
    return bodies


def _leaf_briefs(parent_body: str) -> tuple[list[str], list[str]]:
    notice, rest = _split(parent_body, "100", ((0,), (1, 2)))
    leaves = [notice, *_split(rest, "102", ((0,), (1,)))]
    context, findings = parse_factory_context((ROOT / "factory.md").read_text(encoding="utf-8"))
    assert context, findings
    briefs = [
        _brief(
            issue(7, body=leaf, template=False), context, number=501, branch="factory/issue-7",
            base="main", risk="low", state="building", visible=False, template=parse_intake(leaf, ()), qa=None,
        )
        for leaf in leaves
    ]
    return leaves, briefs


def _brief_exclusions(brief: str) -> list[str]:
    section = brief.split("\n### Out of scope\n", 1)[1].split("\n\n", 1)[0]
    return [line.removeprefix("- ") for line in section.splitlines()]


def _check_ids_owners_and_proofs(parent_body: str, leaves: list[str]) -> None:
    from lib.dispatch.plan import _requirement_gap

    parent_claims = claims_from_child("parent", parent_body)
    leaf_claims = [claims_from_child(f"leaf-{n}", leaf) for n, leaf in enumerate(leaves)]
    assert _requirement_gap(parent_claims, [c for claims in leaf_claims for c in claims]) is None
    assert [[(c.outcome_id, c.proof_ids) for c in claims] for claims in leaf_claims] == [
        [("notice", ("unit-notice",))], [("batch", ("unit-batch",))], [("digest", ("unit-fake",))],
    ]
    for leaf in leaves:
        preview = preview_ticket(leaf, repo="maxharris1/factory")
        assert preview.ok and [c.owner for c in preview.criteria] == ["review"]


def test_shared_limit_under_out_of_scope_reaches_every_split_leaf_brief() -> None:
    integrating, limit = _shared_limit_example()
    assert "fake" in integrating and "offline" in limit and "External delivery" in limit
    parent_body = _parent((*_PREREQUISITES, integrating), (_ORDINARY, limit))
    leaves, briefs = _leaf_briefs(parent_body)
    _check_ids_owners_and_proofs(parent_body, leaves)
    for brief in briefs:
        assert _brief_exclusions(brief) == [_ORDINARY, limit]


def test_limit_only_in_the_integrating_criterion_skips_a_prerequisite_despite_coverage() -> None:
    integrating, limit = _shared_limit_example()
    tagged = integrating.replace(" (req:", f" {limit} (req:")
    parent_body = _parent((*_PREREQUISITES, tagged), (_ORDINARY,))
    leaves, briefs = _leaf_briefs(parent_body)
    _check_ids_owners_and_proofs(parent_body, leaves)
    assert [limit in brief for brief in briefs] == [False, False, True]
    assert all(_brief_exclusions(brief) == [_ORDINARY] for brief in briefs)
