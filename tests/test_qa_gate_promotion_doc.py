from __future__ import annotations

import re
from pathlib import Path

import pytest

from lib.factory_md import EXAMPLE_PATHS

ROOT = Path(__file__).resolve().parents[1]
QA_DOC = "docs/architecture/qa.md"


def promotion_section() -> str:
    text = (ROOT / QA_DOC).read_text(encoding="utf-8")
    start = text.index("\n## Promoting qa.gate from report to block\n")
    end = text.find("\n## ", start + 1)
    return " ".join(text[start : end if end != -1 else len(text)].split())


def test_the_spec_states_the_report_then_block_rule() -> None:
    rule = promotion_section()
    for fact in ("`gate: report`", "`gate: block`", "real-lane proof", "`kind=qa result=PASS`"):
        assert fact in rule, f"promotion rule is missing {fact}"


def test_a_stand_in_proof_does_not_count() -> None:
    rule = promotion_section()
    assert "A stand-in proof does not count" in rule
    for stand_in in ("standalone rehearsal", "test fake", "`qa-no-scenarios`", "`PARTIAL`"):
        assert stand_in in rule, f"stand-in list is missing {stand_in}"


def test_a_queued_live_pass_counts_whatever_verify_method_the_lane_uses() -> None:
    rule = promotion_section()
    assert "local rehearsal" not in rule
    assert "scratch-DB run" not in rule
    assert "dispatcher queued it" in rule
    assert "`verify-factory`" in rule and "scratch state" in rule
    assert "still counts" in rule


def test_the_lane_environment_is_the_configured_environment_or_default_image() -> None:
    rule = promotion_section()
    assert "image other than the one `qa.runners` names" not in rule
    assert "`environment`" in rule
    assert "default image" in rule


def test_the_flip_is_not_automatic_and_needs_max() -> None:
    rule = promotion_section()
    assert "The flip is not automatic" in rule
    assert "No dispatcher, poller or job changes `qa.gate`" in rule
    assert "`factory.md` edit" in rule
    assert "Max's own words" in rule


def test_the_default_bar_is_one_proof_and_three_clean_runs() -> None:
    rule = promotion_section()
    assert "one real-lane proof" in rule
    assert "three clean lane runs in a row" in rule
    assert "Max may set a different number" in rule
    assert "docs/plans/qa-phase3-product-rollout.md" in rule


@pytest.mark.parametrize("relative", EXAMPLE_PATHS)
def test_an_example_shows_report_before_block(relative: str) -> None:
    text = (ROOT / relative).read_text(encoding="utf-8")
    assert re.search(r"^#? *gate: (\w+)", text, re.MULTILINE)[1] == "report"
    assert "gate: block" in text
    assert text.index("gate: report") < text.index("gate: block")
    assert QA_DOC in text
