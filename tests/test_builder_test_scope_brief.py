"""Builder briefs run only the touched tests plus a smoke set and never wait on the full suite (#238)."""

from __future__ import annotations

import pytest

from lib.brief import render_brief
from lib.brief.build import PROOF_EXAMPLE
from tests.regenerate_brief_snapshots import PROOF, render_snapshot
from tests.test_brief import job

SCOPE = (
    "CI runs the full suite and is the gate: a red CI comes back to you "
    "as a fix job. Print mode stops background tasks after your last turn, and unpushed work is lost."
)
NEVER_FULL_SUITE = "Never poll, watch or wait on GitHub Actions or any other CI from inside this job."
FOREGROUND = "in the foreground; never"
BUILDER_KINDS = ["build", "fix", "ci-fix", "merge-only", "resume", "retry"]


def sections(kind: str) -> list[str]:
    variants = render_snapshot(kind).split("===== ")[1:]
    assert len(variants) == 2
    return [v.split("## Method\n", 1)[1].split("\n## ", 1)[0] for v in variants]


@pytest.mark.parametrize("kind", BUILDER_KINDS)
def test_builder_briefs_scope_tests_to_touched_files_and_never_wait_on_the_suite(kind: str) -> None:
    for section in sections(kind):
        lines = section.splitlines()
        assert SCOPE in lines
        assert (NEVER_FULL_SUITE in lines) is (kind == "merge-only")
        assert section.count("in the foreground") == 1
        assert section.count("wait on") == (kind == "merge-only")
        step = next(line for line in lines if FOREGROUND in line)
        assert step.startswith(("3. ", "4. ")) and "in the background or in chunks" in step
        assert "however long they take" not in section


def test_build_step_names_the_scope() -> None:
    for section in sections("build"):
        assert (
            "3. Run only the tests for the files you touched plus a short smoke set, in the foreground; "
            "never the whole suite, in the background or in chunks. "
            "Before `ready`, run the router's \"Before ready\" steps."
        ) in section.splitlines()


@pytest.mark.parametrize("kind", ["fix", "ci-fix"])
def test_fix_step_names_the_scope(kind: str) -> None:
    for section in sections(kind):
        assert "3. Run the tests." not in section
        step = next(line for line in section.splitlines() if line.startswith("3. "))
        assert "the tests for the files you touched, plus a short smoke set" in step
        assert "in the foreground; never the whole suite, in the background or in chunks." in step
        assert "Then run the router's \"Before ready\" steps." in step


@pytest.mark.parametrize("kind", ["plan", "review"])
def test_plan_and_review_briefs_carry_neither_line(kind: str) -> None:
    for section in sections(kind):
        assert SCOPE not in section
        assert NEVER_FULL_SUITE not in section


def _proof(kind: str, **extra: object) -> str:
    detail = {"gitBranchName": "factory/issue-42", "proof": PROOF, **extra}
    text = render_brief(
        job(kind, "claude", **detail), bot="claude-bot", context=None, factory_root="/home/claude-bot/factory"
    )
    return text.split("## Proof\n", 1)[1].split("\n## Job\n", 1)[0]


@pytest.mark.parametrize(
    ("ticket_type", "baseline"),
    [
        ("bug-fix", "the reproduction that fails before your change"),
        ("feature", "the behavior before your change"),
        (None, "the behavior before your change"),
        ("perf-issue", "the baseline measurement before your change"),
    ],
)
def test_build_proof_leads_with_baseline_delta_and_open_risks(ticket_type: str | None, baseline: str) -> None:
    proof = _proof("build", **({"ticket_type": ticket_type} if ticket_type else {}))
    assert (
        "The ready names the pushed head and each criterion's test or command with its output. "
        f"It leads with {baseline}, the observed delta after it and each risk you leave unresolved."
    ) in proof


def test_design_build_inspects_the_binding_reference_and_states_gaps() -> None:
    brief = "**Brief for #42**\n\n### Design reference\n- https://claude.ai/public/artifacts/x\n\n### Ticket\n"
    assert "binding design reference" not in _proof("build")
    proof = _proof("build", brief_text=brief)
    assert (
        "Open the binding design reference under `### Design reference`, compare your result with it, "
        "and name each gap in the ready."
    ) in proof


@pytest.mark.parametrize("kind", ["build", "fix"])
def test_proof_keeps_ids_and_runnable_checks_without_summary_or_ci_polling(kind: str) -> None:
    fix = {"instruction": "https://github.com/owner/repo/pull/42#issuecomment-7", "round": "2/3"}
    proof = _proof(kind, **(fix if kind == "fix" else {}))
    assert "- ac-1 (review)" in proof and PROOF_EXAMPLE in proof
    assert (
        "Give each entry the smallest check that decides it: a runnable command and its output, "
        "or `unverified` where the shape below allows. Do not restate the ticket or wait on CI."
    ) in proof
