import copy
import re
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path

import pytest
import yaml

from lib import factory_md
from lib.factory_md import (
    CheckCommand,
    EXAMPLE_PATHS,
    FactoryConfig,
    QaAllocation,
    QaConfig,
    QaEvidence,
    QaLane,
    QaLanePrerequisites,
    QaMix,
    QaRunner,
    family_findings,
    is_repo_glob,
    load_factory_md,
    parse_factory_context,
    parse_factory_md,
    resolved_family,
    trust_front_matter_changed,
    validate_qa_prerequisites,
)
from lib.schema import AUT0_REPO, HARNESSES
from tests.cli_support import run_orch

ROOT = Path(__file__).resolve().parents[1]

VALID = {
    "base_branch": "main",
    "tickets": "github",
    "builder": {"harness": "claude"},
    "reviewer": {"harness": "codex"},
    "review": {"rounds": {"low": 1, "high": 3}, "verify": "none"},
    "ship": "merge",
    "skills": [],
}


def write_factory(directory: Path, data: dict) -> Path:
    path = directory / "factory.md"
    raw = yaml.safe_dump(data, sort_keys=False)
    path.write_text(f"---\n{raw}---\n", encoding="utf-8")
    return path


def without(path: str) -> dict:
    data = copy.deepcopy(VALID)
    cursor = data
    parts = path.split(".")
    for part in parts[:-1]:
        cursor = cursor[part]
    del cursor[parts[-1]]
    return data


def messages(path: Path) -> list[str]:
    _config, findings = load_factory_md(path)
    return [finding.message for finding in findings]


@pytest.mark.parametrize("relative", EXAMPLE_PATHS)
def test_examples_pass(relative: str) -> None:
    config, findings = load_factory_md(ROOT / relative)
    assert findings == []
    assert config is not None


def test_examples_match_the_spec_choices() -> None:
    aut0, aut0_findings = load_factory_md(ROOT / "examples/aut0/factory.md")
    cleffy, cleffy_findings = load_factory_md(ROOT / "examples/cleffy/factory.md")
    tracy, tracy_findings = load_factory_md(ROOT / "examples/tracy/factory.md")
    assert aut0_findings == [] and cleffy_findings == [] and tracy_findings == []
    assert aut0 is not None and cleffy is not None and tracy is not None

    assert aut0.base_branch == "dev"
    assert aut0.tickets == "linear"
    assert aut0.ship == "handoff"
    assert aut0.verify == "verify-aut0"
    assert aut0.skills == ("nsa-process", "aut0-review", "verify-aut0")
    assert aut0.github_issues is False
    assert aut0.github_labels is False

    assert cleffy.base_branch == "dev"
    assert cleffy.tickets == "github"
    assert cleffy.ship == "merge"
    assert cleffy.verify == "none"
    assert cleffy.rounds_low == 1
    assert cleffy.rounds_high == 3
    cleffy_text = (ROOT / "examples/cleffy/factory.md").read_text(encoding="utf-8")
    for phrase in (
        "migrations",
        "RLS",
        "Edge Functions",
        "supabase/",
        "Stripe",
        "tracking pixels",
        "public-domain",
        "Start free",
        "ui-check",
        "Max's merge",
    ):
        assert phrase in cleffy_text

    assert tracy.base_branch == "main"
    assert tracy.tickets == "github"
    assert tracy.ship == "after:tracy-site"
    assert tracy.verify == "none"
    assert tracy.rounds_low == 1
    assert tracy.rounds_high == 3
    tracy_text = (ROOT / "examples/tracy/factory.md").read_text(encoding="utf-8")
    for phrase in (
        "Vercel",
        "previews",
        "fast-forwarded",
        "no force-push",
        "no merge commit",
        "lint, typecheck and build",
        "Never ship",
        "CLAUDE.md",
        "on the box",
        "ok head=<sha>",
    ):
        assert phrase in tracy_text






@pytest.mark.parametrize(
    ("remove", "message"),
    [
        ("base_branch", "missing required field 'base_branch'"),
        ("tickets", "missing required field 'tickets'"),
        ("builder", "missing required field 'builder.harness'"),
        ("builder.harness", "missing required field 'builder.harness'"),
        ("reviewer", "missing required field 'reviewer.harness'"),
        ("reviewer.harness", "missing required field 'reviewer.harness'"),
        ("review", "missing required field 'review.rounds.low'"),
        ("review.rounds", "missing required field 'review.rounds.low'"),
        ("review.rounds.low", "missing required field 'review.rounds.low'"),
        ("review.rounds.high", "missing required field 'review.rounds.high'"),
        ("review.verify", "missing required field 'review.verify'"),
        ("ship", "missing required field 'ship'"),
        ("skills", "missing required field 'skills'"),
    ],
)
def test_missing_required_field(tmp_path: Path, remove: str, message: str) -> None:
    path = write_factory(tmp_path, without(remove))
    config, findings = load_factory_md(path)
    assert config is None
    assert message in messages(path)
    assert any(finding.severity == "error" for finding in findings)


def _actors(
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
) -> dict:
    data = copy.deepcopy(VALID)
    data["builder"] = {"harness": builder_harness}
    if builder_model is not None:
        data["builder"]["model"] = builder_model
    data["reviewer"] = {"harness": reviewer_harness}
    if reviewer_model is not None:
        data["reviewer"]["model"] = reviewer_model
    return data


@pytest.mark.parametrize("harness", HARNESSES)
def test_same_family_reviewer_is_refused(tmp_path: Path, harness: str) -> None:
    data = copy.deepcopy(VALID)
    data["builder"]["harness"] = harness
    data["reviewer"]["harness"] = harness
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    found = [finding.message for finding in findings]
    if harness == "cursor":
        assert found == [
            "same-family reviewer: builder family not established: "
            "give a claude*/sonnet*/opus*/haiku*/gpt*/codex*/o<n>/gemini*/grok* model hint",
            "same-family reviewer: reviewer family not established: "
            "give a claude*/sonnet*/opus*/haiku*/gpt*/codex*/o<n>/gemini*/grok* model hint",
        ]
        return
    family = {"claude": "anthropic", "codex": "openai", "gemini": "google"}[harness]
    assert found == [
        "same-family reviewer: "
        f"builder family {family!r} and reviewer family {family!r}"
    ]


@pytest.mark.parametrize(
    ("builder_harness", "builder_model", "reviewer_harness", "reviewer_model"),
    [
        ("claude", "claude-sonnet", "cursor", "claude-sonnet"),
        ("claude", None, "cursor", "claude-opus"),
        ("codex", None, "cursor", "gpt-6-astra"),
        ("codex", "codex-mini", "cursor", "codex-mini"),
        ("cursor", "claude-sonnet", "claude", None),
        ("cursor", "claude-sonnet", "claude", "claude-haiku"),
    ],
)
def test_cursor_hint_in_the_same_family_is_refused(
    tmp_path: Path,
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
) -> None:
    data = _actors(builder_harness, builder_model, reviewer_harness, reviewer_model)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    family = "openai" if builder_harness == "codex" else "anthropic"
    assert [finding.message for finding in findings] == [
        "same-family reviewer: "
        f"builder family {family!r} and reviewer family {family!r}"
    ]


@pytest.mark.parametrize(
    "hint",
    [
        "xsonnet",
        "magnum-opus",
        "opusmt",
        "haikus",
        "claudette",
        "opus-mt-en-de",
        "codexes",
        "gpt-j",
        "gpt-neo-2.7b",
        "o3x",
    ],
)
def test_family_word_needs_a_boundary(tmp_path: Path, hint: str) -> None:
    data = _actors("claude", None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        "reviewer family not established" in finding.message for finding in findings
    )
    assert not any("reviewer family 'anthropic'" in f.message for f in findings)


@pytest.mark.parametrize(
    ("hint", "family"),
    [
        ("claude", "anthropic"),
        ("opus", "anthropic"),
        ("claude-3.5", "anthropic"),
        ("sonnet:latest", "anthropic"),
        ("haiku_4", "anthropic"),
        ("gpt5", "openai"),
        ("gpt-4o", "openai"),
        ("codex-mini", "openai"),
        ("o3", "openai"),
        ("o4-mini", "openai"),
    ],
)
def test_family_word_with_a_boundary_resolves(
    tmp_path: Path, hint: str, family: str
) -> None:
    other = "codex" if family == "anthropic" else "claude"
    data = _actors(other, None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None


def test_cursor_reviewer_with_another_family_is_accepted(tmp_path: Path) -> None:
    data = _actors("claude", "claude-sonnet", "cursor", "gpt-6-astra")
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None
    assert findings == []
    assert config.reviewer_harness == "cursor"
    assert config.reviewer_model == "gpt-6-astra"


@pytest.mark.parametrize(
    ("builder_harness", "builder_model", "reviewer_harness", "reviewer_model"),
    [
        ("cursor", None, "cursor", None),
        ("cursor", None, "claude", None),
        ("claude", None, "cursor", None),
        ("cursor", "llama-4", "cursor", "composer-2"),
    ],
)
def test_unresolved_family_is_refused(
    tmp_path: Path,
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
) -> None:
    data = _actors(builder_harness, builder_model, reviewer_harness, reviewer_model)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any("family not established" in finding.message for finding in findings)
    assert any(
        "give a claude*/sonnet*/opus*/haiku*/gpt*/codex*/o<n>/gemini*/grok* model hint"
        in finding.message
        for finding in findings
    )


@pytest.mark.parametrize(
    "hint",
    ["grok", "grok-4", "grok-4.7-xhigh", "grok-4.7-xhigh-fast", "GROK-4", "grok_4", "grok:latest"],
)
def test_grok_hint_resolves_to_xai(tmp_path: Path, hint: str) -> None:
    assert resolved_family("cursor", hint) == ("xai", "xai")
    data = _actors("cursor", hint, "claude", None)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None
    assert findings == []


@pytest.mark.parametrize("hint", ["groks", "grokking", "my-grok"])
def test_grok_non_boundary_hint_stays_unresolved(tmp_path: Path, hint: str) -> None:
    assert resolved_family("cursor", hint) == (None, None)
    data = _actors("claude", None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any("reviewer family not established" in finding.message for finding in findings)
    assert not any("reviewer family 'xai'" in finding.message for finding in findings)


@pytest.mark.parametrize("other", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("cursor_builds", [True, False])
def test_cursor_grok_pairs_cross_family_with_other_harnesses(
    tmp_path: Path, other: str, cursor_builds: bool
) -> None:
    if cursor_builds:
        data = _actors("cursor", "grok-4.7-xhigh", other, None)
    else:
        data = _actors(other, None, "cursor", "grok-4.7-xhigh")
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None
    assert findings == []


def test_cursor_grok_same_family_is_refused(tmp_path: Path) -> None:
    data = _actors("cursor", "grok-4.7-xhigh", "cursor", "grok-4")
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert [finding.message for finding in findings] == [
        "same-family reviewer: builder family 'xai' and reviewer family 'xai'"
    ]


def test_cursor_grok_and_gemini_hints_allow_claude_reviewer() -> None:
    assert family_findings("cursor", "grok-4.7-xhigh", "claude", None) == []
    assert family_findings("cursor", "gemini-4-neon", "claude", None) == []


@pytest.mark.parametrize("hint", ["o3", "O3", "o4-mini"])
def test_o_series_hint_is_openai(tmp_path: Path, hint: str) -> None:
    data = _actors("codex", None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        "same-family reviewer" in finding.message and "openai" in finding.message
        for finding in findings
    )
    assert not any("not established" in finding.message for finding in findings)
    assert not any("unknown model" in finding.message for finding in findings)


def test_opus_hint_is_anthropic_not_openai(tmp_path: Path) -> None:
    data = _actors("claude", None, "cursor", "opus")
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        "reviewer family 'anthropic'" in finding.message for finding in findings
    )
    assert not any("reviewer family 'openai'" in finding.message for finding in findings)


def test_ollama_hint_stays_unresolved_not_openai(tmp_path: Path) -> None:
    data = _actors("claude", None, "cursor", "ollama")
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        "reviewer family not established" in finding.message for finding in findings
    )
    assert not any("reviewer family 'openai'" in finding.message for finding in findings)


@pytest.mark.parametrize(
    "hint",
    ["sonnet-4", "opus-4.1", "haiku-3.5", "SoNnEt-4", "OpUs-4.1", "HaIkU-3.5"],
)
def test_cursor_claude_style_hint_matches_claude_builder(
    tmp_path: Path, hint: str
) -> None:
    data = _actors("claude", None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        "builder family 'anthropic' and reviewer family 'anthropic'"
        in finding.message
        for finding in findings
    )
    assert not any("not established" in finding.message for finding in findings)
    assert not any("unknown model" in finding.message for finding in findings)


@pytest.mark.parametrize("hint", ["sonnet-4", "opus-4.1", "haiku-3.5"])
def test_cursor_claude_style_hint_is_accepted_against_codex(
    tmp_path: Path, hint: str
) -> None:
    data = _actors("codex", None, "cursor", hint)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None
    assert findings == []


@pytest.mark.parametrize(
    ("builder_harness", "builder_model", "reviewer_harness", "reviewer_model", "role"),
    [
        ("claude", "gpt-x", "claude", None, "builder"),
        ("claude", None, "claude", "gpt-x", "reviewer"),
        ("codex", "claude-sonnet", "codex", None, "builder"),
        ("codex", "sonnet-4", "claude", None, "builder"),
        ("codex", None, "codex", "claude-opus", "reviewer"),
        ("claude", "gpt-x", "cursor", "gpt-6-astra", "builder"),
        ("claude", "grok-4.7-xhigh", "codex", None, "builder"),
        ("codex", "grok-4.7-xhigh", "claude", None, "builder"),
        ("gemini", "grok-4.7-xhigh", "claude", None, "builder"),
        ("codex", None, "claude", "grok-4.7-xhigh", "reviewer"),
        ("claude", None, "codex", "grok-4.7-xhigh", "reviewer"),
        ("claude", None, "gemini", "grok-4.7-xhigh", "reviewer"),
    ],
)
def test_hint_that_contradicts_harness_is_refused(
    tmp_path: Path,
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
    role: str,
) -> None:
    data = _actors(builder_harness, builder_model, reviewer_harness, reviewer_model)
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(
        role in finding.message and "contradicts" in finding.message
        for finding in findings
    )


def test_different_models_on_one_harness_are_still_same_family(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["builder"] = {"harness": "claude", "model": "claude-a"}
    data["reviewer"] = {"harness": "claude", "model": "claude-b"}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(finding.severity == "error" for finding in findings)


@pytest.mark.parametrize("flag", ["github_issues", "github_labels"])
def test_linear_plus_github_creation_is_refused(tmp_path: Path, flag: str) -> None:
    data = copy.deepcopy(VALID)
    data["tickets"] = "linear"
    data[flag] = True
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any(flag in finding.message and "linear" in finding.message for finding in findings)


def test_linear_without_github_flags_passes(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["tickets"] = "linear"
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.github_issues is False
    assert config.github_labels is False


def test_github_flags_are_allowed_when_tickets_are_github(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["github_issues"] = True
    data["github_labels"] = True
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.github_issues is True
    assert config.github_labels is True


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("low", 2),
        ("high", 4),
        ("high", 10),
    ],
)
def test_round_caps_above_section_8_are_refused(
    tmp_path: Path, name: str, value: int
) -> None:
    data = copy.deepcopy(VALID)
    data["review"]["rounds"][name] = value
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    ceiling = 1 if name == "low" else 3
    assert any(
        f"review.rounds.{name} must be at most {ceiling}" in finding.message
        for finding in findings
    )


def test_unknown_model_warns_and_still_passes(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["builder"]["model"] = "not-a-real-model"
    data["reviewer"]["model"] = "gpt-6-astra"
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None
    assert config.builder_model == "not-a-real-model"
    assert [finding.severity for finding in findings] == ["warning"]
    assert "unknown model name 'not-a-real-model'" in findings[0].message
    assert "builder.model" in findings[0].message


def test_yaml_off_is_not_a_verify_value(tmp_path: Path) -> None:
    text = """---
base_branch: main
tickets: github
builder:
  harness: claude
reviewer:
  harness: codex
review:
  rounds:
    low: 1
    high: 3
  verify: off
ship: merge
skills: []
---
"""
    path = tmp_path / "factory.md"
    path.write_text(text, encoding="utf-8")
    config, findings = load_factory_md(path)
    assert config is None
    assert any("review.verify" in finding.message for finding in findings)


def test_unknown_field_is_refused(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["owner_bot"] = "grok"
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is None
    assert any("unknown field 'owner_bot'" in finding.message for finding in findings)


def test_unknown_fields_warn_when_read_leniently(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["owner_bot"] = "grok"
    data["builder"]["temperature"] = 1
    text = write_factory(tmp_path, data).read_text(encoding="utf-8")

    config, findings = parse_factory_md(text, strict=False)

    assert config is not None
    assert config.builder_harness == "claude"
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "unknown field 'owner_bot'"),
        ("warning", "unknown field 'builder.temperature'"),
    ]
    context, context_findings = parse_factory_context(text, strict=False)
    assert context is not None
    assert context_findings == findings


@pytest.mark.parametrize(
    ("section", "extra"),
    [
        ("builder", {"model": "claude-opus"}),
        ("reviewer", {"model": "gpt-5"}),
        ("review", {}),
        ("review.rounds", {}),
        ("hold", {"approver": "max-login", "paths": ["src/**"], "label": "qa:hold"}),
    ],
)
def test_lenient_read_drops_only_an_unknown_nested_key(
    tmp_path: Path, section: str, extra: dict
) -> None:
    data = copy.deepcopy(VALID)
    data.setdefault("hold", {})
    parts = section.split(".")
    cursor = data
    for part in parts:
        cursor = cursor[part]
    cursor.update(extra)
    known, known_findings = parse_factory_md(
        write_factory(tmp_path, data).read_text(encoding="utf-8")
    )
    assert known is not None and known_findings == []
    cursor["future_field"] = True
    text = write_factory(tmp_path, data).read_text(encoding="utf-8")

    config, findings = parse_factory_md(text, strict=False)

    assert config == known
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", f"unknown field '{section}.future_field'")
    ]


def test_lenient_read_still_refuses_a_bad_known_field(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["owner_bot"] = "grok"
    data["ship"] = "yolo"
    text = write_factory(tmp_path, data).read_text(encoding="utf-8")

    config, findings = parse_factory_md(text, strict=False)

    assert config is None
    assert [f.severity for f in findings if "owner_bot" in f.message] == ["warning"]
    assert any(f.severity == "error" and "ship" in f.message for f in findings)


def test_ci_runner_is_optional(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci_runner"] = "factory-local"
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_runner == "factory-local"


def test_prose_sections_are_not_required(tmp_path: Path) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, VALID))
    assert findings == []
    assert config is not None


def test_duplicate_key_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "factory.md"
    path.write_text(
        "---\nbase_branch: main\nbase_branch: dev\ntickets: github\n---\n",
        encoding="utf-8",
    )
    config, findings = load_factory_md(path)
    assert config is None
    assert any("duplicate key" in finding.message for finding in findings)


def test_aut0_repo_constant() -> None:
    assert AUT0_REPO == "aut0-code/aut0"




def _checks_runs_on_line() -> str:
    lines = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8").splitlines()
    start = lines.index("  checks:") + 1
    for line in lines[start:]:
        if re.match(r"  \S", line):
            break
        if line.strip().startswith("runs-on:"):
            return line.strip()
    raise AssertionError("the checks job has no runs-on line")




def with_pre_ready(value: object) -> dict:
    data = copy.deepcopy(VALID)
    data["review"]["pre_ready"] = value
    return data


def test_pre_ready_parses_to_its_command_and_timeout(tmp_path: Path) -> None:
    path = write_factory(tmp_path, with_pre_ready({"command": "make test", "timeout_seconds": 900}))
    config, findings = load_factory_md(path)

    assert findings == []
    assert config is not None and config.pre_ready is not None
    assert (config.pre_ready.command, config.pre_ready.timeout_seconds) == ("make test", 900)


def test_pre_ready_is_unset_without_the_key(tmp_path: Path) -> None:
    config, _ = load_factory_md(write_factory(tmp_path, VALID))

    assert config is not None and config.pre_ready is None


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"command": "", "timeout_seconds": 60}, "review.pre_ready.command must be a non-empty string"),
        ({"command": "  ", "timeout_seconds": 60}, "review.pre_ready.command must be a non-empty string"),
        ({"timeout_seconds": 60}, "review.pre_ready.command must be a non-empty string"),
        ({"command": "make", "timeout_seconds": 901}, "review.pre_ready.timeout_seconds must be an integer from 1 to 900"),
        ({"command": "make", "timeout_seconds": 0}, "review.pre_ready.timeout_seconds must be an integer from 1 to 900"),
        ({"command": "make", "timeout_seconds": True}, "review.pre_ready.timeout_seconds must be an integer from 1 to 900"),
        ({"command": "make", "timeout_seconds": "60"}, "review.pre_ready.timeout_seconds must be an integer from 1 to 900"),
        ({"command": "make"}, "review.pre_ready.timeout_seconds must be an integer from 1 to 900"),
        ("make test", "review.pre_ready must be a mapping"),
        ({"command": "make", "timeout_seconds": 60, "env": {}}, "unknown field 'review.pre_ready.env'"),
    ],
)
def test_pre_ready_refuses_bad_values(tmp_path: Path, value: object, message: str) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, with_pre_ready(value)))

    assert config is None
    assert message in [finding.message for finding in findings]


def test_check_config_refuses_a_pre_ready_timeout_over_900(tmp_path: Path) -> None:
    path = write_factory(tmp_path, with_pre_ready({"command": "make", "timeout_seconds": 901}))
    result = run_orch(["check-config", "--factory", str(path)])

    assert result.returncode != 0
    assert "review.pre_ready.timeout_seconds must be an integer from 1 to 900" in (
        result.stdout + result.stderr
    )


def with_review(**keys: object) -> str:
    data = copy.deepcopy(VALID)
    data["review"].update(keys)
    return f"---\n{yaml.safe_dump(data, sort_keys=False)}---\n"


@pytest.mark.parametrize("strict", [True, False])
def test_auto_extra_rounds_warns_under_convergence(strict: bool) -> None:
    text = with_review(stop_on="convergence", auto_extra_rounds=2)

    config, findings = parse_factory_md(text, strict=strict)

    assert config is not None and config.auto_extra_rounds == 2
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "review.auto_extra_rounds is ignored under review.stop_on: convergence; remove it")
    ]


@pytest.mark.parametrize(
    "keys",
    [{"stop_on": "rounds", "auto_extra_rounds": 2}, {"auto_extra_rounds": 2}, {"stop_on": "convergence"}],
)
@pytest.mark.parametrize("strict", [True, False])
def test_auto_extra_rounds_warns_only_beside_convergence(keys: dict, strict: bool) -> None:
    config, findings = parse_factory_md(with_review(**keys), strict=strict)

    assert config is not None
    assert findings == []


@pytest.mark.parametrize(("mode", "plan", "expected"), [
    (None, {}, (400, 5, 1.6)),
    ("hardening", {}, (400, 5, 1.6)),
    ("hardening", {"max_criteria": 7}, (400, 7, 1.6)),
    ("bootstrap", {}, (900, 8, 1.2)),
    ("bootstrap", {"max_lines": 100}, (100, 8, 1.2)),
    ("bootstrap", {"max_criteria": 3}, (900, 3, 1.2)),
    ("bootstrap", {"padding_factor": 1.4}, (900, 8, 1.4)),
])
def test_mode_plan_presets(
    tmp_path: Path, mode: str | None, plan: dict, expected: tuple[int, int, float]
) -> None:
    data = {**VALID, "plan": plan}
    if mode is not None:
        data["mode"] = mode
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert config is not None, findings
    assert config.mode == mode
    assert config.follow_up_backlog_label == "hardening-backlog"
    assert (config.plan_max_lines, config.plan_max_criteria, config.plan_padding_factor) == expected


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize(("extra", "field"), [
    ({"mode": "fast"}, "mode"),
    ({"tickets": "linear", "mode": "bootstrap"}, "linear"),
    ({"follow_up": {"backlog_label": "FACTORY:Ready"}}, "follow_up.backlog_label"),
    ({"follow_up": {"backlog_label": " "}}, "follow_up.backlog_label"),
    ({"follow_up": []}, "follow_up"),
])
def test_unknown_mode_or_invalid_backlog_label_is_an_error(extra: dict, field: str, strict: bool) -> None:
    config, findings = parse_factory_md(f"---\n{yaml.safe_dump({**VALID, **extra})}---\n", strict=strict)
    assert config is None
    assert any(f.severity == "error" and field in f.message for f in findings)


def test_plan_thresholds_default_to_400_lines_and_5_criteria(tmp_path: Path) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, VALID))
    assert findings == []
    assert config is not None
    assert (config.plan_max_lines, config.plan_max_criteria) == (400, 5)


def test_plan_thresholds_are_read_from_factory_md(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["plan"] = {"max_lines": 250, "max_criteria": 3}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert (config.plan_max_lines, config.plan_max_criteria) == (250, 3)


@pytest.mark.parametrize("key", ["max_lines", "max_criteria"])
@pytest.mark.parametrize("value", [0, -1, "x", True, 1.5])
def test_plan_thresholds_that_are_not_positive_integers_are_refused(
    tmp_path: Path, key: str, value: object
) -> None:
    data = copy.deepcopy(VALID)
    data["plan"] = {key: value}
    path = write_factory(tmp_path, data)
    config, findings = load_factory_md(path)
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [
        ("error", f"plan.{key} must be a positive integer")
    ]
    lenient, warnings = parse_factory_md(path.read_text(encoding="utf-8"), strict=False)
    assert lenient is not None
    assert (lenient.plan_max_lines, lenient.plan_max_criteria) == (400, 5)
    assert [f.severity for f in warnings] == ["warning"]


def factory_with_plan(plan: str) -> str:
    return f"---\n{yaml.safe_dump(VALID, sort_keys=False)}plan:\n{plan}---\n"


def test_padding_factor_is_read_from_factory_md_and_defaults_to_1_6() -> None:
    config, findings = parse_factory_md(factory_with_plan("  padding_factor: 1.25\n  max_lines: 100\n"))
    assert findings == []
    assert config is not None
    assert (config.plan_padding_factor, config.plan_max_lines) == (1.25, 100)
    default, _ = parse_factory_md(factory_with_plan("  max_lines: 100\n"))
    assert default is not None and default.plan_padding_factor == 1.6


@pytest.mark.parametrize("value", ["'1.5'", "true", "null", ".inf", ".nan", "0.9", "1" + "0" * 400])
def test_a_padding_factor_that_is_not_a_finite_number_of_at_least_1_is_refused(value: str) -> None:
    text = factory_with_plan(f"  padding_factor: {value}\n")
    config, findings = parse_factory_md(text)
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [
        ("error", "plan.padding_factor must be a finite number of at least 1")
    ]
    lenient, warnings = parse_factory_md(text, strict=False)
    assert lenient is not None and lenient.plan_padding_factor == 1.6
    assert [f.severity for f in warnings] == ["warning"]


def test_plan_must_be_a_mapping_and_its_unknown_keys_warn_when_lenient(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["plan"] = 400
    assert messages(write_factory(tmp_path, data)) == ["plan must be a mapping"]
    data["plan"] = {"max_lines": 300, "max_files": 9}
    config, findings = parse_factory_md(
        write_factory(tmp_path, data).read_text(encoding="utf-8"), strict=False
    )
    assert config is not None and config.plan_max_lines == 300
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "unknown field 'plan.max_files'")
    ]


def test_check_config_refuses_a_zero_plan_line(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["plan"] = {"max_lines": 0}
    path = write_factory(tmp_path, data)
    result = run_orch(["check-config", "--factory", str(path)])
    assert result.returncode != 0
    assert "plan.max_lines must be a positive integer" in result.stdout + result.stderr


DEPTH_LIMITS = [("split", "split_max_depth"), ("follow_up", "followup_max_depth")]


def factory_with(**extra: object) -> str:
    return f"---\n{yaml.safe_dump({**VALID, **extra}, sort_keys=False)}---\n"


@pytest.mark.parametrize(("block", "attribute"), DEPTH_LIMITS)
@pytest.mark.parametrize("limit", [0, 1, 3])
def test_a_depth_limit_is_read_and_sets_only_its_own_field(
    block: str, attribute: str, limit: int
) -> None:
    unset, _ = parse_factory_md(factory_with())
    config, findings = parse_factory_md(factory_with(**{block: {"max_depth": limit}}))
    assert findings == []
    assert unset is not None and config == replace(unset, **{attribute: limit})


@pytest.mark.parametrize("extra", [{}, {"split": {}, "follow_up": {}}], ids=["no-block", "empty-block"])
def test_unset_depth_limits_are_none(extra: dict) -> None:
    config, findings = parse_factory_md(factory_with(**extra))
    assert findings == []
    assert config is not None
    assert (config.split_max_depth, config.followup_max_depth) == (None, None)


@pytest.mark.parametrize(("block", "attribute"), DEPTH_LIMITS)
@pytest.mark.parametrize("value", [-1, True, False, 1.5, 1.0, "1", None])
def test_a_depth_limit_that_is_not_a_non_negative_integer_is_refused(
    block: str, attribute: str, value: object
) -> None:
    text = factory_with(**{block: {"max_depth": value}})
    message = f"{block}.max_depth must be a non-negative integer"
    config, findings = parse_factory_md(text)
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [("error", message)]
    lenient, warnings = parse_factory_md(text, strict=False)
    assert lenient is not None and getattr(lenient, attribute) == 1
    assert [(f.severity, f.message) for f in warnings] == [("warning", message)]


@pytest.mark.parametrize("block", ["split", "follow_up"])
def test_a_depth_limit_block_must_be_a_mapping_of_known_keys(block: str) -> None:
    config, findings = parse_factory_md(factory_with(**{block: 1}))
    assert config is None
    assert [f.message for f in findings] == [f"{block} must be a mapping"]
    config, findings = parse_factory_md(factory_with(**{block: {"max_dept": 1}}))
    assert config is None
    assert [f.message for f in findings] == [f"unknown field '{block}.max_dept'"]


ROOT_FACTORY_MD = (Path(__file__).resolve().parents[1] / "factory.md").read_text(encoding="utf-8")


def _edit(old: str, new: str) -> str:
    assert ROOT_FACTORY_MD.count(old) == 1, old
    return ROOT_FACTORY_MD.replace(old, new)


@pytest.mark.parametrize(
    "head",
    [
        _edit("## Context\n", "## Context\n- A new Context bullet.\n"),
        _edit("    high: 3\n", "    high: 4\n"),
        _edit("shared_paths: [", "shared_paths: [docs/new.md, "),
        _edit("base_branch: main\n", "base_branch: main  # a comment\n"),
    ],
    ids=["context-prose", "review-rounds", "shared-paths", "comment-only"],
)
def test_a_factory_md_edit_outside_the_trust_sections_is_not_a_trust_change(head: str) -> None:
    assert trust_front_matter_changed(ROOT_FACTORY_MD, head) is False


@pytest.mark.parametrize(
    "head",
    [
        _edit("    - .github/**\n", ""),
        _edit("  approver: maxharris1\n", "  approver: someone\n"),
        _edit("  approver: maxharris1\n", "  approver: maxharris1\n  label: other\n"),
        _edit("ship: handoff\n", "ship: merge\n"),
        _edit("finish_line: merge\n", "finish_line: ready-for-review\n"),
        _edit("builder:\n  harness: claude\n", "builder:\n  harness: codex\n"),
        _edit("reviewer:\n  harness: codex\n", "reviewer:\n  harness: claude\n"),
        None,
        "no front matter\n",
        _edit("ship: handoff\n", "ship: handoff\nship: merge\n"),
    ],
    ids=[
        "hold-paths",
        "hold-approver",
        "hold-label",
        "ship",
        "finish-line",
        "builder-harness",
        "reviewer-harness",
        "deleted",
        "no-front-matter",
        "unparseable",
    ],
)
def test_a_trust_front_matter_edit_is_a_trust_change(head: str | None) -> None:
    assert trust_front_matter_changed(ROOT_FACTORY_MD, head) is True


def test_adding_a_hold_mapping_is_a_trust_change() -> None:
    start, end = ROOT_FACTORY_MD.index("hold:\n"), ROOT_FACTORY_MD.index("---\n", 4)
    without_hold = ROOT_FACTORY_MD[:start] + ROOT_FACTORY_MD[end:]

    assert trust_front_matter_changed(without_hold, ROOT_FACTORY_MD) is True
    assert trust_front_matter_changed(None, ROOT_FACTORY_MD) is True


def test_ci_is_absent_by_default(tmp_path: Path) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, VALID))
    assert findings == []
    assert config is not None
    assert (config.ci_branches, config.ci_local_checks) == (None, ())


def test_ci_branches_and_local_checks_are_read_from_factory_md(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {
        "branches": ["dev", "main", "oliver/aut-1928-org-type"],
        "local_checks": ["typecheck", "Jest", "pgTAP"],
    }
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_branches == ("dev", "main", "oliver/aut-1928-org-type")
    assert config.ci_local_checks == ("typecheck", "Jest", "pgTAP")


def test_ci_required_checks_default_to_none(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_required_checks == ()


def test_ci_required_checks_parse_without_branches(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"required_checks": ["ci-ok", "test (*)"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_required_checks == ("ci-ok", "test (*)")
    assert (config.ci_branches, config.ci_local_checks) == (None, ())


def test_ci_required_checks_parse_beside_branches(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"], "required_checks": ["ci-ok"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert (config.ci_branches, config.ci_required_checks) == (("main",), ("ci-ok",))


def test_feeder_and_ci_required_checks_are_set_independently(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["feeder"] = {"required_checks": ["test (*)"]}
    data["ci"] = {"required_checks": ["ci-ok"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.required_checks == ("test (*)",)
    assert config.ci_required_checks == ("ci-ok",)

    data["ci"] = {"branches": ["main"]}
    feeder_only, _ = load_factory_md(write_factory(tmp_path, data))
    assert feeder_only is not None
    assert (feeder_only.required_checks, feeder_only.ci_required_checks) == (("test (*)",), ())

    del data["feeder"]
    data["ci"] = {"required_checks": ["ci-ok"]}
    ci_only, _ = load_factory_md(write_factory(tmp_path, data))
    assert ci_only is not None
    assert (ci_only.required_checks, ci_only.ci_required_checks) == ((), ("ci-ok",))


def test_ci_force_rerun_paths_default_to_workflows(tmp_path: Path) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, VALID))
    assert findings == []
    assert config is not None
    assert config.ci_force_rerun_paths == (".github/workflows/**",)

    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_force_rerun_paths == (".github/workflows/**",)


def test_ci_force_rerun_paths_override_parses_without_branches(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"force_rerun_paths": [".github/workflows/ci.yml", "scripts/ci/**"]}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert config.ci_force_rerun_paths == (".github/workflows/ci.yml", "scripts/ci/**")
    assert (config.ci_branches, config.ci_required_checks) == (None, ())


def test_ci_force_rerun_paths_empty_list_turns_the_path_trigger_off(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"], "force_rerun_paths": []}
    config, findings = load_factory_md(write_factory(tmp_path, data))
    assert findings == []
    assert config is not None
    assert (config.ci_branches, config.ci_force_rerun_paths) == (("main",), ())


@pytest.mark.parametrize(
    ("ci", "message"),
    [
        (["dev"], "ci must be a mapping"),
        ({"local_checks": ["Jest"]}, "ci.branches must be a non-empty list"),
        ({}, "ci.branches must be a non-empty list"),
        ({"required_checks": ["ci-ok"], "branches": []}, "ci.branches must be a non-empty list"),
        ({"required_checks": "ci-ok"}, "ci.required_checks must be a list"),
        ({"required_checks": [""]}, "ci.required_checks[0] must be a non-empty job name glob"),
        ({"required_checks": ["  "]}, "ci.required_checks[0] must be a non-empty job name glob"),
        ({"required_checks": [3]}, "ci.required_checks[0] must be a non-empty job name glob"),
        ({"force_rerun_paths": ".github/workflows/**"}, "ci.force_rerun_paths must be a list"),
        ({"force_rerun_paths": None}, "ci.force_rerun_paths must be a list"),
        (
            {"force_rerun_paths": ["/etc/ci.yml"]},
            "ci.force_rerun_paths[0] must be a repo-relative path or glob",
        ),
        (
            {"force_rerun_paths": ["ok/**", "../x"]},
            "ci.force_rerun_paths[1] must be a repo-relative path or glob",
        ),
        (
            {"force_rerun_paths": [3]},
            "ci.force_rerun_paths[0] must be a repo-relative path or glob",
        ),
        ({"branches": []}, "ci.branches must be a non-empty list"),
        ({"branches": "dev"}, "ci.branches must be a non-empty list"),
        ({"branches": ["dev", "bad branch"]}, "ci.branches[1] must be a branch name"),
        ({"branches": ["dev"], "local_checks": "Jest"}, "ci.local_checks must be a list"),
        ({"branches": ["dev"], "local_checks": [3]}, "ci.local_checks[0] must be a short label"),
    ],
)
def test_a_bad_ci_mapping_is_refused_even_when_lenient(
    tmp_path: Path, ci: object, message: str
) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = ci
    path = write_factory(tmp_path, data)
    assert messages(path) == [message]
    lenient, _ = parse_factory_md(path.read_text(encoding="utf-8"), strict=False)
    assert lenient is None


@pytest.mark.parametrize(
    ("ci", "message"),
    [
        ({"required_checks": ["ci-ok"], "bogus": 1}, "unknown field 'ci.bogus'"),
        ({"force_rerun_paths": [], "bogus": 1}, "unknown field 'ci.bogus'"),
        ({"branches": ["dev"], "on_push": True}, "unknown field 'ci.on_push'"),
    ],
)
def test_unknown_ci_keys_are_errors_when_strict_and_warnings_when_lenient(
    tmp_path: Path, ci: object, message: str
) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = ci
    path = write_factory(tmp_path, data)
    assert messages(path) == [message]
    lenient, findings = parse_factory_md(path.read_text(encoding="utf-8"), strict=False)
    assert lenient is not None
    assert [(f.severity, f.message) for f in findings] == [("warning", message)]


def test_check_config_refuses_an_empty_ci_branch_list(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": []}
    result = run_orch(["check-config", "--factory", str(write_factory(tmp_path, data))])
    assert result.returncode != 0
    assert "ci.branches must be a non-empty list" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("ci", "message"),
    [
        (None, None),
        ({"required_checks": ["ci-ok"]}, None),
        ({"required_checks": "ci-ok"}, "ci.required_checks must be a list"),
        ({"required_checks": [""]}, "ci.required_checks[0] must be a non-empty job name glob"),
        ({"required_checks": [3]}, "ci.required_checks[0] must be a non-empty job name glob"),
        ({"force_rerun_paths": [".github/workflows/ci.yml", "scripts/ci/**"]}, None),
        ({"force_rerun_paths": []}, None),
        ({"force_rerun_paths": "x"}, "ci.force_rerun_paths must be a list"),
        (
            {"force_rerun_paths": ["../ci.yml"]},
            "ci.force_rerun_paths[0] must be a repo-relative path or glob",
        ),
        ({"force_rerun_paths": [], "rerun": True}, "unknown field 'ci.rerun'"),
    ],
)
def test_check_config_reads_ci_required_checks(
    tmp_path: Path, ci: object, message: str | None
) -> None:
    data = copy.deepcopy(VALID)
    if ci is not None:
        data["ci"] = ci
    result = run_orch(["check-config", "--allow-placeholders", "--factory", str(write_factory(tmp_path, data))])
    output = result.stdout + result.stderr
    if message is None:
        assert result.returncode == 0, output
    else:
        assert result.returncode != 0
        assert message in output


def test_removing_a_ci_branch_is_a_trust_change() -> None:
    base = ROOT_FACTORY_MD.replace("---\n", "---\nci:\n  branches: [main, dev]\n", 1)
    head = ROOT_FACTORY_MD.replace("---\n", "---\nci:\n  branches: [main]\n", 1)
    assert trust_front_matter_changed(base, head) is True


TICKET_QA = """qa:
  enabled: true
  gate: report              # report | block
  runners: [claude-cloud, cursor-cloud]   # one or two. first is primary
  shootout: true
  profile: full-stack       # full-stack | supabase | none
  lanes: 3                  # 1 to 3
  paths: [src/**, supabase/**]
  full_rerun_lines: 400
  setup: scripts/qa/cloud-setup.sh
  claude_cloud:
    environment: qa-example
    model: claude-opus-4
  cursor_cloud:
    environment: qa-example
    model: gpt-5
  lane:
    boot: bash scripts/qa/boot-lane.sh
    doctor: [bash scripts/qa/doctor.sh]
    recover: bash scripts/qa/recover.sh
    base_url: http://127.0.0.1:8080
  fixtures:
    load: node scripts/qa-packs/load.mjs
  outside: [PDF_RENDERER_URL]
  secrets: [AWS_ACCESS_KEY_ID]
  verify: verify-example
  timeout_minutes: 60
  evidence:
    video: multi-step       # multi-step | always | never
    trace: on-failure       # on-failure | always | never
"""

MIN_QA = {
    "enabled": True,
    "runners": ["claude-cloud"],
    "profile": "none",
    "claude_cloud": {"environment": "qa-env"},
    "lane": {"boot": "bash boot.sh", "base_url": "http://127.0.0.1:8080"},
}

BOTH_RUNNERS = {
    "runners": ["claude-cloud", "cursor-cloud"],
    "cursor_cloud": {"environment": "qa-env"},
}


ALLOCATED = {
    **BOTH_RUNNERS,
    "allocation": {
        "revision": 1,
        "weights": [
            {"runner": "claude-cloud", "weight": 95},
            {"runner": "cursor-cloud", "weight": 5},
        ],
    },
}


def _weights(*entries: tuple[object, object]) -> dict:
    return {
        **BOTH_RUNNERS,
        "allocation": {"revision": 1, "weights": [{"runner": r, "weight": w} for r, w in entries]},
    }


def with_qa(qa: object) -> dict:
    data = copy.deepcopy(VALID)
    data["qa"] = qa
    return data


def qa_text(qa: object) -> str:
    return "---\n" + yaml.safe_dump(with_qa(qa), sort_keys=False) + "---\n"


def test_no_qa_block_parses_as_today() -> None:
    today = FactoryConfig(
        base_branch="main",
        tickets="github",
        builder_harness="claude",
        reviewer_harness="codex",
        rounds_low=1,
        rounds_high=3,
        verify="none",
        ship="merge",
        skills=(),
    )
    text = "---\n" + yaml.safe_dump(VALID, sort_keys=False) + "---\n"
    assert parse_factory_md(text) == (today, [])
    assert parse_factory_md(qa_text({"enabled": False, "lanes": 2})) == (today, [])
    assert today.qa is None


def test_ticket_qa_block_parses() -> None:
    text = "---\n" + yaml.safe_dump(VALID, sort_keys=False) + TICKET_QA + "---\n"
    config, findings = parse_factory_md(text)
    assert findings == []
    assert config is not None
    assert config.qa == QaConfig(
        runners=(
            QaRunner("claude-cloud", "qa-example", "claude-opus-4"),
            QaRunner("cursor-cloud", "qa-example", "gpt-5"),
        ),
        lane=QaLane(
            boot="bash scripts/qa/boot-lane.sh",
            base_url="http://127.0.0.1:8080",
            doctor=("bash scripts/qa/doctor.sh",),
            recover="bash scripts/qa/recover.sh",
        ),
        profile="full-stack",
        gate="report",
        shootout=True,
        lanes=3,
        paths=("src/**", "supabase/**"),
        full_rerun_lines=400,
        setup="scripts/qa/cloud-setup.sh",
        fixtures_load="node scripts/qa-packs/load.mjs",
        outside=("PDF_RENDERER_URL",),
        secrets=("AWS_ACCESS_KEY_ID",),
        verify="verify-example",
        timeout_minutes=60,
        evidence=QaEvidence(video="multi-step", trace="on-failure"),
    )


def test_qa_defaults_apply() -> None:
    config, findings = parse_factory_md(qa_text(MIN_QA))
    assert findings == []
    assert config is not None
    assert config.qa == QaConfig(
        runners=(QaRunner("claude-cloud", "qa-env"),),
        lane=QaLane(boot="bash boot.sh", base_url="http://127.0.0.1:8080"),
        profile="none",
    )
    qa = config.qa
    assert (qa.gate, qa.shootout, qa.lanes, qa.full_rerun_lines, qa.timeout_minutes) == (
        "report",
        False,
        1,
        400,
        60,
    )
    assert (qa.evidence.video, qa.evidence.trace) == ("multi-step", "on-failure")


_NPM_PREREQUISITES = {"executables": ["supabase", "deno", "stripe"], "boot_files": ["scripts/qa/boot-lane.sh"]}


def _with_prerequisites(value: object) -> dict:
    return {**MIN_QA, "lane": {**MIN_QA["lane"], "prerequisites": value}}


@pytest.mark.parametrize("raw", [
    _NPM_PREREQUISITES,
    {"executables": ["g++", "python3.12", "Deno", "deno", "x" * 64]},
    {"boot_files": [".qa/boot_1.sh", "a" * 160]},
    {"executables": [], "boot_files": []},
    {},
])
def test_qa_lane_prerequisites_round_trip(raw: dict) -> None:
    config, findings = parse_factory_md(qa_text(_with_prerequisites(raw)))
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.lane.prerequisites == QaLanePrerequisites(
        tuple(raw.get("executables", [])), tuple(raw.get("boot_files", []))
    )


@pytest.mark.parametrize("text", [
    ROOT_FACTORY_MD, qa_text(MIN_QA), "---\n" + yaml.safe_dump(VALID) + TICKET_QA + "---\n",
], ids=["root", "minimal", "ticket"])
def test_omitted_prerequisites_are_empty(text: str) -> None:
    config, findings = parse_factory_md(text)
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.lane.prerequisites == QaLanePrerequisites((), ())


def test_disabled_qa_still_checks_prerequisites_without_boot_or_url() -> None:
    lane = {"prerequisites": {"executables": ["deno"]}}
    config, findings = parse_factory_md(qa_text({"enabled": False, "lane": lane}))
    assert config is not None and config.qa is None and findings == []
    lane["prerequisites"]["executables"] = ["../deno"]
    config, findings = parse_factory_md(qa_text({"enabled": False, "lane": lane}))
    assert config is None and "qa.lane.prerequisites.executables" in findings[0].message


_BAD_PREREQUISITE_ITEMS = [
    None, True, 1, [], {}, "", "-flag", "/etc/passwd", "a\\b", "a b", "a\n", "a\0b", "café",
    "a;bad", "a&&bad", "a|bad", "$(bad)", "`bad`", "a'b", 'a"b', "*", "a?", "~",
]


@pytest.mark.parametrize("key", ["executables", "boot_files"])
@pytest.mark.parametrize("item", _BAD_PREREQUISITE_ITEMS)
def test_qa_prerequisites_reject_bad_items(key: str, item: object) -> None:
    text = qa_text(_with_prerequisites({key: [item]}))
    config, findings = parse_factory_md(text)
    assert config is None and f"qa.lane.prerequisites.{key}[0]" in findings[0].message
    config, warnings = parse_factory_md(text, strict=False)
    assert config is not None and config.base_branch == "main" and config.qa is None
    assert _pairs(warnings) == [
        ("warning", findings[0].message), ("warning", "qa is off: its block is invalid")
    ]


@pytest.mark.parametrize("raw", [
    None, [], "deno", {"executables": None}, {"boot_files": None}, {"executables": "deno"},
    {"boot_files": {}}, {"executables": ["x", "x"]}, {"boot_files": ["a/b", "a/b"]},
    *({"executables": [name]} for name in [".deno", "bin/deno", "x" * 65]),
    *({"boot_files": [path]} for path in ["a/", "a//b", ".", "..", "./a", "a/./b", "a/../b", "../a", "a" * 161]),
])
def test_bad_qa_prerequisites_fail_to_load(tmp_path: Path, raw: object) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, with_qa(_with_prerequisites(raw))))
    assert config is None and findings[0].message.startswith("qa.lane.prerequisites")


@pytest.mark.parametrize("key", ["executables", "boot_files"])
def test_qa_prerequisites_bound_errors_before_checking_items(key: str) -> None:
    config, findings = parse_factory_md(qa_text(_with_prerequisites({key: [None] * 1000})))
    assert config is None and len(findings) == 1 and "16" in findings[0].message


def test_qa_prerequisites_combined_limits() -> None:
    names = [str(i).zfill(32) for i in range(8)]
    files = [f"boot{i}".ljust(32, "x") for i in range(8)]
    for paths, cap in [(files, None), (files + ["a"], 16), (files[:-1] + [files[-1] + "a"], 512)]:
        raw = {"executables": names, "boot_files": paths}
        config, findings = parse_factory_md(qa_text(_with_prerequisites(raw)))
        if cap is None:
            assert config is not None and findings == []
        else:
            assert config is None and str(cap) in findings[0].message


def test_qa_prerequisites_unknown_fields_only_warn_in_lenient_mode() -> None:
    text = qa_text(_with_prerequisites({"executables": ["deno"], "extra": "unused"}))
    config, findings = parse_factory_md(text)
    assert config is None
    assert _pairs(findings) == [("error", "unknown field 'qa.lane.prerequisites.extra'")]
    config, warnings = parse_factory_md(text, strict=False)
    assert config is not None and config.qa.lane.prerequisites.executables == ("deno",)
    assert _pairs(warnings) == [("warning", findings[0].message)]


def test_check_config_validates_prerequisites_without_echoing_input(tmp_path: Path) -> None:
    path = write_factory(tmp_path, with_qa(_with_prerequisites(_NPM_PREREQUISITES)))
    command = [sys.executable, str(ROOT / "bin/orch"), "check-config", "--factory", str(path), "--allow-placeholders"]
    subprocess.run(command, check=True, cwd=ROOT)
    raw = {"executables": ["$(private-command)"], "boot_files": ["../private-file"], "bad;private-key": 1}
    write_factory(tmp_path, with_qa(_with_prerequisites(raw)))
    result = subprocess.run(command, capture_output=True, text=True, cwd=ROOT)
    output = result.stdout + result.stderr
    assert result.returncode != 0 and "private-" not in output
    assert "qa.lane.prerequisites.executables" in output and "qa.lane.prerequisites.boot_files" in output


def test_validate_qa_prerequisites_for_direct_callers() -> None:
    assert validate_qa_prerequisites(QaLanePrerequisites(("deno",), ("qa/boot.sh",))) == []
    for bad in [
        None, {},
        QaLanePrerequisites(["deno"]),
        QaLanePrerequisites(boot_files="boot"),
        QaLanePrerequisites(([],)),
        QaLanePrerequisites(boot_files=("../boot",)),
        QaLanePrerequisites(("a", "a")),
        QaLanePrerequisites(tuple(map(str, range(17)))),
        QaLanePrerequisites(boot_files=tuple(c * 160 for c in "abcd")),
    ]:
        assert validate_qa_prerequisites(bad, field="lane")[0].startswith("lane")


def test_qa_prerequisites_changes_on_the_head_are_trust_changes() -> None:
    raw = {"executables": ["deno", "1"], "boot_files": ["qa/boot.sh"]}
    base = qa_text(_with_prerequisites(raw))
    assert not trust_front_matter_changed(base, base + "New prose\n")
    assert trust_front_matter_changed(qa_text(MIN_QA), base)
    assert trust_front_matter_changed(base, qa_text(MIN_QA))
    for change in [{"boot_files": ["other"]}, {"executables": ["1", "deno"]}, {"executables": ["deno", 1]}]:
        assert trust_front_matter_changed(base, qa_text(_with_prerequisites({**raw, **change})))


def test_unknown_qa_runner_model_only_warns() -> None:
    qa = {**MIN_QA, "claude_cloud": {"environment": "qa-env", "model": "mystery-model"}}
    config, findings = parse_factory_md(qa_text(qa))
    assert config is not None and config.qa is not None
    assert config.qa.runners == (QaRunner("claude-cloud", "qa-env", "mystery-model"),)
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "unknown model name 'mystery-model' (qa.claude_cloud.model)")
    ]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"color": "blue"}, "unknown field 'qa.color'"),
        ({"profile": "mobile"}, "qa.profile must be full-stack, supabase or none"),
        ({"lanes": 0}, "qa.lanes must be an integer from 1 to 3"),
        ({"lanes": 4}, "qa.lanes must be an integer from 1 to 3"),
        ({"runners": ["gemini-cloud"]}, "qa.runners[0] must be claude-cloud, cursor-cloud or local-docker"),
        ({"runners": ["claude-cloud", "claude-cloud"]}, "qa.runners names claude-cloud twice"),
        (
            {"runners": ["claude-cloud", "cursor-cloud"]},
            "missing required field 'qa.cursor_cloud.environment'",
        ),
        (
            {"cursor_cloud": {"environment": "qa-env"}},
            "qa.cursor_cloud is set but qa.runners does not name cursor-cloud",
        ),
        ({"shootout": True}, "qa.shootout needs two runners"),
        ({**BOTH_RUNNERS, "shootout": True, "gate": "block"}, "qa.shootout needs gate: report"),
        ({"secrets": ["AWS_ACCESS_KEY_ID=abc"]}, "qa.secrets[0] must be a name, not a value or URL"),
        ({"outside": ["https://pdf.example"]}, "qa.outside[0] must be a name, not a value or URL"),
        ({"lane": {"base_url": "http://127.0.0.1:8080"}}, "missing required field 'qa.lane.boot'"),
        ({**ALLOCATED, "shootout": True}, "qa.allocation cannot be combined with qa.shootout"),
        (
            {
                "runners": ["claude-cloud", "local-docker"],
                "local_docker": {"environment": "qa-env"},
                "allocation": {
                    "revision": 1,
                    "weights": [
                        {"runner": "claude-cloud", "weight": 50},
                        {"runner": "local-docker", "weight": 50},
                    ],
                },
            },
            "qa.allocation cannot be combined with local-docker",
        ),
        (
            _weights(("claude-cloud", 50), ("cursor-cloud", 25), ("gemini-cloud", 25)),
            "qa.allocation.weights[2].runner must be claude-cloud, cursor-cloud or local-docker",
        ),
        (
            _weights(("claude-cloud", 50), (["cursor-cloud"], 50)),
            "qa.allocation.weights[1].runner must be claude-cloud, cursor-cloud or local-docker",
        ),
        (
            _weights(("claude-cloud", 50), ({"name": "cursor-cloud"}, 50)),
            "qa.allocation.weights[1].runner must be claude-cloud, cursor-cloud or local-docker",
        ),
        (
            {**MIN_QA, "allocation": _weights(("claude-cloud", 50), ("cursor-cloud", 50))["allocation"]},
            "qa.allocation.weights[1].runner cursor-cloud is not in qa.runners",
        ),
        (
            _weights(("claude-cloud", 50), ("cursor-cloud", 25), ("claude-cloud", 25)),
            "qa.allocation.weights names claude-cloud twice",
        ),
        (_weights(("claude-cloud", 100)), "qa.allocation.weights has no entry for cursor-cloud"),
        (
            _weights(("claude-cloud", True), ("cursor-cloud", 5)),
            "qa.allocation.weights[0].weight must be an integer from 0 to 100",
        ),
        (
            _weights(("claude-cloud", 95.0), ("cursor-cloud", 5)),
            "qa.allocation.weights[0].weight must be an integer from 0 to 100",
        ),
        (
            _weights(("claude-cloud", -5), ("cursor-cloud", 105)),
            "qa.allocation.weights[0].weight must be an integer from 0 to 100",
        ),
        (
            _weights(("claude-cloud", 0), ("cursor-cloud", 101)),
            "qa.allocation.weights[1].weight must be an integer from 0 to 100",
        ),
        (
            _weights(("claude-cloud", 0), ("cursor-cloud", 0)),
            "qa.allocation.weights must sum to more than 0",
        ),
        (
            {**ALLOCATED, "allocation": {**ALLOCATED["allocation"], "revision": 0}},
            "qa.allocation.revision must be an integer from 1 to 1000000000",
        ),
        (
            {**ALLOCATED, "allocation": {**ALLOCATED["allocation"], "revision": 10**9 + 1}},
            "qa.allocation.revision must be an integer from 1 to 1000000000",
        ),
        (
            {**ALLOCATED, "allocation": {"weights": ALLOCATED["allocation"]["weights"]}},
            "missing required field 'qa.allocation.revision'",
        ),
        (
            {**ALLOCATED, "allocation": {"revision": 1}},
            "missing required field 'qa.allocation.weights'",
        ),
        (
            {**ALLOCATED, "allocation": {**ALLOCATED["allocation"], "mode": "split"}},
            "unknown field 'qa.allocation.mode'",
        ),
        (
            {**ALLOCATED, "allocation": {"revision": 1, "weights": {"claude-cloud": 100}}},
            "qa.allocation.weights must be a non-empty list",
        ),
        (
            {**ALLOCATED, "allocation": {"revision": 1, "weights": ["claude-cloud"]}},
            "qa.allocation.weights[0] must be a mapping",
        ),
        (
            {**ALLOCATED, "allocation": {"revision": 1, "weights": [{"runner": "claude-cloud"}]}},
            "missing required field 'qa.allocation.weights[0].weight'",
        ),
        ({**ALLOCATED, "allocation": "95/5"}, "qa.allocation must be a mapping"),
    ],
    ids=[
        "unknown-key",
        "bad-profile",
        "lanes-0",
        "lanes-4",
        "unknown-runner",
        "repeated-runner",
        "listed-runner-without-block",
        "block-for-unlisted-runner",
        "shootout-one-runner",
        "shootout-gate-block",
        "secret-value",
        "outside-url",
        "no-lane-boot",
        "allocation-with-shootout",
        "allocation-with-local-docker",
        "allocation-unknown-runner",
        "allocation-list-runner",
        "allocation-mapping-runner",
        "allocation-unlisted-runner",
        "allocation-duplicate-runner",
        "allocation-missing-runner",
        "allocation-bool-weight",
        "allocation-float-weight",
        "allocation-negative-weight",
        "allocation-weight-101",
        "allocation-zero-total",
        "allocation-revision-0",
        "allocation-revision-too-large",
        "allocation-no-revision",
        "allocation-no-weights",
        "allocation-unknown-key",
        "allocation-weights-mapping",
        "allocation-weight-not-mapping",
        "allocation-entry-no-weight",
        "allocation-not-mapping",
    ],
)
def test_bad_qa_block_is_refused(tmp_path: Path, changes: dict, message: str) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, with_qa({**MIN_QA, **changes})))
    assert config is None
    assert ("error", message) in [(f.severity, f.message) for f in findings]


def test_check_config_refuses_a_bad_qa_block(tmp_path: Path) -> None:
    path = write_factory(tmp_path, with_qa({**MIN_QA, "lanes": 4}))
    result = run_orch(["check-config", "--factory", str(path)])
    assert result.returncode != 0
    assert "qa.lanes must be an integer from 1 to 3" in result.stdout + result.stderr


def test_lenient_bad_qa_block_turns_qa_off() -> None:
    config, findings = parse_factory_md(qa_text({**MIN_QA, "color": "blue", "lanes": 9}), strict=False)
    assert config is not None
    assert config.qa is None
    assert config.base_branch == "main"
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "unknown field 'qa.color'"),
        ("warning", "qa.lanes must be an integer from 1 to 3"),
        ("warning", "qa is off: its block is invalid"),
    ]


def test_qa_allocation_parses_in_canonical_order() -> None:
    config, findings = parse_factory_md(qa_text({**MIN_QA, **ALLOCATED}))
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.allocation == QaAllocation(
        revision=1, weights=(("claude-cloud", 95), ("cursor-cloud", 5))
    )
    reversed_qa = {
        **MIN_QA,
        **ALLOCATED,
        "runners": ["cursor-cloud", "claude-cloud"],
        "allocation": {"revision": 1, "weights": ALLOCATED["allocation"]["weights"][::-1]},
    }
    reversed_config, findings = parse_factory_md(qa_text(reversed_qa))
    assert findings == []
    assert reversed_config is not None and reversed_config.qa is not None
    assert reversed_config.qa.allocation == config.qa.allocation
    assert [runner.name for runner in reversed_config.qa.runners] == ["cursor-cloud", "claude-cloud"]


def test_without_allocation_runner_order_and_shootout_hold() -> None:
    config, findings = parse_factory_md(qa_text({**MIN_QA, **BOTH_RUNNERS, "shootout": True}))
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.allocation is None
    assert config.qa.shootout is True
    assert [runner.name for runner in config.qa.runners] == ["claude-cloud", "cursor-cloud"]


def test_local_docker_qa_without_allocation_still_parses() -> None:
    qa = {
        **MIN_QA,
        "runners": ["local-docker"],
        "local_docker": {"environment": "qa-env"},
    }
    del qa["claude_cloud"]
    config, findings = parse_factory_md(qa_text(qa))
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.allocation is None
    assert config.qa.runners == (QaRunner("local-docker", "qa-env"),)


@pytest.mark.parametrize(
    ("harness", "model"), [("cursor", "gpt-5"), ("codex", "gpt-5"), ("gemini", "gemini-2.5-pro")]
)
def test_harness_settings_never_name_an_allocation_runner(harness: str, model: str) -> None:
    data = with_qa({**MIN_QA, "allocation": {"revision": 1, "weights": [{"runner": harness, "weight": 100}]}})
    data["builder"] = {"harness": harness, "model": model}
    data["reviewer"] = {"harness": "claude"}
    config, findings = parse_factory_md("---\n" + yaml.safe_dump(data, sort_keys=False) + "---\n")
    assert config is None
    assert (
        "error",
        "qa.allocation.weights[0].runner must be claude-cloud, cursor-cloud or local-docker",
    ) in [(f.severity, f.message) for f in findings]

    data["qa"]["allocation"] = {"revision": 1, "weights": [{"runner": "claude-cloud", "weight": 100}]}
    config, findings = parse_factory_md("---\n" + yaml.safe_dump(data, sort_keys=False) + "---\n")
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.runners == (QaRunner("claude-cloud", "qa-env"),)
    assert config.qa.allocation == QaAllocation(revision=1, weights=(("claude-cloud", 100),))


def test_lenient_bad_qa_allocation_turns_qa_off() -> None:
    config, findings = parse_factory_md(
        qa_text({**MIN_QA, **_weights(("claude-cloud", 0), ("cursor-cloud", 0))}), strict=False
    )
    assert config is not None
    assert config.qa is None
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "qa.allocation.weights must sum to more than 0"),
        ("warning", "qa is off: its block is invalid"),
    ]


@pytest.mark.parametrize("runner", [["cursor-cloud"], {"name": "cursor-cloud"}], ids=["list", "mapping"])
def test_lenient_unhashable_allocation_runner_turns_only_qa_off(runner: object) -> None:
    config, findings = parse_factory_md(
        qa_text({**MIN_QA, **_weights(("claude-cloud", 50), (runner, 50))}), strict=False
    )
    assert config is not None
    assert config.qa is None
    assert config.base_branch == "main"
    assert [(f.severity, f.message) for f in findings] == [
        ("warning", "qa.allocation.weights[1].runner must be claude-cloud, cursor-cloud or local-docker"),
        ("warning", "qa.allocation.weights has no entry for cursor-cloud"),
        ("warning", "qa is off: its block is invalid"),
    ]


def test_qa_allocation_change_is_a_trust_change() -> None:
    base = qa_text({**MIN_QA, **ALLOCATED})
    head = qa_text({**MIN_QA, **_weights(("claude-cloud", 50), ("cursor-cloud", 50))})
    assert trust_front_matter_changed(base, head) is True
    assert trust_front_matter_changed(qa_text({**MIN_QA, **BOTH_RUNNERS}), base) is True
    assert trust_front_matter_changed(base, base) is False



MIX_ENVIRONMENTS = {
    "claude-cloud": "qa-claude",
    "cursor-cloud": "qa-cursor",
    "gemini-cloud": "qa-gemini",
}
MIX = {"enabled": True, "revision": 7, "environments": MIX_ENVIRONMENTS, "saved_version": 3}
MIX_BASE = {**MIN_QA, "gate": "block", "visual_hold": False}
LOCAL_DOCKER_QA = {
    **MIN_QA,
    "runners": ["claude-cloud", "local-docker"],
    "local_docker": {"environment": "qa-env"},
}
SHOOTOUT_QA = {**MIN_QA, **BOTH_RUNNERS, "shootout": True}


def _mix(**changes: object) -> dict:
    return {**MIX, **changes}


def _envs(**changes: object) -> dict:
    return _mix(environments={**MIX_ENVIRONMENTS, **changes})


MIX_BAD = [
    pytest.param({**MIX_BASE, "mix": [MIX]}, "qa.mix must be a mapping", id="not-mapping"),
    pytest.param(
        {**MIX_BASE, "mix": {"revision": 7}}, "missing required field 'qa.mix.enabled'", id="no-enabled"
    ),
    pytest.param({**MIX_BASE, "mix": _mix(enabled="yes")}, "qa.mix.enabled must be true or false", id="enabled-str"),
    pytest.param(
        {**MIX_BASE, "mix": {k: v for k, v in MIX.items() if k != "revision"}},
        "missing required field 'qa.mix.revision'",
        id="no-revision",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(revision=None)},
        "missing required field 'qa.mix.revision'",
        id="revision-null",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(revision=0)},
        "qa.mix.revision must be an integer from 1 to 1000000000",
        id="revision-0",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(revision=True)},
        "qa.mix.revision must be an integer from 1 to 1000000000",
        id="revision-bool",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(revision=10**9 + 1)},
        "qa.mix.revision must be an integer from 1 to 1000000000",
        id="revision-too-large",
    ),
    pytest.param(
        {**MIX_BASE, "mix": {k: v for k, v in MIX.items() if k != "environments"}},
        "missing required field 'qa.mix.environments'",
        id="no-environments",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(environments=["qa-env"])},
        "qa.mix.environments must be a mapping",
        id="environments-list",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(environments={k: v for k, v in MIX_ENVIRONMENTS.items() if k != "gemini-cloud"})},
        "missing required field 'qa.mix.environments.gemini-cloud'",
        id="no-gemini-environment",
    ),
    pytest.param(
        {
            **MIX_BASE,
            "mix": _mix(environments={"claude": "qa-claude", "cursor-cloud": "c", "gemini-cloud": "g"}),
        },
        "unknown field 'qa.mix.environments.claude'",
        id="alias-key",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _envs(**{"local-docker": "qa-env"})},
        "unknown field 'qa.mix.environments.local-docker'",
        id="local-docker-environment",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _envs(**{"gemini-cloud": "qa env"})},
        "qa.mix.environments.gemini-cloud must be a token",
        id="environment-not-token",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(saved_version=0)},
        "qa.mix.saved_version must be a positive integer",
        id="saved-version-0",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(saved_version="3")},
        "qa.mix.saved_version must be a positive integer",
        id="saved-version-str",
    ),
    pytest.param(
        {**MIX_BASE, "mix": _mix(saved_version=None)},
        "qa.mix.saved_version must be a positive integer",
        id="saved-version-null",
    ),
    pytest.param({**MIX_BASE, "mix": _mix(color="blue")}, "unknown field 'qa.mix.color'", id="unknown-key"),
    pytest.param(
        {**MIN_QA, **ALLOCATED, "mix": MIX}, "qa.mix cannot be combined with qa.allocation", id="allocation"
    ),
    pytest.param({**SHOOTOUT_QA, "mix": MIX}, "qa.mix cannot be combined with qa.shootout", id="shootout"),
    pytest.param(
        {**LOCAL_DOCKER_QA, "mix": MIX}, "qa.mix cannot be combined with local-docker", id="local-docker"
    ),
]


def _without_mix(qa: dict) -> dict:
    return {key: value for key, value in qa.items() if key != "mix"}


def _pairs(findings: list) -> list[tuple[str, str]]:
    return [(f.severity, f.message) for f in findings]


def _as_older_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(factory_md, "_QA_KEYS", factory_md._QA_KEYS - {"mix"})
    monkeypatch.setattr(factory_md, "_qa_mix", lambda qa, shootout: (None, []))


def test_qa_mix_parses_in_canonical_order() -> None:
    reversed_envs = dict(reversed(list(MIX_ENVIRONMENTS.items())))
    config, findings = parse_factory_md(qa_text({**MIX_BASE, "mix": _mix(environments=reversed_envs)}))
    assert findings == []
    assert config is not None and config.qa is not None
    assert config.qa.mix == QaMix(
        revision=7,
        environments=(
            ("claude-cloud", "qa-claude"),
            ("cursor-cloud", "qa-cursor"),
            ("gemini-cloud", "qa-gemini"),
        ),
        saved_version=3,
    )
    without_saved = {k: v for k, v in MIX.items() if k != "saved_version"}
    config, findings = parse_factory_md(qa_text({**MIX_BASE, "mix": without_saved}))
    assert findings == []
    assert config.qa.mix.saved_version is None


@pytest.mark.parametrize(("qa", "message"), MIX_BAD)
def test_bad_qa_mix_is_refused_strict(tmp_path: Path, qa: dict, message: str) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, with_qa(qa)))
    assert config is None
    errors = [f.message for f in findings if f.severity == "error"]
    assert errors[0] == message


@pytest.mark.parametrize(("qa", "message"), MIX_BAD)
def test_lenient_bad_qa_mix_disables_only_mix(qa: dict, message: str) -> None:
    config, findings = parse_factory_md(qa_text(qa), strict=False)
    plain, plain_findings = parse_factory_md(qa_text(_without_mix(qa)), strict=False)
    assert plain_findings == []
    assert config is not None and config.qa is not None
    assert config.qa.mix is None
    assert config.qa == plain.qa
    assert {f.severity for f in findings} == {"warning"}
    assert findings[0].message == message
    assert findings[-1].message == f"qa.mix is off: {message}"


def test_lenient_bad_qa_mix_keeps_allocation() -> None:
    config, _findings = parse_factory_md(qa_text({**MIN_QA, **ALLOCATED, "mix": MIX}), strict=False)
    assert config.qa.allocation == QaAllocation(revision=1, weights=(("claude-cloud", 95), ("cursor-cloud", 5)))
    assert config.qa.mix is None


def test_older_reader_without_mix_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _as_older_reader(monkeypatch)
    text = qa_text({**MIX_BASE, "mix": MIX})
    config, findings = parse_factory_md(text, strict=False)
    plain, _ = parse_factory_md(qa_text(MIX_BASE), strict=False)
    assert config is not None and config.qa is not None
    assert (config.qa.runners, config.qa.gate, config.qa.visual_hold) == (plain.qa.runners, "block", False)
    assert config.qa.mix is None
    assert _pairs(findings) == [("warning", "unknown field 'qa.mix'")]

    config, findings = parse_factory_md(text)
    assert config is None
    assert _pairs(findings) == [("error", "unknown field 'qa.mix'")]
    config, _ = load_factory_md(write_factory(tmp_path, with_qa({**MIX_BASE, "mix": MIX})))
    assert config is None


def test_gemini_cloud_runner_is_still_rejected(tmp_path: Path) -> None:
    qa = {**MIX_BASE, "runners": ["claude-cloud", "gemini-cloud"], "mix": MIX}
    config, findings = load_factory_md(write_factory(tmp_path, with_qa(qa)))
    assert config is None
    assert ("error", "qa.runners[1] must be claude-cloud, cursor-cloud or local-docker") in _pairs(findings)
    config, findings = parse_factory_md(qa_text(qa), strict=False)
    assert config is not None and config.qa is not None
    assert [runner.name for runner in config.qa.runners] == ["claude-cloud"]
    assert ("warning", "qa.runners[1] must be claude-cloud, cursor-cloud or local-docker") in _pairs(findings)


def test_disabled_qa_mix_is_none() -> None:
    for qa in ({**MIX_BASE, "mix": {"enabled": False}}, {**MIN_QA, **ALLOCATED, "mix": _mix(enabled=False)}):
        config, findings = parse_factory_md(qa_text(qa))
        assert findings == []
        assert config.qa is not None and config.qa.mix is None
    config, findings = parse_factory_md(qa_text({**MIX_BASE, "mix": {"enabled": False, "revision": 0}}))
    assert config is None
    assert _pairs(findings) == [("error", "qa.mix.revision must be an integer from 1 to 1000000000")]


def test_qa_mix_change_is_a_trust_change() -> None:
    base = qa_text({**MIX_BASE, "mix": MIX})
    assert trust_front_matter_changed(base, qa_text({**MIX_BASE, "mix": _mix(revision=8)})) is True
    assert trust_front_matter_changed(qa_text(MIX_BASE), base) is True


PRE_MIX_QA_FIELDS = {
    "runners", "lane", "profile", "gate", "visual_hold", "shootout", "lanes", "paths",
    "full_rerun_lines", "setup", "fixtures_load", "outside", "secrets", "verify",
    "timeout_minutes", "evidence", "exploration", "allocation",
}  # fmt: skip


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(ROOT_FACTORY_MD, id="root-factory-md"),
        pytest.param("---\n" + yaml.safe_dump(VALID, sort_keys=False) + TICKET_QA + "---\n", id="ticket-qa"),
        pytest.param(qa_text({**MIN_QA, **ALLOCATED}), id="allocated"),
        pytest.param(
            qa_text(
                {
                    **MIN_QA,
                    **ALLOCATED,
                    "runners": ["cursor-cloud", "claude-cloud"],
                    "allocation": {"revision": 1, "weights": ALLOCATED["allocation"]["weights"][::-1]},
                }
            ),
            id="allocated-reversed",
        ),
        pytest.param(qa_text({**MIN_QA, **_weights(("claude-cloud", 0), ("cursor-cloud", 0))}), id="zero-weights"),
        pytest.param(qa_text(LOCAL_DOCKER_QA), id="local-docker"),
        pytest.param(qa_text(SHOOTOUT_QA), id="shootout"),
    ],
)
@pytest.mark.parametrize("strict", [True, False])
def test_without_qa_mix_config_is_unchanged(
    text: str, strict: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, findings = parse_factory_md(text, strict=strict)
    if config is not None and config.qa is not None:
        assert config.qa.mix is None
    _as_older_reader(monkeypatch)
    assert parse_factory_md(text, strict=strict) == (config, findings)


def test_qa_mix_is_the_only_new_qa_field() -> None:
    names = [f.name for f in fields(QaConfig)]
    assert set(names) - {"mix", "lane_profiles"} == PRE_MIX_QA_FIELDS
    assert names[-2:] == ["mix", "lane_profiles"]

def _with_root_qa(text: str, qa: str) -> str:
    return re.sub(r"^qa:\n(?:  .*\n)*", "", text, count=1, flags=re.M).replace("---\n", f"---\n{qa}", 1)


def test_trust_change_when_only_qa_differs() -> None:
    base = _with_root_qa(ROOT_FACTORY_MD, "qa:\n  enabled: false\n")
    head = _with_root_qa(ROOT_FACTORY_MD, "qa:\n  enabled: true\n")
    assert trust_front_matter_changed(base, head) is True
    assert trust_front_matter_changed(ROOT_FACTORY_MD, head) is True


def test_a_qa_scalar_that_changes_only_its_type_is_a_trust_change() -> None:
    base = qa_text(MIN_QA)
    head = qa_text({**MIN_QA, "enabled": 1})
    assert parse_factory_md(base, strict=False)[0].qa is not None
    assert parse_factory_md(head, strict=False)[0].qa is None
    assert trust_front_matter_changed(base, head) is True


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("qa:\n  enabled: true\n", "qa:\n  enabled: 1\n"),
        ("qa:\n  lanes: 1\n", "qa:\n  lanes: 1.0\n"),
        ("qa:\n  shootout: false\n", "qa:\n  shootout: 0\n"),
        ("ci:\n  branches: [main]\n  local_checks: [1]\n", "ci:\n  branches: [main]\n  local_checks: [true]\n"),
        ("qa:\n  1: x\n", "qa:\n  true: x\n"),
    ],
)
def test_a_trust_scalar_that_changes_only_its_type_is_a_trust_change(before: str, after: str) -> None:
    base = _with_root_qa(ROOT_FACTORY_MD, before)
    head = _with_root_qa(ROOT_FACTORY_MD, after)
    assert trust_front_matter_changed(base, head) is True
    assert trust_front_matter_changed(base, base) is False


def test_no_trust_change_when_qa_is_identical() -> None:
    base = _with_root_qa(ROOT_FACTORY_MD, "qa:\n  enabled: true\n")
    head = _with_root_qa(_edit("## Context\n", "## Context\n- A new Context note.\n"), "qa:\n  enabled: true\n")
    assert trust_front_matter_changed(base, head) is False


STOP_ON_MESSAGE = "review.stop_on must be rounds or convergence"


def _stop_on(value: object) -> str:
    data = copy.deepcopy(VALID)
    data["review"]["stop_on"] = value
    return "---\n" + yaml.safe_dump(data, sort_keys=False) + "---\n"


def test_stop_on_defaults_to_rounds() -> None:
    config, findings = parse_factory_md("---\n" + yaml.safe_dump(VALID, sort_keys=False) + "---\n")
    assert findings == []
    assert config is not None and config.stop_on == "rounds"


@pytest.mark.parametrize("value", ["rounds", "convergence"])
def test_stop_on_parses_both_values(value: str) -> None:
    config, findings = parse_factory_md(_stop_on(value))
    assert findings == []
    assert config is not None and config.stop_on == value


@pytest.mark.parametrize("value", ["always", 3, True, None, ["convergence"]])
def test_stop_on_refuses_anything_else(value: object) -> None:
    config, findings = parse_factory_md(_stop_on(value))
    assert config is None
    assert [(f.severity, f.message) for f in findings] == [("error", STOP_ON_MESSAGE)]
    lenient, warned = parse_factory_md(_stop_on(value), strict=False)
    assert lenient is not None and lenient.stop_on == "rounds"
    assert [(f.severity, f.message) for f in warned] == [("warning", STOP_ON_MESSAGE)]


def test_check_config_refuses_an_unknown_stop_on(tmp_path: Path) -> None:
    path = tmp_path / "factory.md"
    path.write_text(_stop_on("always"), encoding="utf-8")
    result = run_orch(["check-config", "--factory", str(path)])
    assert result.returncode != 0
    assert STOP_ON_MESSAGE in result.stdout + result.stderr


def factory_text(rule_engine_line: str) -> str:
    raw = yaml.safe_dump(VALID, sort_keys=False)
    return f"---\n{raw}{rule_engine_line}---\n"


def test_rule_engine_defaults_to_off() -> None:
    config, findings = parse_factory_md(factory_text(""))
    assert findings == []
    assert config is not None
    assert config.rule_engine == "off"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("rule_engine: on\n", "on"),
        ("rule_engine: off\n", "off"),
        ("rule_engine: 'on'\n", "on"),
        ("rule_engine: \"off\"\n", "off"),
    ],
    ids=["bare-on", "bare-off", "quoted-on", "quoted-off"],
)
def test_rule_engine_reads_bare_and_quoted_on_off(line: str, expected: str) -> None:
    config, findings = parse_factory_md(factory_text(line))
    assert findings == []
    assert config is not None
    assert config.rule_engine == expected


@pytest.mark.parametrize(
    "line",
    ["rule_engine: 'true'\n", "rule_engine: 1\n", "rule_engine: maybe\n", "rule_engine: [on]\n"],
    ids=["quoted-true", "one", "maybe", "list"],
)
def test_rule_engine_refuses_a_bad_value(line: str) -> None:
    config, findings = parse_factory_md(factory_text(line))
    assert config is None
    assert [finding.message for finding in findings] == ["rule_engine must be on or off"]


def test_a_lenient_read_of_a_bad_rule_engine_warns_and_stays_off() -> None:
    config, findings = parse_factory_md(factory_text("rule_engine: maybe\n"), strict=False)
    assert config is not None
    assert config.rule_engine == "off"
    assert [(finding.severity, finding.message) for finding in findings] == [
        ("warning", "rule_engine must be on or off")
    ]


def test_check_config_refuses_a_bad_rule_engine(tmp_path: Path) -> None:
    path = tmp_path / "factory.md"
    path.write_text(factory_text("rule_engine: maybe\n"), encoding="utf-8")
    result = run_orch(["check-config", "--factory", str(path)])

    assert result.returncode != 0
    assert "rule_engine must be on or off" in result.stdout + result.stderr


def test_flipping_rule_engine_is_a_trust_change() -> None:
    assert trust_front_matter_changed(
        ROOT_FACTORY_MD, _edit("rule_engine: on\n", "rule_engine: off\n")
    ) is True


def test_this_repo_turns_the_rule_engine_on() -> None:
    config, findings = parse_factory_md(ROOT_FACTORY_MD)
    assert findings == []
    assert config is not None
    assert config.rule_engine == "on"


def test_this_repo_runs_live_app_qa_in_block_mode() -> None:
    from lib.feeder_gates import path_matches

    config, findings = parse_factory_md(ROOT_FACTORY_MD)
    assert findings == []
    assert config.verify == "none"
    qa = config.qa
    assert qa.verify == "verify-factory"
    assert (qa.gate, qa.visual_hold) == ("block", False)
    assert [(runner.name, runner.environment) for runner in qa.runners] == [
        ("cursor-cloud", "factory-qa"),
        ("claude-cloud", "factory-qa"),
    ]
    assert qa.paths
    assert path_matches(qa.paths, "lib/dashboard_pages/floor.py")
    assert path_matches(qa.paths, "lib/dashboard_static/js/inbox.js")
    assert path_matches(qa.paths, "deploy/factory-dashboard-http.py")
    assert not path_matches(qa.paths, "lib/qa_cloud.py")
    assert not path_matches(qa.paths, "docs/SPEC.md")
    assert qa.lane.base_url.startswith("http://127.0.0.1:")


def test_human_reviewers_are_logins_and_a_trust_field(tmp_path: Path) -> None:
    config, findings = load_factory_md(
        write_factory(tmp_path, {**VALID, "human_reviewers": ["olivermillard", "KonstantineBiganashvili"]})
    )
    assert findings == []
    assert config is not None
    assert config.human_reviewers == ("olivermillard", "KonstantineBiganashvili")
    absent, _ = load_factory_md(write_factory(tmp_path, VALID))
    assert absent is not None and absent.human_reviewers == ()
    base = _with_root_qa(ROOT_FACTORY_MD, "human_reviewers: [olivermillard]\n")
    head = _with_root_qa(ROOT_FACTORY_MD, "human_reviewers: [olivermillard, stranger]\n")
    assert trust_front_matter_changed(base, head) is True


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("olivermillard", "human_reviewers must be a list"),
        (["bad login"], "human_reviewers[0] must be a GitHub login"),
        ([7], "human_reviewers[0] must be a GitHub login"),
        (["olivermillard", "OliverMillard"], "human_reviewers[1] is listed twice"),
    ],
)
def test_human_reviewers_rejects_what_is_not_a_login_list(
    tmp_path: Path, value: object, message: str
) -> None:
    path = write_factory(tmp_path, {**VALID, "human_reviewers": value})
    assert messages(path) == [message]


def test_the_aut0_example_names_its_human_reviewers() -> None:
    aut0, _ = load_factory_md(ROOT / "examples/aut0/factory.md")
    assert aut0 is not None
    assert aut0.human_reviewers == ("olivermillard", "KonstantineBiganashvili")


def with_local_gate(value: object) -> dict:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"], "local_gate": value}
    return data


@pytest.mark.parametrize("timeout", [1, 1800])
def test_ci_local_gate_parses_to_its_command_and_timeout(tmp_path: Path, timeout: int) -> None:
    path = write_factory(tmp_path, with_local_gate({"command": "make gate", "timeout_seconds": timeout}))
    config, findings = load_factory_md(path)

    assert findings == []
    assert config is not None
    assert config.ci_local_gate == CheckCommand("make gate", timeout)


GRACE_MESSAGE = "ci.silence_grace_minutes must be an integer from 1 to 60"


def silence_grace(value: object | None = None, *, present: bool = True) -> dict:
    data = copy.deepcopy(VALID)
    ci: dict = {"branches": ["main"]}
    if present:
        ci["silence_grace_minutes"] = value
    data["ci"] = ci
    return data


def test_silence_grace_defaults_to_10_when_the_key_is_absent(tmp_path: Path) -> None:
    missing, missing_findings = load_factory_md(write_factory(tmp_path, copy.deepcopy(VALID)))
    absent, absent_findings = load_factory_md(
        write_factory(tmp_path, silence_grace(present=False))
    )

    assert missing_findings == [] and absent_findings == []
    assert missing is not None and missing.ci_silence_grace_minutes == 10
    assert absent is not None and absent.ci_silence_grace_minutes == 10


@pytest.mark.parametrize("minutes", [1, 60])
def test_silence_grace_accepts_1_and_60(tmp_path: Path, minutes: int) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, silence_grace(minutes)))

    assert findings == []
    assert config is not None and config.ci_silence_grace_minutes == minutes


@pytest.mark.parametrize("value", [0, 61, True, "10", 10.0, None])
def test_silence_grace_refuses_bounds_and_types(tmp_path: Path, value: object) -> None:
    text = write_factory(tmp_path, silence_grace(value)).read_text(encoding="utf-8")

    for strict in (True, False):
        config, findings = parse_factory_md(text, strict=strict)
        assert config is None
        assert [(finding.severity, finding.message) for finding in findings] == [
            ("error", GRACE_MESSAGE)
        ]


def test_ci_local_gate_is_unset_without_the_key(tmp_path: Path) -> None:
    data = copy.deepcopy(VALID)
    data["ci"] = {"branches": ["main"]}
    config, _ = load_factory_md(write_factory(tmp_path, data))

    assert config is not None and config.ci_local_gate is None


LOCAL_GATE_TIMEOUT = "ci.local_gate.timeout_seconds must be an integer from 1 to 1800"
LOCAL_GATE_COMMAND = "ci.local_gate.command must be a non-empty string"
BAD_LOCAL_GATES = [
    ("make gate", "ci.local_gate must be a mapping"),
    (["make gate"], "ci.local_gate must be a mapping"),
    (None, "ci.local_gate must be a mapping"),
    ({"command": "make", "timeout_seconds": 60, "env": {}}, "unknown field 'ci.local_gate.env'"),
    ({"timeout_seconds": 60}, LOCAL_GATE_COMMAND),
    ({"command": "", "timeout_seconds": 60}, LOCAL_GATE_COMMAND),
    ({"command": "  ", "timeout_seconds": 60}, LOCAL_GATE_COMMAND),
    ({"command": ["make"], "timeout_seconds": 60}, LOCAL_GATE_COMMAND),
    ({"command": "make", "timeout_seconds": 0}, LOCAL_GATE_TIMEOUT),
    ({"command": "make", "timeout_seconds": 1801}, LOCAL_GATE_TIMEOUT),
    ({"command": "make", "timeout_seconds": True}, LOCAL_GATE_TIMEOUT),
    ({"command": "make", "timeout_seconds": "60"}, LOCAL_GATE_TIMEOUT),
    ({"command": "make", "timeout_seconds": None}, LOCAL_GATE_TIMEOUT),
    ({"command": "make", "timeout_seconds": 60.0}, LOCAL_GATE_TIMEOUT),
    ({"command": "make"}, LOCAL_GATE_TIMEOUT),
]


@pytest.mark.parametrize(("value", "message"), BAD_LOCAL_GATES)
def test_ci_local_gate_refuses_bad_shapes(tmp_path: Path, value: object, message: str) -> None:
    config, findings = load_factory_md(write_factory(tmp_path, with_local_gate(value)))

    assert config is None
    assert message in [finding.message for finding in findings]


@pytest.mark.parametrize(("value", "message"), BAD_LOCAL_GATES)
def test_check_config_refuses_a_bad_ci_local_gate(tmp_path: Path, value: object, message: str) -> None:
    path = write_factory(tmp_path, with_local_gate(value))
    result = run_orch(["check-config", "--factory", str(path)])

    assert result.returncode != 0
    assert message in result.stdout + result.stderr


@pytest.mark.parametrize(
    "value",
    [
        "bin/orch",
        "lib/dashboard*.py",
        "lib/dashboard_pages/**",
        "tests/fixtures/dashboard_backlog/status.json",
        ".github/workflows/*.yml",
    ],
)
def test_is_repo_glob_accepts_repo_relative_paths_and_globs(value: str) -> None:
    assert is_repo_glob(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/etc/passwd",
        "../secret.py",
        "lib/../secret.py",
        "lib//cli.py",
        "lib/cli.py/",
        "lib/with space.py",
        None,
        123,
    ],
)
def test_is_repo_glob_rejects_unsafe_and_invalid_values(value: object) -> None:
    assert is_repo_glob(value) is False


def test_capabilities_are_off_unless_a_repo_opts_in() -> None:
    config, findings = parse_factory_md(f"---\n{yaml.safe_dump(VALID)}---\n")
    assert findings == []
    assert config is not None and config.capabilities == {}


@pytest.mark.parametrize(("extra", "max_age"), [({}, 1800), ({"max_age_seconds": 900}, 900)])
def test_capabilities_docker_reads_its_paths_and_age(extra: dict, max_age: int) -> None:
    data = {**VALID, "capabilities": {"docker": {"paths": ["supabase/**", "db/"], **extra}}}
    config, findings = parse_factory_md(f"---\n{yaml.safe_dump(data)}---\n")
    assert findings == []
    assert config is not None
    assert config.capabilities == {
        "docker": factory_md.HostCapabilityRule(paths=("supabase/**", "db/"), max_age_seconds=max_age)
    }


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (["docker"], "capabilities must be a mapping"),
        ({"docker": ["supabase/**"]}, "capabilities.docker must be a mapping"),
        ({"docker": {}}, "capabilities.docker.paths must list at least one path"),
        ({"docker": {"paths": "supabase/**"}}, "capabilities.docker.paths must be a list"),
        ({"docker": {"paths": ["/etc"]}}, "capabilities.docker.paths[0] must be a repo-relative path or glob"),
        *(
            (
                {"docker": {"paths": ["supabase/**"], "max_age_seconds": bad}},
                "capabilities.docker.max_age_seconds must be an integer from 1 to 86400",
            )
            for bad in (0, 86401, True, "1800")
        ),
        ({"docker": {"paths": ["supabase/**"], "path": []}}, "unknown field 'capabilities.docker.path'"),
        ({"podman": {"paths": ["supabase/**"]}}, "unknown field 'capabilities.podman'"),
    ],
)
def test_bad_capabilities_are_named(tmp_path: Path, value: object, message: str) -> None:
    assert message in messages(write_factory(tmp_path, {**VALID, "capabilities": value}))


def test_a_capability_newer_than_the_running_code_only_warns_the_poller() -> None:
    text = f"---\n{yaml.safe_dump({**VALID, 'capabilities': {'podman': {'paths': ['a/**']}}})}---\n"
    config, findings = parse_factory_md(text, strict=False)
    assert config is not None and config.capabilities == {}
    assert [finding.severity for finding in findings] == ["warning"]


def test_a_pr_cannot_drop_a_capability_rule_without_a_trust_change() -> None:
    base = f"---\n{yaml.safe_dump({**VALID, 'capabilities': {'docker': {'paths': ['supabase/**']}}})}---\n"
    assert trust_front_matter_changed(base, f"---\n{yaml.safe_dump(VALID)}---\n") is True
    assert trust_front_matter_changed(base, base + "New prose\n") is False
