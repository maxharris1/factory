import ast
import http.client
import json
import os
import re
import socket
import sqlite3
import subprocess
import urllib.request
from dataclasses import fields, replace
from pathlib import Path
from typing import get_args

import pytest
import yaml

from lib import cli
from lib.factory_md import EXAMPLE_PATHS, FactoryConfig, FactoryRouting
from lib.handoff import labels_for, parse_comment
from lib.orchestrate import (
    HELD_INTENTS,
    QUESTION_CLASSES,
    RECOMMENDED_NEXT,
    REQUEST_ORIGINS,
    STOP_ACTIONS,
    STOP_TRIGGERS,
    STOPS,
    ClassifiedQuestion,
    FitChoice,
    GoBlocked,
    HeldIntent,
    OrchestrateError,
    QuestionClass,
    QuestionError,
    ReadResult,
    RequestOrigin,
    RouteDecision,
    RouteError,
    RouteRequest,
    StopActionDecision,
    StopActionKind,
    StopError,
    StopKind,
    StopLedger,
    StopReport,
    TicketFlow,
    answers_comment,
    assert_cross_family,
    brief_comment,
    choose_route,
    decide_stop_action,
    go_comment,
    job_for_file_count,
    read_factory,
    route_from_fit,
    stuck_comment,
)
from lib.schema import AUT0_REPO

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "factory" / "orchestrator" / "SKILL.md"
PROJECTS = tuple(
    relative for relative in EXAMPLE_PATHS if relative.endswith("/factory.md")
)


def write_factory(directory: Path, data: dict, body: str = "") -> Path:
    path = directory / "factory.md"
    raw = yaml.safe_dump(data, sort_keys=False)
    path.write_text(f"---\n{raw}---\n{body}", encoding="utf-8")
    return path


def request_for(
    relative: str,
    *,
    risk: str = "low",
    urgent: bool = False,
    summary: str = "Update the docs.",
    likely_files: tuple[str, ...] = ("README.md",),
    scope_changed: bool = False,
) -> RouteRequest:
    result = read_factory(ROOT / relative)
    assert result.project is not None and result.stop is None
    return RouteRequest(
        config=result.project.config,
        risk=risk,
        urgent=urgent,
        summary=summary,
        likely_files=likely_files,
        scope_changed=scope_changed,
    )


def test_read_factory_accepts_examples_and_their_prose() -> None:
    assert len(PROJECTS) == 3
    for relative in PROJECTS:
        result = read_factory(ROOT / relative)
        assert result.stop is None
        assert result.project is not None
        assert result.project.warnings == ()
        assert result.project.review
        assert result.project.ship_notes
        assert result.project.context
    aut0 = read_factory(ROOT / "examples/aut0/factory.md").project
    assert aut0 is not None
    assert aut0.config.tickets == "linear"
    assert aut0.config.ship == "handoff"


def test_invalid_factory_md_is_refused_once(tmp_path: Path) -> None:
    path = write_factory(tmp_path, {"base_branch": "main"})
    result = read_factory(path)
    assert result.project is None
    assert result.stop is not None
    assert result.stop.stop == "refused"
    assert "missing required field" in result.stop.evidence
    assert result.stop.next_step == RECOMMENDED_NEXT["refused"]
    ledger = StopLedger()
    report = ledger.report("owner/repo#1", result.stop)
    assert "**Evidence**" in report
    assert "**Next step**" in report
    assert result.stop.evidence in report
    with pytest.raises(StopError, match="already reported"):
        ledger.report("owner/repo#1", result.stop)
    blocked = StopReport("blocked", "unparsed header", RECOMMENDED_NEXT["blocked"])
    assert ledger.report("owner/repo#1", blocked)


def test_literals_match_runtime_tuples() -> None:
    assert get_args(QuestionClass) == QUESTION_CLASSES
    assert get_args(StopKind) == STOPS


def test_read_result_needs_exactly_one_of_project_or_stop(tmp_path: Path) -> None:
    project = read_factory(ROOT / PROJECTS[0]).project
    assert project is not None
    stop = read_factory(write_factory(tmp_path, {"base_branch": "main"})).stop
    assert stop is not None
    for project_or_none, stop_or_none in ((None, None), (project, stop)):
        with pytest.raises(OrchestrateError, match="exactly one of project or stop"):
            ReadResult(project=project_or_none, stop=stop_or_none)
    accepted = ReadResult.of_project(project)
    assert (accepted.project, accepted.stop, accepted.is_stop) == (project, None, False)
    refused = ReadResult.of_stop(stop)
    assert (refused.project, refused.stop, refused.is_stop) == (None, stop, True)


def test_unknown_model_warns_and_does_not_refuse(tmp_path: Path) -> None:
    path = write_factory(
        tmp_path,
        {
            "base_branch": "main",
            "tickets": "github",
            "builder": {"harness": "claude", "model": "mystery-x"},
            "reviewer": {"harness": "codex"},
            "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
            "ship": "merge",
            "skills": [],
        },
    )
    result = read_factory(path)
    assert result.stop is None
    assert result.project is not None
    assert result.project.warnings
    assert "mystery-x" in result.project.warnings[0]


def test_read_factory_opens_only_factory_md(tmp_path: Path) -> None:
    for name in (".env", "auth.json", ".runner", "token"):
        path = tmp_path / name
        with pytest.raises(Exception, match="factory.md"):
            read_factory(path)
        assert not path.exists()


def test_brief_has_the_five_parts_and_round_trips() -> None:
    text = brief_comment(
        risk="high",
        goal="Ship the skill.",
        acceptance_criteria=("The brief names the risk.", "CI is green."),
        likely_files=("grok/orchestrate-project/SKILL.md", "lib/orchestrate.py"),
        done_evidence="pytest passes",
    )
    parsed = parse_comment(text)
    assert parsed.as_dict() == {
        "kind": "brief",
        "from": "grok-bot",
        "role": "orchestrator",
        "risk": "high",
    }
    for heading in (
        "**Goal**",
        "**Acceptance criteria**",
        "**Likely files**",
        "**Risk**",
        "**Done-evidence**",
    ):
        assert heading in parsed.body
    assert "\nhigh\n" in parsed.body
    assert labels_for(parsed, tickets="github", repo="maxharris1/Cleffy") == (
        "orch:risk/high",
    )
    assert labels_for(parsed, tickets="github", repo=AUT0_REPO) == ()
    assert labels_for(parsed, tickets="linear", repo=AUT0_REPO) == ()
    with pytest.raises(Exception, match="low or high"):
        brief_comment(
            risk="medium",
            goal="x",
            acceptance_criteria=("y",),
            likely_files=(),
            done_evidence="z",
        )


def test_questions_step_classifies_and_records_defaults() -> None:
    flow = TicketFlow()
    text = flow.post_questions(
        "Max wants the skill on the spec path.",
        (
            ClassifiedQuestion("Which files does the brief list?", "observable"),
            ClassifiedQuestion(
                "Keep the round cap.",
                "default-able",
                default="low 1, high 3",
            ),
            ClassifiedQuestion("Should this ship to production?", "product"),
        ),
    )
    parsed = parse_comment(text)
    assert parsed.as_dict()["kind"] == "questions"
    assert parsed.as_dict()["state"] == "waiting-max"
    assert "[observable] Which files does the brief list?" in parsed.body
    assert "[default-able] Keep the round cap." in parsed.body
    assert "Default: low 1, high 3" in parsed.body
    assert "[product] Should this ship to production?" in parsed.body
    assert labels_for(parsed, tickets="linear", repo=AUT0_REPO) == ()
    with pytest.raises(QuestionError, match="recorded default"):
        ClassifiedQuestion("Pick a timeout.", "default-able")
    with pytest.raises(QuestionError, match="observable, default-able, or product"):
        ClassifiedQuestion("Pick a timeout.", "technical")
    with pytest.raises(QuestionError, match="questions step already ran"):
        flow.post_questions("Again.", ())


def test_product_questions_are_answered_one_at_a_time_before_go() -> None:
    request = request_for("examples/cleffy/factory.md")
    decision = choose_route(request)
    flow = TicketFlow()
    with pytest.raises(GoBlocked, match="questions step has not run"):
        flow.post_go(decision, "none")
    flow.post_questions(
        "Two product calls.",
        (
            ClassifiedQuestion("Ship to production?", "product"),
            ClassifiedQuestion("Which color?", "product"),
            ClassifiedQuestion("Use the existing helper.", "default-able", default="yes"),
        ),
    )
    with pytest.raises(GoBlocked, match="product questions are open"):
        flow.post_go(decision, "none")
    with pytest.raises(QuestionError, match="open product question first"):
        flow.post_answer("Which color?", "blue")
    first = parse_comment(flow.post_answer("Ship to production?", "No."))
    assert first.as_dict()["kind"] == "answers"
    assert "**Answer**\nNo." in first.body
    with pytest.raises(GoBlocked, match="product questions are open"):
        flow.post_go(decision, "none")
    flow.post_answer("Which color?", "blue")
    go = parse_comment(flow.post_go(decision, request.config.verify))
    assert go.as_dict()["kind"] == "go"
    assert go.as_dict()["builder"] == "claude"
    assert go.as_dict()["state"] == "building"
    assert go.as_dict()["risk"] == "low"
    with pytest.raises(GoBlocked, match="already posted"):
        flow.post_go(decision, "none")


def test_go_is_allowed_when_no_product_question_is_open() -> None:
    request = request_for("examples/cleffy/factory.md")
    decision = choose_route(request)
    flow = TicketFlow()
    text = flow.post_questions(
        "Nothing for Max to decide.",
        (
            ClassifiedQuestion("The empty state is visible.", "observable"),
            ClassifiedQuestion("Keep the helper.", "default-able", default="keep it"),
        ),
    )
    parsed = parse_comment(text)
    assert "state" not in parsed.as_dict()
    assert parsed.body.endswith("**Questions**\n- [observable] The empty state is visible.\n- [default-able] Keep the helper.\n  Default: keep it\n")
    go = parse_comment(flow.post_go(decision, "none"))
    assert go.as_dict()["kind"] == "go"
    empty = TicketFlow()
    none = parse_comment(empty.post_questions("Restated.", ()))
    assert "**Questions**\nNone." in none.body
    assert "state" not in none.as_dict()
    assert parse_comment(empty.post_go(decision, "none")).as_dict()["kind"] == "go"


def test_choose_route_uses_route_job_and_keeps_a_cross_family_reviewer() -> None:
    for relative in PROJECTS:
        request = request_for(relative)
        decision = choose_route(request)
        assert decision.builder_harness == request.config.builder_harness
        assert decision.builder_model == request.config.builder_model
        assert decision.reviewer_harness == request.config.reviewer_harness
        assert decision.reviewer_model == request.config.reviewer_model
        assert decision.builder_family != decision.reviewer_family
        assert decision.job == "build"
        assert decision.file_count == 1
        assert decision.urgent is False
    urgent = choose_route(request_for("examples/tracy/factory.md", urgent=True))
    plain = choose_route(request_for("examples/tracy/factory.md"))
    assert urgent.builder_harness == plain.builder_harness
    assert urgent.reviewer_harness == plain.reviewer_harness
    assert urgent.urgent is True


def test_choose_route_falls_back_when_built_by_matches_reviewer_family() -> None:
    base = request_for("examples/cleffy/factory.md", likely_files=("a", "b", "c", "d"))
    request = replace(base, built_by=("codex", None))
    decision = choose_route(request)
    assert decision.builder_harness == "codex"
    assert decision.reviewer_harness == "claude"
    assert decision.builder_family == "openai"
    assert decision.reviewer_family == "anthropic"
    assert decision.job == "plan"
    assert decision.file_count == 4
    assert decision.reviewer_fallback is True
    assert decision.builder_fallback is False
    assert decision.builder_using_reserve is False
    assert decision.reviewer_using_reserve is False
    body = parse_comment(_go_after_questions(decision, "none")).body
    assert body.endswith(
        "**Routing**\n"
        "Reviewer is a fallback from factory.md's reviewer.\n"
        "The dispatcher runs the pair this go names.\n"
    )
    plain = choose_route(base)
    assert (
        plain.builder_using_reserve,
        plain.reviewer_using_reserve,
        plain.builder_fallback,
        plain.reviewer_fallback,
    ) == (False, False, False, False)
    assert "**Routing**" not in parse_comment(_go_after_questions(plain, "none")).body


def test_choose_route_refuses_unknown_built_by() -> None:
    base = request_for("examples/cleffy/factory.md")
    with pytest.raises(RouteError, match="built_by harness"):
        choose_route(replace(base, built_by=("grok", None)))
    with pytest.raises(RouteError, match="built_by family not established"):
        choose_route(replace(base, built_by=("cursor", None)))


def test_same_family_reviewer_is_refused() -> None:
    request = request_for("examples/cleffy/factory.md")
    with pytest.raises(RouteError, match="same-family"):
        route_from_fit(request, FitChoice("claude", None, "claude", None))
    with pytest.raises(RouteError, match="not established"):
        route_from_fit(request, FitChoice("cursor", None, "codex", None))
    with pytest.raises(RouteError, match="contradicts"):
        route_from_fit(request, FitChoice("claude", "gpt-5", "codex", None))
    for changes, message in (
        (
            {"builder_harness": "codex", "reviewer_harness": "codex"},
            "^same-family reviewer: builder family 'openai' and "
            "reviewer family 'openai'$",
        ),
        (
            {"builder_harness": "cursor", "builder_model": None},
            "^same-family reviewer: builder family not established",
        ),
        (
            {"builder_harness": "claude", "builder_model": "gpt-5"},
            "^builder model hint 'gpt-5' contradicts claude harness$",
        ),
    ):
        config = replace(request.config, **changes)
        with pytest.raises(RouteError, match=message):
            choose_route(replace(request, config=config))
    families = assert_cross_family("cursor", "claude-opus", "codex", None)
    assert families == ("anthropic", "openai")


def test_choose_route_takes_the_builder_that_built() -> None:
    request = replace(
        request_for("examples/cleffy/factory.md"), built_by=("cursor", "gpt-5")
    )
    decision = choose_route(request)
    assert decision.built_by == ("cursor", "gpt-5")
    assert (decision.builder_harness, decision.builder_model) == ("cursor", "gpt-5")
    assert decision.builder_family == "openai"
    assert decision.reviewer_harness == "claude"
    assert decision.reviewer_family == "anthropic"
    assert choose_route(request_for("examples/cleffy/factory.md")).built_by is None


def test_go_comment_rechecks_family_and_job() -> None:
    decision = choose_route(request_for("examples/cleffy/factory.md"))
    assert parse_comment(go_comment(decision, "none")).as_dict()["kind"] == "go"
    for changes, message in (
        (
            {"reviewer_harness": "claude", "reviewer_family": "anthropic"},
            "same-family reviewer",
        ),
        ({"builder_family": "openai"}, "builder family"),
        ({"reviewer_harness": "grok"}, "reviewer harness"),
        ({"file_count": 4}, "job 'build' does not match"),
        ({"scope_changed": True}, "job 'build' does not match"),
    ):
        with pytest.raises(RouteError, match=message):
            go_comment(replace(decision, **changes), "none")


def test_route_request_refuses_a_string_for_likely_files() -> None:
    base = request_for("examples/cleffy/factory.md")
    with pytest.raises(RouteError, match="likely_files"):
        RouteRequest(
            config=base.config,
            risk="low",
            urgent=False,
            summary="Docs.",
            likely_files="README.md",  # type: ignore[arg-type]
        )


def test_multi_line_answer_round_trips() -> None:
    flow = TicketFlow()
    flow.post_questions("One call.", (ClassifiedQuestion("Ship it?", "product"),))
    text = flow.post_answer("Ship it?", "  Yes, on Friday.\nNot before QA signs off.  ")
    parsed = parse_comment(text)
    assert parsed.as_dict() == {"kind": "answers", "from": "grok-bot", "role": "orchestrator"}
    assert parsed.body == (
        "**Question**\nShip it?\n\n"
        "**Answer**\nYes, on Friday.\nNot before QA signs off.\n"
    )
    assert flow.questions[0].answer == "Yes, on Friday.\nNot before QA signs off."
    with pytest.raises(QuestionError, match="question text"):
        ClassifiedQuestion("Ship\nit?", "product")
    with pytest.raises(QuestionError, match="answer"):
        answers_comment("Ship it?", "  \n ")
    with pytest.raises(QuestionError, match="question text"):
        answers_comment("Ship\nit?", "Yes.")


def test_plan_starts_over_three_files_or_when_scope_changes() -> None:
    assert job_for_file_count(3) == "build"
    assert job_for_file_count(4) == "plan"
    assert job_for_file_count(1, scope_changed=True) == "plan"
    request = request_for(
        "examples/aut0/factory.md",
        likely_files=("a", "b", "c", "d"),
        scope_changed=False,
    )
    decision = choose_route(request)
    go = parse_comment(_go_after_questions(decision, request.config.verify))
    assert go.as_dict()["state"] == "planning"
    assert go.as_dict()["builder"] == "claude"
    assert go.body == (
        "**Job**\nplan\n\n"
        "**Builder**\nclaude\n\n"
        "**Builder model**\nnone\n\n"
        "**Reviewer**\ncodex\n\n"
        "**Reviewer model**\nnone\n\n"
        "**Verify**\nverify-aut0\n\n"
        "**Files**\n4\n"
    )
    assert labels_for(go, tickets="github", repo="maxharris1/Cleffy") == (
        "orch:state/planning",
        "orch:risk/low",
        "orch:builder/claude",
    )
    assert labels_for(go, tickets="linear", repo=AUT0_REPO) == ()
    assert labels_for(go, tickets="github", repo=AUT0_REPO) == ()


def _go_after_questions(decision: RouteDecision, verify: str) -> str:
    flow = TicketFlow()
    flow.post_questions("Restated.", ())
    return flow.post_go(decision, verify)


def test_each_stop_is_one_report_with_evidence_and_a_next_step() -> None:
    assert tuple(RECOMMENDED_NEXT) == STOPS
    ledger = StopLedger()
    for stop in STOPS:
        report = StopReport(stop, f"evidence for {stop}", RECOMMENDED_NEXT[stop])
        text = ledger.report("issue-7", report)
        assert f"**Stop**\n{stop}\n" in text
        assert f"**Evidence**\nevidence for {stop}\n" in text
        assert f"**Next step**\n{RECOMMENDED_NEXT[stop]}\n" in text
        with pytest.raises(StopError, match="already reported"):
            ledger.report("issue-7", report)
    stuck = StopReport("stuck", "no heartbeat", RECOMMENDED_NEXT["stuck"])
    parsed = parse_comment(stuck_comment(stuck))
    assert parsed.as_dict() == {
        "kind": "stuck",
        "from": "grok-bot",
        "role": "orchestrator",
        "state": "stuck",
    }
    assert "**Evidence**\nno heartbeat\n" in parsed.body
    with pytest.raises(StopError, match="only for stop stuck"):
        stuck_comment(StopReport("blocked", "no", RECOMMENDED_NEXT["blocked"]))
    with pytest.raises(StopError, match="unknown stop"):
        StopReport("paused", "evidence", "wait")


def test_skill_matches_the_interface() -> None:
    text = SKILL.read_text(encoding="utf-8")
    for phrase in (
        "factory.md",
        "**Goal**",
        "**Acceptance criteria**",
        "**Likely files**",
        "**Risk**",
        "**Done-evidence**",
        "observable",
        "default-able",
        "product",
        "one at a time",
        "orch:go",
        "cross-family",
        "evidence",
        "recommended next step",
        "base branch",
        "claude",
        "codex",
        "cursor-agent",
        ".env",
        "auth.json",
        ".runner",
        "GH_TOKEN",
        "projects[].factory_ref",
        "`project.config.base_branch` is not `factory_ref`, refuse",
        "`scope_changed=True`",
        "`job=plan`",
        "a trusted `grok-bot` `kind=go` with the same `state`",
    ):
        assert phrase in text
    assert "set `scope_changed` on any later" not in text
    assert "choose_fit" not in text
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "lib.usage.route_job" not in readme
    assert "choose_fit" not in readme
    source = (ROOT / "lib" / "orchestrate.py").read_text(encoding="utf-8")
    assert "choose_fit" not in source
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None:
                modules.add(node.module)
    assert modules <= {
        "__future__",
        "re",
        "collections.abc",
        "dataclasses",
        "pathlib",
        "typing",
        "lib.config_home",
        "lib.factory_md",
        "lib.handoff",
        "lib.load",
        "lib.orch_yml",
        "lib.role_router",
        "lib.schema",
        "markdown_it",
        "markdown_it.rules_inline",
        "markdown_it.rules_inline.state_inline",
    }


def _named_fields(text: str, label: str) -> tuple[str, ...]:
    prefix = f"{label} fields: "
    line = next(item for item in text.splitlines() if item.startswith(prefix))
    return tuple(re.findall(r"`([A-Za-z0-9_]+)`", line))


def test_only_central_routing_skips_refused_harnesses() -> None:
    base = request_for("examples/cleffy/factory.md")
    legacy = replace(
        base,
        config=replace(base.config, routing=None, reviewer_harness="gemini", reviewer_model=None),
    )
    decision = choose_route(legacy, refused_harnesses=("gemini",))
    assert decision.reviewer_harness == "gemini"
    assert "reviewer=gemini" in _go_after_questions(decision, "none")


def test_skill_limits_refusal_claims_to_central_routing() -> None:
    text = SKILL.read_text(encoding="utf-8")
    routing = re.search(r"^## Routing.*?(?=^## )", text, re.M | re.S).group(0)
    claims = [s for s in re.split(r"(?<=\.)\s+", routing) if "refuse" in s]
    assert all("`routing`" in claim for claim in claims), claims


def test_skill_distinguishes_central_routing_pool_from_legacy_schema_order() -> None:
    loaded = read_factory(ROOT / "examples" / "cleffy" / "factory.md")
    assert loaded.project is not None
    c = loaded.project.config
    cfg = replace(
        c,
        routing=FactoryRouting(slots={"review": (("gemini", None, None), ("claude", None, None))}),
    )
    assert (
        choose_route(
            RouteRequest(cfg, "low", False, "re-review", ("x",), built_by=("codex", None)),
            refused_harnesses=(),
        ).reviewer_harness
        == "gemini"
    )
    assert (
        choose_route(
            RouteRequest(replace(c, routing=None), "low", False, "re-review", ("x",), built_by=("codex", None)),
            refused_harnesses=(),
        ).reviewer_harness
        == "claude"
    )

    text = SKILL.read_text(encoding="utf-8")
    all_sentences = re.split(r"(?<=[.!?])\s+", " ".join(text.split()))
    schema_sentences = [s for s in all_sentences if "schema order" in s.casefold()]
    assert schema_sentences
    assert all("legacy" in s.casefold() for s in schema_sentences), schema_sentences

    for heading in ("Interface", "Routing and go"):
        match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
        assert match is not None, heading
        section_text = " ".join(match.group(1).split())
        for phrase in ("`routing`", "pool", "`routing.slots`", "`config/routing.yml`", "refused", "`built_by`"):
            assert phrase in section_text, f"{heading} missing {phrase!r}"


def test_stop_action_types_and_as_dict() -> None:
    assert get_args(StopActionKind) == STOP_ACTIONS
    assert STOP_ACTIONS == ("retry", "go", "replan", "escalate")
    decision = decide_stop_action(
        stop="stuck",
        tickets="github",
        trusted_senders=("grok-bot",),
    )
    assert isinstance(decision, StopActionDecision)
    assert decision.as_dict() == {
        "action": "retry",
        "command": "orch retry",
        "sender": "grok-bot",
        "visible": False,
        "reason": decision.reason,
    }
    assert decision.reason


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (dict(stop="stuck", tickets="github", trusted_senders=("grok-bot",)), ("retry", "orch retry", "grok-bot", False)),
        (dict(stop="stuck", tickets="github", github_app_enabled=True, trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="stuck", tickets="github", github_app_enabled=True, trusted_senders=("Grok-Bot",), approver_senders=("grok-bot",)), ("retry", "orch retry", "Grok-Bot", False)),
        (dict(stop="stuck", tickets="github", github_app_enabled=True, trusted_senders=("MaxHarris1", "factory-app[bot]"), approver_senders=("maxharris1", "factory-app[bot]"), max_senders=("maxharris1",)), ("replan", None, None, False)),
        (dict(stop="stuck", tickets="github", trusted_senders=("MaxHarris1", "grok-bot"), max_senders=("maxharris1",)), ("retry", "orch retry", "grok-bot", False)),
        (dict(stop="stuck", tickets="linear", github_app_enabled=True, trusted_senders=("linear:grok",)), ("retry", "kind=retry", "linear:grok", True)),
        (dict(stop="stuck", tickets="github", trusted_senders=("grok-bot",), approver_senders=("maxharris1",), max_senders=("maxharris1",)), ("replan", None, None, False)),
        (dict(stop="blocked", tickets="github", trusted_senders=("grok-bot",)), ("go", "kind=go", "grok-bot", False)),
        (dict(stop="stuck", tickets="linear", trusted_senders=("linear:grok",), approver_senders=("linear:max",), max_senders=("linear:max",)), ("replan", None, None, False)),
        (dict(stop="stuck", tickets="linear", trusted_senders=("linear:max", "linear:grok"), approver_senders=("linear:grok",)), ("retry", "kind=retry", "linear:grok", True)),
        (dict(stop="stuck", tickets="linear", trusted_senders=("linear:max",), max_senders=("linear:max",)), ("replan", None, None, False)),
        (dict(stop="stuck", tickets="linear", trusted_senders=("linear:Max",), max_senders=("linear:max",)), ("retry", "kind=retry", "linear:Max", True)),
        (dict(stop="blocked", tickets="github", github_app_enabled=True, approver_senders=("factory-approver",)), ("go", "/go", "factory-approver", False)),
        (dict(stop="blocked", tickets="github", github_app_enabled=False, approver_senders=("MaxHarris1", "factory-app[bot]", "Factory-App[BOT]"), max_senders=("maxharris1",), trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="blocked", tickets="github", github_app_enabled=True, approver_senders=("MaxHarris1", "factory-app[bot]", "Factory-App[BOT]"), max_senders=("maxharris1",), trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="repeat-block", repeat_for="factory", tickets="github", github_app_enabled=False, approver_senders=("MaxHarris1", "factory-app[bot]"), max_senders=("maxharris1",), trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="repeat-block", repeat_for="factory", tickets="github", github_app_enabled=True, approver_senders=("MaxHarris1", "factory-app[bot]"), max_senders=("maxharris1",), trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="repeat-block", repeat_for="factory", tickets="github", approver_senders=("factory-approver",)), ("go", "/go", "factory-approver", False)),
        (dict(stop="blocked", tickets="linear", trusted_senders=("linear:max", "linear:grok"), approver_senders=("linear:max", "linear:grok"), max_senders=("linear:max",)), ("go", "kind=go", "linear:grok", True)),
        (dict(stop="blocked", tickets="linear", trusted_senders=("linear:grok",), approver_senders=("linear:Grok",)), ("replan", None, None, False)),
        (dict(stop="repeat-block", repeat_for="factory", tickets="linear", trusted_senders=("linear:grok",)), ("replan", None, None, False)),
        (dict(stop="repeat-block", repeat_for="max", tickets="github", retries=5, approver_senders=("factory-approver",), trusted_senders=("grok-bot",)), ("escalate", None, None, False)),
        (dict(stop="repeat-block", repeat_for="max", tickets="linear", trusted_senders=("linear:grok",), approver_senders=("linear:grok",)), ("escalate", None, None, False)),
        (dict(stop="capped", tickets="github", survived_replan=True, approver_senders=("factory-approver",)), ("escalate", None, None, False)),
        (dict(stop="capped", tickets="github", approver_senders=("factory-approver",), trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="blocked", tickets="github", adds_round=True, approver_senders=("factory-approver",)), ("replan", None, None, False)),
        (dict(stop="stuck", tickets="github", retries=1, trusted_senders=("grok-bot",)), ("retry", "orch retry", "grok-bot", False)),
        (dict(stop="stuck", tickets="github", retries=2, trusted_senders=("grok-bot",)), ("replan", None, None, False)),
        (dict(stop="blocked", tickets="github", retries=1, max_retries=1, approver_senders=("factory-approver",)), ("replan", None, None, False)),
    ],
)
def test_decide_stop_action_matrix(
    kwargs: dict[str, object],
    expected: tuple[str, str | None, str | None, bool],
) -> None:
    decision = decide_stop_action(**kwargs)
    assert (decision.action, decision.command, decision.sender, decision.visible) == expected
    assert decision.reason.strip() != ""


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(stop="refused", tickets="github"),
        dict(stop="stuck", tickets="jira"),
        dict(stop="repeat-block", tickets="github"),
        dict(stop="repeat-block", tickets="github", repeat_for="other"),
        dict(stop="blocked", tickets="github", repeat_for="factory"),
        dict(stop="stuck", tickets="github", retries=-1),
        dict(stop="stuck", tickets="github", max_retries=-1),
        dict(stop="stuck", tickets="github", retries=True),
        dict(stop="stuck", tickets="github", max_retries=False),
        dict(stop="stuck", tickets="github", github_app_enabled="yes"),
        dict(stop="stuck", tickets="github", adds_round=1),
        dict(stop="stuck", tickets="github", survived_replan=0),
        dict(stop="stuck", tickets="github", trusted_senders="grok-bot"),
        dict(stop="stuck", tickets="github", approver_senders="grok-bot"),
        dict(stop="stuck", tickets="github", max_senders="maxharris1"),
        dict(stop="stuck", tickets="github", trusted_senders=(123,)),
    ],
)
def test_decide_stop_action_rejects_invalid_inputs(kwargs: dict[str, object]) -> None:
    with pytest.raises(OrchestrateError):
        decide_stop_action(**kwargs)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--stop", "stuck", "--tickets", "github", "--trusted-sender", "grok-bot"], ("retry", "orch retry", "grok-bot", False)),
        (["--stop", "blocked", "--tickets", "github", "--approver-sender", "MaxHarris1", "--approver-sender", "factory-app[bot]", "--max-sender", "maxharris1", "--trusted-sender", "grok-bot"], ("replan", None, None, False)),
        (["--stop", "blocked", "--tickets", "github", "--github-app-enabled", "--approver-sender", "MaxHarris1", "--approver-sender", "factory-app[bot]", "--max-sender", "maxharris1", "--trusted-sender", "grok-bot"], ("replan", None, None, False)),
        (["--stop", "blocked", "--tickets", "linear", "--trusted-sender", "linear:grok", "--approver-sender", "linear:grok"], ("go", "kind=go", "linear:grok", True)),
        (["--stop", "repeat-block", "--repeat-for", "max", "--tickets", "github"], ("escalate", None, None, False)),
        (["--stop", "stuck", "--tickets", "github", "--retries", "2", "--trusted-sender", "grok-bot"], ("replan", None, None, False)),
        (["--stop", "blocked", "--tickets", "github", "--adds-round", "--approver-sender", "factory-approver"], ("replan", None, None, False)),
        (["--stop", "capped", "--tickets", "github", "--survived-replan"], ("escalate", None, None, False)),
    ],
)
def test_cli_orchestrator_stop_action_outputs_json_without_db(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected: tuple[str, str | None, str | None, bool],
) -> None:
    missing_dir = tmp_path / "no-such-db-dir"
    monkeypatch.setenv("ORCH_DB", str(missing_dir / "orch.db"))
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("stop-action must not open SQLite")),
    )
    rc = cli.main(["orchestrator", "stop-action", *argv])
    out = capsys.readouterr()
    assert rc == 0
    assert out.err == ""
    assert not missing_dir.exists()
    payload = json.loads(out.out)
    assert (payload["action"], payload["command"], payload["sender"], payload["visible"]) == expected
    assert isinstance(payload["reason"], str) and payload["reason"]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--stop", "stuck"],
        ["--stop", "bogus", "--tickets", "github"],
        ["--stop", "repeat-block", "--tickets", "github"],
        ["--stop", "stuck", "--tickets", "github", "--retries", "-1"],
        ["--stop", "stuck", "--tickets", "github", "--retries", "abc"],
        ["--stop", "stuck", "--tickets", "github", "--unknown-flag"],
    ],
)
def test_cli_orchestrator_stop_action_rejects_invalid_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)
    rc = cli.main(["orchestrator", "stop-action", *argv])
    out = capsys.readouterr()
    assert rc == 2
    assert out.out == ""
    assert "orch orchestrator stop-action:" in out.err


def test_cli_orchestrator_help_mentions_stop_action(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["orchestrator", "--help"]) == 0
    assert "stop-action" in capsys.readouterr().out
    assert cli.main(["--help"]) == 0
    assert "orchestrator stop-action" in capsys.readouterr().out


HELD_HEAD = "a" * 40
OTHER_HEAD = "b" * 40
PRIVATE_SENTINEL = "SYNTHETIC-PRIVATE-NOTE-9f8e7d"
RELAYED_TEXT = (
    f"Relayed from factory-approver (from=grok-bot): please investigate {PRIVATE_SENTINEL}? "
    "Should we /ok this head?"
)


def test_decide_stop_action_awaiting_ok_intent_and_auth() -> None:
    assert "awaiting-ok" in STOP_TRIGGERS
    assert get_args(HeldIntent) == HELD_INTENTS
    assert HELD_INTENTS == ("request-changes", "approve", "overrule")
    assert get_args(RequestOrigin) == REQUEST_ORIGINS
    assert REQUEST_ORIGINS == ("factory", "relayed-factory", "owner", "ambiguous")

    gh_app_go = decide_stop_action(
        stop="awaiting-ok", tickets="github", github_app_enabled=True,
        approver_senders=("MaxHarris1", "factory-app[bot]", "factory-approver"),
        max_senders=("maxharris1",), held_intent="request-changes",
        request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD.upper(),
    )
    assert (gh_app_go.action, gh_app_go.command, gh_app_go.sender, gh_app_go.visible) == (
        "go", "kind=go", "factory-approver", False,
    )

    gh_legacy_go = decide_stop_action(
        stop="awaiting-ok", tickets="github", github_app_enabled=False,
        trusted_senders=("MaxHarris1", "grok-bot"),
        max_senders=("maxharris1",), held_intent="request-changes",
        request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD,
    )
    assert (gh_legacy_go.action, gh_legacy_go.command, gh_legacy_go.sender, gh_legacy_go.visible) == (
        "go", "kind=go", "grok-bot", False,
    )

    for app_on in (False, True):
        lin_go = decide_stop_action(
            stop="awaiting-ok", tickets="linear", github_app_enabled=app_on,
            trusted_senders=("linear:max", "linear:grok"), max_senders=("linear:max",),
            held_intent="request-changes", request_origin="factory",
            held_head=HELD_HEAD, target_head=HELD_HEAD,
        )
        assert (lin_go.action, lin_go.command, lin_go.sender, lin_go.visible) == (
            "go", "kind=go", "linear:grok", True,
        )

    for tickets, trusted, approvers, sender in (
        ("github", ("grok-bot",), ("factory-approver",), "factory-approver"),
        ("github", ("grok-bot",), ("maxharris1",), None),
        ("linear", ("linear:grok", "linear:lead"), ("linear:lead",), "linear:lead"),
        ("linear", ("linear:grok",), ("linear:max",), None),
    ):
        listed = decide_stop_action(
            stop="awaiting-ok", tickets=tickets, trusted_senders=trusted, approver_senders=approvers,
            max_senders=("maxharris1", "linear:max"), held_intent="request-changes",
            request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD,
        )
        assert (listed.action, listed.sender) == ("escalate" if sender is None else "go", sender)

    for intent in (None, "approve", "overrule"):
        for origin in (None, "factory", "relayed-factory", "owner", "ambiguous"):
            decision = decide_stop_action(
                stop="awaiting-ok", tickets="github", github_app_enabled=True,
                approver_senders=("factory-approver",), trusted_senders=("grok-bot",),
                held_intent=intent, request_origin=origin,
                held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT,
            )
            assert (decision.action, decision.command, decision.sender, decision.visible) == (
                "escalate", None, None, False,
            )
            assert PRIVATE_SENTINEL not in decision.reason


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(stop="stuck", tickets="github", held_intent="request-changes"),
        dict(stop="blocked", tickets="github", request_origin="factory"),
        dict(stop="capped", tickets="github", held_head=HELD_HEAD),
        dict(stop="stuck", tickets="github", target_head=HELD_HEAD),
        dict(stop="stuck", tickets="github", request_text=RELAYED_TEXT),
        dict(stop="awaiting-ok", tickets="github", held_intent=PRIVATE_SENTINEL),
        dict(stop="awaiting-ok", tickets="github", request_origin=PRIVATE_SENTINEL),
        dict(stop="awaiting-ok", tickets="github", held_head=f"bad-{PRIVATE_SENTINEL}"),
        dict(stop="awaiting-ok", tickets="github", target_head="abc123"),
        dict(stop="awaiting-ok", tickets="github", held_head=123),
        dict(stop="awaiting-ok", tickets="github", request_text=123),
    ],
)
def test_decide_stop_action_awaiting_ok_rejects_invalid_inputs_without_leak(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(OrchestrateError) as excinfo:
        decide_stop_action(**kwargs)
    assert PRIVATE_SENTINEL not in str(excinfo.value)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, approver_senders=("MaxHarris1", "factory-app[bot]", "factory-approver"), max_senders=("maxharris1",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("go", "kind=go", "factory-approver", False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=False, trusted_senders=("MaxHarris1", "grok-bot"), max_senders=("maxharris1",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("go", "kind=go", "grok-bot", False)),
        (dict(stop="awaiting-ok", tickets="linear", github_app_enabled=True, trusted_senders=("linear:max", "linear:grok"), max_senders=("linear:max",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("go", "kind=go", "linear:grok", True)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, approver_senders=("MaxHarris1", "factory-app[bot]"), trusted_senders=("grok-bot",), max_senders=("maxharris1",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=False, trusted_senders=("MaxHarris1",), max_senders=("maxharris1",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", github_app_enabled=False, trusted_senders=("linear:max",), max_senders=("linear:max",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", trusted_senders=("linear:Max",), max_senders=("linear:max",), held_intent="request-changes", request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("go", "kind=go", "linear:Max", True)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="ambiguous", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", trusted_senders=("linear:grok",), held_intent="request-changes", request_origin=None, held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="factory", held_head=HELD_HEAD, target_head=OTHER_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", trusted_senders=("linear:grok",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=None, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, retries=5, adds_round=True, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="owner", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", retries=5, trusted_senders=("linear:grok",), held_intent="request-changes", request_origin="owner", held_head=HELD_HEAD, target_head=OTHER_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", retries=5, adds_round=True, approver_senders=("factory-approver",), held_intent="approve", request_origin="owner", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, retries=1, max_retries=2, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("go", "kind=go", "factory-approver", False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, retries=2, max_retries=2, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="relayed-factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("replan", None, None, False)),
        (dict(stop="awaiting-ok", tickets="linear", adds_round=True, trusted_senders=("linear:grok",), held_intent="request-changes", request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("replan", None, None, False)),
        (dict(stop="awaiting-ok", tickets="github", github_app_enabled=True, survived_replan=True, approver_senders=("factory-approver",), held_intent="request-changes", request_origin="factory", held_head=HELD_HEAD, target_head=HELD_HEAD, request_text=RELAYED_TEXT), ("escalate", None, None, False)),
    ],
)
def test_decide_stop_action_awaiting_ok_attribution_and_redaction(
    kwargs: dict[str, object],
    expected: tuple[str, str | None, str | None, bool],
) -> None:
    decision = decide_stop_action(**kwargs)
    assert (decision.action, decision.command, decision.sender, decision.visible) == expected
    assert decision.reason.strip() != ""
    assert PRIVATE_SENTINEL not in decision.reason
    if kwargs.get("request_origin") == "relayed-factory" and decision.action == "go":
        assert "not owner words" in decision.reason.casefold()


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (
            [
                "--stop", "awaiting-ok", "--tickets", "github", "--github-app-enabled",
                "--approver-sender", "MaxHarris1", "--approver-sender", "factory-app[bot]",
                "--approver-sender", "factory-approver", "--max-sender", "maxharris1",
                "--held-intent", "request-changes", "--request-origin", "relayed-factory",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
                "--request-text", RELAYED_TEXT,
            ],
            ("go", "kind=go", "factory-approver", False),
        ),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "linear",
                "--trusted-sender", "linear:max", "--trusted-sender", "linear:grok",
                "--max-sender", "linear:max",
                "--held-intent", "request-changes", "--request-origin", "relayed-factory",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
                "--request-text", RELAYED_TEXT,
            ],
            ("go", "kind=go", "linear:grok", True),
        ),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "github",
                "--held-intent", "request-changes", "--request-origin", "ambiguous",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
                "--request-text", RELAYED_TEXT,
            ],
            ("escalate", None, None, False),
        ),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "github", "--github-app-enabled",
                "--approver-sender", "factory-approver",
                "--held-intent", "request-changes", "--request-origin", "factory",
                "--held-head", HELD_HEAD, "--target-head", OTHER_HEAD,
                "--request-text", RELAYED_TEXT,
            ],
            ("escalate", None, None, False),
        ),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "github",
                "--held-intent", "approve", "--request-origin", "owner",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
                "--request-text", RELAYED_TEXT,
            ],
            ("escalate", None, None, False),
        ),
        (
            ["--stop", "awaiting-ok", "--tickets", "linear", "--request-text", RELAYED_TEXT],
            ("escalate", None, None, False),
        ),
    ],
)
def test_cli_orchestrator_stop_action_awaiting_ok_no_private_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected: tuple[str, str | None, str | None, bool],
) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)
    rc = cli.main(["orchestrator", "stop-action", *argv])
    out = capsys.readouterr()
    assert rc == 0
    assert out.err == ""
    assert PRIVATE_SENTINEL not in out.out
    payload = json.loads(out.out)
    assert set(payload) == {"action", "command", "sender", "visible", "reason"}
    assert (payload["action"], payload["command"], payload["sender"], payload["visible"]) == expected


@pytest.mark.parametrize(
    "argv",
    [
        ["--stop", "awaiting-ok", "--tickets", "github", "--held-intent", PRIVATE_SENTINEL],
        ["--stop", "awaiting-ok", "--tickets", "github", "--request-origin", PRIVATE_SENTINEL],
        ["--stop", "awaiting-ok", "--tickets", "github", "--held-head", PRIVATE_SENTINEL],
        ["--stop", "awaiting-ok", "--tickets", "github", "--target-head", PRIVATE_SENTINEL],
        ["--stop", "stuck", "--tickets", "github", "--request-text", PRIVATE_SENTINEL],
    ],
)
def test_cli_orchestrator_stop_action_awaiting_ok_invalid_flags_no_private_leak(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    monkeypatch.delenv("ORCH_DB", raising=False)
    rc = cli.main(["orchestrator", "stop-action", *argv])
    out = capsys.readouterr()
    assert rc == 2
    assert out.out == ""
    assert "orch orchestrator stop-action:" in out.err
    assert PRIVATE_SENTINEL not in out.err


def test_stop_action_matrix_and_awaiting_ok_have_no_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def forbid(name: str):
        def _fail(*_args, **_kwargs):
            raise AssertionError(f"stop-action must not call {name}")

        return _fail

    missing_dir = tmp_path / "no-side-effects"
    monkeypatch.setenv("ORCH_DB", str(missing_dir / "orch.db"))
    monkeypatch.setattr(sqlite3, "connect", forbid("sqlite3.connect"))
    monkeypatch.setattr(subprocess, "run", forbid("subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", forbid("subprocess.Popen"))
    monkeypatch.setattr(os, "system", forbid("os.system"))
    monkeypatch.setattr(socket, "create_connection", forbid("socket.create_connection"))
    monkeypatch.setattr(socket.socket, "connect", forbid("socket.socket.connect"))
    monkeypatch.setattr(urllib.request, "urlopen", forbid("urllib.request.urlopen"))
    monkeypatch.setattr(http.client.HTTPConnection, "request", forbid("HTTPConnection.request"))
    monkeypatch.setattr(http.client.HTTPSConnection, "request", forbid("HTTPSConnection.request"))

    cli_cases = [
        (["--stop", "stuck", "--tickets", "github", "--trusted-sender", "grok-bot"], "retry"),
        (["--stop", "blocked", "--tickets", "github", "--approver-sender", "factory-approver"], "go"),
        (["--stop", "repeat-block", "--repeat-for", "factory", "--tickets", "linear", "--trusted-sender", "linear:grok", "--approver-sender", "linear:grok"], "go"),
        (["--stop", "capped", "--tickets", "github"], "replan"),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "github", "--github-app-enabled",
                "--approver-sender", "factory-approver",
                "--held-intent", "request-changes", "--request-origin", "relayed-factory",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
            ],
            "go",
        ),
        (
            [
                "--stop", "awaiting-ok", "--tickets", "linear",
                "--held-intent", "approve", "--request-origin", "owner",
                "--held-head", HELD_HEAD, "--target-head", HELD_HEAD,
            ],
            "escalate",
        ),
    ]
    for argv, expected_action in cli_cases:
        assert cli.main(["orchestrator", "stop-action", *argv]) == 0
        out = capsys.readouterr()
        assert out.err == ""
        assert json.loads(out.out)["action"] == expected_action

    assert not missing_dir.exists()
    assert list(tmp_path.iterdir()) == []


def test_skill_documents_held_pr_preflight_example_and_lifecycle() -> None:
    text = SKILL.read_text(encoding="utf-8")
    wakes_lines = text.split("\n## Wakes\n", 1)[1].split("\n## ", 1)[0].splitlines()
    awaiting_row = next(line for line in wakes_lines if line.startswith("| `awaiting-ok` |"))
    assert "Stalled ticket" in awaiting_row

    stalled = " ".join(text.split("\n## Stalled ticket\n", 1)[1].split("\n## ", 1)[0].split())
    for phrase in (
        "--stop awaiting-ok",
        "--held-intent",
        "--request-origin",
        "--held-head",
        "--target-head",
        "relayed-factory",
        "factory-attributed",
        "superseded-hold-changes",
        "ship_holds",
        "temporary absence of the old approval record",
        "fresh review and verification",
        "new `awaiting-ok` hold",
    ):
        assert phrase in stalled, f"Stalled ticket missing {phrase!r}"
