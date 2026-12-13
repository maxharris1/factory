"""The rebase job: rebase the PR onto the base branch and push with a lease, never a merge."""

from __future__ import annotations

from lib.brief.build import builder_notes, proof_lines
from lib.brief.common import NO_CI_WAIT, TEST_SCOPE, Lead, detail_of, pr_ref, stack_lines
from lib.queue import Job


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    base = facts["base"] or "<base branch>"
    head = facts["head"] or "<pr-head>"
    branch = facts["branch"] or "<pr-branch>"
    return Lead(
        f"Rebase {pr_ref(facts)} onto `origin/{base}`, nothing else.",
        (
            *stack_lines(facts),
            f"1. Check out `{branch}` at {head} and run `git fetch origin {base}`.",
            f"2. `git rebase --onto origin/{base} {facts['onto_from']}`, without `--rebase-merges`. "
            "Never run `git merge`."
            if facts["onto_from"]
            else f"2. `git rebase origin/{base}`, without `--rebase-merges`. Never run `git merge`.",
            "3. Resolve each conflict without changing behavior, then `git rebase --continue`. "
            f"Before you edit a conflicted file, name what `origin/{base}` changed there and what the PR "
            "changed, the assumption each change relied on, where the two overlap, and the tests that "
            "prove each one. Keep both intended changes.",
            f"4. Check that `git rev-list --merges origin/{base}..HEAD` prints nothing.",
            f"5. Run only the tests for the files you touched while resolving conflicts and the tests "
            f"that prove each side of a conflict, plus a short smoke set, {TEST_SCOPE} When the rebase "
            f"applies cleanly, run the PR's own tests too: a change on `origin/{base}` can still break "
            "an assumption they rely on.",
            f"6. `git push --force-with-lease={branch}:{head} origin HEAD:{branch}`. "
            "Never push with a bare `--force`.",
            "7. Post the ready handoff below with the head you pushed, and finish the job.",
            "Never reinterpret what either change is for: that is a product decision, not yours. "
            "If a conflict cannot be resolved without changing behavior or making that decision, or the "
            "wall-clock budget runs short: list the files with `git diff --name-only --diff-filter=U`, run "
            f"`git rebase --abort 2>/dev/null; git reset --hard {head}` (the abort ends a rebase still in "
            "progress, the reset undoes one that already finished), "
            f"check that `git rev-parse HEAD` prints `{head}`, push nothing, and post a `questions` "
            "handoff that names each file and the decision it leaves open. That questions handoff is "
            "the job's handoff.",
            *builder_notes(job, facts, show_decided=False),
            NO_CI_WAIT,
        ),
        (
            f"The ready names the pushed head: `origin/{base}` plus the PR's commits, with no merge commit.",
            "For each conflicted file, it names the assumption each side changed, where they overlap, and "
            "the tests you ran at the pushed head. With no conflict, it says the rebase applied cleanly "
            "and names the PR tests you ran.",
            *proof_lines(detail_of(job), factory_root),
        ),
    )
