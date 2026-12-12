from dataclasses import replace
from pathlib import Path

import pytest

import tests.regenerate_brief_snapshots as snapshots
from lib import main_fix
from lib.brief import render_brief
from lib.brief.common import detail_of, facts_of
from lib.brief.review import LIGHT_MAX_LINES, lead, review_mode
from lib.factory_md import parse_factory_context, parse_factory_md, trust_front_matter_changed
from lib.followups import followup_start, followups_active


def policy(value: str | None, text: str = snapshots.FACTORY_MD) -> str:
    if value is None:
        return text
    return text.replace("review:\n", f"review:\n  break_glass: {value}\n")


@pytest.mark.parametrize(("value", "expected"), [(None, False), ("false", False), ("true", True)])
def test_break_glass_is_opt_in(value, expected):
    config, findings = parse_factory_md(policy(value))
    assert findings == []
    assert config is not None and config.break_glass is expected


@pytest.mark.parametrize("value", ['"yes"', "1", '"true"', "null"])
def test_non_boolean_policy_fails_closed(value):
    message = "review.break_glass must be true or false"
    config, findings = parse_factory_md(policy(value))
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [("error", message)]
    config, findings = parse_factory_md(policy(value), strict=False)
    assert config is not None and config.break_glass is False
    assert [(f.severity, f.message) for f in findings] == [("warning", message)]


@pytest.mark.parametrize(
    ("before", "after"),
    [(None, "true"), (None, "false"), ("false", "true"), ("true", None), ("true", "1")],
)
def test_break_glass_changes_require_trust_approval(before, after):
    root = (Path(__file__).resolve().parents[1] / "factory.md").read_text()
    base, head = policy(before, root), policy(after, root)
    assert trust_front_matter_changed(base, head)
    assert not trust_front_matter_changed(head, head)


@pytest.mark.parametrize(
    ("enabled", "labels", "expected"),
    [
        (False, ["factory:main-fix", "incident:break-glass"], False),
        (True, ["factory:main-fix"], True),
        (True, ["risk:high", "Incident:Break-Glass"], True),
        (True, ["risk:high", "factory:main-fix-other"], False),
        (True, [], False),
    ],
)
def test_only_enabled_repairs_qualify(enabled, labels, expected):
    assert main_fix.is_break_glass(labels, enabled=enabled) is expected


LARGE_REPAIR = {"risk": "high", "changed_lines": LIGHT_MAX_LINES + 500, "break_glass": True}


@pytest.mark.parametrize(
    ("overrides", "mode"),
    [
        ({}, "light"),
        ({"rebased": True}, "light"),
        ({"qa_evidence_check": True}, "evidence-check"),
        ({"update": {"merge": snapshots.HEAD}}, "update-check"),
        ({"rebase": {"retarget": True}}, "fix-check"),
        ({"break_glass": False}, "full"),
        ({"round_number": 2, "prior_findings": ({"id": "f-1"},)}, "fix-check"),
        ({"round_number": 2}, "full"),
    ],
)
def test_break_glass_mode_precedence(overrides, mode):
    facts = {"round_number": 1, **LARGE_REPAIR, **overrides}
    assert review_mode(facts)[0] == mode


def review_job(**changes):
    action, recipient, attempt, head, extra = snapshots.CASES["review"]
    return snapshots._job(action, recipient, attempt, head, {**extra, **LARGE_REPAIR, **changes})


@pytest.mark.parametrize(
    ("policy_value", "detail_value"),
    [(None, True), ("false", True), ("true", False), ("true", "true"), ("true", 1)],
)
def test_inactive_policy_or_unconfirmed_job_keeps_the_normal_lead(policy_value, detail_value):
    context, findings = parse_factory_context(policy(policy_value))
    assert context is not None, findings
    job = review_job(break_glass=detail_value)
    facts = facts_of(job, detail_of(job), context)
    assert facts["break_glass"] is False
    assert review_mode(facts)[0] == "full"
    normal = lead(facts)
    del facts["break_glass"]
    assert lead(facts) == normal
    assert "Break glass" not in "\n".join(normal.method)


def test_no_context_cannot_enable_break_glass():
    job = review_job()
    assert facts_of(job, detail_of(job), None)["break_glass"] is False


def test_opt_in_alone_does_not_mark_every_review_as_an_incident():
    context, findings = parse_factory_context(policy("true"))
    assert context is not None, findings
    job = snapshots._job(*snapshots.CASES["review"])
    assert facts_of(job, detail_of(job), context)["break_glass"] is False


@pytest.mark.parametrize("block_on", ["any-failure", "user-impact"])
def test_active_review_brief_audits_the_incident_and_keeps_high_risk(block_on):
    text = policy("true").replace("review:\n", f"review:\n  block_on: {block_on}\n")
    context, findings = parse_factory_context(text)
    assert context is not None, findings
    brief = render_brief(review_job(), bot="codex-bot", context=context, factory_root=snapshots.BOX_FACTORY_ROOT)
    assert "Mode: `light`" in brief
    assert "small low-risk" not in brief
    assert "Blocking bar" not in brief
    assert "risk=high" in brief
    assert "headless-review/SKILL.md" not in brief
    audit = next(line for line in brief.splitlines() if "Break glass" in line)
    for term in (
        "Keep CI green", "fix the incident", "security", "data loss",
        "hold.paths", "approve_rule", "secret scanning", "required checks",
    ):
        assert term in audit
    if block_on == "user-impact":
        assert "Tag non-critical debt `[follow-up]` for post-incident cleanup." in audit
        assert "The tag is one of `[blocking]`, `[follow-up]` or `[minor]`" in brief
    else:
        assert "Tag non-critical debt `[minor]`." in audit
        assert "[follow-up]" not in audit
        assert "The tag is one of `[blocking]` or `[minor]`" in brief


@pytest.mark.parametrize(
    ("block_on", "followup_from_round"),
    [("any-failure", None), ("any-failure", 1), ("any-failure", 2), ("user-impact", None)],
)
def test_break_glass_offers_follow_up_only_when_dispatcher_files_it(block_on, followup_from_round):
    context, findings = parse_factory_context(policy("true"))
    assert context is not None, findings
    config = replace(context.config, block_on=block_on, followup_from_round=followup_from_round)
    brief = render_brief(
        review_job(), bot="codex-bot", context=replace(context, config=config), factory_root=snapshots.BOX_FACTORY_ROOT
    )
    start = followup_start(config.followup_from_round, config.block_on)
    assert ("[follow-up]" in brief) == followups_active(start, 1)


def test_evidence_only_review_has_no_incident_audit():
    context, findings = parse_factory_context(policy("true"))
    assert context is not None, findings
    job = review_job(source="qa-evidence")
    method = "\n".join(lead(facts_of(job, detail_of(job), context)).method)
    assert "Mode: `evidence-check`" in method
    assert "Break glass" not in method
