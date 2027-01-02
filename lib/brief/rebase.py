"""The rebase job: rebase the PR onto the base branch and push with a lease, never a merge."""

from __future__ import annotations

from lib.brief.build import builder_notes, port_lines, proof_lines
from lib.brief.common import NO_CI_WAIT, TEST_SCOPE, Lead, detail_of, pr_ref, stack_lines
from lib.queue import Job


def lead(job: Job, facts: dict, factory_root: str | None = None) -> Lead:
    base = facts["base"] or "<base branch>"
    head = facts["head"] or "<pr-head>"
    branch = facts["branch"] or "<pr-branch>"
    detail = detail_of(job)
    step = detail.get("rebase")
    notes = (*builder_notes(job, facts, show_decided=False), NO_CI_WAIT)
    proof = proof_lines(detail, factory_root)
    if isinstance(step, dict) and step.get("port") is True:
        return Lead(
            f"Rebuild {pr_ref(facts)} on `origin/{base}` from the checked head.",
            (*stack_lines(facts), *port_lines(base, branch, head, factory_root), *notes),
            (
                f"The ready names the pushed head, `origin/{base}` plus one port commit, with no merge commit.",
                *proof,
            ),
        )
    return Lead(
        f"Rebase {pr_ref(facts)} onto `origin/{base}`, nothing else.",
        (
            *stack_lines(facts),
            f"1. Check out `{branch}` at {head} and run `git fetch origin {base}`.",
            f"2. `git rebase --onto origin/{base} {facts['onto_from']}`, without `--rebase-merges`. "
            "Never run `git merge`."
            if facts["onto_from"]
            else f"2. `git rebase origin/{base}`, without `--rebase-merges`. Never run `git merge`.",
            f"3. Conflict or not, name each PR assumption `origin/{base}` changed, their overlap, each "
            "side's tests and any open decision. Resolve each conflict without changing behavior, keeping "
            "both changes, then `git rebase --continue`.",
            f"4. Check that `git rev-list --merges origin/{base}..HEAD` prints nothing.",
            "5. Run only the tests for the files you touched and for each side, plus a short smoke set, "
            f"{TEST_SCOPE}",
            f"6. `git push --force-with-lease={branch}:{head} origin HEAD:{branch}`. "
            "Never push with a bare `--force`.",
            "7. Post the ready handoff below with the head you pushed, and finish the job.",
            "If a conflict or open decision cannot be resolved without changing behavior or deciding what a "
            "change is for, or the wall-clock budget runs short: list the files with "
            "`git diff --name-only --diff-filter=U`, run "
            f"`git rebase --abort 2>/dev/null; git reset --hard {head}` (the abort ends a rebase still in "
            "progress, the reset undoes one that already finished), "
            f"check that `git rev-parse HEAD` prints `{head}`, push nothing, and post a `questions` "
            "handoff that names each file and open decision. That questions handoff is the job's handoff.",
            *notes,
        ),
        (
            f"The ready names the pushed head: `origin/{base}` plus the PR's commits, with no merge commit, "
            "and step 3's findings.",
            *proof,
        ),
    )
