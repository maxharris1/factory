# Several Factories in one repo

Teammates can each run their own Factory against the same GitHub repo and Linear
project. Each Factory then works only on its own tickets: it starts no job for
another one, and writes nothing to it on GitHub or Linear. Everything on this page
applies to projects with `shared_repo: true`. Other projects behave as before.

## Set up a Factory

In that Factory's own [orch.yml](../../config/orch.example.yml) (`orch config where` prints its path):

- `factory_owner`: a short name such as `alice`, different for every Factory. It
  marks this Factory's pull requests. It cannot be changed later.
- `shared_repo: true` on the project. It cannot be combined with `driver_inbox`.
- Whose tickets it takes: `intake.linear_assignees` with Linear user ids for every
  Linear project, or `intake.github_assignees` with logins for GitHub issues.
  [Operations](../../knowledge-base/OPERATIONS.md) has the rules.

`orch check-config` refuses the file when one of these is missing. No two Factories
may list the same person.

## Upgrade order

Seed first, because a repo that becomes shared may have tickets in progress. For the
Factory that already works in the repo:

1. Update its code and stop its poller.
2. Add the settings above and run `orch check-config`.
3. Run `orch ownership seed`. It lists every open ticket with a proposal, asks once,
   and adds the marker to the pull requests you keep.
4. Start the poller. `orch ownership status` shows what it has.

Until step 3 those tickets are `unconfirmed`: they keep running, whoever they are
assigned to, and an attention item asks for the seed. Then set up the next Factory
the same way, with a new, empty database. Start it only after the first one is seeded.

## What makes a ticket yours

The feeder records a ticket in the `owned_tickets` table of its own database before it
writes anything about it. That row is what counts. The pull request also carries a
marker in its description, for the other Factories to read:

- `<!-- factory-owner: alice -->`: Alice's Factory has it.
- `<!-- factory-owner: none; from: alice -->`: Alice's Factory let it go.

A marker without a row proves nothing, for example after a lost database. A ticket is
held, not built, when this Factory did not make the branch it needs, or when another
open pull request is on a branch named after it, a person's own included. For a Linear
ticket that is its key at the start of the name (`bob/app-1-fix`), for a GitHub issue
`factory/issue-<n>` or `factory/<slug>/issue-<n>`. The attention item `ticket-not-ours`
names the pull request and the command that takes it over.

`ticket-stopped` is about a ticket this Factory was working on. `stopped:` means that it
now belongs to another Factory. `waiting:` means that it is still this Factory's, but
nothing new starts until somebody settles what the item says.

Branches: a Linear ticket keeps the branch name Linear gives it. A GitHub issue gets
`factory/<factory_owner>/issue-<n>`. On a shared repo, natural Linear intake opens the
draft pull request at once, so that other Factories see the claim.

## Give a ticket to someone else

Assign it to them in Linear or GitHub. The first Factory starts nothing new, lets a
running job finish, posts one goodbye comment, changes the marker and cancels its
queued jobs. If the ticket comes back to it before that, it carries on. The other
Factory then holds the ticket until its owner runs a takeover.

Once a ticket is approved, waits for its merge or was handed off, a new assignee is
taken to be its reviewer, and the ticket stays where it is. It moves only with
`takeover --from`. A GitHub issue stays with a Factory while one of its people is
still assigned. An assignee that cannot be read changes nothing.

## Commands

| Command | What it does |
| --- | --- |
| `orch ownership status` | Lists the tickets this Factory has and whether its database is usable. |
| `orch ownership seed` | Settles the tickets that were open when the repo became shared. `--keep` and `--release` change the proposal, `--yes` skips the question. |
| `orch ownership takeover <repo> <ticket>` | Continues a ticket that somebody else began, on their pull request and branch. |
| `orch ownership adopt-database` | Uses a database that was made on another machine. |

Name a ticket by its Linear key or GitHub issue number, or, in a repo with GitHub
tickets, as `pr:<n>` when its pull request names no issue. For `seed`, write `repo#ticket` when two repos have the same
number. Its list names each pull request's author. A person's pull request that this
Factory already worked on is kept when its ticket is assigned to your people.

`takeover` needs the ticket to be assigned to this Factory's people. It refuses a pull
request that another Factory still has; `--from <slug>` takes it anyway, and that
Factory stops at its next poll. `--pr <n>` chooses when several pull requests are open
for the ticket, and `--pr none` begins a new one. Comments made before the takeover do
not count as instructions, so the ticket gets a new brief and go. For a pull request
that names no issue, a person has to post those.

For a Linear ticket, `seed` and `takeover` first read the issue from Linear and refuse one
that is missing, is in another project, or has a `gitBranchName` that is missing, malformed
or names another ticket. They refuse a ticket whose record names another Linear issue too.
With no pull request, they also refuse a name that differs from the recorded branch;
`takeover --pr none` begins on the current one. `seed` lists a refused ticket as
`undecided`, and `--keep` does not change that
([tests](../../tests/test_linear_branch_identity.py)).

## What is checked

Every GitHub and Linear write of the poller passes [one gate](../../lib/write_gate.py),
as do the QA, cloud build, settings and `orch retry` writes. The
[gate tests](../../tests/test_write_gate.py) cover each of them. The writes of
`linear-split accept` pass it too
([tests](../../tests/test_linear_split_handoff.py)). These are not checked:

- an agent's own `gh` and `git` calls. No job starts for a ticket that is not yours,
  but an agent is not stopped from touching another pull request;
- comment and label buttons on the dashboard, which act as the signed-in person;
- the count of runner machines that `deploy/runner-pool-sync.sh` publishes.

## Copied and restored databases

A database belongs to one machine. A copy on another machine starts no job and writes
nothing in shared repos, and an attention item says so. It leaves the cloud runs it finds
recorded for those repos alone. To move a Factory, stop the old one for good, copy the
database, then run `orch ownership adopt-database`. A backup
restored on the same machine works at once, but does not know tickets taken after it
was made: those are held until a takeover.

## Limits

- Two Factories can see a new ticket at the same moment only if both list its
  assignee. The first to create the branch keeps it.
- A person's pull request that only says `Closes #7` is not seen as work on issue 7.
- When `local_finish_line_cap` is set while a merge waits after a conflict update, the
  pull request is not handed off. An attention item asks to finish it by hand.
- Removing that setting while such a handoff still waits does not bring the merge back.
  Finish that pull request by hand.
- Under that setting, a second APPROVE on the same commit does not release a queued pull
  request that a review objected to. An attention item asks to finish it by hand.
- A held ticket costs a few GitHub reads per poll.
- A `takeover --from` during a poll can miss a write the other Factory has already
  begun. Take a ticket from a running Factory by reassigning it when you can.

## Related settings

- `local_finish_line_cap: ready-for-review` in `orch.yml`: this Factory never merges,
  whatever `factory.md` says ([merge queue](merge-queue.md)).
- `min_factory_version` in `factory.md`: an older Factory stops working on the repo
  ([architecture](../../knowledge-base/ARCHITECTURE.md)). Update every Factory first.
- `hold.approvers` in `factory.md`: further people who may clear a hold, beside
  `hold.approver` ([operations](../../knowledge-base/OPERATIONS.md)).

The [two-Factory tests](../../tests/test_two_factories.py) run two real pollers against
stand-ins for GitHub and Linear and cover the cases on this page.
