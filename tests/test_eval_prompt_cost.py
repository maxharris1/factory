import json
from dataclasses import asdict

import pytest

from lib.brief.common import fenced
from lib.eval_prompt_cost import measure_prompt
from lib.journeys import Journey, qa_plan
from tests.test_brief_review_evidence import brief as review_brief


def test_three_feeder_copies_count_two_extra_assertions():
    assertion = "The café receipt shows €5."
    criterion = f"qa(checkout): {assertion}"
    plan = qa_plan("verify-shop", "a" * 40, (Journey("checkout"),), [("ac-1", criterion)])
    source = f"## Acceptance criteria\n- [ ] {criterion}"
    feeder = "\n".join([
        "### Acceptance criteria", f"- {criterion}", *plan.render(), "### Ticket", fenced(source),
    ])
    brief = "## Ticket\n" + fenced(feeder, "ticket") + "\n"
    report = measure_prompt("build", brief)
    ticket = report.sections["ticket"]
    assert ticket.total_bytes == len(brief.encode())
    assert ticket.redundant_bytes == 2 * len(assertion.encode())
    assert ticket.unique_bytes == ticket.total_bytes - ticket.redundant_bytes
    assert ticket.repeat_method == "exact-line-or-criterion-text"
    assert report.rendered == ticket


def test_sections_count_repeats_in_render_order_and_keep_fenced_headings_as_data():
    parts = {
        "other": "# Factory job brief: review\n",
        "skill_references": "## Skills\n- /path/to/SKILL.md\n",
        "ticket": "## Ticket\n" + fenced("## Rules\nSave the note.", "ticket") + "\n",
        "plan": "## First plan\nSave the note.\nSave two notes.\n",
        "rules": "## Rules\nCheck the result.\n",
        "qa_evidence": "## Evidence\nSave the note.",
    }
    brief = "".join(parts.values())
    report = measure_prompt("review", brief)
    assert report.role == "review"
    assert report.rendered.total_bytes == len(brief.encode())
    assert report.rendered.redundant_bytes == 2 * len("Save the note.")
    for name, part in parts.items():
        section = report.sections[name]
        assert section.total_bytes == len(part.encode())
        assert section.redundant_bytes == (len("Save the note.") if name in ("plan", "qa_evidence") else 0)
        assert section.unique_bytes + section.redundant_bytes == section.total_bytes
        assert section.repeat_method == report.rendered.repeat_method


def test_review_evidence_step_is_separate_from_instructions_and_quoted_ticket():
    step = "2. QA report `9001` reported `PASS` at https://example.org/report. Read both.\r\n"
    ticket = "## Ticket\r\n" + fenced("Private\u2028text\n" + step, "ticket") + "\r\n"
    method = "## Method\r\n1. Assign owners.\r\n" + step + "3. Cite evidence.\r\n"
    report = measure_prompt("review", ticket + method)
    assert report.sections["ticket"].total_bytes == len(ticket.encode())
    assert report.sections["qa_evidence"].total_bytes == len(step.encode())
    assert report.sections["other"].total_bytes == len(method.encode()) - len(step.encode())


def test_provider_counts_and_rendered_estimate_stay_separate_without_raw_text():
    brief = "## Ticket\nPrivate ticket body\n## Private heading\nMore private text"
    usage = {"tokens_in": 230, "tokens_cached": 190, "tokens_out": 31, "tokens_unknown": 0}
    report = measure_prompt("plan", brief, usage=usage)
    assert asdict(report.provider) == {"tokens_in": 230, "tokens_cached": 190, "tokens_out": 31}
    assert report.estimated_tokens == 17
    assert report.estimate_method == "ceil(utf8_bytes/4)"
    assert "private" not in json.dumps(asdict(report)).lower()


@pytest.mark.parametrize("usage", [
    None,
    {},
    {"tokens_unknown": 0},
    {"tokens_in": 0, "tokens_cached": 0, "tokens_out": 0, "tokens_unknown": None},
    {"tokens_in": 300, "tokens_unknown": 1},
])
def test_missing_usage_stays_unknown_even_with_an_estimate(usage):
    report = measure_prompt("qa", "## QA evidence\nPassed.", usage=usage)
    assert report.provider is None
    assert report.estimated_tokens > 0
    assert report.sections["qa_evidence"].total_bytes == report.rendered.total_bytes


def test_measured_zero_and_missing_counters_are_distinct():
    report = measure_prompt("build", "", usage={"tokens_unknown": 0, "tokens_in": 0})
    assert asdict(report.provider) == {"tokens_in": 0, "tokens_cached": None, "tokens_out": None}


def test_review_checkbox_and_numbered_criterion_count_one_extra_copy():
    criterion = "Retain café after reload."
    control = "Keep the draft list."
    text = review_brief(
        "review",
        brief_text=f"- {control}\n{control}\n\n## Acceptance criteria\n- [ ] {criterion}\n- [ ] Show the saved count.\n",
        evidence={"criteria": {"criteria": [{"id": "ac-1", "text": criterion}]}, "findings": None, "ci": None},
    )
    report = measure_prompt("review", text)
    ticket = report.sections["ticket"]
    assert f"- [ ] {criterion}" in text and f"ac-1: {criterion}" in text
    assert ticket.redundant_bytes == len(criterion.encode())
    assert ticket.unique_bytes == ticket.total_bytes - ticket.redundant_bytes
    assert report.rendered.redundant_bytes == ticket.redundant_bytes
    assert report.rendered.total_bytes == len(text.encode())
