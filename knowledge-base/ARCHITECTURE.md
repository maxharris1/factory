# Architecture

[Guide](README.md) · Component owner · Update on changes to a boundary or its source of truth.

## Trace one change

| Stage | Evidence to follow | Code or contract |
| --- | --- | --- |
| Intake and planning | Original outcome, criterion IDs, references, journey owners, split dependencies | [Ticket authoring](../skills/factory/feed-ticket/SKILL.md), [intake preview](../lib/ticket_check.py), [planner](../lib/brief/plan.py) |
| Dispatch | Registered project, trusted base, role, revision and job state | [State chart](../model/chart.mmd), [dispatch policy](../lib/dispatch/POLICY.md), [role context](../lib/role_context.py) |
| Build and repair | Ready head, evidence for changed claims, unresolved findings and their owners | [Build](../lib/brief/build.py), [fix](../lib/brief/fix.py), [handoff validator](../lib/handoff_check.py) |
| Independent checks | Review verdict and QA scenario outcomes for the correct revision and scope | [Review](../lib/brief/review.py), [QA packet](../lib/brief/qa.py), [gate decision](../lib/dispatch/qa.py) |
| Integration | Effective head, required checks, holds and queue position after base movement | [Transitions](../lib/dispatch/transitions.py), [merge queue](../lib/dispatch/merge_queue.py), [project rules](../factory.md) |

The [poller](../lib/poll/source.py) takes CI from a batched PR summary and reuses
an unchanged PR's last read. A main repair the feeder recorded is the exception.
GitHub leaves `workflow_dispatch` runs out of that summary, so a dispatched proof
can finish on the commit without changing it. While the summary shows no run for
one of the repair's required checks, each tracked read takes CI from the commit.
This adds two or three GitHub calls per read, and nothing else about the PR is
read again. PRs with only a `main-fix` label and bases without CI keep the batched
read ([read cost tests](../tests/test_poll_tracked_read_cost.py),
[ready replay](../tests/test_ready_ci_gate.py)).

A read that a merge acts on also reads the head's workflow runs, one more call.
A green Actions check counts there only if it comes from a `pull_request` or `push`
run on the PR's own branch. A dispatched run on that branch counts only for a check
`ci.required_checks` names, or a recorded main repair's proof. The merge waits while
one of the PR's own runs is unfinished, or ended badly with no failed check listed.
With `ci.required_checks` set that includes runs with only optional jobs left, since
GitHub does not say which run will still create a required check. A failed optional
job does not block. The merge also waits when the runs cannot be read. A
403 shows as a missing `Actions: read` permission. That wait, and one for a run that
needs a rerun or an approval, raises `ci-stale` after two hours. Commit statuses and
other apps' checks count as before
([run tests](../tests/test_ci_unlisted_runs.py)).

For a ready from a build or fix, `review.pre_ready` is not run if every check in
`ci.required_checks` already passed in the PR's own finished runs at that exact head.
The `pre-ready-passed` event then ends in `not run, required CI passed: <checks>`.
CI is read once and never waited for, so a ready posted right after a push still runs
the check. A check that could not run (exit 75, no checkout) leaves the ready waiting, and
each later try reads CI again first. It also runs for a PR into any base but `base_branch`, for one that ever changed
its base or shares its commit with a PR into another, while `factory.md` has a faulty `qa` or
`hold` block, and for a PR that touches `.github/`, an `action.yml`, a `conftest.py`,
pytest config (`pytest.ini`, `pyproject.toml` and the like), `factory.md`, `orch.yml`, `ci.force_rerun_paths` or a hold path. List any
other script or config your CI uses in `ci.force_rerun_paths`: a PR that weakens an unlisted one
can turn its own CI green and skip the check.
`ci.local_gate` always runs ([skip tests](../tests/test_pre_ready_ci.py)).

On `update-from-main`, the box and remote waiter can defer `review.pre_ready`
when Git reproduces the pushed merge of the approved head and base without
conflicts or extra edits. The job's starting head must match the approval stored
for that ticket generation. A second update starting from an unapproved push
runs locally, even on retry. Changes to CI definitions or `ci.force_rerun_paths`
on either side require a local run, even with green required checks. The PR's
own CI must be queued, running or green at the exact pushed head. Without
`ci.required_checks`, the factory uses the runs GitHub reports for that head.
The `pre-ready-deferred` event records the reason without a command or a pass.
A waiting check retries locally unless CI proves the head green
([box, remote and retry tests](../tests/test_pre_ready_ci.py)).
The dispatcher neither carries the approval nor ships such a head until a fresh
read shows its CI green. Failed CI queues the usual CI fix. If CI cannot decide
(nothing reported after 30 minutes, cancelled, skipped, unread or not run on this
base), or the dispatcher's own check finds no clean merge, it records
`pre-ready-unavailable` once and the waiter runs the check locally
([dispatcher tests](../tests/test_update_pre_ready_deferral.py)).
If the update job dies after its push and leaves no handoff, the merge queue
settles the head. While CI is pending or missing, the head waits. The deferral
then counts only when a fresh read shows the PR's own CI green there and the
update is a clean merge. Otherwise a fix job runs the check, even if the PR is on
hold. Failed or cancelled CI queues the CI fix. Once the approval has carried,
every later merge or ship attempt at that head reads the PR's own CI again. The
head waits while that CI is pending. Once CI cannot decide, a fix job runs the
check, or the head waits if the PR is on hold.

When one outcome spans several parts, the [planner](../lib/brief/plan.py) assigns
the full pass test to the integrating part, which depends on every prerequisite.
Each prerequisite keeps the source criterion ID and requirement tag and names a
check that can run on its own revision. The [split tests](../tests/test_dispatch_split.py)
trace those obligations and the integration proof into the filed tickets.

Planners and builders keep work from an abandoned PR by porting it onto the
ticket's branch as new commits with [`bin/port-branch`](../bin/port-branch), never
by merging or starting from the old head. Split parts repeat that rule in `Scope:`
([porting tests](../tests/test_port_branch.py), [brief tests](../tests/test_brief.py)).

When a fix job sets `rebase.port` to true, the [recovery brief](../lib/brief/rebase.py)
rebuilds the PR branch on the fetched base with one port commit. The push requires
the remote branch to match the checked head. On a conflict or lease rejection,
the worker restores that head locally and posts `questions` without retrying
([bare remote tests](../tests/test_rebase_brief.py)).

A plan may add an optional `Breakdown:` line under its `Estimate:`. The
[parser](../lib/followups.py) reads it only to explain a size stop in the private wake.
The estimate, deletions and criteria alone decide the size
([size tests](../tests/test_plan_size.py)).

A size stop records the repository, ticket, head, plan, estimate breakdown, criteria
and project limits it was made on. An approval builds once, and only if those
inputs are unchanged and it was posted after the stop. One from the same second as
the stop does not count. Otherwise the dispatcher records `size-approval-stale`,
builds nothing and asks for a fresh review that names the change. A stop with no
usable record needs a fresh review too. If the source issue cannot be read, the
dispatcher builds nothing and reads the approval again on the next poll
([size tests](../tests/test_plan_size.py)).

The offline [Linear split preview](../lib/linear_split.py) checks the source
revision against the caller's expectations and the plan's captured fields.
The source update time must describe the content revision. It may equal the
plan's creation time. A later update or an edited plan invalidates the preview.
`verify_proposal_freshness` reruns the preview and checks the saved fingerprint
against both the new proposal and the saved proposal's contents. The split
stays in `waiting-max-size` pending an operator decision
([freshness tests](../tests/test_linear_split.py)).

An ordinary size approval never grants consent to split. The
[dispatcher](../lib/dispatch/plan.py) records one split fingerprint per repository,
ticket and plan comment in `linear_split_decisions`. The claim takes the same
SQLite write lock as an as-is resume and requires the newest plan to remain
parked. A stuck ticket has no live size hold. Queued or running jobs on the
ticket block the claim, including QA jobs and evidence reviews. Grok wakes
are exempt. A matching retry returns `partial`. A different fingerprint leaves
the decision unchanged. Once claimed, an as-is approval for
that plan records `size-approval-stale` without requesting another size review
([decision and replay tests](../tests/test_linear_split_handoff.py)).

An operator previews that split with
[`python3 -m lib.commands.ops linear-split preview`](../lib/commands/ops.py). Only a
`linear:` approver in the current `orch.yml` may run it, with or without dashboard
settings. It finds the parked plan in the database and reads the issue from Linear.
It reads the plan comment where the builder posted it, on the linked pull request
or in Linear, and writes nothing.
The fingerprint covers `--child-state`, so an approval must name the same state.
A ticket that is itself a split child gets no proposal
([preview tests](../tests/test_linear_split_handoff.py)).

`linear-split accept --child-state STATE --fingerprint SHA256 --receipt-dir PATH` is
the separate consent.
It repeats the preview's checks and live reads and refuses any other fingerprint
without writing. Before claiming, it validates and locks the private 0700 receipt
directory, then creates the children in Linear while reading the source again before
each write. After creation it re-previews the live source and re-reads `linear_blocks`
for every blocked child, writes a private `LinearSplitReceipt` (recording each child
and each blocker as `added`, `present` or `missing`) and prints its redacted render to
stdout. The parent moves to `abandoned` and the decision to `done` only when creation,
live re-preview (`coverage.ok` with matching fingerprint), blocker re-read, and a final
recheck of current authority (actor and decider) and ownership all pass (including on
adoption-only retries); otherwise the decision is marked `partial` and the parent stays
`waiting-max` while the partial receipt preserves confirmed children and blockers so a
later accept can resume. Replaying a completed split with the same fingerprint prints
the stored receipt without writing, while a different fingerprint is refused
([accept, receipt and resume tests](../tests/test_linear_split_handoff.py)).
In a shared repo, a ticket that is not this Factory's is refused before the claim, and
the [write gate](../lib/write_gate.py) checks its ownership again at every write. A split
that needs more Linear requests than one budget window allows waits for the next window
and rereads the source before it writes again. One write and the source reread before it
must fit a single window. When the initial reads succeed but show that a write cannot fit,
because the source has too many relations, preview and accept exit 4 with
`split-exceeds-linear-budget`. With still more relations, the initial reads themselves
overrun the window, and both exit 2 with `Linear poll budget is exhausted` on stderr.
Either way there is no fingerprint and no new claim, and the operator must remove relations
from the source. If the source outgrows the window after the claim, accept exits 7 with
`write-refused` and the claim stays
([budget tests](../tests/test_linear_split_handoff.py)).

The [private Linear split receipt](../lib/max_actions.py) groups children and
blocker relations by repository, parent issue, plan comment and fingerprint.
The file retains verbatim branches. Use `LinearSplitReceipt.render()` for
redacted text. Replaying identical content leaves the file untouched, while
new results atomically replace a partial receipt at the same path
([receipt tests](../tests/test_linear_split_handoff.py)).

The [initiative finding assessment](../lib/initiative_findings.py) is read-only.
A material finding is `already-satisfied` only when independent rechecks pass
on every exposed head at the current intent revision. The record links each
pass to its receipt by object key and SHA-256 digest. Counted failures give
`reproduced`, or `conflict` if a counted check also passed. Weak observations
retain their result and reason. Identical events count once per kind and ID.
Conflicting payloads for one event, missing mappings or stale intent leave a
material finding unresolved. Subjective polish stays advisory and requests no
recheck ([assessment tests](../tests/test_initiative_findings.py)).

The [dispatcher](../lib/dispatch/plan.py) excludes the parent issue and PR in the
same repository from the conflicts each child inherits. It records each filed
child's issue number and its parent issue and PR in `split_lineage`.
`read_split_ancestors` follows these records within one
repository, nearest parent first. Editing the child's `Split from` text cannot
change its ancestry ([replay tests](../tests/test_dispatch_split.py)).
With `split.max_depth` above 0, a ticket's split depth counts these records, and a trusted
login's `Split from` line where an issue has none. The count uses the same walk as
follow-up depth below, so it goes on through a follow-up to the splits above it, and a
split does not reset the follow-up count either
([mixed chains](../tests/test_depth_chains.py)). The split check stops reading at a path
that has reached the limit, and an ancestor it cannot read delays the plan only while no path
has and no cycle is found. A ticket at the limit, or in a cycle,
files no children. Its PR stays open and waits for a decision. Before a pending split is
parked, any part it already filed gets its lineage row, so its conflicts still hold
([depth tests](../tests/test_split_depth.py)).
A child holds or closes its split parent only when a trusted login wrote the
child issue or `split_lineage` records it. A child closed as not planned counts as
done once an issue trusted the same way names it in `Split from` and that issue and
all its own parts are done. With no such replacement the parent stays open.
While a ticket whose plan proposed a split still has a live PR, its issue stays open even
if every filed part is done ([close tests](../tests/test_split_parent_close.py)).

Linear intake sends one query for a repo's projects without `linear_assignees` and one
for each distinct assignee list, so projects with the same list share a query. Lists that
only overlap stay separate, and an empty list matches nobody and sends nothing. Each
query pages on its own, up to 40 pages of 50 issues (2,000) shared by its projects. One
`linear_intake` call reads one workflow state. If any of its queries fails or passes that
cap, the call yields no issues. The feeder reads `linear_state` and `natural_linear_state`
in separate calls, so a failed call drops only its own state's issues from that poll
([intake tests](../tests/test_intake_assignees.py),
[budget test](../tests/test_linear_discovery_floor.py)).

Each poll reads the issue list and blockers again. If the request budget runs out
midway through a history, intake returns no list for that state. The client remembers
the latest move and next history cursor for ten minutes after the last matching listing, including
completed histories with multiple pages. It retains at most 2,048 entries in memory.
Reuse requires the same repo, state, issue, revision, identifier, project, assignee,
creator and first history page. A revision change during pagination stops the read.
Only a complete history can establish who moved the issue
([history tests](../tests/test_intake_live.py), [budget replay](../tests/test_linear_discovery_floor.py)).

When the [feeder](../lib/feeder/runner.py) needs a new Linear branch, it uses the
issue's `gitBranchName` verbatim for the branch, PR head and ownership record.
Strict intake, recovery and natural intake on a shared repo first check the issue's
identity: it has a Linear id, its name is valid and names the ticket, and the name equals
any branch in `feeder_items` or an active `owned_tickets` row and the head of an open PR
the feed would reuse. The check runs before refusals, target branches, gates and capacity.
A mismatch writes nothing to GitHub, Linear or the ownership record.
It raises the `linear-branch-invalid` attention flag, shown in the driver's inbox, until a
later poll reads the branch and PR and finds them fixed. A failed PR read keeps the flag.
Strict intake and recovery leave the ticket in `waiting-blocked` with the reason. A feed
whose go was already posted, or whose go cannot be read, keeps its `feeding` or `error`
state, so its path holds last. Fed, done and closed rows are not checked
([identity tests](../tests/test_linear_branch_identity.py)).

The [poll source](../lib/poll/source.py) gives a tracked Linear ticket the branch of its
pull request when GitHub says the head is in this repo, else the valid `gitBranchName`.
When there is neither, the [dispatcher](../lib/dispatch/comments.py) leaves the ticket's
comments unhandled, except a trusted abandonment, which ends it. It starts and retries no
job for the ticket and raises `linear-branch-held` with the reason until a later poll finds
a branch ([identity tests](../tests/test_linear_branch_identity.py),
[live journey](../skills/factory/verify-factory/features/dashboard-inbox-linear-branch.md)).

The [feeder](../lib/feeder/runner.py) reads `split_lineage` once per poll.
A `Conflicts with` edge that names a split parent's issue or PR then holds against
every recorded descendant, in either admission order
([gates](../lib/feeder_gates.py)). Lineage widens conflict identity only. Path caps,
`Depends on` waits and sibling admission are unchanged. A ticket that names its own
ancestor matches nothing through it, so a split never chains its siblings. GitHub
sees a child's intake label before its lineage row is written, so a candidate whose
`orch-split` marker names a split still filing waits until the row exists. The marker
only defers admission and never grants lineage. Limits:
children filed before #6453 have no lineage row and need a direct `Conflicts with`
edge. Lineage stays within one repository and covers GitHub tickets only, not
Linear. Work already fed is never re-gated. The new rule applies only to new
admissions ([lineage tests](../tests/test_feeder_gates.py)).

When a fed GitHub issue closes while its pull request is open and unmerged, the
[feeder](../lib/feeder/runner.py) retires the row to `abandoned`, releases its paths and
queues one driver wake naming the issue and the PR. It never closes the PR, and reopening
the issue does not feed it again. A split parent closed as completed is left alone. If the
issue, its PR or the repository's intake cannot be read, or a locked `orch.db` defers
the retirement, the row keeps its paths. Once the issue has read as closed, an incomplete read,
a failed confirmation or a deferred retirement also stops the PR from shipping until a later
poll settles the closure
([retirement tests](../tests/test_feeder_retire.py),
[split-parent test](../tests/test_split_parent_close.py)).
In the same poll the [dispatcher](../lib/dispatch/merge_queue.py) marks the PR's ticket
`abandoned` and cancels its queued jobs, even when a closed stack parent holds it. That wake
is still delivered. The PR stays open and [nothing ships it](../lib/dispatch/holds.py). While
the factory's own close and reopen of the PR settles, the row still retires at once, and the
ticket is marked when that ends. A stuck or stopped ticket is marked at its next read, up
to five minutes later
([dispatcher tests](../tests/test_feeder_retire.py),
[stacked child test](../tests/test_stack_retarget_transition.py)).

At intake and before review, a branch carrying another open PR's commits
waits even if that PR's source issue was abandoned. The [feeder](../lib/feeder/runner.py)
checks every source mapped to the PR in `feeder_items`. Only fresh GitHub reads
confirming that all sources closed as `not_planned` trigger a decision wake.
Grok gets one per dependent ticket and set of abandoned PRs, even after a
generic stack wake. A merged or closed PR stops blocking the branch. The check also
runs while CI is pending when `start_before_ci` is on
([stack hold tests](../tests/test_feeder_holds.py)).

When the ticket replaces every blocker and all are abandoned, the
[dispatcher](../lib/dispatch/rebase.py) queues one `rebase.port` fix per ticket, even if
the blocker set changes later. It waits while a job runs, a question waits on Max or the
label events are unread, and refuses while the [hold label](../lib/hold.py) counts as on.
The rebuilt head passes the same stack check, then gets a full review whatever its round.
The old PRs are never closed ([recovery tests](../tests/test_feeder_holds.py)).

When a poll cannot read a repository's `factory.md` or list its intake, the
[feeder](../lib/feeder/runner.py) keeps that repository's `feeder_items` rows as they
were. A ticket whose feed never began is kept as a record, not a signal: it cannot
feed, holds no paths, sets no job's base branch, and stays out of `orch status` and the
dashboard's feeder counts, which show only tickets seen by the last poll. A begun feed
keeps its recorded base. The dashboard's Tree view draws every
row, so it still shows the ticket as waiting. Recovery is the next complete listing
and needs no operator step. A ticket still listed keeps its `first_seen_at` and has its
blockers checked again. One no longer listed loses its row if its feed never began.
Other repositories in the same poll are unaffected
([retention tests](../tests/test_feeder_retention.py)).

The [feeder gates](../lib/feeder_gates.py) still require a merged PR or completed
ticket. The offline [review target check](../lib/verified_dependency.py) accepts
only an authorized `verified-review-head` policy. It matches fresh snapshots to
the trusted project, state ID, name and optional team, then checks the open,
non-draft PR against the expected repository, number and base branch. It returns
the full head and base commit IDs for further checks. A generic `started` state
alone is insufficient ([target tests](../tests/test_verified_dependency.py)).

`factory_review_evidence` in the [queue](../lib/queue.py) lets that check count a
Factory approval when the PR has no native one. The verdict must be the handoff of a
done review job on the same PR, from a trusted author, unedited, at the job's exact
head, with `base_sha` in the job's detail. The approval must be handled and still in force:
one that waits for an OK (including `after:` ships), or that the owner reopened, does not
count. Only harnesses that started a writing job count as writers, and a report-only
evidence check never blocks. Review jobs do not record `base_sha` yet and nothing in
production calls the adapter
([adapter tests](../tests/test_verified_dependency_lifecycle.py)).

The [queue](../lib/queue.py) stores each verified dependency pin by repository,
ticket and blocker. If any pin is stale or has reached its stored expiry,
`claim_order` skips queued work for that ticket, even after a restart without
a recheck. The timeout sweep leaves that work queued while the pin blocks it.
Pins never block driver notifications to `grok`. Those notifications and
already running jobs keep their usual timeouts. Claims leave the history alone.
A recheck can extend a fresh pin. Replacing a stale pin requires a new decision
and preserves the earlier events
([lifecycle tests](../tests/test_verified_dependency_lifecycle.py)).
The `paired_pins` table records pins that go stale together. `claim_order` skips a ticket
that has any unless the caller names each pin decision it has just checked, so a plain or
device claim never takes that work, even after a restart. A decision is named by the id of
the event that stamped it, so a check never covers a later stamp. `claim_checked` in the
[ship gate module](../lib/dispatch/holds.py) reads the proof, records a failure at the
`claim` stage before any work starts, then claims. A recorded pair fails at recheck, claim
and handoff once it expires, when the current pins no longer pair it, or when one side has
no pin. No recheck extends an expired pair
([paired claim tests](../tests/test_correction_gate.py)).

The [feeder](../lib/feeder/runner.py) takes an optional `VerifiedPins` port: the
enrolled consumer and blocker pairs, plus a reader for their evidence. It is empty
by default and nothing in production fills it, so every open blocker still waits. For
an enrolled pair, each poll reads the evidence once and uses the result in both
blocker checks. Proof that passes clears that blocker for that consumer only, and the
feed records the pin before it posts the brief or go. If the proof expires before
either post, the ticket waits for new evidence. A retry also waits while any pin
recorded for the ticket is expired or stale, even if its blocker has since finished,
because that pin would block the claim. The feeder marks a verified feed in its row, so
one that failed midway rechecks every blocker, even after its enrollment is gone. The
consumer keeps its configured base and own branch: a PR on another base or a stacked
target holds it, on every retry too, even once its blockers finish. The upstream is only read
([intake tests](../tests/test_verified_dependency_lifecycle.py)).

Each later poll rechecks the fresh pins of tickets with open work. The pin is extended only
if the proof still passes for the same PR, head, base and artifact. Any other result, a failed
read included, marks it stale with a reason. The [ship gate](../lib/dispatch/holds.py) reads
the proof again and refuses the APPROVE if a pin is stale, expired or no longer matches,
whether or not the repo has a hold. After those reads it checks every pin's state and expiry
once more, so a pin that changed or expired meanwhile refuses too. The APPROVE stays unhandled.
Right before a merge, handoff or fast-forward, that last check and the record that the write may
have been sent share one transaction. If the pins refuse or the database is locked, nothing is
recorded and a later poll tries again. Once recorded, the write is never sent twice. Entering
the merge queue without a handoff sends nothing, but its approval is recorded under the same check.
A pin that goes stale later also stops the merge, the handoff and its retry, the
reconciliation of an earlier handoff and the approver's ship, while PRs behind it in the
merge queue can still merge. A stale pin never recovers, even if a new policy matches the new
upstream head: only a newly recorded decision replaces it
([recheck and ship tests](../tests/test_verified_dependency_lifecycle.py)).

The offline [correction helper](../lib/correction_input.py) is disabled by default.
It requires private operator authorization and a successful decision for the same
source policy. It binds the source head, trusted base, artifact digest and allowed
paths with blob digests to one correction branch in the same repository. This
in-memory binding grants no consumer eligibility, review credit or integration
rights. A human must reconcile any replacement with the original PR
([binding tests](../tests/test_correction_input.py)).

Its default-off `plan_correction_files` helper validates a complete manifest and
base tree before returning an immutable in-memory file plan for a test-only
materializer, rejecting incomplete reads, manifest mismatches, unsafe or git
metadata paths, non-added or non-`100644` entries, non-text blobs, digest
mismatches, and exact, ancestor, or case/Unicode collisions. The plan grants no
consumer eligibility, review credit or integration rights
([correction tests](../tests/test_correction_input.py)).

The default-off [correction gate](../lib/correction_gate.py) covers a consumer that waits
on both an original and its correction. It is offline and nothing live calls it. The
original alone never releases that consumer: each of the two native blockers needs its
own exact verified result, and the correction's must come from the correction's PR, head
and digest. A missing, unauthorized, circular, stale or conflicting relationship drops
every verified result of that consumer, and an enabled gate holds the consumer even after
its native blockers complete. A valid pairing that only lacks proof waits on its native
blockers. Ordinary consumers keep their results and waits. The gate never closes or
completes the original.
The correction must pass at least the original's required checks on the same base branch.
The original's approval never counts for it, even one given on the commit that is now the
correction's head, nor does one for a ticket on another tracker: either attempt holds the
consumer like an invalid relationship. A result does not carry its reviews, so both
results must follow again from the evidence supplied with them. When the evidence holds
several reads of one pair under different spellings of a ref, every read must prove it.
The declared files must cover every prepared path and equal a complete diff read at the
correction's head and base. A missing diff leaves the pair unproven and a different one
makes it stale. Passing selects only the correction's head, artifact and files. It makes
the consumer eligible for work and does not mean both PRs can merge: a human must
reconcile them first ([gate tests](../tests/test_correction_gate.py)).
`correction_pins` puts the same gate behind a `VerifiedPins` port. Reading either edge reads
both again, plus every other enrolled consumer's read of the original, whose review history
can show that an approval was the original's. If one of those reads fails, both edges are
refused. When a recheck, claim or handoff finds either pin stale, expired or different from
its recorded decision, both go stale and both need a new decision. Stamping other work on
one side also ends the other side's decision, and pins stamped before their pairing was
recorded go stale. Intake pins both sides when a pair releases an open blocker, even if the
other blocker completed. It also asks the port about a consumer that no blocker holds, so an
invalid pairing still holds it after native completion
([pin stage tests](../tests/test_correction_gate.py)).
In the offline [coordinated release preview](../lib/release_coordination.py), a side with a
`SideCorrection` stays disabled by default (`ReleasePair.corrections_enabled=False`), waiting
with `correction-disabled` while still reporting blocker and native rule codes. When enabled,
the side adds both the source and correction blockers (deduplicating Linear identifiers on
both) and judges them through `correction_blocker_waits`, passing the peer side's valid
pairing too so conflicting corrections fail closed on both sides during preview, intake,
reconcile and submit while a missing or malformed pairing on one side does not hold the
other. The private record must bind the correction's own verified pin (`pin-missing` when
the gate drops results, `binding-refused` when bound to the source head). The side
fingerprint binds the pairing, correction policy, hashes of both edges' evidence (excluding
snapshot `read` metadata and PR `updated_at` so re-reading unchanged evidence preserves the
fingerprint and lets duplicate signals suppress), both kept pins, the diff, and the gate
decision, and the pair fingerprint includes `corrections_enabled` whenever a side carries a
correction, so any real change between preview and intake refuses and any drift after a
restart requires an operator decision while keeping the ledger intact. Ordinary sides keep
their existing path and fingerprints unchanged, and `render_preview` emits only closed codes
from `PREVIEW_REASON_CODES`, which includes `CORRECTION_GATE_REASONS`
([preview tests](../tests/test_correction_gate.py)).

A new `followup_filings` row records the source issue of the PR whose review made the
follow-up. When the ticket names none, that is the issue of the PR's `feeder_items` row, or
the PR's own number if there is no such row. With `follow_up.max_depth` set, the
[drain](../lib/dispatch/followups.py) also stores that issue's follow-up and split depths
before it files anything. The walk uses filing rows
and `split_lineage` first, then a trusted login's `Follow-up of` or `Split from` line. A
promotion from before the `Follow-up of` line counts by its `parked on #N` text when #N is
a parked follow-up issue. An issue can have several parents: findings from several PRs can
share one backlog issue, and a body can have both lines. The walk takes every parent, and
each depth is the highest count of its kind on any one path. A path ends at a filing row
with stored depths and adds them. To find a cycle, the walk still follows filing rows and
`split_lineage` above that row, but reads no issue there. A pending row that has chosen an
issue counts only once its comment is on that issue, so a comment that failed to post
changes no depth. If those comments cannot be read, that counts as a failed issue read. A
cycle stores 1,000,000 for both depths, even if another ancestor cannot be read.
Depths stored for a source issue are never recomputed, so a retry or a later round on the same PR keeps them after the source issue
is edited. The one exception is a cycle in those records: the next drain replaces the PR's
stored depths with it. Depths stored for the PR's own number are replaced once the source issue is
known. The drain and the feeder also save the depths they find for the other rows of the
same PR and for each PR whose rows they walk through, where those lack them. If an issue read
fails and no cycle is found, no depth is stored, and the filing and the PR's done wake wait
for a later poll.
With the key unset, no issue is read for follow-up depth and no depth is stored. When the stored
follow-up depth is at the limit or over it, the drain adds the findings to the
repository's newest over-limit issue filed under the backlog label if it is open, still has that label,
lacks the intake label and is not the PR's own source issue. Otherwise it files a new
issue under `follow_up.backlog_label`. A retry that never posted its comment chooses the
issue again. A cycle is over every limit. The done wake for that verdict names no issue,
so nobody is asked to triage it. The blocking findings in the same verdict still queue a fix
([depth tests](../tests/test_followup_depth.py)).

The feeder applies the same limit at GitHub intake, so labelling a deeper follow-up does
not start it. An issue past the limit whose feed has not begun is parked once: the feeder
comments, adds the backlog label, removes the intake label and records the park in
`followup_depth_parks` with GitHub's time for that label. A later intake label from a
trusted login releases the issue. The release also covers parts it is split into, but not
its follow-ups. Natural intake checks the depth before it opens a pull request and parks an
issue past the limit the same way, but leaves the natural label on. It skips a parked issue
until its release, and any issue with the backlog label. The feeder reads the ancestry again
on every poll until the feed begins, so an ancestor edited while the ticket waits still
counts. A filing row without depths, or with depths stored for the PR's own number, takes
its source issue from the `feeder_items` row for its PR, and the feeder stores the depths it
finds. A parked issue with no filing row is recognized by its `Follow-ups from` title
and `orch-followup` marker when a trusted login wrote it. If an issue read fails, the ticket
waits for a later poll
([intake cases](../tests/test_followup_depth.py)).

Review and QA can overlap. A successful journey and a valid review defect can coexist.
A changed head or a resumed run needs its own evidence reconciliation. Use
[the cross-harness replay](../docs/architecture/handoff-replay.md) to trace what survives.
An accepted overrule of a failed QA stop records a `qa_overrules` disposition linking the
decision to the originating head, primary QA run, QA report revision, and scenario ID while
leaving the stored QA result unchanged. At the same-head `APPROVE` gate,
[the QA coordinator](../lib/dispatch/qa.py) recomputes the report's failed scenarios and honors
the disposition via `HonorOverrule` only when every failure matches the stop origin
([disposition tests](../tests/test_qa_overrule_disposition.py)). Already-parked repeat stops
remain in `waiting-max` until an authorized operator step; pre-migration stops with `NULL`
origin columns stay untrusted and require a fresh round rather than guessed origin
([parked-stop recovery](OPERATIONS.md#recover-a-parked-qa-repeat-stop)).

## What can a tracker share in an offline contract packet?

The [packet API](../lib/contract_packet.py) generates a repeatable example from a
contract slug, version and seed. V1 export and verification both apply the
[public text scanner](../lib/artifact_store.py) and require three short `syn-`
strings, a priority from 1 to 5 and a Boolean `actionable` flag. Consumers can
check the format and digest offline. Neither check authenticates the producer
or proves which generator produced the values. A separate private record binds
the packet to the evidence digest, source revision and intended consumer
([round-trip and refusal tests](../tests/test_contract_packet.py)).

## What does the offline journey verifier see?

The [journey runner](../lib/journey_run.py) calls `Adapter.open(target, fixtures, brief)`
with one pinned revision, the required fixtures and a brief drawn from the
[verifier view](../lib/journey_case.py). The brief gives the current arm's steps
and expected observations under a fresh `arm-<n>` reference. The runner keeps
the arm name, role and retry phase private. It runs controls first and checks
each new session's reset against the first readback before performing any steps.
The [runner tests](../tests/test_journey_run.py) check what crosses this boundary
and how a failed observation is reproduced. Rehearsals earn no production credit.

## Where knowledge lives

- **Git** carries reviewed guidance, product intent, policy and tests. Agent entry
  files point here. A worker's required reading depends on the
  [skill inventory](../docs/architecture/agent-skills.md) and [stage selection](../lib/brief/skills.py).
  Installed skills and consumed model tokens are different measurements.
- **Factory state** holds scoped, source-linked observations. Resolve
  [project identity](../lib/project_identity.py) before [claim selection](../lib/knowledge_claims.py).
  The [derived search index](../lib/knowledge_retrieval.py) ranks candidates. The authoritative
  store checks scope, currency and supersession. A stale or missing index can
  cause fallback to trusted guidance. See [store and rebuild semantics](../docs/architecture/knowledge-store.md).
- **Evidence storage** holds the proof. A dashboard summary, private checkpoint
  and playable stream have separate availability. Both [cloud runners](../tests/test_qa_cloud.py)
  record private checkpoint times without enabling [dashboard playback](../docs/architecture/qa.md).
  In private and full collection, the [worker](../lib/qa_cloud.py) validates
  startup receipts against the lane attempt and tested commit. Until a scenario
  checkpoint appears, it records the first confirmed activity and the latest
  startup step seen in each poll. A poll that confirms a checkpoint records only
  that milestone and preserves earlier observations. [Restart and polling tests](../tests/test_qa_cloud.py)
  cover unknown durations between steps first seen together. Startup receipts
  cannot satisfy a scenario or pass a lane.
  With a signed heartbeat link, the [lane brief](../lib/brief/qa.py) posts a
  start time before checkout and records upload attempts independently of the
  receipts. The [record](../lib/qa_storage.py) keeps the last 16 entries for
  that attempt. A missing heartbeat leaves the start unconfirmed unless other
  evidence establishes it. [Rendered command tests](../tests/test_qa_brief.py)
  cover lost receipts and heartbeat failures.
  The [worker](../lib/qa_cloud.py) saves the startup receipt offer with the
  attempt. After a restart, the stall line reads local progress to distinguish
  an intentional omission from an empty or failed private probe. The worker
  records progress write failures as `qa-progress-error` job events for the
  affected lane attempt. Even after a restart,
  the [bucket sweep](../tests/test_qa_cloud.py) reports incomplete records for
  accepted cloud attempts as `qa-retention-incomplete` and deletes the hosted
  objects on schedule. The local timeline survives deletion. Any remaining
  activity polls finish without reading the deleted objects.
  A confirmed private final probe fixes the observation cutoff even if the
  worker must retry the database update that closes the lane.
  In private mode, [poll diagnostics](../docs/architecture/qa.md#reading-observation-gaps-privately)
  track missed reads separately from milestones. A fresh read can close an
  attempt's gap even when the observer remains unavailable. [Recovery tests](../tests/test_qa_cloud.py)
  cover worker restarts and sibling lanes.
  After closure, the worker can credit a delayed read at the close time only
  if the final probe listed the object within its existing time limit. The
  [progress recorder](../lib/qa_lane_progress.py) keeps other observations in
  `qa-progress/late/`, outside the [diagnosis](../tests/test_qa_lane_diagnosis.py).
  First visibility gives an upper bound on the event time. Its lower bound
  remains unknown even if the object was absent from the closing listing.
  The [cloud tests](../tests/test_qa_cloud.py) distinguish an absent object,
  an incomplete or failed listing and a restart that lost the listing.
  After bucket deletion, [run detail](../tests/test_qa_run_detail.py) and the
  [dashboard](../tests/test_dashboard.py) still link retained local evidence.
  A folder with only manifests and lane results counts as pruned.
  [Offline diagnosis](../tests/test_qa_lane_progress.py) uses the saved activity
  flag to distinguish checkpoint observation from activity collection.
  [Run detail](../lib/qa_run_detail.py) checks post-boot exploration against the
  saved job, lane attempt, measurement receipt and probe evidence using the
  [worker's checks](../lib/qa_cloud.py). [After a restart](../tests/test_qa_pilot_collection.py),
  each supported probe counts once and remains advisory. Each lane that was asked
  to explore reports its `stage` (requested, eligible, offered, executed or
  reset-confirmed) and the `stage_reason` it stopped there, even when its
  evidence never arrived. A replaced attempt keeps its stage but adds no findings.
  At or after expiry, the [QA worker](../lib/qa_cloud.py) records each lane attempt's
  first timely result and bundle identities in `qa-deadline-version` events using
  the store timestamp and a hash of the ETag. If pinning fails, the worker writes
  `qa-deadline-version-pending` events in the same transaction as the unreadable
  diagnosis. [Retries after a restart](../tests/test_qa_cloud.py) must pin the
  earliest recorded identities before fetching. The `qa-deadline-evidence` events
  distinguish an unreadable store from a missing object and retain the original
  offset on replacement.
- **Tracker history** records human decisions and receipts. A comment alone cannot
  prove dispatch registration, execution, current configuration or an unreported attempt.

An [operator action receipt](../lib/max_actions.py) binds the project, ticket,
channel, head, wait and action with a SHA-256 key. Only a PR can supply a head.
Changing a criterion requires the stop comment ID. The [receipt tests](../tests/test_operator_receipt.py)
cover these checks and rejection of recognizable tokens in identifiers.
The [private receipt store](../lib/max_actions.py) keeps one receipt per key in a
`0700` directory of `0600` files and replaces each one atomically. It returns nothing
for a missing receipt. The [store tests](../tests/test_operator_receipt.py) cover
symlinks, foreign owners, loose modes and mismatched content, which it refuses.

[Linear action application](../lib/linear_act.py) accepts only pre-PR Linear
tickets. It checks explicit `approvals` before opening the database or contacting
Linear. Passing `receipt_dir` requires those approvals. A repeat click checks the
original receipt and, when needed, its Linear comment marker. If the initial
marker lookup fails, it leaves no pending receipt. While a post remains uncertain,
the worker returns `failed` for that request ID because [audit reconciliation](../lib/max_actions.py)
treats `refused` as permission to retry. A confirmed or uncertain post blocks
another write for the same binding ([retry tests](../tests/test_operator_receipt.py)).
The [settings worker](../lib/settings_apply.py) omits `receipt_dir` and still
checks the incoming request's marker.

## Two routing questions

Which harness was assigned to build or review? Which cloud runner actually executed
the QA lane? A weighted builder or reviewer draw that misses every interval still records
the last table entry and its guard reason, because routing orders the fallback pool from them.
The stored `routing.sample` entry also records `landed`, the draw-time fact of whether
the draw fell inside an interval. [The route trace](../lib/eval_route_trace.py) credits a weighted
choice only on `picked: true` or `landed: true`. It reports a miss as `missed` with no harness
and a guard reason without `landed` (an older sample) as `unclassified`. It never rebuilds
eligibility from current settings ([tested](../tests/test_eval_route_trace.py)).

For a repository and action with a [proof requirement](../lib/qa_proof_placement.py),
the [device pool](../lib/device_pool.py) ranks only account and device pairs with
fresh measurements for that harness, environment and probe set. A cloud claim
has no measured pair. When qualification blocks placement, the [queue](../lib/queue.py)
keeps the job pending past its timeout and other jobs can proceed. One
`qa-proof-unqualified` flag per ticket names the missing capabilities and the
operator's next step. A qualified pair waiting for capacity needs no flag.
Each such claim is an attempt in `qa_proof_attempts`, which is never pruned. A start
rechecks the claimed pair as it records the worker, and a refused start launches
nothing and requeues the job. A submitted attempt settles only when its worker is
confirmed gone or its harness provably never ran. The requeue or failure that proves
a harness never ran settles it in the same transaction. A worker is not confirmed gone
while a process of its box run is left, or after `machines.yml` switches its device
between local and remote: a held slot is then kept with its attempt. When a new runner
takes over a held slot, dropping the confirmed-gone worker settles that worker's attempt
in the same transaction. A later start on that slot rechecks the pair and records a new
submitted attempt. If nothing starts, the job can requeue and be placed again.
A timeout cannot fail that job.
After a link drop or device loss the same row can return to the queue with the
attempt still submitted. While the requirement applies, that submission blocks
claims, starts, retries and [failover](../lib/dispatch/jobs.py) for the same
repository, ticket, action, source comment and head. A retry is checked at its own
head, so a merge-only fix whose PR moved can retry at the new head. A held retry
leaves its job failed, raises the ticket's `qa-proof-unqualified` flag and records one
`attempt-unconfirmed` job event. Once the attempt settles or the requirement is
withdrawn, the next poll queues the retry. A lost job's attempt also settles when the
[device monitor](../lib/device_monitor.py) confirms its orphaned worker gone. An
orphan dropped because nothing could check it stays submitted
([placement and recovery tests](../tests/test_qa_proof_placement.py)).

Operators manage qualification through `python -m lib.qa_proof_placement`:
`require` opts a repository and action in with explicit probes, a maximum receipt
age (at most 24 hours) and the operator's name; `measure` runs those probes as
the target account on a device and stores the resulting receipt; `status` opens
the database read-only to list requirements, receipt verdicts with 12-character
digest prefixes and active attempts; `settle --confirmed-gone` ends a `submitted`
attempt once the operator has confirmed its worker is gone and records a
`qa-proof-settled` job event; `withdraw` removes the requirement while keeping
all recorded attempt history ([operator path tests](../tests/test_qa_proof_placement.py)).

A build or fix can also need a host capability, today only `docker`. The need
comes from the trusted base's [`capabilities` rules](../lib/factory_md.py), matched
against the ticket's `Touches:` paths and the PR's changed files, plus any
[`Requires:` line](../lib/feeder_gates.py), which can only add one. A changed-files
list that is unread, or that contradicts GitHub's own count, counts as a match.
Dispatch stamps the need on the job. Retries, replays and failovers keep it and add
what the ticket needs by then
([dispatch tests](../tests/test_dispatch_capabilities.py)). While a project has a
rule or a queued job has a need, the [device monitor](../lib/device_monitor.py)
runs `docker info` as each account's bot user. The device pool places the job only
on a pair where that passed recently, within the project's pins. An installed CLI
that is refused the daemon does not count. With no such pair the job stays queued
under a `capability-unqualified` flag and other jobs proceed
([placement tests](../tests/test_device_pool.py),
[live journey](../skills/factory/verify-factory/features/dashboard-inbox-capability.md)).
[Venue routing](../lib/venue_routing.py) keeps such a job local, even under a cloud
override, because no cloud environment is verified to offer Docker
([venue tests](../tests/test_venue_routing.py)).

Follow the QA path from [configuration](../lib/factory_md.py) through
[dispatch](../lib/dispatch/qa.py) to [collection](../lib/qa_cloud.py).
The [poller](../lib/poll/source.py) reads `qa.lane.prerequisites` from the
project's trusted base. Its optional `executables` and `boot_files` lists
hold command names and repository-relative file paths. Both default to
empty. Edits on the tested head count as trust changes
([schema and trust tests](../tests/test_factory_md.py)). Optional
`qa.lane_profiles` maps bounded non-overlapping journey subsets to complete
variant lanes sharing `qa.lane.base_url`'s canonical ASCII/IP origin; strict
validation refuses invalid declarations or origin/policy changes, lenient
parsing warns and falls back to the default `qa.lane`, and edits count as
trust changes ([lane profile matrix](../tests/test_qa_lane_profiles.py)).

A `qa` or `hold` block the [lenient parser](../lib/factory_md.py) must drop, or a
near miss of a gate key such as `gates:`, sets `gate_faults`. The project still
polls and builds, but no merge, handoff or approver's ok ships until the file is
fixed, even after a restart. The poller records each distinct mistake once, naming
the field. One `gate-config-invalid` attention item per project stays up until the
file is fixed, and the merge queue shows it as the wait reason. Keys newer than the
running code only warn, as does an unknown runner listed beside a known one
([gate block tests](../tests/test_broken_gate_block.py)).

`min_factory_version` names the oldest Factory that may work on a repo, compared
number by number with [`FACTORY_VERSION`](../lib/version.py). A Factory that is too
old, or cannot read the value, holds the repo: its poller feeds, claims, posts and
ships nothing there, while running jobs finish and other repos carry on. One
`factory-update-needed` attention item says which version is needed. The hold is
stored, so it outlasts a restart and a poll that could not read the file, and it
lifts on the first read with a version this Factory has. The key is read on its own,
before the rest of the file, so a newer schema this Factory cannot parse still holds.
A Factory older than the key ignores it, and does not hold the PR that adds it as a
trust change, so update every Factory first
([version tests](../tests/test_min_factory_version.py)).

Several Factories can work in one repo with `shared_repo: true`: each records the
tickets it took and [one gate](../lib/write_gate.py) checks its writes against that
record ([ownership](../docs/architecture/ownership.md)).

The offline [`select_qa_lane` selector](../lib/qa_lane_profiles.py) returns a variant
only when trusted bindings tie every selected check to existing journeys covered
by one profile. Every selection carries a policy identity covering the verifier,
default lane and variants. Only the order of doctor commands matters among lane
requirements. The identity stays stable when profiles, journeys or prerequisites
are reordered. `LaneSelection.audit_record()` and `format_diagnostic()` report
which kind of lane was selected and why. They identify the policy and lane by
digest to keep commands and identifiers private.
[Selection and identity tests](../tests/test_qa_lane_profiles.py)
cover these outputs and the default fallback for exploratory runs and mixed requirements.

The [poll runtime](../lib/commands/poll.py) gives dispatch a
[feature map reader](../lib/poll/source.py). It checks the configured base
branch and reads the policy and journey filenames at one commit. When the
policy has changed or the map cannot be read, dispatch uses the default lane.
An environment retry checks the issue again before carrying a selection, even
if no PR comment changed. A failed issue refresh keeps the full checks on
both fresh dispatch and retry. See the [runtime and retry tests](../tests/test_qa_lane_selection.py).

At [fresh QA dispatch](../lib/dispatch/qa.py), projects with lane profiles store the
`qa-lane-audit/v1` record in `jobs.detail["lane_policy"]` for each arm, including
default fallbacks. [Dispatch tests](../tests/test_qa_lane_selection.py) verify that
projects without profiles omit the field and keep their existing runner assignments.
Retries, resumes, reruns and primary recovery retain a variant only when the
saved policy and scope still match. Otherwise they use the full default lane.
Before carrying a same-patch pass or an untouched baseline, dispatch follows
the carry chain to the job that ran. It checks each targeted `Verified` row
against its reporting job in the same way. Under the same policy, the default
lane covers any selection and a variant covers only itself. A readable job
that never recorded a policy covers only the default lane. An invalid record,
missing policy sidecar or unresolved job covers neither
([continuity and reuse tests](../tests/test_qa_lane_selection.py)).

The [QA worker](../lib/qa_cloud.py) checks the current policy at pickup,
including after a capacity wait. It records the lane and verifier digests in
`qa-lane-policy` when it reserves the first lane. A refused launch that leaves
no lane rows releases that reservation and its event. Before reusing a verdict,
[dispatch](../lib/dispatch/qa.py) checks the policy that ran, when recorded,
as well as the original job detail.

After a restart, base checks and retries keep the same lane and verifier even
if another profile changed. A missing lane or changed verifier blocks a new
launch. The worker reports whether an earlier submission may have started an
agent and checks running agents' results against the original verifier. Older
events without a verifier digest require the full policy to match. Runs with
lane rows but no event keep the full default lane
([replay matrix](../tests/test_qa_lane_selection.py)).

With `qa.allocation`, [the runner policy](../lib/qa_runner_policy.py) selects one
primary per repository and ticket. Dispatch stores the original draw in
`jobs.detail.assignment`. The worker traverses `assignment.order` intersected with
`qa.runners` at claim and unaccepted launch, recording bounded `qa-runner-moved` and
`qa-unserved` events in `job_events` without mutating the assignment or bypassing
quotas, caps, circuits, or placement. The final QA receipt preserves both the assigned
and accepted runner (with the bounded move reason) while `qa_lanes.runner` records which
provider served each lane after a [fallback](../tests/test_qa_cloud.py).

The signed-in [run detail](../lib/qa_run_detail.py) reads the primary from
`jobs.detail.runner` or the first move’s assignment and the last runner from
`qa_runs.runner`. Its `route` shows moves since the job’s last requeue. A runner
change without a recorded cause stays unknown. The [worker](../lib/qa_cloud.py)
sets `started_at` on reservation, so the [route tests](../tests/test_qa_run_detail.py)
distinguish acceptance from a refused launch using agent and lane state. The
executed count includes only head scenarios with a recorded result. The
[QA run view](../lib/dashboard_static/js/qa_run.js) renders `route` only from
signed-in detail (header route summary, pre-acceptance refusal line, and moved
lane rows), keeping direct runs compact, verified in
[dashboard QA run tests](../tests/test_dashboard_qa_run.py).

A reported lane delivered a result. The [floor](../tests/test_dashboard_floor.py)
shows that state in a neutral color. The [lane header](../tests/test_dashboard_qa_lane.py)
labels the overall QA verdict separately, including when a failed health check
blocked every scenario.

`reconcile_assignments` in [the worker](../lib/qa_cloud.py) is a read-only audit that puts
every assigned primary QA job in exactly one of terminal, active, explicit unserved or
unreconciled, and counts retries and base-check lanes apart from new assignments
([tested](../tests/test_qa_cloud.py)).
Without allocation the first configured runner stays primary. During a project’s
active circuit cooldown, the [worker](../lib/qa_cloud.py) can claim a queued primary
on its configured second cloud runner if eligible. This keeps fresh jobs moving
without moving accepted lanes or changing shootouts. Once backoff expires, normal
claims probe the first runner again ([coverage](../tests/test_qa_cloud.py)).
Automatic environment retries carry the saved selection. When an operator
explicitly [resumes a blocked cycle](../tests/test_dispatch_qa.py) after the
two cloud runners swap order, the new cycle uses the current first runner
if the previous run used its specified runner. This leaves persisted allocations,
shootouts, held reruns and previously served lanes unchanged.

[Mixed QA staging](../docs/architecture/qa-mixed-policy.md) combines a saved routing
snapshot with an explicit project opt-in for an in-memory preview. A missing provider
blocks the proposal and a later save invalidates it. For each policy version, the
[preview](../lib/qa_mixed_policy.py) draws once per repository and ticket. Its
[distribution tests](../tests/test_qa_mixed_policy.py) count lanes, retries and later
heads of one ticket as a single observation. Dispatch still uses the project configuration.

When a review fails over to another harness, `orch trace --json` shows what the
dispatcher recorded while the review waited. [The queue-wait page](../docs/architecture/queue-wait.md)
has redacted legacy, queued, rerouted and eligible examples and lists the facts that trace cannot recover.
Its `source_check` tells a source the dispatcher last found placeable before the decision from no such check.
Its `reroute_basis` tells whether fresh quota numbers stood behind the harness a failover chose.
When ticket processing moves a queued job to another harness in place, the job's `moves` name the
two harnesses and whether a routing exclusion or a quota or account hold moved it.
Placement holds an account with fresh headroom only at `0` or strictly below the optional
`headroom_floor` in `machines.yml` (default `0`, so equality with a positive floor stays eligible;
[failover boundary tests](../tests/test_dispatch_failover.py)). Changes to `headroom_floor` ride
the shared live settings row (`account_live` in [live settings](../lib/live_settings.py)) with no
restart, using the highest floor across recorded sources ([live settings tests](../tests/test_live_settings.py)).
[Its tests](../tests/test_trace.py) check that the examples match real trace output and that the
`queue` object holds no ids, machine details or raw provider text.

Each rise in an account's usage is split between the device jobs that ran on it since the last
reading, by overlapping seconds ([usage history](../lib/usage_readings.py)). A job counts from its
claim until its slot is freed. A claim that never started counts for nothing: any share it already
took goes back to the jobs charged for the same rise. A usage drop or a window reset charges nobody and
marks those jobs. Samples last 14 days and ended jobs 30, except that each account window keeps its
newest sample, so a replayed reading is never charged twice
([history tests](../tests/test_headroom_placement.py)). Each claim stores a per-window nearest-rank
p75 cost estimate from ended, non-reset runs inside that 30-day window, falling back from
`(account, harness, action, project)` through `(account, harness, action)`, `(harness, action)`,
and `(harness)` when fewer than five samples remain to the default `0.02`
(`test_the_p75_estimate_comes_from_attributed_history`,
`test_expired_runs_do_not_count_toward_claim_estimates`). Device claims also store the longest
p75 duration among windows with enough history. Live runs use 3600 seconds when no estimate
exists or an older claim stored zero (`test_estimate_p90_and_duration_and_live_runs`).
Placement charges each live running job's
remaining cost `max(0, estimate - attributed)` per window instead of a flat pending charge
(`test_a_running_job_counts_only_its_remaining_cost` in
[headroom placement tests](../tests/test_headroom_placement.py)).
A device claim then walks the accounts in burn-rate order and takes the first whose forecast fits
its running jobs, the next job and a margin before every reset. A skipped account is not held, a
retry after a dropped device is checked the same way, and a job that fits no account stays queued
while the next one is tried
(`test_the_forecast_overrides_the_burn_rate_leader_until_capacity_frees`,
`test_a_job_no_account_can_fit_stays_queued_while_a_smaller_one_runs`). A claim that
finds only the forecast in a job's way restarts its queue wait, so it does not time out or fail over
(`test_a_forecast_full_job_stays_queued_past_its_timeout_and_is_placed_once_an_account_frees`).
Claude Cloud QA picks its pooled account by the same forecast, and each accepted lane is a
`usage_jobs` run keyed by its lane (`test_qa_pool_uses_the_same_forecast_as_device_placement`).

The dispatcher reads from the ticket's jobs every harness that started writing it, a stopped cloud
run included. No writer's model family reviews it: routing picks another reviewer even when a `go`
named that one, an APPROVE from a writer is refused, and a finished build with no reviewer left goes stuck
naming the writers. A review that usage limits hold for six hours wakes Grok once. A replacement's
ready counts on a first or second attempt ([failover author tests](../tests/test_failover_author.py)).

## Manual QA trials

The [readiness checks](../lib/qa_trial_readiness.py) use the supplied environment
and optional queue database path to exclude production state from each arm.
The local demonstration claims a fresh evidence directory before writing fixtures.
Pair validation checks the recorded freshness flag because a successful run has
already populated that directory. The [isolation tests](../tests/test_qa_trial_readiness.py)
cover symlink aliases, repeated runs and failed reset stages.

The [offline canary assessment](../scripts/qa_trial_preflight.py) checks live
receipts for the clean dashboard against the proposed revision, frozen manifest
and supplied operator decisions. It checks that the approved total covers both
full provider caps before either arm starts. A `go` grants no launch authority.
The JSON calls this field `launch_permission` because the redactor treats names containing
`auth` as credentials. The [assessment tests](../tests/test_qa_trial_preflight.py)
check that missing inputs and facts still unknown after a `go` stay separate.

The [fake launch rehearsal](../docs/architecture/qa-trial-preflight.md#launch-fakes-only)
binds both receipts, the operator decisions, the blinded work and the private
ledger path before opening the ledger. Each arm gets an independent copy of the
work. The [pair tests](../tests/test_qa_trial_preflight.py) check that a failed
start or missing size ends the pair. A missing byte count cannot hide a
refusal, bad evidence or a timeout. Replaying a prepared pair cannot launch
either arm again. The CLI only assesses evidence.

The [hosted pair command](../docs/architecture/qa-hosted-pair.md) composes that
rehearsal with real provider runners, bound profiles and a live meter. It
refuses offline by default, launches at most one pair per ledger directory and
records a confirmed shutdown or an escalation for each started arm.

The [trial ledger](../lib/qa_trial_limits.py) tracks manual trials separately
from QA routing. If an arm ID arrives after a stop, `record_started` invalidates
any confirmation for the pending reservation. If the caller supplies a
`stopper`, the ledger requests shutdown immediately. The arm stays unconfirmed
until an independent observer confirms termination. The
[ledger tests](../tests/test_qa_trial_limits.py) cover both launch APIs and
replay after restart.

## Cloud dev execution and venue routing

Development jobs (`plan`, `build`, `fix`) resolve an orthogonal execution venue
(`local` vs `cloud`) independently of model/harness routing through
[venue routing](../lib/venue_routing.py). Defaults keep dev roles at `0%` cloud
(`qa` stays `100%` cloud, `review` stays local until cross-family cloud review is
enabled, and maintenance/rebase/local-only paths stay pinned local). Live fleet
defaults, per-repository overrides, and per-ticket `auto`/`local`/`cloud`
overrides persist in audited SQLite tables (`venue_settings_audit`,
`venue_ticket_overrides`, `venue_override_audit`) applied live without restarts
via [settings apply](../lib/settings_apply.py) and surfaced in Mission Control
(`accounts.html` and `ticket.html`; [venue tests](../tests/test_venue_routing.py),
[Mission Control tests](../tests/test_venue_mission_control.py)). On the Floor
(`index.html`), the separate `#fl-cloud` working box stays visible first, above local
machine boxes, in a `STANDBY`/`PAUSED` state at 0% / `local-only` defaults (linking
directly to `Where jobs run`) and expands into live slot tiles plus dashed idle
slots whenever cloud dev is active, queued, or enabled (separate from `QA`),
while cloud dev jobs display `☁ cloud` indicators on Floor tiles, Tickets
(`tickets.html`), and Ticket Story (`ticket.html`; [cloud slots UI tests](../tests/test_cloud_slots_ui.py)).
The Floor and Accounts hide a disabled device that holds no slot or local job.
Machine folds its card, with `Turn on`, under a closed `Turned off` list
([machine tests](../tests/test_dashboard_machine.py)).

At dispatch, [queue/dispatch helpers](../lib/dispatch/helpers.py) stamp
`jobs.detail.venue` (with `cloud_held` when `cloud-only` has no cloud capacity).
On insertion the [queue](../lib/queue.py) checks the final plan, build or fix
recipient against the cloud worker's supported recipients, including on replay.
An unsupported recipient such as Gemini stays on the same harness and goes to
its local waiter when policy permits. Cloud-only or unknown policy holds the
job with reason `cloud-recipient-unsupported`. Existing holds are preserved.
Local waiters filter out cloud and held jobs ([queue dispatch tests](../tests/test_venue_queue_dispatch.py)),
while `orch cloud-dev-worker` ([cloud dev worker](../lib/cloud_dev.py),
[CLI](../lib/commands/cloud_dev.py), supervised via
[cloud-dev-worker-service.sh](../deploy/cloud-dev-worker-service.sh) on non-systemd
hosts such as WSL; [supervisor tests](../tests/test_cloud_dev_worker_service.py)) claims
`venue="cloud"` jobs, launches zero-credential cloud sandboxes from the
repository's pre-trusted `base_branch` checkout (passing PR starting commit SHAs
via `Lane.commits` so workspace trust is preserved), prefers the recipient's
matching runner with same-tick failover across eligible runners on `UsageLimit`
and pre-submission `RunnerOutage` (failing closed on `LaunchFailed` and
`submission_uncertain` to prevent duplicate launches), supplies scoped
presigned S3 upload links and smart app-boot briefs in canonical stage order
(`setup`, `boot`, `doctor`, `fixtures_load`; [cloud briefs](../lib/brief/cloud_dev.py)),
and cleans up S3 prefixes after completion ([worker tests](../tests/test_cloud_dev.py)).
When the bundle secret scan rejects a ready build, the worker pushes and publishes
nothing. It copies the uploaded files to an owner-only directory under
`cloud-dev-recovery/` beside the queue database and records that path in the run's
error. If the copy fails, it keeps the S3 prefix instead
([rejection test](../tests/test_cloud_bundle.py)).
A `claude-cloud` session never reports that it ended, so while a runner says
`running` the worker checks S3 each tick. Once `handoff.md`, `manifest.json`, any
listed attachments and a ready build's `changes.bundle` are all uploaded, it downloads
them, stops the session and collects the run from those copies. A failed or short
download leaves the session and its uploads alone until the next tick.

Unless `ORCH_TELEMETRY=off`, each launch also carries an upload form scoped to the
attempt's telemetry prefix (left out when the collector would clip the task text), and
the worker keeps one [follower](../lib/cloud_telemetry.py) per launched run. It reads
new batches every second into the same `job_telemetry` row and `stream.jsonl` a local
run writes. Each tick also reads them before it returns, for at most 20 seconds, so
slow storage cannot hold up heartbeats. `--once` reads every run's uploads before it
exits, and gives up on a run only after 20 seconds without a new batch. A restarted
worker resumes its runs. A telemetry failure never fails the job
([follower tests](../tests/test_cloud_dev.py)).

In a Claude sandbox the [collector](../lib/cloud_telemetry_collector.py) merges new
transcript records by time on each pass, preserving order within each file. A subagent
joins the stream once its `.meta.json` names the call that launched it. Its final
`end_turn` reply produces a completion notification. Unless `run_in_background` is a
boolean, the collector follows the [host](../lib/telemetry.py) and treats `Agent`
as background and `Task` as foreground. Only foreground replies are reduced to
message ID and usage. The collector skips a later matching `queued_command`
and forwards only the IDs and status of other queued notifications. Thinking records
carry Claude's reported duration in milliseconds. The batch header carries the model
and a turn count: the latest prompt's `turnPosition.turnIndex` plus the main
thread's tool-result records. A foreground subagent's prompt is sent without its
text. At finish the
[follower](../lib/cloud_telemetry.py) uses the highest reported count for turns
([collector and follower tests](../tests/test_cloud_telemetry.py)).

In a Cursor sandbox the [collector](../lib/cloud_telemetry_collector.py) uploads the
session's transcript, its subagents' transcripts and Cursor's hooks. For the hooks it
writes a `.cursor/hooks.json` that `.git/info/exclude` hides. If the checkout tracks that
file, or git would show it, the collector writes nothing and uploads transcripts only
([collector tests](../tests/test_cloud_telemetry.py)).

The [QA worker](../lib/qa_cloud.py) keeps the same follower for each running
`claude-cloud` and `cursor-cloud` lane, writing a `job_telemetry` row whose `job_id` is
the lane and whose `parent_job_id` is the QA job. With a shared `ORCH_REPLAY_ROOT` the
worker's older `LaneStream` writes the replay log until the first batch opens the
follower's session, which sets the row's `harness` to `claude` or `cursor`; a restarted
worker reads that to leave the lane to the follower. From then on the follower writes the
log and the row, skips a message `LaneStream` already logged, and the
worker passes it the lane's checkpoints. A `qa-telemetry` thread of `orch qa-worker` reads
every followed lane's new batches each second, as often as the cloud dev path does. The
tick, every 15 seconds by default, reads them too; the two take turns on a lane, and each
waits at most 0.2 seconds for it. The session's events are captured alike whether
`ORCH_REPLAY_ROOT` and `ORCH_QA_PROGRESS_ROOT` are set or not, and after the first
checkpoint ([QA telemetry tests](../tests/test_qa_cloud_telemetry.py)).
Before a lane's end state is stored, the worker waits up to 0.5 seconds for a read still
in progress on a lane with no session yet, then reads its last batches and
writes the final row with that state's exit: `reported` 0, `gap` 1, `timed-out` 124,
`cancelled` and `dropped` 143; checkpoints uploaded with the result are appended after
that. A restarted worker follows its running lanes again, including one that closes or is
cancelled on its first tick. The final read and write get at most 1.2 seconds per lane.
When a close is interrupted and the lane later ends another way, storing the new state
corrects the exit. Each tick also gives a closed lane's unfinished or mismatched row its
state's exit, once no older replay poll is owed. A follower failure never changes the lane
or its verdict ([QA follower tests](../tests/test_qa_cloud.py)).

The long-running worker writes a [health heartbeat](../lib/health.py) naming the
commit it loaded, so [self-heal](../lib/heal.py) restarts it when the checkout moves
on or it is down. A project's `qa_storage` makes it an expected component, so a
worker with no heartbeat yet reads as down and is replaced once. The
[service script](../deploy/cloud-dev-worker-service.sh) rechecks the stop marker under
its lock, so a worker an operator stopped during the pass stays stopped. On SIGTERM the
[worker](../lib/commands/cloud_dev.py) finishes its tick before it exits. Its remote
runs stay in `orch.db` for the replacement to collect
([restart tests](../tests/test_cloud_dev_worker_service.py),
[self-heal tests](../tests/test_heal.py)).

Rich visual context and commit-linked review packets publish through the
tracker-pluggable [artifact store](../lib/artifact_store.py): GitHub public
repositories enforce a fail-closed sanitization gate before publishing GitHub
Issue/PR Artifacts, while Linear-backed repositories (`aut0-code/aut0`) publish
issue-level visuals to Linear and commit-linked PR verification packets to
private GitHub PR Artifacts ([artifact tests](../tests/test_artifact_store.py)).
For cloud `build` and `fix` jobs, the host-side
[bundle bridge](../lib/cloud_bundle.py) validates `changes.bundle` integrity,
fast-forward ancestry, `handoff.md` head matching, and
[secret scanning](../lib/secret_scan.py) BEFORE performing a non-force push and
pinning PR Artifacts to the exact pushed commit SHA; UI `build`/`fix` `kind=ready`
jobs require self-verification proof, while broken app environments fail cleanly
via `kind=stuck` without a code bundle ([bundle tests](../tests/test_cloud_bundle.py)).
The [bundle scanner](../lib/cloud_bundle.py) compares raw file contents in each
commit with the same path at the scan base. An unrelated edit can leave an
existing fixture intact. [Regression tests](../tests/test_cloud_bundle.py) cover
changed private-key bodies, extra copies, moves and secrets removed before the tip.

A box or device job finds `bin/guard` first on its PATH. Its `gh` and its
pre-push hook [refuse text that reads as a secret](../lib/outbound.py) before it
is sent, and what the control process posts to GitHub or Linear has such text
masked ([outbound tests](../tests/test_outbound.py)). It stops a slip, not a
program that calls the API itself.
