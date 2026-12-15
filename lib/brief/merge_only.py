"""The merge-only job: bring the base branch in by a merge commit, nothing else."""

from __future__ import annotations

from lib.brief.build import builder_notes, proof_lines
from lib.brief.common import GH, NO_CI_WAIT, TEST_SCOPE, Lead, code_span, detail_of, pr_ref
from lib.queue import Job


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    base = facts["base"] or "<base branch>"
    head = facts["head"] or "the PR head"
    approved = job.request.action == "update-from-main"
    if approved:
        check_out = (
            f"1. Check out the PR branch at {head}, run `git fetch origin {base}`, and confirm "
            f"`{GH} pr view {facts['pr']} --json headRefOid --jq .headRefOid` prints exactly {head}."
        )
        push = (
            "5. Push, then confirm the PR head is now your merge commit and its first parent is "
            f"{head}. If both hold, post the ready handoff below with that head and finish the job. "
            "If either does not or the check does not settle, push nothing more, post nothing and "
            "finish the job as failed (Finish the job)."
        )
    else:
        check_out = f"1. Check out the PR branch at {head} and run `git fetch origin {base}`."
        push = "5. Push, post the ready handoff below with the head you pushed, and finish the job."
    return Lead(
        f"Bring `origin/{base}` into {pr_ref(facts)} by a merge commit, nothing else.",
        (
            check_out,
            f"2. `git merge origin/{base}`: a merge commit only, no rebase, no force-push.",
            "3. Resolve any conflict without changing behavior. Change nothing besides the merge resolution.",
            "4. Run only the tests for the files you touched while resolving the merge, plus a short "
            f"smoke set, {TEST_SCOPE} With no conflicts to resolve, the smoke set is enough.",
            push,
            *(_approved_notes(head, facts) if approved else ()),
            *builder_notes(job, facts, show_decided=False, run_pre_ready=False),
            NO_CI_WAIT,
        ),
        (
            f"The ready names the pushed head, a merge commit of `origin/{base}` that changes only conflict hunks.",
            *proof_lines(detail_of(job), factory_root),
        ),
    )


def _shared_paths_note(shared: tuple[str, ...] | None) -> str:
    if shared is None:
        return (
            "In a file the project's factory.md lists under `shared_paths`, keeping both "
            "sides of a hunk, one after the other and unchanged, also carries the approval. "
        )
    if not shared:
        return ""
    paths = ", ".join(code_span(path) for path in shared)
    return (
        f"In a file matching this project's `shared_paths` ({paths}), keeping both "
        "sides of a hunk, one after the other and unchanged, also carries the approval. "
    )


def _approved_notes(head: str, facts: dict) -> list[str]:
    return [
        f"The approval covers {head} only. Before you push, if the PR head is not exactly that, "
        "`git merge` reports `Already up to date`, or a check in steps 1-4 does not settle, push "
        "nothing, post nothing and finish the job as failed (Finish the job): the poller re-checks "
        "the approval itself.",
        "Implement nothing, ask no one for a new approval or review, and wait for nothing.",
        "Compare each side with the merge base. Preserve the behavior of the PR and the base branch. "
        "For a generated file, resolve its inputs first and use the project's generator for that file. "
        "If the intended behavior is ambiguous, fail without pushing and name the conflicting paths. "
        "Never discard a change just to retain approval.",
        "The PR is approved. Resolve each conflict hunk by taking exactly one side when you "
        "can, and change nothing else: the poller then carries the approval to your merge "
        "commit. "
        + _shared_paths_note(facts["shared_paths"])
        + "Any other edit sends the PR back to review.",
    ]
