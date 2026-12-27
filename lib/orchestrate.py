"""Grok Bot `orchestrate-project` interface (docs/SPEC.md F1-07).

Stable names for orchestrator routing and handoffs:

- `RouteRequest` — input. Do not add a required field.
- `FitChoice` — harness pair built for a ticket.
- `RouteDecision` — what `orch:go` posts. Families and `job` are set here.
- `choose_route(request)` — checks the factory.md pair with
  `assert_cross_family` and selects a cross-family reviewer against
  `request.built_by` when set.
- `route_from_fit(request, fit)` — cross-family check, then a decision.
- `assert_cross_family(...)` — the check-config family rule. Same family raises.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.rules_inline import backtick, html_inline, image
from markdown_it.rules_inline.state_inline import StateInline

from lib.config_home import orch_yml, present
from lib.factory_md import (
    FactoryConfig,
    family_findings,
    load_factory_md,
    resolved_family,
)
from lib.handoff import Handoff, format_comment
from lib.load import Finding, split_front_matter
from lib.orch_yml import load_orch_yml
from lib.role_router import RoutingConfig, RoutingError, central_routing, resolve_pair
from lib.schema import HARNESSES

FROM = "grok-bot"
ROLE = "orchestrator"

QuestionClass = Literal["observable", "default-able", "product"]
QUESTION_CLASSES: tuple[QuestionClass, ...] = ("observable", "default-able", "product")
JOBS = ("build", "plan")
ROOT = Path(__file__).resolve().parents[1]
StopKind = Literal["refused", "stuck", "blocked", "capped", "abandoned"]
STOPS: tuple[StopKind, ...] = ("refused", "stuck", "blocked", "capped", "abandoned")
StopActionKind = Literal["retry", "go", "replan", "escalate"]
STOP_ACTIONS: tuple[StopActionKind, ...] = ("retry", "go", "replan", "escalate")
StopTrigger = Literal["stuck", "blocked", "repeat-block", "capped", "awaiting-ok"]
STOP_TRIGGERS: tuple[StopTrigger, ...] = (
    "stuck",
    "blocked",
    "repeat-block",
    "capped",
    "awaiting-ok",
)
HeldIntent = Literal["request-changes", "approve", "overrule"]
HELD_INTENTS: tuple[HeldIntent, ...] = ("request-changes", "approve", "overrule")
RequestOrigin = Literal["factory", "relayed-factory", "owner", "ambiguous"]
REQUEST_ORIGINS: tuple[RequestOrigin, ...] = (
    "factory",
    "relayed-factory",
    "owner",
    "ambiguous",
)
RepeatOwner = Literal["factory", "max"]
StopCommand = Literal["orch retry", "kind=retry", "/go", "kind=go"]
_FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
_ORDERED_MARKER = re.compile(r"^\d{1,9}(?=[.)])")
_BACKTICK_FENCE = re.compile(r"^`{3,}[^`]*$")
_OPENER_CHARACTERS = frozenset("-+*_=#>~<[")

RECOMMENDED_NEXT = {
    "refused": (
        "Fix factory.md so orch check-config accepts it, then hand the ticket back."
    ),
    "stuck": "Factory retries by cause and replans after two retries.",
    "blocked": "Read the evidence. Max decides the unblock.",
    "capped": "Factory splits or replans. No extra round is asked of Max.",
    "abandoned": "No further work unless Max reopens it.",
}


class OrchestrateError(ValueError):
    """The skill refused to take the next step."""


class RouteError(OrchestrateError):
    """The builder and reviewer pair cannot be used."""


class GoBlocked(OrchestrateError):
    """orch:go is not allowed yet."""


class QuestionError(OrchestrateError):
    """A question record is not valid for this step."""


class StopError(OrchestrateError):
    """A stop report cannot be sent."""


@dataclass(frozen=True)
class RouteRequest:
    config: FactoryConfig
    risk: str
    urgent: bool
    summary: str
    likely_files: tuple[str, ...]
    scope_changed: bool = False
    built_by: tuple[str, str | None] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.likely_files, str):
            raise RouteError("likely_files must be a sequence of paths, not a string")
        object.__setattr__(self, "likely_files", tuple(self.likely_files))
        if self.built_by is not None:
            object.__setattr__(self, "built_by", tuple(self.built_by))


@dataclass(frozen=True)
class FitChoice:
    builder_harness: str
    builder_model: str | None
    reviewer_harness: str
    reviewer_model: str | None


@dataclass(frozen=True)
class RouteDecision:
    builder_harness: str
    builder_model: str | None
    reviewer_harness: str
    reviewer_model: str | None
    builder_family: str
    reviewer_family: str
    job: str
    urgent: bool
    risk: str
    file_count: int
    scope_changed: bool
    builder_using_reserve: bool = False
    reviewer_using_reserve: bool = False
    builder_fallback: bool = False
    reviewer_fallback: bool = False
    built_by: tuple[str, str | None] | None = None


@dataclass(frozen=True)
class ClassifiedQuestion:
    text: str
    classification: QuestionClass
    default: str | None = None
    answer: str | None = None

    def __post_init__(self) -> None:
        if self.classification not in QUESTION_CLASSES:
            raise QuestionError(
                "question class must be observable, default-able, or product"
            )
        object.__setattr__(
            self,
            "text",
            _one_line(self.text, "question text", QuestionError),
        )
        if self.classification == "default-able":
            if not isinstance(self.default, str):
                raise QuestionError("default-able question has no recorded default")
            object.__setattr__(
                self,
                "default",
                _one_line(self.default, "default", QuestionError),
            )
        elif self.default is not None:
            raise QuestionError("default is only valid on default-able")
        if self.answer is not None:
            if self.classification != "product":
                raise QuestionError("answer is only valid on product")
            object.__setattr__(
                self,
                "answer",
                _text(self.answer, "answer", QuestionError),
            )


@dataclass(frozen=True)
class Project:
    config: FactoryConfig
    review: str
    ship_notes: str
    context: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ReadResult:
    project: Project | None
    stop: StopReport | None

    def __post_init__(self) -> None:
        if (self.project is None) == (self.stop is None):
            raise OrchestrateError("read result needs exactly one of project or stop")

    @classmethod
    def of_project(cls, project: Project) -> ReadResult:
        return cls(project=project, stop=None)

    @classmethod
    def of_stop(cls, stop: StopReport) -> ReadResult:
        return cls(project=None, stop=stop)

    @property
    def is_stop(self) -> bool:
        return self.stop is not None


@dataclass(frozen=True)
class StopReport:
    stop: StopKind
    evidence: str
    next_step: str

    def __post_init__(self) -> None:
        if self.stop not in STOPS:
            raise StopError(f"unknown stop {self.stop!r}")
        if not isinstance(self.evidence, str) or self.evidence.strip() == "":
            raise StopError("stop report needs evidence")
        if not isinstance(self.next_step, str) or self.next_step.strip() == "":
            raise StopError("stop report needs a next step")


@dataclass(frozen=True)
class StopActionDecision:
    action: StopActionKind
    command: StopCommand | None
    sender: str | None
    visible: bool
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "command": self.command,
            "sender": self.sender,
            "visible": self.visible,
            "reason": self.reason,
        }


class StopLedger:
    """One report per ticket and stop. A later different stop can still be sent."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()

    def report(self, ticket: str, stop: StopReport) -> str:
        if not isinstance(stop, StopReport):
            raise StopError("stop must be a StopReport")
        if not isinstance(ticket, str) or ticket.strip() == "":
            raise StopError("ticket is empty")
        key = (ticket, stop.stop)
        if key in self._seen:
            raise StopError(f"stop {stop.stop!r} already reported")
        self._seen.add(key)
        return format_stop_report(stop)


class TicketFlow:
    """Intake order: questions, then product answers one at a time, then go."""

    def __init__(self) -> None:
        self._questions_posted = False
        self._questions: tuple[ClassifiedQuestion, ...] = ()
        self._went = False

    @property
    def questions(self) -> tuple[ClassifiedQuestion, ...]:
        return self._questions

    def post_questions(
        self,
        restatement: str,
        questions: Sequence[ClassifiedQuestion],
        *,
        visible: bool = False,
    ) -> str:
        if self._questions_posted:
            raise QuestionError("questions step already ran")
        if not isinstance(restatement, str) or restatement.strip() == "":
            raise QuestionError("restatement is empty")
        checked: list[ClassifiedQuestion] = []
        for question in questions:
            if not isinstance(question, ClassifiedQuestion):
                raise QuestionError("question must be classified")
            if question.classification == "product" and question.answer is not None:
                raise QuestionError("record a product answer with post_answer")
            checked.append(question)
        self._questions = tuple(checked)
        self._questions_posted = True
        return questions_comment(restatement, self._questions, visible=visible)

    def post_answer(
        self,
        text: str,
        answer: str,
        *,
        visible: bool = False,
    ) -> str:
        if not self._questions_posted:
            raise QuestionError("questions step has not run")
        text = _one_line(text, "question text", QuestionError)
        answer = _text(answer, "answer", QuestionError)
        current = next_product_question(self._questions)
        if current is None:
            raise QuestionError("no open product question")
        if current.text != text:
            raise QuestionError("answer the open product question first")
        updated: list[ClassifiedQuestion] = []
        replaced = False
        for question in self._questions:
            if not replaced and question == current:
                updated.append(
                    ClassifiedQuestion(
                        text=question.text,
                        classification="product",
                        answer=answer,
                    )
                )
                replaced = True
            else:
                updated.append(question)
        self._questions = tuple(updated)
        return answers_comment(text, answer, visible=visible)

    def post_answers(
        self,
        answers: Sequence[tuple[str, str]],
        *,
        visible: bool = False,
    ) -> str:
        """One answers comment for every open product question, in question order."""
        if not self._questions_posted:
            raise QuestionError("questions step has not run")
        given = _answer_pairs(answers)
        open_texts = [
            question.text
            for question in self._questions
            if question.classification == "product" and question.answer is None
        ]
        if not open_texts:
            raise QuestionError("no open product question")
        if set(given) != set(open_texts):
            raise QuestionError("answer every open product question, and only those")
        self._questions = tuple(
            replace(question, answer=given[question.text])
            if question.text in given and question.answer is None
            else question
            for question in self._questions
        )
        return answers_for(
            [(text, given[text]) for text in open_texts],
            visible=visible,
        )

    def post_go(
        self,
        decision: RouteDecision,
        verify: str,
        *,
        visible: bool = False,
    ) -> str:
        if not self._questions_posted:
            raise GoBlocked("questions step has not run")
        if self._went:
            raise GoBlocked("orch:go already posted")
        if not product_questions_cleared(self._questions):
            raise GoBlocked("product questions are open")
        self._went = True
        return go_comment(decision, verify, visible=visible)


def read_factory(path: Path) -> ReadResult:
    """Read one factory.md. Any other filename is refused before the file is opened."""
    if path.name != "factory.md":
        raise OrchestrateError("path must be factory.md")
    config, findings = load_factory_md(path)
    if config is None:
        return ReadResult.of_stop(refused_stop(findings))
    _raw, body = split_front_matter(path.read_text(encoding="utf-8"))
    sections = _sections(body)
    warnings = tuple(
        finding.message for finding in findings if finding.severity == "warning"
    )
    project = Project(
        config=config,
        review=sections.get("Review", ""),
        ship_notes=sections.get("Ship", ""),
        context=sections.get("Context", ""),
        warnings=warnings,
    )
    return ReadResult.of_project(project)


def refused_stop(findings: Sequence[Finding]) -> StopReport:
    errors = [finding.message for finding in findings if finding.severity == "error"]
    evidence = "\n".join(errors) if errors else "factory.md refused"
    return StopReport(
        stop="refused",
        evidence=evidence,
        next_step=RECOMMENDED_NEXT["refused"],
    )


def deployed_refused_harnesses(path: Path | None = None) -> tuple[str, ...]:
    """orch.yml refused_harnesses with its local overlay, () when absent. Raises RouteError when invalid."""
    path = orch_yml(path, root=ROOT)
    if not present(path):
        return ()
    config, findings = load_orch_yml(path, allow_placeholders=True, allow_template=True)
    errors = "; ".join(f.message for f in findings if f.severity == "error")
    if config is None or errors:
        raise RouteError(f"{path}: {errors}")
    return config.refused_harnesses


def choose_route(
    request: RouteRequest,
    *,
    routing: object | None = None,
    ticket_type: str | None = None,
    refused_harnesses: Sequence[str] | None = None,
    unavailable_harnesses: Sequence[str] = (),
) -> RouteDecision:
    """Resolve builder and cross-family reviewer from routing.yml / factory.md.

    The factory.md pair must pass `assert_cross_family` first, so a config
    check-config would refuse is refused here rather than routed around.
    When `routing` (a `RoutingConfig`) or `request.config.routing` is set,
    delegates to `lib.role_router.resolve_pair` with mechanical cross-family
    filtering, reading the shipped `config/routing.yml` when `routing` is
    None. Otherwise keeps legacy `factory.md` pair resolution.
    On that routing path, `refused_harnesses` of None reads the deployed
    orch.yml refusals; the legacy path ignores refusals.
    """
    _check_request(request)
    config = request.config
    assert_cross_family(
        config.builder_harness,
        config.builder_model,
        config.reviewer_harness,
        config.reviewer_model,
    )
    if routing is not None or config.routing is not None:
        if routing is not None and not isinstance(routing, RoutingConfig):
            raise RouteError("routing must be a RoutingConfig")
        try:
            if routing is None:
                routing = central_routing()
            if refused_harnesses is None:
                refused_harnesses = deployed_refused_harnesses()
            builder_slot, reviewer_slot = resolve_pair(
                routing=routing,
                factory=config,
                ticket_type=ticket_type,
                built_by=request.built_by,
                refused_harnesses=refused_harnesses,
                unavailable_harnesses=unavailable_harnesses,
            )
        except RoutingError as exc:
            raise RouteError(str(exc)) from exc
        file_count = len(request.likely_files)
        job = job_for_file_count(file_count, scope_changed=request.scope_changed)
        return RouteDecision(
            builder_harness=builder_slot.harness,
            builder_model=builder_slot.model,
            reviewer_harness=reviewer_slot.harness,
            reviewer_model=reviewer_slot.model,
            builder_family=builder_slot.family,
            reviewer_family=reviewer_slot.family,
            job=job,
            urgent=request.urgent,
            risk=request.risk,
            file_count=file_count,
            scope_changed=request.scope_changed,
            builder_using_reserve=False,
            reviewer_using_reserve=False,
            builder_fallback=builder_slot.harness != config.builder_harness,
            reviewer_fallback=reviewer_slot.harness != config.reviewer_harness,
            built_by=request.built_by,
        )
    if request.built_by is None:
        builder_harness = config.builder_harness
        builder_model = config.builder_model
    else:
        builder_harness, builder_model = request.built_by
        if builder_harness not in HARNESSES:
            raise RouteError(f"built_by harness {builder_harness!r} is unknown")
    builder_family, _ = resolved_family(builder_harness, builder_model)
    if builder_family is None:
        raise RouteError(f"built_by family not established for {builder_harness!r}")

    reviewer_candidates: list[tuple[str, str | None]] = [
        (config.reviewer_harness, config.reviewer_model),
        *((harness, None) for harness in HARNESSES if harness != config.reviewer_harness),
    ]
    chosen_reviewer: tuple[str, str | None] | None = None
    for cand_harness, cand_model in reviewer_candidates:
        cand_family, _ = resolved_family(cand_harness, cand_model)
        if cand_family is None or cand_family == builder_family:
            continue
        chosen_reviewer = (cand_harness, cand_model)
        break
    if chosen_reviewer is None:
        raise RouteError("no-fit")

    fit = FitChoice(
        builder_harness=builder_harness,
        builder_model=builder_model,
        reviewer_harness=chosen_reviewer[0],
        reviewer_model=chosen_reviewer[1],
    )
    return replace(
        route_from_fit(request, fit),
        builder_using_reserve=False,
        reviewer_using_reserve=False,
        builder_fallback=False,
        reviewer_fallback=chosen_reviewer[0] != config.reviewer_harness,
    )


def route_from_fit(request: RouteRequest, fit: FitChoice) -> RouteDecision:
    _check_request(request)
    _check_fit(fit)
    builder_family, reviewer_family = assert_cross_family(
        fit.builder_harness,
        fit.builder_model,
        fit.reviewer_harness,
        fit.reviewer_model,
    )
    file_count = len(request.likely_files)
    job = job_for_file_count(file_count, scope_changed=request.scope_changed)
    return RouteDecision(
        builder_harness=fit.builder_harness,
        builder_model=fit.builder_model,
        reviewer_harness=fit.reviewer_harness,
        reviewer_model=fit.reviewer_model,
        builder_family=builder_family,
        reviewer_family=reviewer_family,
        job=job,
        urgent=request.urgent,
        risk=request.risk,
        file_count=file_count,
        scope_changed=request.scope_changed,
        built_by=request.built_by,
    )


def assert_cross_family(
    builder_harness: str,
    builder_model: str | None,
    reviewer_harness: str,
    reviewer_model: str | None,
) -> tuple[str, str]:
    """Return (builder family, reviewer family) using the check-config rule."""
    findings = family_findings(
        builder_harness,
        builder_model,
        reviewer_harness,
        reviewer_model,
    )
    errors = [finding.message for finding in findings if finding.severity == "error"]
    if errors:
        raise RouteError(errors[0])
    builder_family, _builder_hint = resolved_family(builder_harness, builder_model)
    reviewer_family, _reviewer_hint = resolved_family(reviewer_harness, reviewer_model)
    if builder_family is None or reviewer_family is None:
        raise RouteError("same-family reviewer: family not established")
    if builder_family == reviewer_family:
        raise RouteError(
            "same-family reviewer: "
            f"builder family {builder_family!r} and "
            f"reviewer family {reviewer_family!r}"
        )
    return builder_family, reviewer_family


def job_for_file_count(count: int, *, scope_changed: bool = False) -> str:
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise RouteError("file count must be a non-negative integer")
    if not isinstance(scope_changed, bool):
        raise RouteError("scope_changed must be a boolean")
    if scope_changed or count > 3:
        return "plan"
    return "build"


def state_for_job(job: str) -> str:
    if job == "plan":
        return "planning"
    if job == "build":
        return "building"
    raise RouteError(f"unknown job {job!r}")


def product_questions_cleared(questions: Sequence[ClassifiedQuestion]) -> bool:
    return all(
        question.classification != "product" or question.answer is not None
        for question in questions
    )


def next_product_question(
    questions: Sequence[ClassifiedQuestion],
) -> ClassifiedQuestion | None:
    for question in questions:
        if question.classification == "product" and question.answer is None:
            return question
    return None


def brief_comment(
    *,
    risk: str,
    goal: str,
    acceptance_criteria: Sequence[str],
    likely_files: Sequence[str],
    done_evidence: str,
    out_of_scope: Sequence[str] = (),
    visible: bool = False,
) -> str:
    if risk not in ("low", "high"):
        raise OrchestrateError("risk must be low or high")
    if not isinstance(goal, str) or goal.strip() == "":
        raise OrchestrateError("goal is empty")
    if not isinstance(done_evidence, str) or done_evidence.strip() == "":
        raise OrchestrateError("done-evidence is empty")
    criteria = [_one_line(item, "acceptance criterion") for item in acceptance_criteria]
    if not criteria:
        raise OrchestrateError("acceptance criteria are empty")
    files = [_one_line(item, "likely file") for item in likely_files]
    scope = [_one_line(item, "out of scope item") for item in out_of_scope]
    body = "".join(
        (
            _paragraph("Goal", goal.strip()),
            _items("Acceptance criteria", [f"[ ] {item}" for item in criteria]),
            _items("Likely files", files),
            _items("Out of scope", scope) if scope else "",
            _paragraph("Risk", risk),
            _paragraph("Done-evidence", done_evidence.strip()),
        )
    )
    return _comment(
        {"kind": "brief", "from": FROM, "role": ROLE, "risk": risk},
        body,
        visible=visible,
    )


def questions_comment(
    restatement: str,
    questions: Sequence[ClassifiedQuestion],
    *,
    visible: bool = False,
) -> str:
    if not isinstance(restatement, str) or restatement.strip() == "":
        raise QuestionError("restatement is empty")
    for question in questions:
        if not isinstance(question, ClassifiedQuestion):
            raise QuestionError("question must be classified")
    lines = ["**Restatement**", restatement.strip(), "", "**Questions**"]
    if not questions:
        lines.append("None.")
    else:
        for question in questions:
            lines.append(f"- [{question.classification}] {question.text}")
            if question.classification == "default-able":
                lines.append(f"  Default: {question.default}")
    fields: dict[str, str] = {"kind": "questions", "from": FROM, "role": ROLE}
    if next_product_question(questions) is not None:
        fields["state"] = "waiting-max"
    return _comment(fields, "\n".join(lines) + "\n", visible=visible)


def answers_comment(
    question: str,
    answer: str,
    *,
    visible: bool = False,
) -> str:
    question = _one_line(question, "question text", QuestionError)
    answer = _text(answer, "answer", QuestionError)
    body = f"**Question**\n{question}\n\n**Answer**\n{answer}\n"
    return _comment(
        {"kind": "answers", "from": FROM, "role": ROLE},
        body,
        visible=visible,
    )


def answers_for(
    answers: Sequence[tuple[str, str]],
    *,
    visible: bool = False,
) -> str:
    """One answers comment holding every answer to one questions comment.

    The dispatcher resumes the paused step on the first trusted answers and
    rejects any later one, so all answers go in this single comment."""
    pairs = _answer_pairs(answers)
    body = "\n".join(
        f"**Question**\n{question}\n\n**Answer**\n{answer}\n"
        for question, answer in pairs.items()
    )
    return _comment(
        {"kind": "answers", "from": FROM, "role": ROLE},
        body,
        visible=visible,
    )


def go_comment(
    decision: RouteDecision,
    verify: str,
    *,
    visible: bool = False,
) -> str:
    if not isinstance(decision, RouteDecision):
        raise RouteError("decision must be a RouteDecision")
    if decision.risk not in ("low", "high"):
        raise RouteError("risk must be low or high")
    if decision.builder_harness not in HARNESSES:
        raise RouteError("builder harness must be claude, codex or cursor")
    if decision.reviewer_harness not in HARNESSES:
        raise RouteError("reviewer harness must be claude, codex or cursor")
    _one_line(verify, "verify", RouteError)
    if decision.job not in JOBS:
        raise RouteError(f"unknown job {decision.job!r}")
    families = assert_cross_family(
        decision.builder_harness,
        decision.builder_model,
        decision.reviewer_harness,
        decision.reviewer_model,
    )
    if families != (decision.builder_family, decision.reviewer_family):
        raise RouteError(
            f"builder family {decision.builder_family!r} and reviewer family "
            f"{decision.reviewer_family!r} do not match the harnesses"
        )
    expected = job_for_file_count(
        decision.file_count, scope_changed=decision.scope_changed
    )
    if decision.job != expected:
        raise RouteError(
            f"job {decision.job!r} does not match {decision.file_count} files"
        )
    body = _go_body(decision, verify.strip())
    return _comment(
        {
            "kind": "go",
            "from": FROM,
            "role": ROLE,
            "risk": decision.risk,
            "state": state_for_job(decision.job),
            "builder": decision.builder_harness,
            "reviewer": decision.reviewer_harness,
        },
        body,
        visible=visible,
    )


APPROVAL_TOKEN_VARIABLES = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


@dataclass(frozen=True)
class ApproverGo:
    body: str
    env: dict[str, str]


def approver_go_post(
    kind: str,
    max_words: str,
    environ: Mapping[str, str],
    *,
    app_trust: bool,
    gh_config_dir: Path | None,
    visible: bool = False,
) -> ApproverGo:
    """Short-term (#172, until T02f #173): the capped-ticket go Grok posts
    as maxharris1, quoting Max's exact words, with the gh environment from
    orch.yml's approvals (lib.orch_yml.approvals). Any other kind, ok above
    all, is refused: Max posts his own ok. Token variables are always
    dropped. With the app switch on, gh reads only Max's approver profile;
    with none configured this refuses."""
    if kind != "go":
        raise OrchestrateError(
            f"never post kind={kind} as Max: only a capped-ticket go, and Max posts his own ok"
        )
    body = _comment(
        {"kind": "go", "from": FROM, "role": ROLE, "state": "building"},
        _max_words_block(max_words),
        visible=visible,
    )
    return ApproverGo(body, _approver_env(environ, app_trust, gh_config_dir))


def extra_round_go(
    ticket: str,
    max_words: str,
    instruction: str,
    environ: Mapping[str, str],
    *,
    app_trust: bool,
    gh_config_dir: Path | None,
    visible: bool = False,
) -> ApproverGo:
    """The go for one extra round on a capped ticket (D16, short-term until
    T02f #173): the ticket, Max's exact words quoted unchanged, and the
    instruction for the round, posted as maxharris1 through the same gh
    environment as approver_go_post. It writes a go and nothing else."""
    ticket = _one_line(ticket, "ticket")
    instruction = _text(instruction, "instruction")
    body = (
        f"**Ticket**\n{ticket}\n\n"
        f"{_max_words_block(max_words)}\n"
        f"**Instruction**\n{instruction}\n"
    )
    comment = _comment(
        {"kind": "go", "from": FROM, "role": ROLE, "state": "building"},
        body,
        visible=visible,
    )
    return ApproverGo(comment, _approver_env(environ, app_trust, gh_config_dir))


def _max_words_block(max_words: str) -> str:
    words = _text(max_words, "Max's exact words")
    quoted = "\n".join(f"> {line}".rstrip() for line in words.splitlines())
    return f"**Max's words**\n{quoted}\n"


def _approver_env(
    environ: Mapping[str, str],
    app_trust: bool,
    gh_config_dir: Path | None,
) -> dict[str, str]:
    env = {key: value for key, value in environ.items() if key not in APPROVAL_TOKEN_VARIABLES}
    if gh_config_dir is None:
        if not app_trust:
            return env
        raise OrchestrateError(
            "no approver_gh_config_dir in orch.yml: post it from maxharris1 by hand"
        )
    env["GH_CONFIG_DIR"] = str(gh_config_dir)
    return env


def format_stop_report(report: StopReport) -> str:
    return (
        f"**Stop**\n{report.stop}\n\n"
        f"**Evidence**\n{report.evidence.strip()}\n\n"
        f"**Next step**\n{report.next_step.strip()}\n"
    )


def stuck_comment(report: StopReport, *, visible: bool = False) -> str:
    if not isinstance(report, StopReport):
        raise StopError("stop must be a StopReport")
    if report.stop != "stuck":
        raise StopError("stuck comment is only for stop stuck")
    return _comment(
        {"kind": "stuck", "from": FROM, "role": ROLE, "state": "stuck"},
        format_stop_report(report),
        visible=visible,
    )


def decide_stop_action(
    *,
    stop: StopTrigger,
    tickets: Literal["github", "linear"],
    retries: int = 0,
    max_retries: int = 2,
    repeat_for: RepeatOwner | None = None,
    github_app_enabled: bool = False,
    adds_round: bool = False,
    survived_replan: bool = False,
    trusted_senders: Sequence[str] = (),
    approver_senders: Sequence[str] = (),
    max_senders: Sequence[str] = (),
    held_intent: HeldIntent | None = None,
    request_origin: RequestOrigin | None = None,
    held_head: str | None = None,
    target_head: str | None = None,
    request_text: str | None = None,
) -> StopActionDecision:
    if stop not in STOP_TRIGGERS:
        raise OrchestrateError(f"unknown stop {stop!r}")
    if tickets not in ("github", "linear"):
        raise OrchestrateError(f"unknown tickets {tickets!r}")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        raise OrchestrateError("retries must be a non-negative integer")
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise OrchestrateError("max_retries must be a non-negative integer")
    if stop == "repeat-block":
        if repeat_for not in ("factory", "max"):
            raise OrchestrateError("repeat-block requires repeat_for of 'factory' or 'max'")
    elif repeat_for is not None:
        raise OrchestrateError(f"repeat_for is only valid for repeat-block, not {stop!r}")
    for flag_name, flag_value in (
        ("github_app_enabled", github_app_enabled),
        ("adds_round", adds_round),
        ("survived_replan", survived_replan),
    ):
        if not isinstance(flag_value, bool):
            raise OrchestrateError(f"{flag_name} must be a boolean")
    has_held_args = any(
        value is not None
        for value in (held_intent, request_origin, held_head, target_head, request_text)
    )
    if stop != "awaiting-ok" and has_held_args:
        raise OrchestrateError("held-PR options are only valid for awaiting-ok")
    trusted = _sender_names(trusted_senders, "trusted_senders")
    approvers = _sender_names(approver_senders, "approver_senders")
    max_names = _sender_names(max_senders, "max_senders")

    if stop == "awaiting-ok":
        if held_intent is not None and (
            not isinstance(held_intent, str) or held_intent not in HELD_INTENTS
        ):
            raise OrchestrateError(
                "held_intent must be 'request-changes', 'approve', or 'overrule'"
            )
        if request_origin is not None and (
            not isinstance(request_origin, str) or request_origin not in REQUEST_ORIGINS
        ):
            raise OrchestrateError(
                "request_origin must be 'factory', 'relayed-factory', 'owner', or 'ambiguous'"
            )
        checked_held_head = _validate_sha(held_head, "held_head")
        checked_target_head = _validate_sha(target_head, "target_head")
        if request_text is not None and not isinstance(request_text, str):
            raise OrchestrateError("request_text must be a string")
        return _decide_held_action(
            tickets=tickets,
            retries=retries,
            max_retries=max_retries,
            github_app_enabled=github_app_enabled,
            adds_round=adds_round,
            survived_replan=survived_replan,
            trusted=trusted,
            approvers=approvers,
            max_names=max_names,
            held_intent=held_intent,
            request_origin=request_origin,
            held_head=checked_held_head,
            target_head=checked_target_head,
        )

    if stop == "repeat-block" and repeat_for == "max":
        return StopActionDecision("escalate", None, None, False, "repeat-block is marked for=max")
    if survived_replan:
        return StopActionDecision("escalate", None, None, False, "stop survived a prior replan")
    if stop == "capped":
        return StopActionDecision("replan", None, None, False, "capped stop requires replanning")
    if adds_round:
        return StopActionDecision("replan", None, None, False, "resuming would add a review round")
    if retries >= max_retries:
        return StopActionDecision(
            "replan", None, None, False, f"retry cap reached ({retries}/{max_retries})"
        )

    key = str.casefold if tickets == "github" else (lambda name: name)
    excluded = {key(name) for name in max_names}
    non_max_trusted = [name for name in trusted if key(name) not in excluded]
    non_max_approvers = [name for name in approvers if key(name) not in excluded]

    if tickets == "github":
        gh_approvers = [name for name in non_max_approvers if not _is_bot_login(name)]
        gh_approver_keys = {key(name) for name in gh_approvers}
        if stop == "stuck":
            eligible = (
                [name for name in non_max_trusted if key(name) in gh_approver_keys]
                if github_app_enabled or approvers
                else non_max_trusted
            )
            if eligible:
                return StopActionDecision(
                    "retry", "orch retry", eligible[0], False, "authorized non-Max GitHub retry sender"
                )
            return StopActionDecision(
                "replan", None, None, False, "no authorized non-Max sender for GitHub stuck retry"
            )
        if gh_approvers:
            return StopActionDecision(
                "go", "/go", gh_approvers[0], False, "authorized non-Max GitHub approver"
            )
        if not (github_app_enabled or approvers) and non_max_trusted:
            return StopActionDecision(
                "go", "kind=go", non_max_trusted[0], False, "authorized non-Max GitHub trusted sender"
            )
        return StopActionDecision(
            "replan", None, None, False, "no authorized non-Max sender for GitHub go"
        )

    approver_keys = {key(name) for name in non_max_approvers}
    if stop == "stuck":
        eligible = (
            [name for name in non_max_trusted if key(name) in approver_keys]
            if approvers
            else non_max_trusted
        )
        if eligible:
            return StopActionDecision(
                "retry", "kind=retry", eligible[0], True, "authorized non-Max Linear retry sender"
            )
        return StopActionDecision(
            "replan", None, None, False, "no authorized non-Max sender for Linear stuck retry"
        )
    eligible = [name for name in non_max_trusted if key(name) in approver_keys]
    if eligible:
        return StopActionDecision(
            "go", "kind=go", eligible[0], True, "authorized non-Max Linear trusted approver"
        )
    return StopActionDecision(
        "replan", None, None, False, "no authorized non-Max sender for Linear go"
    )


def _validate_sha(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise OrchestrateError(f"{label} must be a 40-hex commit SHA")
    cleaned = value.strip()
    if not _FULL_SHA.fullmatch(cleaned):
        raise OrchestrateError(f"{label} must be a 40-hex commit SHA")
    return cleaned


def _decide_held_action(
    *,
    tickets: Literal["github", "linear"],
    retries: int,
    max_retries: int,
    github_app_enabled: bool,
    adds_round: bool,
    survived_replan: bool,
    trusted: tuple[str, ...],
    approvers: tuple[str, ...],
    max_names: tuple[str, ...],
    held_intent: HeldIntent | None,
    request_origin: RequestOrigin | None,
    held_head: str | None,
    target_head: str | None,
) -> StopActionDecision:
    def escalate(reason: str) -> StopActionDecision:
        return StopActionDecision("escalate", None, None, False, reason)

    head_mismatch = (
        held_head is not None
        and target_head is not None
        and held_head.casefold() != target_head.casefold()
    )
    if held_intent is None:
        return escalate("awaiting-ok holds for owner approval; no factory change request specified")
    if held_intent == "approve":
        if head_mismatch:
            return escalate(
                "owner approval is bound to the exact held head; mismatched head cannot approve a different revision"
            )
        if request_origin in ("factory", "relayed-factory"):
            return escalate(
                "factory advice cannot approve a held PR; owner approval requires explicit owner /ok for the held head"
            )
        return escalate("owner-only approval on awaiting-ok; factory never posts /ok or approval")
    if held_intent == "overrule":
        if head_mismatch:
            return escalate(
                "owner overrule is bound to the exact held head; mismatched head cannot apply to a different revision"
            )
        if request_origin in ("factory", "relayed-factory"):
            return escalate(
                "factory advice cannot overrule a held PR; overrule is an owner-only decision"
            )
        return escalate("owner-only overrule on awaiting-ok; never posted via a factory route")
    if request_origin in (None, "ambiguous"):
        return escalate(
            "ambiguous change-request origin on awaiting-ok; cannot infer authority from body text or pasted questions"
        )
    if request_origin == "owner":
        if head_mismatch:
            return escalate(
                "owner change request targets a mismatched head; cannot apply to a different revision"
            )
        return escalate(
            "explicit owner decision on awaiting-ok; keep owner attribution separate from factory routes"
        )
    if held_head is None or target_head is None:
        return escalate(
            "missing held_head or target_head; cannot bind factory change request to held revision"
        )
    if head_mismatch:
        return escalate(
            "mismatched head on awaiting-ok; factory change request cannot apply to a different revision"
        )
    if survived_replan:
        return escalate("stop survived a prior replan")
    if adds_round:
        return StopActionDecision("replan", None, None, False, "resuming would add a review round")
    if retries >= max_retries:
        return StopActionDecision(
            "replan", None, None, False, f"retry cap reached ({retries}/{max_retries})"
        )

    origin_note = (
        "relayed factory change request (factory-attributed, not owner words)"
        if request_origin == "relayed-factory"
        else "factory change request (factory-attributed)"
    )
    key = str.casefold if tickets == "github" else (lambda name: name)
    excluded = {key(name) for name in max_names}
    non_max_trusted = [name for name in trusted if key(name) not in excluded]
    non_max_approvers = [name for name in approvers if key(name) not in excluded]

    if tickets == "github":
        if github_app_enabled or approvers:
            gh_approvers = [name for name in non_max_approvers if not _is_bot_login(name)]
            if gh_approvers:
                return StopActionDecision(
                    "go", "kind=go", gh_approvers[0], False,
                    f"authorized non-Max GitHub approver for {origin_note}",
                )
            return escalate(f"no authorized non-Max GitHub approver for {origin_note}; do not post as owner")
        if non_max_trusted:
            return StopActionDecision(
                "go", "kind=go", non_max_trusted[0], False,
                f"authorized non-Max GitHub trusted sender for {origin_note}",
            )
        return escalate(f"no authorized non-Max GitHub trusted sender for {origin_note}; do not post as owner")

    eligible = (
        [name for name in non_max_trusted if name in non_max_approvers]
        if approvers
        else non_max_trusted
    )
    if eligible:
        return StopActionDecision(
            "go", "kind=go", eligible[0], True,
            f"authorized non-Max Linear trusted sender for {origin_note}",
        )
    return escalate(f"no authorized non-Max Linear trusted sender for {origin_note}; do not post as owner")


def _is_bot_login(login: str) -> bool:
    return login.casefold().endswith("[bot]")


def _sender_names(senders: Sequence[str], label: str) -> tuple[str, ...]:
    if isinstance(senders, (str, bytes)) or not isinstance(senders, Sequence):
        raise OrchestrateError(f"{label} must be a sequence of sender names")
    cleaned: list[str] = []
    for item in senders:
        if not isinstance(item, str):
            raise OrchestrateError(f"{label} entries must be strings")
        name = item.strip()
        if name:
            cleaned.append(name)
    return tuple(cleaned)


def _check_request(request: RouteRequest) -> None:
    if not isinstance(request, RouteRequest):
        raise RouteError("request must be a RouteRequest")
    if not isinstance(request.config, FactoryConfig):
        raise RouteError("config must be a FactoryConfig")
    if request.risk not in ("low", "high"):
        raise RouteError("risk must be low or high")
    if not isinstance(request.urgent, bool):
        raise RouteError("urgent must be a boolean")
    if not isinstance(request.scope_changed, bool):
        raise RouteError("scope_changed must be a boolean")
    if not isinstance(request.summary, str) or request.summary.strip() == "":
        raise RouteError("summary is empty")
    for path in request.likely_files:
        _one_line(path, "likely file", RouteError)
    if request.built_by is not None:
        if len(request.built_by) != 2:
            raise RouteError("built_by must be (harness, model)")
        harness, model = request.built_by
        _one_line(harness, "built_by harness", RouteError)
        if model is not None:
            _one_line(model, "built_by model", RouteError)


def _check_fit(fit: FitChoice) -> None:
    if not isinstance(fit, FitChoice):
        raise RouteError("fit must be a FitChoice")
    if fit.builder_harness not in HARNESSES:
        raise RouteError("builder harness must be claude, codex or cursor")
    if fit.reviewer_harness not in HARNESSES:
        raise RouteError("reviewer harness must be claude, codex or cursor")
    if fit.builder_model is not None:
        _one_line(fit.builder_model, "builder model", RouteError)
    if fit.reviewer_model is not None:
        _one_line(fit.reviewer_model, "reviewer model", RouteError)


def _go_body(decision: RouteDecision, verify: str) -> str:
    return (
        f"**Job**\n{decision.job}\n\n"
        f"**Builder**\n{decision.builder_harness}\n\n"
        f"**Builder model**\n{_or_none(decision.builder_model)}\n\n"
        f"**Reviewer**\n{decision.reviewer_harness}\n\n"
        f"**Reviewer model**\n{_or_none(decision.reviewer_model)}\n\n"
        f"**Verify**\n{verify}\n\n"
        f"**Files**\n{decision.file_count}\n"
        f"{_routing(decision)}"
    )


def _routing(decision: RouteDecision) -> str:
    flags = (
        (decision.builder_fallback, "Builder is a fallback from factory.md's builder."),
        (decision.builder_using_reserve, "Builder is using its usage reserve."),
        (decision.reviewer_fallback, "Reviewer is a fallback from factory.md's reviewer."),
        (decision.reviewer_using_reserve, "Reviewer is using its usage reserve."),
    )
    lines = [text for flag, text in flags if flag]
    if not lines:
        return ""
    lines.append("The dispatcher runs the pair this go names.")
    return "\n**Routing**\n" + "\n".join(lines) + "\n"


def _or_none(value: str | None) -> str:
    if value is None:
        return "none"
    return value


def _sections(body: str) -> dict[str, str]:
    current: str | None = None
    chunks: dict[str, list[str]] = {}
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            chunks.setdefault(current, [])
            continue
        if current is not None:
            chunks[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in chunks.items()}


def _items(title: str, items: Sequence[str]) -> str:
    if not items:
        rendered = "None."
    else:
        rendered = "\n".join(f"- {item}" for item in items)
    return f"**{title}**\n{rendered}\n\n"


def _paragraph(title: str, text: str) -> str:
    raw = [line.lstrip() for line in text.splitlines()]
    lines: list[str] = []
    first = 0
    for index, line in enumerate(raw):
        if not line:
            lines.append(line)
            first = len(lines)
        elif lines and len(lines) == first:
            lines.append(_escape_block_opener(line))
        elif _inside_inline_markup("\n".join(lines[first:]), raw[index:]):
            lines[-1] += f" {line}"
        elif _BACKTICK_FENCE.match(line):
            lines.append(f"    {line}")
        else:
            lines.append(_escape_block_opener(line))
    return f"**{title}**\n" + "\n".join(lines) + "\n\n"


def _inside_inline_markup(before: str, after: Sequence[str]) -> bool:
    rest = "\n".join(after).split("\n\n", 1)[0]
    spans: list[range] = []
    env: dict[str, object] = {"base": 0, "spans": spans}
    _INLINE_SPANS.parseInline(f"{before}\n{rest}", env)
    return any(len(before) in span for span in spans)


def _recording(rule: Callable[[StateInline, bool], bool], kind: str) -> Callable[[StateInline, bool], bool]:
    def record(state: StateInline, silent: bool) -> bool:
        start, count = state.pos, len(state.tokens)
        if not rule(state, silent):
            return False
        if len(state.tokens) > count and state.tokens[-1].type == kind:
            base = state.env["base"]
            state.env["spans"].append(range(base + start + 1, base + state.pos))
        return True

    return record


def _offset_image_alt(state: StateInline, silent: bool) -> bool:
    base = state.env["base"]
    state.env["base"] = base + state.pos + 2
    try:
        return image(state, silent)
    finally:
        state.env["base"] = base


_INLINE_SPANS = MarkdownIt("commonmark")
_INLINE_SPANS.inline.ruler.at("backticks", _recording(backtick, "code_inline"))
_INLINE_SPANS.inline.ruler.at("html_inline", _recording(html_inline, "html_inline"))
_INLINE_SPANS.inline.ruler.at("image", _offset_image_alt)


def _escape_block_opener(line: str) -> str:
    number = _ORDERED_MARKER.match(line)
    if number is not None:
        return f"{line[: number.end()]}\\{line[number.end():]}"
    if line[:1] in _OPENER_CHARACTERS or _BACKTICK_FENCE.match(line):
        return f"\\{line}"
    return line


def _comment(
    fields: Mapping[str, str],
    body: str,
    *,
    visible: bool = False,
) -> str:
    text = body if body.endswith("\n") else body + "\n"
    return format_comment(
        Handoff(fields=tuple(fields.items()), body=text),
        visible=visible,
    )


def _answer_pairs(answers: Sequence[tuple[str, str]]) -> dict[str, str]:
    if isinstance(answers, str):
        raise QuestionError("each answer must be a question and answer pair")
    pairs: dict[str, str] = {}
    for pair in answers:
        if isinstance(pair, str) or len(pair) != 2:
            raise QuestionError("each answer must be a question and answer pair")
        question = _one_line(pair[0], "question text", QuestionError)
        if question in pairs:
            raise QuestionError(f"question {question!r} answered twice")
        pairs[question] = _text(pair[1], "answer", QuestionError)
    if not pairs:
        raise QuestionError("answers need at least one answer")
    return pairs


def _text(
    value: object,
    label: str,
    error: type[OrchestrateError] = OrchestrateError,
) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise error(f"{label} must not be empty")
    return value.strip()


def _one_line(
    value: object,
    label: str,
    error: type[OrchestrateError] = OrchestrateError,
) -> str:
    if not isinstance(value, str) or value.strip() == "" or "\n" in value:
        raise error(f"{label} must be one non-empty line")
    return value.strip()
