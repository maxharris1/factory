"""`orch check-ticket --handoffs`: the handoffs a draft generates (#4925, P00-12)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from lib import proof
from lib.commands.config import _check_ticket
from lib.factory_md import CONTEXT_LIMIT, parse_factory_context
from lib.feeder.template import BODY_LIMIT, IntakeIssue, _brief, _go, parse_intake
from lib.followups import SplitPart, split_issue
from lib.journeys import Journey, QaPlan

FACTORY = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "handoff",
    "skills": [],
    "qa": {
        "enabled": True,
        "gate": "block",
        "runners": ["claude-cloud"],
        "claude_cloud": {"environment": "qa-app"},
        "profile": "none",
        "verify": "verify-app",
        "paths": ["web/**"],
        "lanes": 1,
        "lane": {"boot": "python3 -m http.server 8787", "base_url": "http://127.0.0.1:8787/"},
    },
}
PROSE = "## Context\n- PRs target `main`.\n"

OPS_DRAFT = """\
Risk: low
Plan first: no
Depends on: none
Touches: lib/poller.py

## Acceptance criteria
- The poller logs one line per skipped repository.
- ops: Restart the poller on the box after merge.

## Out of scope
- Dashboard changes.
"""

DESIGN_DRAFT = """\
Risk: low
Plan first: no
Depends on: none
Touches: web/board.tsx
Features: existing-flow
Design ref: docs/design/board.md, docs/design/gone.md, https://www.figma.com/file/abc/Board

## Goal
Redraw the board header.

## Design
Header matches the mock.

## Acceptance criteria
- The header component renders the repo name.
- qa: The board header shows the repo name beside the logo.

## Out of scope
- Mobile layout.
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _factory_text(prose: str = PROSE) -> str:
    return f"---\n{yaml.safe_dump(FACTORY, sort_keys=False)}---\n{prose}"


def _seed(tmp_path: Path, *, prose: str = PROSE) -> tuple[Path, Path, str]:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main")
    _git(checkout, "config", "user.name", "Test")
    _git(checkout, "config", "user.email", "test@example.com")
    (checkout / "factory.md").write_text(_factory_text(prose), encoding="utf-8")
    features = checkout / "skills" / "verify-app" / "features"
    features.mkdir(parents=True)
    (features.parent / "SKILL.md").write_text("# Verify\n", encoding="utf-8")
    (features / "README.md").write_text("# Features\n", encoding="utf-8")
    (features / "existing-flow.md").write_text("# existing-flow\n", encoding="utf-8")
    (checkout / "docs" / "design").mkdir(parents=True)
    (checkout / "docs" / "design" / "board.md").write_text("# Board\n", encoding="utf-8")
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-m", "seed")
    orch = tmp_path / "orch.yml"
    orch.write_text(
        yaml.safe_dump({"poll_seconds": 30, "projects": [{"repo": "acme/app", "factory_ref": "main"}]}),
        encoding="utf-8",
    )
    return checkout, orch, _git(checkout, "rev-parse", "HEAD")


def _run(capsys: pytest.CaptureFixture[str], tmp_path: Path, draft: str, *args: str) -> tuple[int, str]:
    path = tmp_path / "draft.md"
    path.write_text(draft, encoding="utf-8")
    code = _check_ticket(["--repo", "acme/app", "--draft", str(path), "--handoffs", *args])
    return code, capsys.readouterr().out


def _feature_draft() -> tuple[str, str]:
    title, body = split_issue(
        "4925",
        "https://github.com/acme/app/issues/4925#issuecomment-1",
        "1",
        1,
        SplitPart(
            title="Show the board filter",
            scope="Add a filter to the board.",
            criteria=(
                "The filter state persists in the URL.",
                "qa(existing-flow): Typing in the filter narrows the board to matching tickets.",
            ),
            depends=(),
            estimate=60,
        ),
        "low",
        (),
        (Journey("existing-flow"),),
    )
    return title, body


def test_dry_run_against_seeded_settings_shows_sections_owners_and_lane_pass_tests(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    checkout, orch, sha = _seed(tmp_path)
    title, body = _feature_draft()

    code, out = _run(capsys, tmp_path, body, "--title", title, "--orch", str(orch), "--checkout", str(checkout))

    assert code == 0, out
    assert "handoffs: rendered" in out
    assert (
        "feeder_sections: Acceptance criteria, QA journeys, QA criteria, Ticket, factory.md (from `main`)"
        in out
    )
    assert "review_owners (2):\n  - ac-1 [review]\n  - ac-2 [qa: existing-flow]" in out
    assert f"qa_base: {sha}" in out
    assert (
        "lane_pass_tests (1):\n"
        "  - qa-1 (ac-2) [regression]: Typing in the filter narrows the board to matching tickets."
    ) in out
    assert "handoff_clipped (0): none" in out


def test_missing_design_references_and_clipping_are_visible(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    checkout, orch, _sha = _seed(tmp_path, prose=PROSE + "x" * (CONTEXT_LIMIT + 10))
    long_body = DESIGN_DRAFT + "\n## Notes\n" + "y" * BODY_LIMIT + "\n"

    code, out = _run(capsys, tmp_path, long_body, "--orch", str(orch), "--checkout", str(checkout))

    assert code == 1, out
    assert "[body-clipped]" in out
    assert (
        "design_refs (3):\n"
        "  - docs/design/board.md: found\n"
        "  - docs/design/gone.md: missing\n"
        "  - https://www.figma.com/file/abc/Board: url"
    ) in out
    assert "handoff_clipped (2):" in out
    assert f"  - brief: ticket body cut at {BODY_LIMIT} characters" in out
    assert f"  - brief: factory.md prose cut at {CONTEXT_LIMIT} characters" in out


def test_design_ticket_without_a_design_ref_is_flagged(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    checkout, orch, _sha = _seed(tmp_path)
    draft = DESIGN_DRAFT.replace(
        "Design ref: docs/design/board.md, docs/design/gone.md, https://www.figma.com/file/abc/Board\n", ""
    )

    code, out = _run(capsys, tmp_path, draft, "--orch", str(orch), "--checkout", str(checkout))

    assert code == 0, out
    assert "design_refs (0): none (the ticket has a Design section but no Design ref line)" in out


@pytest.mark.parametrize("kind", ["ops", "feature", "design"])
def test_preview_matches_the_real_renderer_on_shared_fields(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, kind: str
) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(_factory_text(), encoding="utf-8")
    features = tmp_path / "features"
    features.mkdir()
    (features / "existing-flow.md").write_text("# existing-flow\n", encoding="utf-8")
    title, body = {
        "ops": ("Log skipped repositories", OPS_DRAFT),
        "feature": _feature_draft(),
        "design": ("Redraw the board header", DESIGN_DRAFT),
    }[kind]

    code, out = _run(
        capsys, tmp_path, body, "--title", title, "--factory", str(factory_path),
        "--features-dir", str(features), "--json",
    )

    assert code == 0, out
    payload = json.loads(out)
    handoffs = payload["handoffs"]
    context, _ = parse_factory_context(_factory_text(), strict=False)
    assert context is not None
    template = parse_intake(body, ())
    issue = IntakeIssue(
        repo="acme/app", tracker="github", key="draft", title=title, body=body,
        labels=(), created_at=0.0, applied_by=None,
    )
    qa = None
    if template.journeys:
        from lib.evidence.criteria import numbered
        from lib.journeys import qa_plan

        qa = qa_plan("verify-app", "0" * 40, template.journeys, ((c.id, c.text) for c in numbered(body)))
    expected_brief = _brief(
        issue, context, number=0, branch="factory/issue-draft", base="main",
        risk=payload["risk"], state=payload["start_state"], visible=False, template=template,
        qa=qa, plan_mode=payload["plan_mode"], touches=tuple(payload["paths"]),
    )
    assert handoffs["brief"] == expected_brief
    assert handoffs["go"] == _go(issue, state=payload["start_state"], risk=payload["risk"], number=0, visible=False)
    assert handoffs["review_owners"] == proof.to_detail(proof.required(expected_brief, body))
    assert [(o["id"], o["kind"]) for o in handoffs["review_owners"]] == [
        (c["id"], c["owner"]) for c in payload["criteria"] if c["owner"] != "operator"
    ]
    assert handoffs["design_refs"] == [
        {"ref": ref, "status": "url" if ref.startswith("https://") else "unchecked"}
        for ref in payload["design_refs"]
    ]
    if kind == "ops":
        assert "Ops step (operator action, not the builder's)" in handoffs["feeder_sections"]
        assert handoffs["lane_pass_tests"] == []


def test_output_excludes_signed_links_and_private_payloads(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(_factory_text(), encoding="utf-8")
    signed = (
        "https://bucket.s3.amazonaws.com/shot.png"
        "?X-Amz-Signature=deadbeefcafe&X-Amz-Credential=AKIAABCDEFGHIJKLMNOP"
    )
    token = "ghp_" + "a" * 36
    draft = OPS_DRAFT.replace(
        "## Out of scope",
        f"## Notes\nScreenshot: {signed}\nOld token {token} was rotated.\n\n## Out of scope",
    )

    for extra in ((), ("--json",)):
        code, out = _run(capsys, tmp_path, draft, "--factory", str(factory_path), *extra)
        assert code == 0, out
        assert "deadbeefcafe" not in out
        assert "AKIAABCDEFGHIJKLMNOP" not in out
        assert token not in out
        assert "https://bucket.s3.amazonaws.com/shot.png" in out


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_signed_links_are_scrubbed_from_preflight_fields_too(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, extra: tuple[str, ...]
) -> None:
    checkout, orch, _sha = _seed(tmp_path)
    draft = DESIGN_DRAFT.replace(
        "https://www.figma.com/file/abc/Board", "https://example.org/art.png?X-Amz-Signature=CANARY_VALUE"
    )

    code, out = _run(capsys, tmp_path, draft, "--orch", str(orch), "--checkout", str(checkout), *extra)

    assert code == 0, out
    assert "CANARY_VALUE" not in out
    assert "https://example.org/art.png?[redacted]" in out


@pytest.mark.parametrize("extra", [(), ("--json",)])
def test_markdown_link_to_a_local_port_keeps_its_delimiters(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, extra: tuple[str, ...]
) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(_factory_text(), encoding="utf-8")
    draft = OPS_DRAFT + "\n## Notes\nOpen [preview](http://localhost:8787) to check, or http://localhost:99999.\n"

    code, out = _run(capsys, tmp_path, draft, "--factory", str(factory_path), *extra)

    assert code == 0, out
    assert "Open [preview](http://localhost:8787) to check" in out


@pytest.mark.parametrize("extra", [(), ("--json",)])
@pytest.mark.parametrize(
    "pass_test",
    [
        "Open `http://localhost:8787` and verify that typing in the filter narrows the board.",
        "Open http://[::1]:8787/board and verify that typing in the filter narrows the board.",
        "Open http://LocalHost:8787/board and verify that typing in the filter narrows the board.",
    ],
)
def test_unsigned_url_in_a_lane_pass_test_matches_the_renderer(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, extra: tuple[str, ...], pass_test: str
) -> None:
    checkout, orch, _sha = _seed(tmp_path)
    title, body = _feature_draft()
    body = body.replace("Typing in the filter narrows the board to matching tickets.", pass_test)
    assert pass_test in body

    code, out = _run(
        capsys, tmp_path, body, "--title", title, "--orch", str(orch), "--checkout", str(checkout), *extra
    )

    assert code == 0, out
    if extra:
        handoffs = json.loads(out)["handoffs"]
        assert pass_test in handoffs["brief"]
        assert [lane["pass_test"] for lane in handoffs["lane_pass_tests"]] == [pass_test]
    else:
        assert f"  - qa-1 (ac-2) [regression]: {pass_test}" in out
        assert "[redacted" not in out


def test_trusted_qa_base_survives_the_scrub(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    checkout, orch, sha = _seed(tmp_path)
    title, body = _feature_draft()

    code, out = _run(
        capsys, tmp_path, body, "--title", title, "--orch", str(orch), "--checkout", str(checkout), "--json"
    )

    assert code == 0, out
    handoffs = json.loads(out)["handoffs"]
    assert handoffs["qa_base"] == sha
    plan = QaPlan.parse(handoffs["brief"])
    assert plan is not None
    assert plan.base_sha == sha


def test_refused_intake_renders_no_handoffs(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    factory_path = tmp_path / "factory.md"
    factory_path.write_text(_factory_text(), encoding="utf-8")
    draft = OPS_DRAFT.replace("- The poller logs one line per skipped repository.\n", "")

    code, out = _run(capsys, tmp_path, draft, "--factory", str(factory_path))

    assert code == 1
    assert "handoffs: none (the feeder refuses this draft at intake, so it posts no brief)" in out
