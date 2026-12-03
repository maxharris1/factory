"""The merge-only job: bring the base branch in by a merge commit, nothing else."""

from __future__ import annotations

from lib.brief.build import builder_notes, proof_lines
from lib.brief.common import NO_CI_WAIT, TEST_SCOPE, Lead, code_span, detail_of, pr_ref
from lib.queue import Job


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    base = facts["base"] or "<base branch>"
    head = facts["head"] or "the PR head"
    return Lead(
        f"Bring `origin/{base}` into {pr_ref(facts)} by a merge commit, nothing else.",
        (
            f"1. Check out the PR branch at {head} and run `git fetch origin {base}`.",
            f"2. `git merge origin/{base}`: a merge commit only, no rebase, no force-push.",
            "3. Resolve any conflict without changing behavior. Change nothing besides the merge resolution.",
            "4. Run only the tests for the files you touched while resolving the merge, plus a short "
            f"smoke set, {TEST_SCOPE} With no conflicts to resolve, the smoke set is enough.",
            "5. Push, post the ready handoff below with the head you pushed, and finish the job.",
            *_approved_note(job, facts),
            *builder_notes(job, facts, show_decided=False),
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


def _approved_note(job: Job, facts: dict) -> list[str]:
    if job.request.action != "update-from-main":
        return []
    return [
        "The PR is approved. Resolve each conflict hunk by taking exactly one side when you "
        "can, and change nothing else: the poller then carries the approval to your merge "
        "commit. "
        + _shared_paths_note(facts["shared_paths"])
        + "Any other edit sends the PR back to review."
    ]
