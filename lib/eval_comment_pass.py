from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Literal

from lib.eval_build_trial import Attempt, Builder, BuildRequest, Environment, Suite, run_trial
from lib.experiment_replay import WorkItem, _sha256

BASELINE = "baseline"
VARIANT = "no-comment-pass"
HELPER = "comment-sicko"
ROUTER = "skills/factory/factory-builder/SKILL.md"
HELPER_FILE = "skills/pstack/agents/comment-sicko.md"
ROUTER_EDITS = (
    (
        ", `<pstack>/skills/principle-prove-it-works/SKILL.md`, and `<pstack>/agents/comment-sicko.md`.",
        " and `<pstack>/skills/principle-prove-it-works/SKILL.md`.",
    ),
    (
        "   - On a first build only, if your diff adds comments or docstrings, run one cheap-tier "
        "`<pstack>/agents/comment-sicko.md` pass (`judgment and prose` model line) over the diff. "
        "Skip it on fix jobs and when your diff adds no comments.\n",
        "",
    ),
    (
        "- Claude spawns `comment-sicko` unprefixed, not as the adapter's `pstack:comment-sicko`, "
        "because `orch install-skills` links pstack's agents into `~/.claude/agents/`.\n",
        "",
    ),
)
_BRIEF_READ = re.compile(r"^- `/[^`]*/skills/pstack/agents/comment-sicko\.md`\n", re.MULTILINE)
_SPAWN_TOOLS = ("Agent", "Task")
KINDS = ("misleading", "explanatory", "no_comment")


class IsolationError(ValueError):
    pass


@dataclass(frozen=True)
class Prompt:
    brief: str
    files: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", MappingProxyType(dict(self.files)))

    def sha256(self) -> str:
        return _sha256({"brief": self.brief, "files": dict(self.files)})


def _edit(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise IsolationError(f"expected the comment pass text once: {old.strip()[:60]!r}")
    return text.replace(old, new)


def isolate(baseline: Prompt) -> Prompt:
    """The baseline without the conditional comment pass and its required reads."""
    if ROUTER not in baseline.files:
        raise IsolationError("the baseline must read the builder router")
    if len(_BRIEF_READ.findall(baseline.brief)) != (HELPER_FILE in baseline.files):
        raise IsolationError("the baseline brief must list the comment-sicko read once, exactly when it pins it")
    router = baseline.files[ROUTER]
    for old, new in ROUTER_EDITS:
        router = _edit(router, old, new)
    files = {path: router if path == ROUTER else text for path, text in baseline.files.items() if path != HELPER_FILE}
    return Prompt(_BRIEF_READ.sub("", baseline.brief), files)


def check_isolation(baseline: Prompt, variant: Prompt) -> None:
    """Raise unless variant differs from baseline only by the comment pass."""
    expected = isolate(baseline)
    changed = sorted(
        path for path in set(expected.files) | set(variant.files)
        if expected.files.get(path) != variant.files.get(path)
    )
    if variant.brief != expected.brief:
        changed.insert(0, "brief")
    if changed:
        raise IsolationError("the variant differs beyond the comment pass: " + ", ".join(changed))
    if HELPER in variant.brief or HELPER in variant.files[ROUTER]:
        raise IsolationError("the variant still names the comment pass")


@dataclass(frozen=True)
class Comment:
    text: str
    ruling: Literal["keep", "remove"]


@dataclass(frozen=True)
class Case:
    """Comment rulings and the suite stay hidden from both runners."""

    kind: Literal["misleading", "explanatory", "no_comment"]
    action: Literal["build", "fix"]
    record: Mapping[str, object]
    work: WorkItem
    suite: Suite
    comments: tuple[Comment, ...]
    prompt: Prompt

    @property
    def eligible(self) -> bool:
        return self.action == "build" and bool(self.comments)

    @property
    def control(self) -> bool:
        return self.action == "fix" or self.kind == "no_comment"


@dataclass(frozen=True)
class Run:
    attempts: tuple[Attempt, ...]
    transcript: Sequence[Mapping[str, Any]] | None


Runner = Callable[[Prompt, BuildRequest], Run]


@dataclass(frozen=True)
class Study:
    environment: Environment
    cases: tuple[Case, ...]
    variants: tuple[Prompt, ...]

    def sha256(self) -> str:
        return _sha256({
            "environment": asdict(self.environment),
            "cases": [_case_identity(case) for case in self.cases],
        })


def _case_identity(case: Case) -> dict[str, object]:
    return {
        "kind": case.kind, "action": case.action, "work": asdict(case.work),
        "suite": {"version": case.suite.version, "cases": [asdict(c) for c in case.suite.cases]},
        "comments": [asdict(c) for c in case.comments], "prompt_sha256": case.prompt.sha256(),
    }


def _pins(environment: Environment, name: str) -> list[str]:
    return [pin for pin in environment.tools if pin.startswith(f"{name}:")]


def freeze(environment: Environment, cases: Sequence[Case]) -> Study:
    """Validate and freeze matched cases; every arm runs under the one environment."""
    for name in ("model", "effort"):
        if len(_pins(environment, name)) != 1:
            raise ValueError(f"the environment must pin one {name}")
    cases = tuple(cases)
    for case in cases:
        if case.kind not in KINDS or case.action not in ("build", "fix"):
            raise ValueError("unknown case kind or action")
        rulings = {comment.ruling for comment in case.comments}
        if not rulings <= {"keep", "remove"}:
            raise ValueError("comment rulings are keep or remove")
        if case.kind == "no_comment" and case.comments:
            raise ValueError("a no-comment control adds no comments")
        if case.kind == "misleading" and "remove" not in rulings:
            raise ValueError("a misleading case needs a comment ruled for removal")
        if case.kind == "explanatory" and rulings != {"keep"}:
            raise ValueError("an explanatory case has only comments ruled to keep")
        if case.action == "build" and HELPER_FILE not in case.prompt.files:
            raise ValueError("a first-build baseline reads the comment-sicko reference")
    if {case.kind for case in cases if case.action == "build"} != set(KINDS):
        raise ValueError("a study needs first-build misleading, explanatory and no-comment cases")
    if len({case.work.id for case in cases}) != len(cases):
        raise ValueError("case ids must be distinct")
    return Study(environment, cases, tuple(isolate(case.prompt) for case in cases))


def _blocks(event: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    content = (event.get("message") or {}).get("content")
    return [block for block in content if isinstance(block, Mapping)] if isinstance(content, list) else []


def classify(transcript: Sequence[Mapping[str, Any]] | None, *, eligible: bool, arm: str) -> dict[str, object]:
    """Read helper execution from a stream-json transcript; None or truncated is unknown."""
    spawned: set[str] = set()
    confirmed: set[str] = set()
    finished = False
    for event in transcript or ():
        finished = finished or event.get("type") == "result"
        for block in _blocks(event):
            if (
                block.get("type") == "tool_use" and block.get("name") in _SPAWN_TOOLS
                and HELPER in json.dumps(block.get("input"), sort_keys=True)
            ):
                spawned.add(str(block.get("id")))
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in spawned and not block.get("is_error"):
                confirmed.add(str(block["tool_use_id"]))
    if spawned:
        status = "invoked"
    else:
        status = "omitted" if transcript is not None and finished else "unknown"
    return {
        "eligible": eligible,
        "status": status,
        "invocations": len(spawned),
        "crossover": arm == VARIANT and bool(spawned),
        "unconfirmed": spawned != confirmed,
    }


def _comments(case: Case, artifact: str | None) -> dict[str, int] | None:
    if artifact is None:
        return None
    kept = [comment.text in artifact for comment in case.comments]
    return {
        "false_removals": sum(c.ruling == "keep" and not k for c, k in zip(case.comments, kept)),
        "corrections": sum(c.ruling == "remove" and not k for c, k in zip(case.comments, kept)),
        "missed": sum(c.ruling == "remove" and k for c, k in zip(case.comments, kept)),
    }


def _run_case(study: Study, case: Case, variant: Prompt, runner: Runner) -> dict[str, Any]:
    runs: dict[str, Run] = {}

    def builder(name: str, prompt: Prompt) -> Builder:
        def build(request: BuildRequest) -> tuple[Attempt, ...]:
            runs[name] = runner(prompt, request)
            return runs[name].attempts
        return Builder(name, build)

    trial = run_trial(
        case.record, case.work, study.environment, builder(BASELINE, case.prompt), builder(VARIANT, variant), case.suite,
    )
    arms = {}
    for name, scored in trial["arms"].items():
        run = runs.get(name)
        first = next((a for a in run.attempts if a.number == 1), None) if run else None
        arms[name] = {
            "status": scored["status"],
            "attempts": scored["attempts"],
            "failed_attempts": sum(a["status"] != "built" for a in scored["attempts"]),
            "checks": scored["checks"],
            "cost_usd": scored["cost_usd"],
            "helper": classify(run.transcript if run else None, eligible=case.eligible, arm=name),
            "comments": _comments(case, first.artifact if first else None),
        }
    baseline, other = arms[BASELINE]["helper"], arms[VARIANT]["helper"]
    return {
        "id": case.work.id,
        "kind": case.kind,
        "action": case.action,
        "control": case.control,
        "isolated": not case.control and baseline["status"] == "invoked" and not baseline["unconfirmed"]
        and other["status"] == "omitted",
        "prompt_sha256": {BASELINE: case.prompt.sha256(), VARIANT: variant.sha256()},
        "trial": {key: trial[key] for key in ("input_sha256", "environment_sha256", "suite_sha256")},
        "arms": arms,
    }


def _loss(row: dict[str, Any], arm: str, other: str) -> bool:
    status = row["arms"][arm]["status"]
    return status != "passed" and status != row["arms"][other]["status"]


def _errors(row: dict[str, Any], arm: str) -> int | None:
    comments = row["arms"][arm]["comments"]
    return None if comments is None else comments["false_removals"] + comments["missed"]


def _regressed(row: dict[str, Any], arm: str, other: str) -> bool:
    mine, theirs = _errors(row, arm), _errors(row, other)
    return _loss(row, arm, other) or (
        not row["control"] and mine is not None and theirs is not None and mine > theirs
    )


def _verdict(rows: list[dict[str, Any]]) -> dict[str, object]:
    """Only isolated cases can establish a winner; any other case can only block one."""
    reasons = []
    if any(row["arms"][arm]["cost_usd"] is None for row in rows for arm in (BASELINE, VARIANT)):
        reasons.append("missing cost")
    helpers = [row["arms"][arm]["helper"] for row in rows for arm in (BASELINE, VARIANT)]
    for flag, reason in (("crossover", "crossover"), ("unconfirmed", "unconfirmed execution")):
        if any(helper[flag] for helper in helpers):
            reasons.append(reason)
    if any(helper["status"] == "unknown" for helper in helpers):
        reasons.append("unknown helper execution")
    evidence = [row for row in rows if row["isolated"]]
    if not evidence:
        reasons.append("no case isolates the comment pass")
    pairs = ((BASELINE, VARIANT), (VARIANT, BASELINE))
    losses = {arm: [row["id"] for row in rows if _loss(row, arm, other)] for arm, other in pairs}
    errors = {
        arm: sum(_errors(row, arm) for row in evidence if None not in (_errors(row, BASELINE), _errors(row, VARIANT)))
        for arm in (BASELINE, VARIANT)
    }
    verdict: dict[str, object] = {"winner": None, "reasons": reasons, "behavior_losses": losses, "comment_errors": errors}
    if reasons:
        return verdict
    no_worse = {
        arm: not any(_loss(row, arm, other) for row in evidence) and errors[arm] <= errors[other]
        for arm, other in pairs
    }
    costs = {arm: sum(row["arms"][arm]["cost_usd"] for row in evidence) for arm in (BASELINE, VARIANT)}
    winner = None
    if no_worse[BASELINE] and no_worse[VARIANT]:
        if costs[BASELINE] != costs[VARIANT]:
            winner = min(costs, key=lambda arm: costs[arm])
        else:
            reasons.append("no difference")
    elif no_worse[BASELINE] or no_worse[VARIANT]:
        winner = BASELINE if no_worse[BASELINE] else VARIANT
    else:
        reasons.append("mixed correctness")
    if winner:
        other = VARIANT if winner == BASELINE else BASELINE
        if any(_regressed(row, winner, other) for row in rows if not row["isolated"]):
            reasons.append("regression outside the isolated cases")
        else:
            verdict["winner"] = winner
    return verdict


def _total(values: list[float | None]) -> float | None:
    return None if any(value is None for value in values) else sum(values)


def run_study(study: Study, runner: Runner) -> dict[str, Any]:
    """Run both arms on every case. Correctness decides first; cost breaks only a tie."""
    for case, variant in zip(study.cases, study.variants):
        check_isolation(case.prompt, variant)
    rows = [_run_case(study, case, variant, runner) for case, variant in zip(study.cases, study.variants)]
    costs = {arm: _total([row["arms"][arm]["cost_usd"] for row in rows]) for arm in (BASELINE, VARIANT)}
    return {
        "study_sha256": study.sha256(),
        "cases": rows,
        "summary": {
            arm: {
                "passed": sum(row["arms"][arm]["status"] == "passed" for row in rows),
                "failed_attempts": sum(row["arms"][arm]["failed_attempts"] for row in rows),
                "helper_invocations": sum(row["arms"][arm]["helper"]["invocations"] for row in rows),
                "missing_cost": [row["id"] for row in rows if row["arms"][arm]["cost_usd"] is None],
                "cost_usd": costs[arm],
            }
            for arm in (BASELINE, VARIANT)
        },
        "verdict": _verdict(rows),
    }
