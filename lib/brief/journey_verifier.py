"""Render the role packet a fresh journey verifier reads, and read back its bounded report (#6993).

The packet is built only from the blind verifier view (#6984) and the chosen challenge (#6985).
Provenance and claims never reach it, so prior verdicts, builder answers and seeded faults
cannot change a word. A packet that cannot hold every binding condition is refused, never cut.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from lib.journey_case import VerifierView
from lib.journey_challenge import Plan, Skipped
from lib.qa_exploration import HANDOVER_MARGIN_MINUTES

MAX_PACKET_CHARS = 12_000
MAX_OBSERVATIONS = 24
MAX_TEXT_CHARS = 400
RESULTS = ("observed", "contradicted", "stopped")
FIDELITY = ("real", "simulated", "missing")
_PROOF_REF = re.compile(r"(?!/)(?!.*(?:^|/)\.\.(?:/|$))[\w.-]+(?:/[\w.-]+)*")

METHOD = (
    "Attempt the journey yourself, as the actor, on the actual local application built from the isolated "
    "project build. Do not read its source, diff, tickets or review history.",
    "Before any click, scroll, focus, resize or key press on a screen, capture what a person could observe "
    "there: a screenshot and the visible text.",
    "After the end state appears, take the next step the actor would take, and reload to confirm every durable "
    "effect the task promises.",
    "Record contradictory evidence as well as successes. A correct screen does not prove the next step works.",
    "When you suspect material harm, reset and repeat it once beside a clean control run.",
    "Blame the change for harm only when a comparable base build, run the same way, does not show it. Without "
    "that base, record the harm as unattributed.",
    "Opinion about taste, wording or design is advisory and never decides an obligation.",
)


class PacketError(ValueError):
    pass


class ReportError(ValueError):
    pass


@dataclass(frozen=True)
class Observation:
    obligation: str
    result: str
    seen: str
    proof: tuple[str, ...]
    missing: str | None = None


@dataclass(frozen=True)
class Report:
    case: str
    observations: tuple[Observation, ...]
    fidelity: Mapping[str, str]
    missing: tuple[str, ...]
    advisory: tuple[str, ...]


def _bullets(lines: tuple[str, ...] | list[str], empty: str) -> list[str]:
    return [f"- {line}" for line in lines] or [f"- {empty}"]


def _steps(view: VerifierView) -> list[str]:
    return [o.id for o in view.obligations]


SKIPPED_STEP = "challenge"


def _challenge_ids(challenge: Plan | Skipped) -> list[str]:
    if isinstance(challenge, Skipped):
        return [SKIPPED_STEP]
    return [f"arm:{arm.id}" for arm in challenge.challenge.arms]


def _challenge(challenge: Plan | Skipped) -> list[str]:
    if isinstance(challenge, Skipped):
        return [
            f"No recovery challenge runs: {challenge.reason}. Do not substitute another; record step "
            f"`{SKIPPED_STEP}` as stopped with this reason as its missing fact."
        ]
    body = challenge.challenge
    pins = body.pins
    lines = [
        f"- Guard: {challenge.transition.capability}.",
        f"- Reset with `{challenge.reset}` before every arm.",
        f"- Input: {pins.input}. Measure: {pins.dimensions}. Order: {pins.order}. Compare: {pins.comparison}.",
    ]
    for arm in body.arms:
        lines.append(f"- Arm `arm:{arm.id}` ({arm.role}):")
        lines.extend(f"  - Do: {step}" for step in arm.steps)
        lines.extend(f"  - Check: {line}" for line in arm.oracle)
    return lines


def _budget(challenge: Plan | Skipped) -> str:
    if isinstance(challenge, Skipped):
        return f"Stop after one journey attempt. Leave {HANDOVER_MARGIN_MINUTES} minutes to write the report."
    arms = len(challenge.challenge.arms)
    return (
        f"Run one journey attempt, then at most {arms} challenge arms in {challenge.challenge.minutes} minutes "
        f"(arm budget {challenge.budget.probes}). Leave {HANDOVER_MARGIN_MINUTES} minutes to write the report. "
        "Stop when the budget runs out and record unrun steps as stopped."
    )


def _effects(view: VerifierView, challenge: Plan | Skipped, identity: str | None) -> list[str]:
    env = view.environment
    writes = isinstance(challenge, Plan) and challenge.challenge.writes
    lines = [
        f"Cause only the journey's own effect ({view.task.effect})"
        + (" and the challenge's writes" if writes else "")
        + ", and only on the listed fixtures.",
        *(f"Real dependency: {dep}." for dep in env.permitted),
        *(f"Simulated dependency: {dep}. It can support acceptance, never delivery." for dep in env.simulated),
        f"Test identity: {identity}." if identity else "No test identity is permitted. Stop every step that needs one.",
        "A step that needs a reset, dependency or identity this packet does not list stops; record what is missing.",
    ]
    return [*lines, *view.safety]


def _evidence(view: VerifierView, challenge: Plan | Skipped) -> list[str]:
    deps = sorted({*view.environment.permitted, *view.environment.simulated})
    example = {
        "case": view.case_ref,
        "observations": [
            {"obligation": "<step id>", "result": "|".join(RESULTS), "seen": "<what a person could see>",
             "proof": ["<relative path under your evidence folder>"], "missing": "<only when stopped>"}
        ],
        "dependencies": {dep: "|".join(FIDELITY) for dep in deps},
        "missing": ["<fact you needed and did not have>"],
        "advisory": ["<opinion>"],
    }
    return [
        f"Step ids: {', '.join(f'`{s}`' for s in _steps(view) + _challenge_ids(challenge))}.",
        f"Return one JSON object, at most {MAX_OBSERVATIONS} observations of at most {MAX_TEXT_CHARS} characters "
        "each. Every observed or contradicted entry cites at least one local proof file. Give no verdict, grade "
        "or score.",
        "```json",
        json.dumps(example, indent=2),
        "```",
    ]


def render(
    view: VerifierView, challenge: Plan | Skipped, *, identity: str | None = None, limit: int = MAX_PACKET_CHARS
) -> str:
    task = view.task
    sections = [
        "# Journey verification packet",
        f"You are a fresh, independent tester. Purpose: {view.purpose}. Case `{view.case_ref}`.",
        "## Approved intent",
        task.outcome,
        "## Journey",
        f"- Actor: {task.actor}",
        f"- Start: {task.start}",
        f"- Observable end state: {task.end}",
        f"- Durable effect: {task.effect}",
        "## Non-goals",
        *_bullets(task.exclusions, "None stated."),
        "## Fixtures",
        *_bullets(view.environment.fixtures, "None supplied. Stop every step that needs one."),
        "## Permitted effects",
        *(f"- {line}" for line in _effects(view, challenge, identity)),
        "## Obligations",
        *(f"- `{o.id}`: {o.observe}" for o in view.obligations),
        "## Method",
        *(f"{n}. {line}" for n, line in enumerate(METHOD, 1)),
        "## Recovery challenge",
        *_challenge(challenge),
        "## Stop budget",
        _budget(challenge),
        "## Evidence format",
        *_evidence(view, challenge),
    ]
    packet = "\n".join(sections) + "\n"
    if len(packet) > limit:
        raise PacketError(f"packet needs {len(packet)} characters to hold every binding condition; limit is {limit}")
    return packet


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{where} needs text")
    if len(value) > MAX_TEXT_CHARS:
        raise ReportError(f"{where} is {len(value)} characters; limit is {MAX_TEXT_CHARS}")
    return value.strip()


def _keys(record: Mapping, allowed: set[str], where: str) -> None:
    if extra := set(record) - allowed:
        raise ReportError(f"{where} carries fields outside the format: {sorted(extra)}")


def _observation(entry: object, steps: set[str], n: int) -> Observation:
    where = f"observation {n}"
    if not isinstance(entry, Mapping):
        raise ReportError(f"{where} is not an object")
    _keys(entry, {"obligation", "result", "seen", "proof", "missing"}, where)
    if entry.get("obligation") not in steps:
        raise ReportError(f"{where} names unknown step {entry.get('obligation')!r}")
    result = entry.get("result")
    if result not in RESULTS:
        raise ReportError(f"{where} result must be one of {RESULTS}")
    proof = entry.get("proof", [])
    if not isinstance(proof, list) or not all(isinstance(p, str) and _PROOF_REF.fullmatch(p) for p in proof):
        raise ReportError(f"{where} proof must be relative local paths")
    if result != "stopped" and not proof:
        raise ReportError(f"{where} is {result} without a proof reference")
    missing = _text(entry.get("missing"), f"{where} missing") if result == "stopped" else None
    if result != "stopped" and "missing" in entry:
        raise ReportError(f"{where} names missing facts but is not stopped")
    return Observation(entry["obligation"], result, _text(entry.get("seen"), f"{where} seen"), tuple(proof), missing)


def _list(record: Mapping, field: str) -> list:
    value = record.get(field, [])
    if not isinstance(value, list):
        raise ReportError(f"report {field} must be a list")
    return value


def read_report(view: VerifierView, challenge: Plan | Skipped, record: Mapping) -> Report:
    _keys(record, {"case", "observations", "dependencies", "missing", "advisory"}, "report")
    if record.get("case") != view.case_ref:
        raise ReportError(f"report is for case {record.get('case')!r}, not {view.case_ref}")
    entries = record.get("observations")
    if not isinstance(entries, list) or not entries:
        raise ReportError("report has no observations")
    if len(entries) > MAX_OBSERVATIONS:
        raise ReportError(f"report has {len(entries)} observations; limit is {MAX_OBSERVATIONS}")
    steps = {*_steps(view), *_challenge_ids(challenge)}
    observations = tuple(_observation(entry, steps, n) for n, entry in enumerate(entries, 1))
    deps = {*view.environment.permitted, *view.environment.simulated}
    fidelity = record.get("dependencies")
    if not isinstance(fidelity, Mapping) or set(fidelity) != deps:
        raise ReportError(f"report must give fidelity for exactly {sorted(deps)}")
    for dep, value in fidelity.items():
        if value not in FIDELITY:
            raise ReportError(f"dependency {dep} fidelity must be one of {FIDELITY}")
        if value == "real" and dep in view.environment.simulated:
            raise ReportError(f"dependency {dep} is simulated in this environment; it cannot be real")
    if isinstance(challenge, Skipped) and any(
        o.obligation == SKIPPED_STEP and o.result != "stopped" for o in observations
    ):
        raise ReportError("a skipped challenge can only be stopped")
    missing = tuple(_text(m, "missing fact") for m in _list(record, "missing"))
    if any(o.result == "stopped" for o in observations) and not missing:
        raise ReportError("a stopped step needs its missing fact listed")
    advisory = tuple(_text(a, "advisory") for a in _list(record, "advisory"))
    return Report(view.case_ref, observations, dict(fidelity), missing, advisory)
