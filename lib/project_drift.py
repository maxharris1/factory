"""Read-only drift check between a project's registration, its trusted guidance and the environment it was tested in."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from lib.draft_ci import skips_draft_prs
from lib.feeder_gates import path_matches
from lib.journeys import FeatureMap
from lib.ticket_check_git import GitCheckoutError, git_read_blob, git_tree_blobs, load_git_feature_map, resolve_trusted_revision

TRUSTED_REF = "trusted-ref"
JOURNEY = "journey"
EVIDENCE = "evidence"
UNREACHABLE = "unreachable"
MAX_EVIDENCE_AGE_DAYS = 30
LEDGER_VERSION = 1


@dataclass(frozen=True)
class Target:
    project: str
    checkout: Path
    trusted_ref: str
    verify: str | None = None
    journeys: tuple[str, ...] = ()
    registered_refs: tuple[tuple[str, str | None], ...] = ()
    tested_revision: str | None = None
    evidence_recorded: date | None = None


@dataclass(frozen=True)
class Finding:
    project: str
    kind: str
    subject: str
    detail: str

    @property
    def key(self) -> str:
        return f"{self.project}:{self.kind}:{self.subject}"


@dataclass(frozen=True)
class Observation:
    project: str
    revision: str | None
    findings: tuple[Finding, ...]

    @property
    def reachable(self) -> bool:
        return not any(f.kind == UNREACHABLE for f in self.findings)


def unreachable(project: str, reason: str) -> Observation:
    return Observation(project, None, (Finding(project, UNREACHABLE, "checkout", reason),))


def observe(target: Target, as_of: date) -> Observation:
    findings = [*_registration_findings(target), *_evidence_findings(target, as_of)]
    try:
        revision = resolve_trusted_revision(target.checkout, target.trusted_ref)
        blobs = git_tree_blobs(target.checkout, revision)
        feature_map = load_git_feature_map(target.checkout, blobs, target.verify) if target.verify else None
        for path, sha in sorted(blobs.items()):
            if (path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))
                    and path.count("/") == 2 and skips_draft_prs(git_read_blob(target.checkout, sha, label=path))):
                findings.append(Finding(
                    target.project, "draft-ci", path,
                    "This workflow skips all jobs on draft PRs. Verify required checks can run "
                    "on a draft before enabling broad intake.",
                ))
    except (GitCheckoutError, OSError) as exc:
        return unreachable(target.project, str(exc))
    if target.tested_revision is not None and target.tested_revision != revision:
        findings.append(Finding(
            target.project, TRUSTED_REF, target.trusted_ref,
            f"{target.trusted_ref} moved to {revision} since readiness was tested at {target.tested_revision}",
        ))
    findings.extend(_journey_findings(target, feature_map, blobs))
    return Observation(target.project, revision, tuple(findings))


def _registration_findings(target: Target) -> Iterable[Finding]:
    for repo, ref in target.registered_refs:
        if ref is not None and ref != target.trusted_ref:
            yield Finding(
                target.project, TRUSTED_REF, repo,
                f"orch.yml registers {repo} at {ref} but the manifest trusts {target.trusted_ref}",
            )


def _evidence_findings(target: Target, as_of: date) -> Iterable[Finding]:
    if target.evidence_recorded is None:
        yield Finding(target.project, EVIDENCE, "recorded", "readiness evidence names no recorded date")
    elif (age := (as_of - target.evidence_recorded).days) > MAX_EVIDENCE_AGE_DAYS:
        yield Finding(
            target.project, EVIDENCE, "recorded",
            f"readiness evidence from {target.evidence_recorded} is {age} days old (limit {MAX_EVIDENCE_AGE_DAYS})",
        )
    if target.tested_revision is None:
        yield Finding(target.project, EVIDENCE, "revision", "readiness evidence names no tested revision")


def _journey_findings(target: Target, feature_map: FeatureMap | None, blobs: Mapping[str, str]) -> Iterable[Finding]:
    if not target.journeys:
        return
    if feature_map is None:
        detail = f"no {target.verify or 'verify'} skill at {target.trusted_ref}"
        yield from (Finding(target.project, JOURNEY, journey_id, detail) for journey_id in target.journeys)
        return
    by_id = {journey.id: journey for journey in feature_map.journeys}
    for journey_id in target.journeys:
        journey = by_id.get(journey_id)
        if journey is None:
            detail = f"{feature_map.skill_dir}/features/{journey_id}.md is missing"
            yield Finding(target.project, JOURNEY, journey_id, detail)
            continue
        broken = [p for p in journey.source_paths if not any(path_matches((p,), blob) for blob in blobs)]
        if broken:
            detail = f"{journey.path} names missing source paths: {', '.join(broken)}"
            yield Finding(target.project, JOURNEY, journey_id, detail)


def empty_ledger() -> dict[str, Any]:
    return {"version": LEDGER_VERSION, "incidents": []}


def record(ledger: Mapping[str, Any], observations: Iterable[Observation], *, at: str) -> dict[str, Any]:
    """Merge one scan: open new problems, refresh seen ones, resolve ones a reachable scan no longer sees."""
    incidents = [dict(item) for item in ledger["incidents"]]
    for observation in observations:
        seen = {f.key: f for f in observation.findings}
        stamp = {"at": at, "revision": observation.revision}
        for incident in incidents:
            if incident["project"] != observation.project or incident["resolved"] is not None:
                continue
            finding = seen.pop(_key(incident), None)
            if finding is not None:
                incident["detail"] = finding.detail
                incident["last_seen"] = stamp
            elif observation.reachable or incident["kind"] == UNREACHABLE:
                incident["resolved"] = stamp
        for finding in seen.values():
            number = 1 + sum(_key(item) == finding.key for item in incidents)
            incidents.append({
                "id": f"{finding.key}#{number}",
                "project": finding.project,
                "kind": finding.kind,
                "subject": finding.subject,
                "detail": finding.detail,
                "opened": stamp,
                "last_seen": stamp,
                "resolved": None,
            })
    return {"version": LEDGER_VERSION, "incidents": incidents}


def current(ledger: Mapping[str, Any], project: str | None = None) -> list[dict[str, Any]]:
    return [
        item for item in ledger["incidents"]
        if item["resolved"] is None and (project is None or item["project"] == project)
    ]


def _key(incident: Mapping[str, Any]) -> str:
    return f"{incident['project']}:{incident['kind']}:{incident['subject']}"
