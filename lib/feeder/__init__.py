"""Backlog feeder: tagged tickets become queued jobs by themselves (issue #85).

Each poll, before discovery, the feeder reads every project whose orch.yml
entry has an `intake` section and finds its eligible tickets:

* a GitHub project (factory.md `tickets: github`): an open issue carrying
  the project's intake label, applied by a trusted login and, when
  `github_assignees` is set, assigned to one of those logins and nobody else;
* a Linear project: an issue in the project's intake workflow state, moved
  there by a trusted Linear user and, when `linear_assignees` lists its
  Linear project, assigned to one of the users listed for it.

On a `shared_repo: true` project both lists are required, and a Linear project
missing from `linear_assignees` is not read at all.

The signal (label or state) and the trusted appliers are per-project
config (lib/orch_yml.py Intake). Nothing here names a project, a label or a
state. Trusted appliers default to the keys of `trusted_logins` (GitHub) or
`trusted_linear_users` (Linear).

For each eligible ticket, in priority order and only while its builder
harness has room, the feeder:

1. opens a branch from the base branch with an empty start commit (a GitHub
   issue gets `factory/issue-<n>`; a Linear issue uses its own
   gitBranchName);
2. opens a draft PR whose body says "Fixes <ticket>";
3. on a GitHub-ticket repo only, labels the PR `factory` and
   `orch:state/<building|planning>` (a Linear repo gets no GitHub labels);
4. posts a `brief` handoff rendered from the ticket body plus the repo's
   factory.md prose, then a `go` handoff (state=planning when the ticket
   says `Plan first: yes` or names more than 3 files, else building; risk
   from the ticket's `Risk:` line, raised to high by a `risk:high` label),
   both as the orchestrator. On a Linear project both go on the Linear
   issue, in the visible header form.

Intake template (#204, parse_intake): a ticket not started yet is fed only
when its body has an `Acceptance criteria` section with at least one
builder criterion, a `Risk: low|high` line, a `Plan first: yes|no` line and
a `Depends on:` line. Risk is never defaulted to low. A criterion about
other PRs' state (SF-5, the N-02 case) is refused: PR order belongs in
`Blocked by` / `Conflicts with`. A criterion that needs an operator action
is not refused; it goes into the brief's separate ops step. Optional
`Assumed environment` and `Out of scope` sections (#1033) go into the brief
beside the criteria; a builder criterion with an unbounded quantifier
("every", "all", "never") on a ticket with no `Out of scope` section adds an
intake warning to the brief and is never refused. An optional `Target branch:`
line names the draft PR's base (SPEC section 4.4); a second line, a bad
value or the ticket's own head branch is a defect. A target that does not
exist yet holds the ticket `waiting-blocked` with needs-attention
(`target-branch-missing`) and one Grok `blocked` wake until it does. A ticket that
fails is `refused-intake` with its reasons, takes no room and no holds,
posts nothing, raises needs-attention (`intake-refused`) and queues one
Grok `refused` wake per distinct defect set. It is re-checked every poll,
so a fixed ticket feeds. A ticket fed, or feeding with its branch recorded, is not re-checked.
An optional `Features:` line names QA journeys (lib/journeys.py, #1029); each
poll reads the qa.verify skill's feature map at the base once, refuses ids the
map contradicts or a project with no qa.verify, and leaves a ticket eligible while that read fails.

It is idempotent, keyed on (repo, ticket): `feeder_items` records each step
(branch, PR, comment ids) before the next, a PR already open on the branch
is reused, and a brief or go already on the ticket is not posted again. A
ticket that was fed is never fed again, so a re-poll never opens a second PR.
Nor is a ticket that `ticket_state` (read-only) shows past `questions` with
no feed in flight, so one started by a go comment and moved back to the
intake state by hand is not fed as new (#749).
A feed that resumes on a recorded PR first checks that PR is still open; one
closed or merged meanwhile ends the feed (`closed`) with nothing posted.

Room for a harness h is the free slots on every schedulable device that
lists h (machines.yml, minus held slots), minus the jobs queued for any
harness listed on a device that takes new work for h, minus the tickets this
feeder fed for those harnesses in the last FED_PENDING_SECONDS whose job is
not queued yet. Every ticket fed this poll takes one unit of room, a resumed
one (some steps already done) as much as a new one; resumed tickets only go
first. So the queue never holds more work for a harness than it has free
slots.

Gates (#156, lib/feeder_gates.py): a ticket not started yet is fed only
once every ticket or PR its `Blocked by` or `Depends on` lines (and, on
Linear, its blocks relations) name is done, fewer than the project's
factory.md `feeder.max_holders_per_path` tickets in flight (default 2, #269)
hold each of its `Touches:` paths, and nothing in flight shares a
`Conflicts with` edge with it. A `Touches:` path in the project's
`shared_paths` never collides; one in its `feeder.exclusive_paths` keeps one
holder. A ticket fed onto a path another ticket holds logs
`feeder: owner/app#3 shares lib/x.py with #1`, and the serial merge plus the
base update resolve the overlap. In flight is a fed ticket whose PR is still
open, or one selected earlier in this poll. A ticket that waits is
`waiting-blocked` with its reason and takes no room; it is re-checked every
poll. Blocker and holder statuses come from one batched, cached read per
poll, and none when no ticket has a gate line. A blocker cycle, a blocker
closed without finishing and one that does not exist raise needs-attention.
So does an open blocker in a tracked repo that is neither a candidate nor
fed (`critical-path-blocker`, `gates N candidates, best tier T`), until it
closes; a failed status read keeps the flag.
A holder whose ticket is `capped` in `ticket_state` (read-only) holds only
its `Conflicts with` edges while it waits for a go, and takes its paths back
on the poll after the round resumes (#270).

Idle and blocked (#1262): a GitHub-ticket project with ready tickets waiting
on open blockers, and no ticket fed or waiting on capacity this poll, no
queued or running non-Grok job, no ticket fed in the last
FED_PENDING_SECONDS without a job and no open factory PR, raises
needs-attention (`idle-blocked-ready`, `waiting on #18`) on each such ticket.
An open PR is factory work when the feeder recorded it, its branch starts
with `factory/`, or `ticket_state` tracks it in a non-terminal state.
A `feeder_idle_stalls` row names each project's stall by when it began, and
the project's one Grok `blocked` wake is keyed on it. The row also records the
latest non-Grok job activity (created or finished) the stall has seen, read in
the same statement as the in-flight check. The stall ends when the project
stops stalling, and a new one begins (flags re-raised, a new wake) when a
non-Grok job was created or finished after that mark, so a job that ran
between polls counts and one that finished before the first alert does not. A failed open-PR read keeps that project's
row and flags as they were and wakes nothing.

Stop the line (#1025): for a project whose factory.md sets
`feeder.required_checks`, each poll reads its base branch's checks once
(GitHubIntake.base_checks). While a required check is red there, or the read
fails, a ticket whose feed has not begun (no branch recorded yet, whatever
its state, a failed first attempt included) is `waiting-blocked` with the red
checks and head, unless it is labelled `factory:main-fix`. A begun feed, and
its jobs, go on.

Pause intake (#2624, lib/intake_pause.py): while a `feeder_pause` row names
who paused intake and since when, read once per poll, a ticket whose feed has
not begun is `waiting-blocked` (`intake is paused by <actor> since <time>`) and
natural-label intake is skipped. A begun feed, queued and running jobs and fix
rounds go on. A paused project counts as busy, so it raises no idle-and-blocked
flag and wakes no Grok bot. Deleting the row resumes intake on the next poll.

Main-fix filing (#1061, lib/main_fix.py): the first red read of a streak files
one issue labelled with the intake label and `factory:main-fix`, carrying the
red checks and their log tails, and the same poll feeds it as `building`. A
`feeder_main_fix` row per streak and a marker in the issue body keep it to one
issue across crashes and feeders; a green read ends the streak, and an issue
closed while main stays red starts a new one. The row stores the title and body
rendered from the streak's first red read, and a feeder posts or retires it
only while it holds the row's claim, which lapses after CLAIM_SECONDS. Each
later red head of the streak adds one comment with its log to the open issue,
once per head by a marker, under the row's claim. A head whose log read fails
posts nothing until a later poll reads it.

Follow-up depth (#7784): with factory.md `follow_up.max_depth` set, a GitHub ticket
whose feed has not begun and whose follow-up ancestry is past the limit is parked
once: the feeder comments, adds `follow_up.backlog_label` and removes the intake
label. A `followup_depth_parks` row keeps GitHub's time for that intake label, and a
later one from a trusted login releases the ticket and the parts it is split into.
Natural intake makes the same check before it opens a PR and parks the ticket the same
way, but leaves the natural label on, which releases nothing. The ancestry is read again
on every poll until the feed begins, and a ticket whose ancestry cannot be read waits for
the next poll.

Stacked branches (#205, #8199, lib/branch_stack.py)
The feeder checks an existing branch at intake and again before review,
against its open PR's base or the recorded base if it has no PR. Carrying
commits of another open PR holds the ticket until that PR merges or closes.
The feeder counts a blocker as abandoned only when fresh `issue_record`
reads confirm every source mapped in `feeder_items` is a GitHub issue closed
as `not_planned`. Grok gets one `feeder-stack-abandoned:` wake per set of
abandoned blockers and outcome. With none confirmed, Grok gets the usual
`blocked` wake per stack. Both paths keep the hold. Before review, when every
blocker is abandoned and the ticket replaces each one, the feeder calls the
`recover` hook if its caller passed one, and the wake says recovery was queued
if the hook returns True. Replacement comes from `replaces #n` in issues a
trusted login wrote, followed as a chain; a split part inherits what its parent
replaces. Only a visible sentence whose subject is the ticket itself counts
(`This replaces #n`, `This ticket (#own) replaces #n`, `Replaces: #n`). A
`feeder_stack_recovery` row records each attempt before the hook runs, so the
hook gets a blocker set once, even if it refuses, fails or its wake is lost; a
later head that still carries the set needs a decision. The dispatcher's hook
queues one `rebase.port` fix per ticket and refuses a second or one under the hold
label. It returns None while a job runs, a question waits on Max or the label is
unread, which drops the row so the next poll asks again.

Priority order (#258, #1050, lib/queue.py rank): a ticket's tier first, then
urgent, then bug, then how many of this poll's candidates it unblocks
(critical_path_counts; 0 with `critical_path_order: false`), then the oldest.
A ticket's own tier is the first of the project's `priority_labels` it
carries, or its Linear priority when the project sets `priority_from_linear`,
or 0 when it has neither and is urgent. It ranks on its effective tier: the
best own tier of itself and every candidate, fed or not, it transitively
unblocks through Blocked by / Depends on (effective_tiers). No tier sorts
after every tier.

Project share (#1050): while a project with `intake.capacity_share` holds
fewer tickets in flight than its share of its builder's schedulable slots,
its best eligible ticket is fed before any other project's, after the
tickets whose feed is already under way. In flight is a ticket with a queued
or running non-Grok job, one fed in the last FED_PENDING_SECONDS with no job
yet, or one fed earlier in this poll. With no share set, the order is the
priority order above.

Each poll also refreshes the claim order (`ticket_priority`) of every ticket
the feeder has a ticket id for, so a label or blocker change after the feed
still moves its queued job.

The feeder starts no harness and runs no job. It writes only through the
GitHub and Linear clients it is given; tests pass fakes.
"""

from lib.feeder.template import (
    BODY_LIMIT,
    IntakeIssue,
    IssueRecord,
    URGENT_LABELS,
    _brief,
    _fence,
    _pull_body,
    parse_intake,
)
from lib.feeder.store import (
    FEEDER_TABLE,
    POLL_TABLE,
    SPLIT_UNSETTLED_TABLE,
    STATES,
    close_fed,
    ensure_tables,
    fed_untracked,
    feeder_counts,
    feeder_items,
    last_feeder_poll,
)
from lib.feeder.gates import (
    github_intake_label,
    go_state_for,
    intake_trusted,
    plan_mode_for,
)
from lib.feeder.runner import (
    CLAIM_SECONDS,
    FeedReport,
    Feeder,
    INTAKE_REFUSED,
    SPLIT_RECHECK_MAX_PER_CYCLE,
    TARGET_BRANCH_MISSING,
    inline_fan_out,
    resolve_verify_dir,
)

__all__ = [
    "BODY_LIMIT",
    "CLAIM_SECONDS",
    "FEEDER_TABLE",
    "FeedReport",
    "Feeder",
    "INTAKE_REFUSED",
    "IntakeIssue",
    "IssueRecord",
    "POLL_TABLE",
    "SPLIT_RECHECK_MAX_PER_CYCLE",
    "SPLIT_UNSETTLED_TABLE",
    "STATES",
    "TARGET_BRANCH_MISSING",
    "URGENT_LABELS",
    "_brief",
    "_fence",
    "_pull_body",
    "close_fed",
    "ensure_tables",
    "fed_untracked",
    "feeder_counts",
    "feeder_items",
    "github_intake_label",
    "go_state_for",
    "inline_fan_out",
    "intake_trusted",
    "last_feeder_poll",
    "parse_intake",
    "plan_mode_for",
    "resolve_verify_dir",
]
