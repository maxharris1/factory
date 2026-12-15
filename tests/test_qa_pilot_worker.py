from __future__ import annotations

import json
import re
import shlex
from dataclasses import replace

import pytest

from lib import qa_exploration
from lib.brief import BriefError, render_qa_brief
from lib.brief.qa import POST_BOOT_HEADING, PostBoot
from tests.regenerate_brief_snapshots import BASE_COMMIT, HEAD, QA_CASES, QA_FACTS, QA_SNAPSHOTS
from tests.test_qa_brief import MANIFEST, sections

REQUEST = {"scenario": 'Say "hi"\nthen wait', "minutes": 5, "nested": {"b": [1, 2], "a": None}}
SCOPE = PostBoot(
    revision=HEAD,
    run_id=QA_FACTS.run_id,
    lane_id="lane-1",
    lane_no=QA_FACTS.lane,
    attempt=2,
    runner="claude-cloud",
    deadline_epoch=1765800000.5,
    timeout_minutes=12,
    request=json.dumps(REQUEST, indent=2),
)
PILOT = replace(QA_FACTS, post_boot=SCOPE)
SECTION = "Post-boot investigation (optional)"


def _command(section: str) -> list[str]:
    body = re.search(r"\n(`{3,})\n(.*?)\n\1", section, re.S).group(2)
    assert "\n" not in body
    return shlex.split(body)


def test_post_boot_section_orders_between_result_and_handover_and_guarantees_handover() -> None:
    brief = render_qa_brief(PILOT, "claude-cloud")
    names = list(sections(brief))
    assert names[names.index("Result file") + 1:names.index("Result file") + 3] == [SECTION, "Hand-over"]
    assert brief.count(POST_BOOT_HEADING) == 1
    assert brief.count("\n## Hand-over\n") == 1
    prose = sections(brief)[SECTION].split("\n\n", 1)[0]
    for point in (
        "only after `/tmp/swarm-42/worker-1/result.json` is written",
        "from the base clone you started in, not the second worktree",
        "Never edit `result.json`, any listed artifact or the verdict checkpoint",
        "never changes a scenario verdict",
        "when `bin/orch` is missing, the command times out or it declines an offer, go straight on to Hand-over",
    ):
        assert point in prose


@pytest.mark.parametrize("runner", ["claude-cloud", "cursor-cloud"])
def test_post_boot_command_quotes_scope_and_canonical_request_for_each_runner(runner: str) -> None:
    facts = replace(PILOT, post_boot=replace(SCOPE, runner=runner))
    argv = _command(sections(render_qa_brief(facts, runner))[SECTION])
    assert argv[:5] == ["timeout", "12m", "bin/orch", "qa", "lane-investigate"]
    flags = dict(zip(argv[5::2], argv[6::2], strict=True))
    assert flags == {
        "--run": "qa-run-7",
        "--lane": "lane-1",
        "--lane-no": "1",
        "--attempt": "2",
        "--runner": runner,
        "--commit": HEAD,
        "--folder": "/tmp/swarm-42/worker-1",
        "--deadline-epoch": "1765800000.5",
        "--request": json.dumps(REQUEST, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    }
    assert json.loads(flags["--request"]) == REQUEST


@pytest.mark.parametrize(("deadline", "shown"), [(1765800000, "1765800000"), (1765800000.0, "1765800000"),
                                                 (1e12 + 0.25, "1000000000000.25")])
def test_post_boot_deadline_prints_without_exponent(deadline: float, shown: str) -> None:
    facts = replace(PILOT, post_boot=replace(SCOPE, deadline_epoch=deadline))
    argv = _command(sections(render_qa_brief(facts, "claude-cloud"))[SECTION])
    assert argv[argv.index("--deadline-epoch") + 1] == shown


def test_base_lane_records_the_base_commit() -> None:
    facts = replace(QA_CASES["regression"], post_boot=replace(SCOPE, revision=BASE_COMMIT, lane_no=2))
    argv = _command(sections(render_qa_brief(facts, "claude-cloud"))[SECTION])
    assert argv[argv.index("--commit") + 1] == BASE_COMMIT
    assert argv[argv.index("--folder") + 1] == "/tmp/swarm-42/worker-2"


BAD = {
    "not a scope": {"post_boot": {"revision": HEAD}},
    "short revision": {"revision": HEAD[:39]},
    "uppercase revision": {"revision": HEAD.upper()},
    "base revision on a head lane": {"revision": BASE_COMMIT},
    "bad run_id": {"run_id": "qa run"},
    "dot run_id": {"run_id": ".."},
    "other run_id": {"run_id": "qa-run-8"},
    "bad lane_id": {"lane_id": "lane/1"},
    "dot lane_id": {"lane_id": "."},
    "other lane_no": {"lane_no": 2},
    "bool lane_no": {"lane_no": True},
    "zero attempt": {"attempt": 0},
    "bool attempt": {"attempt": True},
    "unknown runner": {"runner": "codex-cloud"},
    "other runner": {"runner": "cursor-cloud"},
    "bool deadline": {"deadline_epoch": True},
    "zero deadline": {"deadline_epoch": 0},
    "negative deadline": {"deadline_epoch": -1.5},
    "nan deadline": {"deadline_epoch": float("nan")},
    "inf deadline": {"deadline_epoch": float("inf")},
    "string deadline": {"deadline_epoch": "1765800000"},
    "bool timeout": {"timeout_minutes": True},
    "zero timeout": {"timeout_minutes": 0},
    "long timeout": {"timeout_minutes": 121},
    "bytes request": {"request": b"{}"},
    "invalid request": {"request": "{"},
    "list request": {"request": "[]"},
    "nan request": {"request": '{"a": NaN}'},
    "nul request": {"request": '{"a": "\x00"}'},
    "surrogate request": {"request": '{"a": "\\ud800"}'},
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_post_boot_validation_refuses_bad_scope(case: str) -> None:
    change = BAD[case]
    scope = change["post_boot"] if "post_boot" in change else replace(SCOPE, **change)
    with pytest.raises(BriefError):
        render_qa_brief(replace(QA_FACTS, post_boot=scope), "claude-cloud")


@pytest.mark.parametrize("case", sorted(QA_CASES))
def test_no_pilot_brief_matches_snapshots_and_preserves_callback_path(case: str) -> None:
    facts = QA_CASES[case]
    assert facts.post_boot is None
    brief = render_qa_brief(facts, "claude-cloud")
    assert brief.encode("utf-8") == (QA_SNAPSHOTS / f"{case}.txt").read_bytes()
    assert brief == render_qa_brief(facts, "cursor-cloud")
    assert POST_BOOT_HEADING not in brief


@pytest.mark.parametrize("facts", [replace(QA_FACTS, environment_manifest=MANIFEST),
                                   replace(PILOT, environment_manifest=MANIFEST)], ids=["callback", "pilot"])
def test_exploration_still_lands_before_the_one_handover(facts: object) -> None:
    exploration = "## Measured exploration\nExplore."
    brief = qa_exploration.with_exploration(render_qa_brief(facts, "claude-cloud"), exploration)
    names = list(sections(brief))
    assert names.count("Hand-over") == 1
    assert names[names.index("Hand-over") - 1] == "Measured exploration"
    assert ("Environment manifest" in names) and ((SECTION in names) == (facts.post_boot is not None))
