"""Assessment reads observations and never changes `qa.gate`, a registration or the manifest;
activation stays an operator call even when the pilot and readiness both pass.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from lib.factory_md import QaConfig
from lib.feeder_gates import path_matches
from lib.project_identity import ProjectId, ProjectIdentityError, normalize_repo
from lib.project_manifest import ProjectManifest, TrustedSettings
from lib.project_readiness import QaRun, Readiness

VERIFIED = "verified"
MISSING = "missing"
FAILED = "failed"
INAPPLICABLE = "inapplicable"

STEPS = ("approval", "ticket", "head", "ci", "qa", "evidence", "merge")

_REPAIRS = {
    "approval": "have a trusted reviewer approve the pilot for {repo}",
    "ticket": "link the pilot PR on {repo} to its ticket, reusing the open pilot ticket instead of filing another",
    "head": "push the pilot PR on {repo} so it has a head",
    "ci": "make CI pass on the pilot PR at {head}",
    "qa": (
        "let the dispatcher queue QA on a qa.runners lane at {head} with live scenarios "
        "until it posts `kind=qa result=PASS` with stored evidence"
    ),
    "evidence": "store and link the QA evidence for {head}",
    "merge": "merge the pilot PR at {head} through the normal ship gate",
}


@dataclass(frozen=True)
class PilotApproval:
    approver: str
    project_id: ProjectId
    repo: str


@dataclass(frozen=True)
class PilotTicket:
    issue: str
    pr: str


@dataclass(frozen=True)
class Ci:
    head: str
    conclusion: Literal["success", "failure", "pending"]
    link: str


@dataclass(frozen=True)
class PilotQa:
    head: str
    run: QaRun


@dataclass(frozen=True)
class Evidence:
    head: str
    link: str


@dataclass(frozen=True)
class Merge:
    head: str
    merged: bool
    link: str


@dataclass(frozen=True)
class PilotRun:
    """`repo`, `head` and `files` are what GitHub reports for the pilot PR, not what the pilot claims.

    `files` is None when the changed paths are unknown, which keeps path-scoped QA applicable.
    """

    repo: str | None = None
    ticket: PilotTicket | None = None
    head: str | None = None
    ci: Ci | None = None
    qa: tuple[PilotQa, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    merge: Merge | None = None
    files: tuple[str, ...] | None = None
    simulated: bool = False


@dataclass(frozen=True)
class Repair:
    """`key` is stable for the same project, repo, step and head, so repeating a resume queues nothing new."""

    step: str
    action: str
    key: str


@dataclass(frozen=True)
class Step:
    name: str
    status: str
    links: tuple[str, ...] = ()
    detail: str = ""
    repair: Repair | None = None


@dataclass(frozen=True)
class PilotReport:
    project_id: ProjectId
    steps: tuple[Step, ...]
    operator_approval_required: bool = True

    @property
    def delivered(self) -> bool:
        return all(step.status in (VERIFIED, INAPPLICABLE) for step in self.steps)

    @property
    def repairs(self) -> tuple[Repair, ...]:
        return tuple(step.repair for step in self.steps if step.repair)

    @property
    def resume_from(self) -> str | None:
        return next((step.name for step in self.steps if step.repair), None)

    def step(self, name: str) -> Step:
        return next(step for step in self.steps if step.name == name)

    def recommend_activation(self, readiness: Readiness) -> bool:
        return self.delivered and readiness.ready


def assess_pilot(
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    approval: PilotApproval | None,
    run: PilotRun,
    *,
    qa: QaConfig | None,
) -> PilotReport:
    """`qa` is the trusted factory.md QA config of the pilot's repo; the manifest profile does not decide QA."""
    project_repos = {normalize_repo(entry.repo) for entry in manifest.repos}
    observed = _repo(run.repo)
    approved = _repo(approval.repo) if approval else None
    if observed in project_repos:
        repo = observed
    elif run.repo is None and approved in project_repos:
        repo = approved
    elif run.repo is None and len(project_repos) == 1:
        repo = next(iter(project_repos))
    else:
        repo = None
    head = run.head
    found = {"approval": _approval(manifest, trusted, approval, run.repo, observed)}
    if run.simulated:
        found.update({name: (MISSING, (), "a simulated run proves no delivered change") for name in STEPS[1:]})
    else:
        found["ticket"] = _ticket(run.ticket, run.repo, observed, project_repos)
        found["head"] = (VERIFIED, (), head) if head else (MISSING, (), "the pilot PR has no head")
        found["ci"] = _ci(run.ci, head)
        found["qa"] = _qa(run.qa, head) if _qa_applies(qa, run.files) else (INAPPLICABLE, (), _no_qa(qa))
        found["evidence"] = _evidence(run.evidence, head)
        found["merge"] = _merge(run.merge, head)
    steps = []
    for name in STEPS:
        status, links, detail = found[name]
        repair = None
        if status in (MISSING, FAILED):
            action = _REPAIRS[name].format(
                repo=repo or "one of the project's repositories", head=head or "the pilot PR's head"
            )
            repair = Repair(name, action, f"pilot:{manifest.project_id}:{repo or '-'}:{name}:{head or '-'}")
        steps.append(Step(name, status, links, detail, repair))
    return PilotReport(manifest.project_id, tuple(steps))


def _repo(value: str | None) -> str | None:
    try:
        return normalize_repo(value) if value is not None else None
    except ProjectIdentityError:
        return None


def _approval(
    manifest: ProjectManifest,
    trusted: TrustedSettings,
    approval: PilotApproval | None,
    pr_repo: str | None,
    observed: str | None,
) -> tuple[str, tuple[str, ...], str]:
    if approval is None:
        return MISSING, (), "no pilot approval"
    if approval.approver.casefold() not in {login.casefold() for login in trusted.reviewers}:
        return MISSING, (), f"{approval.approver} is not a trusted reviewer"
    try:
        repo = normalize_repo(approval.repo)
    except ProjectIdentityError:
        return MISSING, (), f"approval names an invalid repo {approval.repo!r}"
    if approval.project_id != manifest.project_id or repo not in {normalize_repo(r.repo) for r in manifest.repos}:
        return MISSING, (), "approval is for another project"
    if pr_repo is not None and observed != repo:
        return MISSING, (), f"approval is for {repo}, but the pilot PR is on {pr_repo}"
    return VERIFIED, (), f"approved by {approval.approver}"


def _ticket(
    ticket: PilotTicket | None, pr_repo: str | None, observed: str | None, project_repos: set[str]
) -> tuple[str, tuple[str, ...], str]:
    if pr_repo is None:
        return MISSING, (), "no pilot PR repository observed"
    if observed not in project_repos:
        return MISSING, (), f"the pilot PR is on {pr_repo}, not a repository of this project"
    if ticket is None or not ticket.issue.strip() or not ticket.pr.strip():
        return MISSING, (), "no pilot PR linked to a ticket"
    return VERIFIED, (ticket.issue, ticket.pr), ""


def _qa_applies(qa: QaConfig | None, files: tuple[str, ...] | None) -> bool:
    if qa is None:
        return False
    return files is None or not qa.paths or any(path_matches(qa.paths, path) for path in files)


def _no_qa(qa: QaConfig | None) -> str:
    return "factory.md enables no QA for this repo" if qa is None else "the pilot PR touches no qa.paths"


def _ci(ci: Ci | None, head: str | None) -> tuple[str, tuple[str, ...], str]:
    if head is None:
        return MISSING, (), "no head to check"
    if ci is None or ci.head != head:
        return MISSING, (), f"no CI result at {head}"
    if ci.conclusion == "failure":
        return FAILED, (ci.link,), f"CI failed at {head}"
    if ci.conclusion != "success":
        return MISSING, (ci.link,), f"CI is {ci.conclusion} at {head}"
    return VERIFIED, (ci.link,), ""


def _qa(runs: tuple[PilotQa, ...], head: str | None) -> tuple[str, tuple[str, ...], str]:
    if head is None:
        return MISSING, (), "no head to check"
    at_head = [qa.run for qa in runs if qa.head == head]
    real = next((run for run in at_head if run.stand_in_reason() is None), None)
    if real is not None:
        return VERIFIED, (real.link,), ""
    links = tuple(run.link for run in at_head)
    if not at_head:
        return MISSING, (), f"no QA run at {head}"
    reasons = "; ".join(f"{run.link}: {run.stand_in_reason()}" for run in at_head)
    failed = any(run.source == "dispatched" and run.result in ("FAIL", "BLOCKED") for run in at_head)
    return (FAILED if failed else MISSING), links, f"no dispatched QA counts: {reasons}"


def _evidence(evidence: tuple[Evidence, ...], head: str | None) -> tuple[str, tuple[str, ...], str]:
    links = tuple(item.link for item in evidence if head is not None and item.head == head and item.link.strip())
    if not links:
        return MISSING, (), f"no stored evidence at {head or 'any head'}"
    return VERIFIED, links, ""


def _merge(merge: Merge | None, head: str | None) -> tuple[str, tuple[str, ...], str]:
    if merge is None:
        return MISSING, (), "the pilot PR has not merged"
    if not merge.merged:
        return FAILED, (merge.link,), "the pilot PR closed without merging"
    if merge.head != head:
        return FAILED, (merge.link,), f"merged {merge.head}, not the verified head {head}"
    return VERIFIED, (merge.link,), ""
