"""Quality evidence beyond approval rate (#4875, P02-04).

Three ledgers stay apart:

- escaped defects: shipped tickets in an eval_corpus cohort whose post-ship
  outcome regressed. A revert is a reversion; a main fix or regression fix is
  a verified regression; an outcome the cohort left unknown is unadjudicated.
- review noise: each reviewer finding, keyed by repo, ticket and the
  reviewer's finding id (`f-<n>`, as `lib/evidence/findings.py` carries it),
  so the same finding raised again in a later round, however reworded, is one
  finding. A record without an id falls back to its path, rule and summary
  with shas, line references (`line 12`, `#L12`, and `<file>:12` naming the
  finding's own file), case and spacing normalised; other numbers, such as
  status codes and ports, still tell findings apart. A fixed finding is a
  genuine defect. An overrule is a false positive only when someone
  confirmed it as one, and a coverage
  dispute when it was adjudicated as one; any other overrule, and an open
  finding, is unadjudicated.
- operator overhead: distinct human decisions, bot answers and wakes, with
  repeated wakes counted apart from first ones.

Each rate carries its adjudicated denominator, the unadjudicated count left
out of it and the cohort's maturity window. A rate is measured when nothing
was left out, estimated when some was, and unavailable with no denominator.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from lib import eval_corpus

Label = Literal[
    "verified-regression",
    "reversion",
    "genuine-defect",
    "coverage-dispute",
    "confirmed-false-positive",
    "unadjudicated",
]
LABELS: tuple[Label, ...] = (
    "verified-regression",
    "reversion",
    "genuine-defect",
    "coverage-dispute",
    "confirmed-false-positive",
    "unadjudicated",
)
FINDING_OUTCOMES = frozenset({"fixed", "overruled", "open"})
ADJUDICATIONS = frozenset({"false-positive", "coverage"})
ACTORS = frozenset({"human", "bot"})
EVENT_KINDS = frozenset({"decision", "answer", "wake"})
_UNKNOWN_SOURCES = frozenset({"immature", "missing", "undated"})
_CLEAN_SOURCES = frozenset({"clean-shipped", "overruled-false-positive"})
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_LINE_REF = re.compile(r"\b(lines?\s+)\d+(?:\s*-\s*\d+)?|(#l)\d+(?:-l\d+)?")
_SPACE = re.compile(r"\s+")


class EvalQualityError(ValueError):
    pass


@dataclass(frozen=True)
class Rate:
    name: str
    numerator: int
    denominator: int
    unadjudicated: int
    status: Literal["measured", "estimated", "unavailable"]

    @property
    def value(self) -> float | None:
        return self.numerator / self.denominator if self.denominator else None


@dataclass(frozen=True)
class Overhead:
    human_decisions: int
    bot_answers: int
    wakes: int
    repeated_wakes: int


@dataclass(frozen=True)
class Quality:
    escapes: dict[str, Label | None]
    findings: dict[str, Label]
    occurrences: dict[str, int]
    rates: tuple[Rate, ...]
    overhead: Overhead
    maturity_seconds: int | None
    cutoff: str | None


def _line_ref(match: re.Match[str]) -> str:
    return f"{''.join(filter(None, match.groups()))}#"


def finding_id(finding: dict) -> str:
    scope = (str(finding["repo"]).lower(), str(finding["ticket"]))
    if finding.get("id"):
        parts = (*scope, str(finding["id"]).lower())
    else:
        summary = _SHA.sub("<sha>", str(finding["summary"]).lower())
        summary = _LINE_REF.sub(_line_ref, summary)
        name = re.escape(str(finding["path"]).lower().rsplit("/", 1)[-1])
        if name:
            summary = re.sub(rf"(?<![\w.:/-])(/?(?:[\w.-]+/)*{name}:)\d+(?:-\d+)?", _line_ref, summary)
        summary = _SPACE.sub(" ", summary).strip()
        parts = (*scope, str(finding["path"]), str(finding["rule"]), summary)
    key = "\0".join(parts)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def escape_label(record: dict) -> Label | None:
    source = record["source"]
    if source == "revert":
        return "reversion"
    if source in eval_corpus.POSITIVE_SOURCES:
        return "verified-regression"
    if source in _UNKNOWN_SOURCES:
        return "unadjudicated"
    if source in _CLEAN_SOURCES:
        return None
    raise EvalQualityError(f"unknown cohort source: {source!r}")


def finding_label(finding: dict) -> Label:
    outcome, adjudication = finding["outcome"], finding.get("adjudication")
    if outcome not in FINDING_OUTCOMES:
        raise EvalQualityError(f"unknown finding outcome: {outcome!r}")
    if adjudication is not None and adjudication not in ADJUDICATIONS:
        raise EvalQualityError(f"unknown adjudication: {adjudication!r}")
    if outcome == "fixed":
        return "genuine-defect"
    if outcome == "overruled" and adjudication == "false-positive":
        return "confirmed-false-positive"
    if outcome == "overruled" and adjudication == "coverage":
        return "coverage-dispute"
    return "unadjudicated"


def overhead(events: Iterable[dict]) -> Overhead:
    decisions: set[tuple[str, str, str]] = set()
    answers = 0
    wakes: Counter[tuple[str, str, str]] = Counter()
    for event in events:
        actor, kind = event["actor"], event["kind"]
        if actor not in ACTORS or kind not in EVENT_KINDS:
            raise EvalQualityError(f"unknown event: {actor!r} {kind!r}")
        key = (str(event["repo"]).lower(), str(event["ticket"]), str(event["subject"]))
        if kind == "wake":
            wakes[key] += 1
        elif actor == "human":
            decisions.add(key)
        else:
            answers += 1
    total = sum(wakes.values())
    return Overhead(len(decisions), answers, total, total - len(wakes))


def _rate(name: str, labels: Iterable[Label | None], hits: frozenset[Label]) -> Rate:
    counts = Counter(labels)
    unadjudicated = counts.pop("unadjudicated", 0)
    denominator = sum(counts.values())
    status = "unavailable" if not denominator else "estimated" if unadjudicated else "measured"
    return Rate(name, sum(counts[label] for label in hits), denominator, unadjudicated, status)


def build(cohort: dict, findings: Iterable[dict], events: Iterable[dict]) -> Quality:
    escapes = {record["id"]: escape_label(record) for record in cohort.get("records", [])}
    labelled: dict[str, Label] = {}
    occurrences: Counter[str] = Counter()
    for finding in sorted(findings, key=lambda item: item.get("round", 0)):
        identity = finding_id(finding)
        occurrences[identity] += 1
        labelled[identity] = finding_label(finding)
    rates = (
        _rate("escape rate", escapes.values(), frozenset({"verified-regression", "reversion"})),
        _rate("genuine-defect rate", labelled.values(), frozenset({"genuine-defect"})),
        _rate("false-positive rate", labelled.values(), frozenset({"confirmed-false-positive"})),
        _rate("coverage-dispute rate", labelled.values(), frozenset({"coverage-dispute"})),
    )
    return Quality(
        escapes,
        labelled,
        dict(occurrences),
        rates,
        overhead(events),
        cohort.get("maturity_seconds"),
        cohort.get("cutoff"),
    )


def _window(quality: Quality) -> str:
    days = "unknown" if quality.maturity_seconds is None else f"{quality.maturity_seconds / 86400:g}d"
    return f"maturity {days}, cutoff {quality.cutoff or 'unknown'}"


def render(quality: Quality) -> str:
    window = _window(quality)
    lines = ["Escaped defects"]
    escapes = Counter(label for label in quality.escapes.values() if label)
    lines += [f"  {label}: {escapes[label]}" for label in ("verified-regression", "reversion", "unadjudicated")]
    lines.append("Review findings")
    findings = Counter(quality.findings.values())
    lines += [f"  {label}: {findings[label]}" for label in LABELS[2:]]
    repeats = sum(quality.occurrences.values()) - len(quality.occurrences)
    lines.append(f"  distinct: {len(quality.findings)}, repeats: {repeats}")
    lines.append("Rates")
    for rate in quality.rates:
        value = "-" if rate.value is None else f"{rate.value:.1%}"
        lines.append(
            f"  {rate.name}: {value} ({rate.numerator}/{rate.denominator} adjudicated, "
            f"{rate.unadjudicated} unadjudicated; {window}) [{rate.status}]"
        )
    load = quality.overhead
    lines += [
        "Operator overhead",
        f"  human decisions: {load.human_decisions}",
        f"  bot answers: {load.bot_answers}",
        f"  wakes: {load.wakes} ({load.repeated_wakes} repeated)",
    ]
    return "\n".join(lines) + "\n"
