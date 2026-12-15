from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from io import StringIO

from lib import exposure, job_detail
from lib.brief.build import compact_role_context
from lib.brief.common import detail_of, facts_of
from lib.brief.review import _is_followup_review
from lib.checkout_sha import STARTED_SHA
from lib.journeys import qa_tag
from lib.markdown_fences import FENCE_OPEN
from lib.markdown_items import MARKDOWN
from lib.pricing import tokens_known
from lib.pstack_pin import ROOT
from lib.queue import Job, Proof, SQLiteJobQueue, require_proof

HANDOFF_FORMAT_VERSION = 1
_SECTIONS = {
    "ticket": "ticket",
    "plan": "plan",
    "first plan": "plan",
    "rules": "rules",
    "review rules (docs/spec.md section 8)": "rules",
    "skills": "skill_references",
    "skill references": "skill_references",
    "qa evidence": "qa_evidence",
    "evidence": "qa_evidence",
}
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+(?P<checkbox>\[[ xX]\]\s+)?")
_CRITERION = re.compile(r"^ac-\d+(?: \[[^]]+\])?:\s*", re.IGNORECASE)


@dataclass(frozen=True)
class ByteCounts:
    total_bytes: int
    unique_bytes: int
    redundant_bytes: int
    repeat_method: str = "exact-line-or-criterion-text"


@dataclass(frozen=True)
class ProviderUsage:
    tokens_in: int | None
    tokens_cached: int | None
    tokens_out: int | None


@dataclass(frozen=True)
class PromptCost:
    role: str
    rendered: ByteCounts
    sections: dict[str, ByteCounts]
    provider: ProviderUsage | None
    estimated_tokens: int
    estimate_method: str = "ceil(utf8_bytes/4)"


def _provider(usage: Mapping[str, int | None] | None) -> ProviderUsage | None:
    if not usage:
        return None
    counts = ProviderUsage(usage.get("tokens_in"), usage.get("tokens_cached"), usage.get("tokens_out"))
    if counts.tokens_in is None and counts.tokens_cached is None and counts.tokens_out is None:
        return None
    if not tokens_known(
        usage.get("tokens_unknown"),
        tokens_in=counts.tokens_in or 0,
        tokens_cached=counts.tokens_cached or 0,
        tokens_out=counts.tokens_out or 0,
    ):
        return None
    return counts


def _repeat_unit(line: str) -> str:
    text = line.strip()
    if not text or text.startswith("#") or FENCE_OPEN.match(text):
        return ""
    bullet = _BULLET.match(text)
    item = text[bullet.end():] if bullet else text
    if tag := qa_tag(item):
        return tag.text
    if prefix := _CRITERION.match(item):
        return item[prefix.end():]
    if bullet and bullet["checkbox"]:
        return item
    return line.rstrip("\r\n")


def _counts(total: int, redundant: int) -> ByteCounts:
    return ByteCounts(total, total - redundant, redundant)


def _section_lines(brief: str) -> Iterator[tuple[str, str]]:
    tokens = MARKDOWN.parse(brief)
    headings = {
        token.map[0]: tokens[i + 1].content.strip().casefold()
        for i, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0 and token.tag == "h2" and token.map
    }
    title = ""
    for i, line in enumerate(StringIO(brief, newline="")):
        title = headings.get(i, title)
        if title == "method" and re.match(r"\d+\. QA report `", line):
            yield "qa_evidence", line
        else:
            yield _SECTIONS.get(title, "other"), line


def measure_prompt(
    role: str, brief: str, *, usage: Mapping[str, int | None] | None = None,
) -> PromptCost:
    totals: Counter[str] = Counter()
    redundant: Counter[str] = Counter()
    seen: set[str] = set()
    for section, line in _section_lines(brief):
        totals[section] += len(line.encode())
        unit = _repeat_unit(line)
        if unit in seen:
            redundant[section] += len(unit.encode())
        elif unit:
            seen.add(unit)

    rendered = _counts(totals.total(), redundant.total())
    return PromptCost(
        role=role,
        rendered=rendered,
        sections={name: _counts(total, redundant[name]) for name, total in totals.items()},
        provider=_provider(usage),
        estimated_tokens=(rendered.total_bytes + 3) // 4,
    )


def _handoff_format(job: Job) -> str:
    action = job.request.action
    if action not in ("build", "fix", "review"):
        return "not_applicable"
    detail = detail_of(job)
    if action == "review":
        facts = facts_of(job, detail, context=None)
        ctx = compact_role_context("review", detail)
        compact = not facts["qa_evidence_check"] and _is_followup_review(facts, ctx)
    else:
        ctx = compact_role_context("build", detail) or compact_role_context("fix", detail)
        compact = ctx is not None
    return "compact" if compact else "legacy"


def record_prompt_cost(queue: SQLiteJobQueue, job: Job, proof: Proof, brief: str, *, remote: bool) -> None:
    cost = measure_prompt(job.request.action, brief)
    inputs = {
        "job_id": job.id,
        "attempt_id": f"{job.id}:{job.request.attempt}",
        "role": cost.role,
        "handoff_format": _handoff_format(job),
        "handoff_format_version": HANDOFF_FORMAT_VERSION,
        "harness": job.request.recipient,
        "placement": "remote" if remote else "local",
        "factory_revision": STARTED_SHA,
        "brief_template_hash": exposure.brief_template_hash(ROOT),
        "skills_lock_sha": exposure.skills_lock_sha(ROOT),
        "brief_sha256": exposure.brief_sha256(brief.encode()),
        "rendered": asdict(cost.rendered),
        "section_bytes": {key: counts.total_bytes for key, counts in cost.sections.items()},
        "section_redundant_bytes": {key: counts.redundant_bytes for key, counts in cost.sections.items()},
        "estimated_tokens": cost.estimated_tokens,
        "estimate_method": cost.estimate_method,
    }
    with queue.connect() as connection:
        connection.execute("PRAGMA busy_timeout = 0")
        connection.execute("BEGIN IMMEDIATE")
        require_proof(connection, job.id, proof)
        connection.execute(
            """UPDATE jobs SET detail = json_set(coalesce(detail, '{}'), '$.prompt_cost', json(?))
               WHERE id = ? AND state = 'running' AND json_type(coalesce(detail, '{}')) = 'object'""",
            (json.dumps(inputs), job.id),
        )


def _job_usage(connection: sqlite3.Connection, job_id: str) -> ProviderUsage | None:
    columns = {column[1] for column in connection.execute("PRAGMA table_info(job_telemetry)")}
    counters = [name for name in ("tokens_in", "tokens_cached", "tokens_out", "tokens_unknown") if name in columns]
    if not counters or "job_id" not in columns:
        return None
    usage = connection.execute(
        f"SELECT {', '.join(counters)} FROM job_telemetry WHERE job_id = ?", (job_id,),
    ).fetchone()
    if usage is None:
        return None
    return _provider({
        key: value for key, value in zip(counters, usage) if isinstance(value, int) and value >= 0
    })


def read_prompt_cost(connection: sqlite3.Connection, job_id: str) -> dict[str, object] | None:
    inputs = job_detail.prompt_inputs(connection, job_id)
    if inputs is None:
        return None
    provider = _job_usage(connection, job_id)
    return {**inputs, "provider": asdict(provider) if provider is not None else None}
