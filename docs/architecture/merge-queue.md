# Following an approved PR

Open **Floor → Merge queue** or expand **Merge queue** on Tickets. Select
a ticket for its history or the CI badge for the PR's GitHub checks.
The position on a ticket links back to the queue.

In a project with `finish_line: merge`, the dispatcher owns the PR after
approval. It records the `merged` outcome when the PR lands. Routine
completion can produce a notice without waking Grok. A project that finishes
at `ready-for-review` can hand off a ticket without entering this queue.
`local_finish_line_cap: ready-for-review` in this Factory's
[orch.yml](../../config/orch.example.yml), at the top level or on one project, does
the same whatever factory.md says. It never merges there. A PR already in this
queue, or waiting for its approver, is handed off instead, once its own checks have run.
When its approval, checks, a hold, a later review or the approver's stop do not allow
that, a `ship-failed` attention item says why and what to do. An `/ok` does not settle a
later verdict of the PR's own review there: a person marks that PR ready
([cap tests](../../tests/test_local_finish_line_cap.py)).
An external approver or a hold can still be required before shipping.

## Reading a wait

Each repository has its own order, oldest approval first. Search keeps the
original positions. **Since approval** includes time spent on earlier steps.
**Current step** measures how long the dispatcher has observed the same
blocker on this head. A base update includes the wait for a builder and the
work itself. A 30-minute highlight is a prompt to investigate. It has no
effect on eligibility, retries or priority.

| What you see | What to check |
| --- | --- |
| Green CI with a conflict or a branch behind base | The checks ran on the earlier head. Look for an update job and its builder, then fresh checks on the pushed commit. |
| Base branch unreadable | The comparison with the base branch failed, so the PR waits, the next poll retries and ready PRs behind it can pass. After 30 minutes the ticket needs attention, except in an `after:` repo, where the approved ship is retried each poll. Check GitHub's status and the poll errors. |
| Waiting for a CI rerun | The dispatcher limits automatic retries per head. A matching failure on the base branch can hold the PR until the base recovers. |
| Waiting for CI with no checks reported | Read the ticket's `ci-silent` note. A `base_branch` missing from `ci.branches` still waits for CI: run `orch check-config`, then list it, or set `ci.local_gate` if CI never runs there. With `ci.local_gate` set, a missing `base_branch`, a typo included, merges once the gate passes: nothing waits for CI to report, `ci.required_checks` is ignored (a check already reported still counts), and `orch check-config` only warns. |
| Your ok on a held PR does nothing | `review.pre_ready` failed at this head, or a fix that may have pushed it has not finished (outcome `approve-pre-ready-unmet`). It ships once a ready passes the check. If the retry was cancelled, push a new commit. |
| Local gate not passed | CI does not run on this base and `ci.local_gate` has no pass at this exact head. A waiter runs it within a minute and a failure queues a fix. A gate that cannot run (exit 75, no checkout) is tried again, at last every 10 minutes. After 2 hours at one head the ticket needs attention, sooner as `check-unavailable` when a ready's own gate could not run 6 times: check that harness's waiter. A `ready-for-review` handoff waits the same way, in review. |
| Waiting for the check before review | The newest ready's `review.pre_ready` could not run at this head, or was left to a CI that could not decide it. The waiter tries it again; after 6 misses the ticket's `check-unavailable` item says what to do. |
| A fix job says `pre_ready` "never passed at that head" | The update job pushed this head and died without a handoff, and the check has no pass there. If the job had left the check to CI, the approval carries without a fix only when the PR's own CI is green at this head and the update is a clean merge. Each later merge attempt reads that CI again, so the fix can also come after the approval carried. The fix job runs the check: let it finish before you push. After the approval carried, a PR on hold gets no new fix. It waits until the hold clears, which queues the fix, or until you push a commit. |
| Local gate failed | The gate failed at this head on a PR that is held or waits for an approver, so no fix is queued. The ticket's `ci-stale` item gives the failure. Push a fix or ask for changes. |
| Fix factory.md qa or hold | The repository's `gate-config-invalid` item names the invalid field. Nothing ships until `factory.md` is fixed on the base branch. |
| Updating base for a long time | Inspect the builder's job and heartbeat in the ticket. A second failed update, or a base that moved during five updates since the ticket's last retry, stops the ticket for attention. |
| New commit needs review | Check that the approval covers the latest commit. A substantive conflict resolution needs another review. |
| Approval on hold or waiting for an approver | Inspect the ticket's hold and the current head before acting. Green checks alone cannot release a hold. |
| Held with `owner-stop` | An approver commented `stop` or `do not merge`, requested changes or turned the PR into a draft. It gets no new base update or QA until that person undoes it or posts a newer `/ok <sha>`; an update already running still finishes, with its QA. In an `after:` repo the stop also defers a ship already approved with an ok ([tests](../../tests/test_owner_stop.py)). |
| Held for a label the PR does not show, or for paths on an empty diff | GitHub's label events say the label is on, an event read before has been missing for 10 minutes, or the PR lists no files or has disagreed with its own file count for 10 minutes. A new `/ok <sha>` from the approver releases it. |
| Checking hold for a long time | The file list disagrees with the PR's own file count, or a label event read before is missing. The poll errors name which. |
| Waiting for a turn | Check the first PR in this repository. A later PR may share files with it or another PR may already have merged this poll. |
| Awaiting next poll or PR unavailable | Check the poller health indicator. The dashboard can show position before it has a usable check result. |

## How work moves

The dispatcher merges at most one PR per repository per poll. A ready PR
can pass a PR waiting on an update, pending checks or a confirmed hold.
The dispatcher re-reads the candidate and applies its own approval, CI,
QA, target branch and hold checks. The existing file overlap limit still
applies during updates and checks. If no candidate can merge while checks
run or a hold is active, one later PR can start a base update.

Just before a merge the dispatcher compares the PR's merge base with the base
branch's tip. If the base moved, the green checks ran on code that will not
land: the PR gets one base update, and CI on the new head decides. Only the PR
about to merge is checked, so other open PRs are not updated in advance. While
the first PR is updating or running checks, a PR behind it that is only out of
date waits, for at most 30 minutes in that state. Once the first PR needs a
second update, no other PR passes it until it merges, is held or stalls that
long ([tests](../../tests/test_merge_queue_stale_base.py)). A push to the base
between the comparison and the merge is not seen.

Approved updates use `update-from-main`. The builder merges the base into
the PR, resolves conflicts, regenerates affected outputs from their inputs
and tests the resolution. If the intended behavior is unclear it stops
before pushing. The dispatcher classifies the resulting changes before
carrying approval. Separate rebase jobs use a lease tied to the original
commit.

The [dispatcher](../../lib/dispatch/merge_queue.py) and the
[dashboard](../../lib/merge_queue_status.py) share the membership query.
The poller keeps only the latest observation for each member. The dashboard
reads it without contacting GitHub. A missing or outdated observation
cannot grant approval or trigger work.
