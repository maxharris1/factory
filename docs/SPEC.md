# Factory specification, plan and to-do

Status: **draft specification** for [maxharris1/factory](https://github.com/maxharris1/factory). Nothing is built yet. This document is the full spec, plan and to-do list for the simplified factory. It is based on [docs/archive/PLAN-2026-11.md](archive/PLAN-2026-11.md) at `aa941d27`, [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md), the approved state chart, and Max's decisions on 2026-11-10 (America/New_York). It does not invent decisions. Anything still open is in [Open questions](#16-open-questions). Technical decisions by Factory are recorded as "Factory decided (technical)" in the Decisions table and in the section they affect.

Shorter companion: [docs/archive/PLAN-2026-11.md](archive/PLAN-2026-11.md). Aut0 cleanup detail: [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md).

| Section | Heading | File |
|---|---|---|
| Decision log | [Decisions on 2026-11-10 (ET)](archive/SPEC-decisions-2026-11-10.md#decisions-on-2026-11-10-et) | [archive/SPEC-decisions-2026-11-10.md](archive/SPEC-decisions-2026-11-10.md) |
| 12 | [Phase 1](archive/SPEC-checklists-2026-11.md#12-phase-1) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| 14 | [Aut0 cleanup (summary)](archive/SPEC-checklists-2026-11.md#14-aut0-cleanup-summary) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| 17 | [To-do checklist](archive/SPEC-checklists-2026-11.md#17-to-do-checklist) | [archive/SPEC-checklists-2026-11.md](archive/SPEC-checklists-2026-11.md) |
| 4.2.1 | [4.2.1 QA runs (issue #763)](architecture/qa.md#421-qa-runs-issue-763) | [architecture/qa.md](architecture/qa.md) |
| 4.2.2 | [4.2.2 The QA worker (issue #784)](architecture/qa.md#422-the-qa-worker-issue-784) | [architecture/qa.md](architecture/qa.md) |
| 7 | [QA storage and evidence intake](architecture/qa.md#qa-storage-and-evidence-intake) | [architecture/qa.md](architecture/qa.md) |
| 7 | [QA evidence page](architecture/qa.md#qa-evidence-page) | [architecture/qa.md](architecture/qa.md) |
| 7 | [QA receipts audit](architecture/qa.md#qa-receipts-audit) | [architecture/qa.md](architecture/qa.md) |
| 4 | [4. Ticket lifecycle and transitions](architecture/statechart.md#4-ticket-lifecycle-and-transitions) | [architecture/statechart.md](architecture/statechart.md) |
| 4.1 | [4.1 States](architecture/statechart.md#41-states) | [architecture/statechart.md](architecture/statechart.md) |
| 4.2 | [4.2 Dispatcher transition table](architecture/statechart.md#42-dispatcher-transition-table) | [architecture/statechart.md](architecture/statechart.md) |
| 4.3 | [4.3 Invariants, and where they live now](architecture/statechart.md#43-invariants-and-where-they-live-now) | [architecture/statechart.md](architecture/statechart.md) |
| 4.4 | [4.4 Target branches and stacked tickets (issue #1447)](architecture/statechart.md#44-target-branches-and-stacked-tickets-issue-1447) | [architecture/statechart.md](architecture/statechart.md) |
| 9 | [9. Failure handling](architecture/statechart.md#9-failure-handling) | [architecture/statechart.md](architecture/statechart.md) |

## 1. Goals

Max, in his words: "I want to use the P-Stack skills to integrate into my Grok bot to be able to use it as an orchestrator to work on projects. I want to be able to develop across Cursor, Claude, and Codex using the Grok bot as my central orchestrator and handoff."

Done means Max can hand Grok Bot a ticket on any configured project, answer only product questions, and get back a merged or handed-off PR that one harness built and a different-family harness reviewed, with pstack driving how each session works.

The factory is four parts and nothing else:

1. **pstack in every harness.** One pinned pstack source, installed where Claude Code, Codex and Cursor load skills. pstack (poteto-mode plus the principle skills) decides *how* work gets done. The orchestrator adds no work rules of its own.
2. **One handoff format.** Each piece of work is one ticket plus its PR. The brief, questions, answers, plan, verdicts and "done" are comments, with one small machine-readable header. There is no other state store. The dispatcher's local job list can be rebuilt from the tracker at any time.
3. **One Grok Bot skill, `orchestrate-project`.** Grok Bot plans with Max, asks him product questions, decides technical ones, picks the builder and reviewer, and handles everything the dispatcher cannot decide. It reads each project's `factory.md`.
4. **One dispatcher script, `orch`.** A few hundred lines. It polls the configured trackers, applies the transition table, and wakes an agent only when judgment is needed. Bots wait on a blocking `orch wait <role>` shell call, which costs no tokens. It creates no credentials. Its only inbound endpoint is the optional Linear webhook listener (section 7, Nov 12 decision), which only marks Linear issues dirty for the next poll. Outbound Grok delivery uses the existing routine webhook. GitHub uses the existing `gh` login, and Aut0 uses existing Linear access.

The factory repo's `orch.yml` lists which projects to poll and the dispatcher settings. Per-repo policy lives in that repo's `factory.md`.

## 2. Non-goals

These stay out until a real run shows they are needed. They are not Phase 1 or Phase 2 work:

- A custom bash driver, exit-code protocol, or run directories. Comments (and labels on GitHub-issue repos, or Linear on Aut0) replace them.
- Two reviewers plus a separate Judge inside the factory loop. One cross-family reviewer gives the verdict. If Aut0 Judge still runs, it is part of Oliver's flow after handoff, not of the factory loop.
- A separate pre-merge QA stage. The reviewer runs `verify-<repo>` when the project has one.
- Cleffy's deployed QA and its 1-in-10 post-merge audit (dispatcher T9). Deferred past Phase 1.
- Byte-identical rebase proofs. Replaced by `git patch-id --stable` plus re-review when the patch differs.
- A live reader patch, lane coexistence, or old/new cutover. There is no old lane in this repo.
- A mission-control dashboard (anything that controls the factory). Phase 2 `orch status` is a read-only text summary. The requested `orch dashboard snapshot` is a read-only, redacted static view of the same data that is pushed out from the box; it controls nothing (README "Dashboard").
- Per-run `decisions.tsv` and receipts. PR comments are the trail.
- Self-improvement routines (weekly correct, reflect, blinded evals, daily maintain jobs). The weekly factory eval report in Phase 1 is a measurement of runs against the chart, not that list.
- Inbound webhooks other than the Linear webhook listener (section 7), any
  new credential or login, or creating another Grok routine webhook. Outbound
  delivery to the existing Grok routine is part of the dispatcher. The Linear
  signing secret is created by Max in Linear, not by the factory.
- A genericity purge or protected-field base reads. The repo starts generic. `factory.md` is read from the project's base branch.
- Arena and swarm by default. They stay available to the builder as pstack tools.

The 125-item old factory plan, its state-chart formalization of that plan, and its driver are retired. A backup of that repo is at `/workspace/factory-backup-20261110`. This specification does not carry those items forward.

## 3. Roles

| Role | Who | Does | Does not |
|---|---|---|---|
| Consumer | Max | Hands Grok Bot a ticket; answers product questions one at a time; provisions logins and runners; picks the first live-test tickets; OKs extra review rounds in his own words; merges Aut0 PRs (and any other `ship: handoff` repo); gives or withholds an external OK when a repo uses `ship: after:<approver>`. | Does not have to poll CI, drive review rounds under the cap, or answer technical questions the orchestrator can decide. |
| Orchestrator | Grok Bot, skill `orchestrate-project` (this Factory bot) | Intake, clarifying questions, routing, technical decisions, stop reports, posting `orch:go`, relaying product questions. | Does not start `claude`, `codex`, or `cursor-agent`. Does not create logins or credentials. Does not treat another agent's approval as Max's. Does not create GitHub issues or labels on Aut0. |
| Builder session | Claude Bot, Codex Bot, or Cursor Bot, as routed | Its own waiter (`orch wait <bot> --autostart`, running as that bot) starts its harness under `orch job run` from the standard brief plus `factory.md`; the session builds or plans as poteto-mode, self-checks, posts `ready`. | Does not start a harness it does not own. |
| Reviewer session | A bot whose model family differs from the builder | Reviews code and logic, never boots or drives the app, posts `verdict`. Blocks only on a demonstrated failure. | Does not merge. Does not act as a second Judge. |
| Dispatcher | `orch`, a script | Polls GitHub every `poll_seconds` (30 or 60; shipped 30) and Linear on its own 60-second cadence, applies the transition table, queues jobs, merges when `ship: merge` and the head is the approved SHA, marks terminal states. | Does not make judgment calls. Does not exec a harness binary. Wakes Grok Bot or a harness bot when the next action is not fully determined. |
| Aut0 after handoff | Oliver's existing flow | Whatever Aut0 already does after Ready for Review, which may include Aut0 Judge and human review. | Not part of the factory loop. The factory does not run a second judge. |

Harness ownership is fixed: **Claude Bot starts every Claude session, Codex Bot every Codex session, Cursor Bot every Cursor CLI job.** Grok Bot, the dispatcher and `orch poll` only queue requests. A bot's harness is started by that bot's own waiter, which runs as the bot's own user and login (section 4.3).

Phase 1 runs on one machine: the box. Phase 2 adds Max's other Tailscale devices, with each harness eligible only where Max has provisioned its login under that bot's user.

## 5. Handoff comment format

Each handoff is one comment. The first line is a header the dispatcher parses. The rest is plain prose for people and agents.

```
<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=2/3 head=3f9c2ab ac=met verdict=REVISE risk=high -->
**Review round 2 of 3: REVISE** (Codex Bot, gpt-6-astra high)
- ac-1: met. `tests/test_x.py::test_retry_stops` passes at 3f9c2ab.
1. [closed] f-1. The retry stops after three attempts; `tests/test_x.py::test_retry_stops` passes.
2. [blocking] f-2. Rule: an empty result is not a resolved one. tools/x.py:40. Repro: `python -m tools.x --empty` exits 0.
3. [minor] f-3. Rule: each log line names its ticket. tools/x.py:52. The retry log line has no ticket id.

Full report: <link>
```

The review brief gives the reviewer this form and calls it exact: the criteria by `ac-<n>` as `- ac-<n>: <state>. Owner: <review|qa>. <evidence>.`, then one numbered item per finding, `[blocking] f-<n>. Rule: <the rule it breaks>. <file:line>. <repro>.`, with the tag first. The tags are `[blocking]`, `[minor]` and, while follow-ups are filed (section 8), `[follow-up]`; under `review.block_on: user-impact` `[minor]` is not used. From round 2 an item `[closed] f-<n>. <what shows it closed>.` closes an earlier finding. The dispatcher reads the tag, the id and the `Rule:` sentence to carry a finding into later rounds (`lib/evidence/findings.py`). The verdict ends with one non-blocking line, `Could delete: <...>. Size: <lines changed> vs the plan's estimate of <estimate>.`, without the estimate when the plan has none (issue #1023). `tests/test_handoff.py` parses every fenced handoff example in this file.

Comment kinds: `brief`, `questions`, `answers`, `go`, `plan`, `ready`, `verdict`, `ok`, `decline`, `done`, `stuck`, `retry`, `qa`, `rebase`.

Max may also post three plain commands with no `orch:v1` header:

- `/go` (issue #173) is a first non-blank line of `/go`, in any case, with at most one more non-blank line as an instruction for the step it releases. Anything else is chat. Only a login in `orch.yml` `approver_logins` may post it, whether `github_app.enabled` is on or off. From a trusted bot login it is `go-not-from-approver` and wakes Grok Bot once; from anyone else it is ignored. An edited one is refused. It releases what an approver's go releases, in this order: a review parked at `waiting-max` (an `unsat=` park, whose review it resumes where a `state=building` go would queue a fix, or a repeat stop, T3), a BLOCKED review (TB), a `capped` ticket (one more round, T1), or a step paused on a question (T5). Before any of these, a `/go` that names `Overrule the finding` at a repeat, capped or stalled stop records the decision and queues one review of the current head at the stopped round, with `review_round` set to that round minus one and no `cap_extra` (T3, issue #1420). With nothing to release it is `slash-go-no-target`. On a stuck ticket it is `ticket-stuck`.
- `/qa right` or `/qa wrong` (issue #795) records Max's ruling on a QA result. Its first non-blank line is `/qa`, the ruling and an optional runner name, in any case. At most one more non-blank line is the reason. Anything else is chat. Only a login in `orch.yml` `approver_logins` may post it, as for `/go`. From anyone else it is `qa-ruling-not-from-approver` and wakes no one. An edited one is `rejected-edited` and wakes no one. It rules the newest `qa_runs` row at the current head whose state is `reported` and whose report was posted (`comment_id` set). That row is the primary arm's, or the named runner's when one is given. It writes `ruling`, `ruled_by` (the author), `ruled_at` and `ruling_reason` on that row, and is `qa-ruled`. With no such row it is `qa-ruling-no-run` and writes nothing. A later ruling replaces the earlier one. After a merge it is `after-merge`, like any other comment. It changes no job, round, workflow state or ship outcome under either `qa.gate`.
- `/ok <sha>` (issue #86) is a first line of `/ok` and a 40-character head sha. It clears a hold (T4H) as `<!-- orch:v1 kind=ok head=<sha> -->` does: only from `factory.md` `hold.approver`, who must be a `trusted_logins` key (with `github_app.enabled`, a login in `approver_logins`), only unedited, and only when the sha covers the current head (same commit or equal patch id). A `/ok` gets no `handled_comments` outcome of its own; a `kind=ok` records `hold-ok`, `hold-ok-other-head`, `ok-no-hold` or `rejected-hold-ok-author` (T4H, issues #1418 and #1419).

The orchestrator (Grok Bot) may post a `go` or an `ok` that stands for Max's only when it quotes Max's own words for that PR and that head. Another agent's approval is never Max's.

A `retry` comes only from Grok Bot and quotes Max in its body (TR, issue #216). `orch retry` writes this one:

```
<!-- orch:v1 kind=retry from=grok-bot role=orchestrator -->

Retry requested: <Max's words>
```

On GitHub-issue repos, labels hold current state, round and counters: `orch:state/<name>`, `orch:round/<n>`, `orch:risk/<low|high>`, `orch:builder/<harness>`.

On Aut0, those same facts stay in the `orch:` header and on the Linear ticket. The orchestrator does not create GitHub issues or labels in `aut0-code/aut0`.

Linear comments may use the visible first line
`` `orch:v1 key=value …` `` when Linear strips or visibly renders HTML
comments. `lib.orchestrate` and `format_comment(..., visible=True)` write that
form without hand-written headers, and it has the same validation as
`<!-- orch:v1 … -->`. For
Linear-backed tickets, brief/questions/answers/go stay on Linear;
ready/verdict/stuck are PR issue comments, not reviews or inline comments.
The poll source joins both streams using the linked PR.

Max can read everything on the ticket and the PR. Nothing else is needed to resume.

The `orch:v1` header keys in the example are `kind`, `from`, `role`, `round`, `head`, `ac`, `verdict` and `risk`.
In `round=<n>/<cap>`, `cap` is the effective cap (section 8). `n` and `cap` have at most 9 digits. Any such `n` parses, even one over its own `cap`; the dispatcher judges it against the effective cap (issue #105). `risk=` counts only from a comment whose author is trusted for its `from`.
A `verdict` may add `repeat=<id>` (the same broken rule as an earlier round's blocker, by its `ac-<n>` or `f-<n>` id) and `unsat=<ac-n>` (a criterion the PR cannot satisfy) (issue #186).
A `plan` may add `unsat=<ac-n>`, the criterion it left unmapped (issue #502). The changed lines a plan expects are not a header key: they are the first plan body line that reads `Estimate: <n>`, a non-negative integer of at most 9 digits with no leading zero (issues #586, #1021). A longer number, or text in place of the number, is no estimate. `orch job done` refuses a plan without one; the dispatcher treats such a plan as a plan with a criterion left unmapped (T1P). The size check pads the estimate by 1.35, rounded up, because estimates run low.

A `verdict=APPROVE` with `ac=unmet` does not parse (issue #187). It is a refused verdict (T7, `rejected-approve-ac-unmet`), never a ship. An APPROVE with no `ac` still parses, so readers of accepted verdicts see them as before, but `orch job done` and T4 refuse it (issue #508). `orch job done` also refuses an APPROVE with an open `[blocking]` list item and names what to change; T4 applies both rules only to comments posted at or after the `approve_rule_floor` time.
A `plan` uses `ac=met|unmet` and `round=<n>/2`: `n=1` for the first plan and `n=2` after one gap. The round is checked against the persisted plan-gap count. Extra keys are added only when a real run needs them (Factory decided (technical), 10:19 AM ET).

A plan may end with a `Verify, live` section (issue #761). It lists the live scenarios QA will run, each with its pass test fixed before the code exists. When the ticket had no plan step, the section goes at the end of the ready. Only briefs for a project whose factory.md has `qa.enabled: true` ask for it. The shape:

```
## Verify, live
- qa-1 (ac-1): As a practice user, upload the file from pack case-happy-01 on a draft case.
  Pass: the table shows the three lines the pack expects. Saves: after screenshot, video.
- qa-2 (ac-2): As an admin, open the case and accept the proposed values.
  Pass: the case's status reads "pending review". Saves: after screenshot.
- Regression lane: qa-1 on base.
- Not live: ac-3 (unit only). ac-4 (needs a human: sends a real email).
```

`lib/evidence/scenarios.py` reads it. The section runs from that heading to the next level 1 or 2 heading, and a heading inside a code fence does not count. Each `qa-<n>` id is unique, and every scenario needs `Pass:`. `Saves:` is optional. A line or bullet that is not one of the three entry shapes makes the whole section invalid, and the reader names that line. In `Not live:`, a reason may hold balanced parentheses, and any text outside the `ac-<n> (<reason>)` pairs, beyond one `.`, `,` or `;` after each, makes the section invalid. The latest plan's section wins over a later ready. A ready's section counts only when no plan has one.

A `go` may name `builder=<harness>` and `reviewer=<harness>` (issue #206). T1 queues the step to that builder and records the pair in the job detail as `routing`; later steps of the ticket use the pair of its newest plan, build or fix step (a T6 retry repeats an older step and does not change the pair). T2 accepts a ready only from that pair's builder, so an obsolete retry under the old pair cannot start a review. A side it leaves out is factory.md's. A pair whose families are the same, or whose family cannot be resolved (the section 6 rule, with factory.md's model hint only for a side whose harness matches factory.md's), is refused with no job. A go on a capped ticket is routed the same way before its extra round's fix is queued. When a later poll restores the pair and it no longer passes that rule (factory.md's model hint changed), the ticket is marked stuck (`route-same-family`), its queued jobs are cancelled and Grok wakes, before any review or ship. A watched PR that closed unmerged is abandoned first.

A `qa` reports a QA run (issue #758): an agent drove the project's real UI at the PR head and checked each criterion. The orchestrator posts it, as it posts `brief` and `go`. Its `from` is the label the orchestrator's own comments already use, and it is trusted by the same `trusted_logins` rule; there is no QA identity. On a Linear-ticket repo it uses the visible header form, as a `verdict` does. With QA on, the dispatcher records it on its `qa_runs` row (section 4.2.1); it changes no review, fix, round or ship. With QA off it stays unhandled. `orch job done` accepts a `kind=qa` only as the handoff of a `qa` job, from `grok-bot` with role `qa` (or no role) at exactly the job's head, and refuses a `verdict` or `questions` for a `qa` job.

```
<!-- orch:v1 kind=qa from=grok-bot role=qa round=1/3 head=3f9c2ab0d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6 ac=met result=PASS scope=full lanes=3 env=full-stack runner=cursor-cloud arm=primary attempt=1 -->
**QA round 1 of 3: PASS** (full run, 3 lanes, 14 min)
| Flow | Proves | Result | Evidence |
|---|---|---|---|
| qa-1 | ac-1 | Verified | after screenshot, video |
Evidence: <link>
```

A `qa` requires `head`, `result`, `scope`, `runner` and `arm`, and its `head` is the full 40-character sha. Its `role`, when present, is `qa`. It may carry `round` and `ac`. These keys are valid only on `kind=qa`; any other kind that carries one does not parse:

- `result`: `PASS`, `FAIL` or `BLOCKED`.
- `cause`: `product` or `drift`, on a `FAIL` only: whether the product broke or the verify skill or its map drifted (section 4.2.2, Decision).
- `scope`: `full`, `targeted` or `smoke`.
- `lanes`: an integer from 1 to 3.
- `env`: `full-stack`, `supabase` or `none`.
- `runner`: `claude-cloud` or `cursor-cloud`, the harness that ran the agent. (`cursor-cloud` is the cloud QA runner, distinct from the local `cursor-bot` CLI harness running `cursor-agent -p` with `skills/factory/harness/cursor.md`.)
- `arm`: `primary` or `shootout`; a shootout runs both runners on the same head.
- `attempt`: an integer of 1 or more.

## 6. `factory.md` schema

Every project repo keeps a root `factory.md` that the orchestrator reads from the base branch. It is about one screen: a short YAML front block plus a few short prose sections. Human developers can ignore it.

### Required YAML fields

| Field | Type | Meaning |
|---|---|---|
| `builder.harness` | `claude` \| `codex` \| `cursor` \| `gemini` | Preferred builder harness. The orchestrator may pick a different builder by fit. |
| `reviewer.harness` | `claude` \| `codex` \| `cursor` \| `gemini` | Preferred reviewer harness. The reviewer must be a different model family than the builder actually used. |
| `review.rounds.low` | integer | Round cap for low-risk work. Default 1 if the field is present as decided; examples use 1. |
| `review.rounds.high` | integer | Round cap for high-risk work. Examples use 3. |
| `review.verify` | skill name or `none` | Read by no review brief since issue #1023: the reviewer never boots the app, and `qa.verify` names the skill QA drives the app with. |
| `ship` | `merge` \| `handoff` \| `after:<approver>` | What happens on APPROVE of the covered head. |
| `tickets` | `github` \| `linear` | Ticket source. `linear` means the orchestrator creates no GitHub issues or labels in that repo. |
| `base_branch` | branch name | Integration branch (`main`, `dev`, …). |
| `skills` | list of names | Special repo skills to load, besides pstack. |

Optional:

- `builder.model` and `reviewer.model` as hints. There is no fixed allow-list. `orch check-config` warns on an unknown model name, and the owning bot can refuse (Factory decided (technical), 10:19 AM ET).
- `ci_runner` — self-hosted runner label for this repo, when Phase 2 self-hosted CI is in use. Runner labels are repo policy, so they live here, not in `orch.yml` (Factory decided (technical), 10:19 AM ET).
- `hold` — a per-PR human hold before a `ship: merge` or `ship: handoff` (issues #86 and #183, T4H). A mapping, every key optional:

  | Key | Type | Default | Meaning |
  |---|---|---|---|
  | `hold.label` | GitHub label name | `factory:hold` | A PR carrying this label is held. |
  | `hold.approver` | GitHub login | `max` | Whose `kind=ok head=<sha>` comment, or removal of the label, clears the hold. It must also be a `trusted_logins` key in `orch.yml`, and in `approver_logins` when that is set (`check-config` refuses anything else, issue #122); otherwise the hold never clears. Matched case-insensitively. |
  | `hold.paths` | list of repo-relative globs | none | A PR whose diff against base touches a matching path is held automatically. `*` and `?` stay inside one directory; `**` spans directories. A matched repo-root `factory.md` holds only when its `hold`, `ship`, `finish_line`, `builder` or `reviewer` front matter differs from base, so a prose-only edit is not held (issue #564). |

  `hold: {}` turns on the label hold alone. `check-config` refuses an unknown key, a bad label, login or glob, and warns that `hold` has no effect on a `ship: after:<approver>` repo, where a hold is never applied. Cleffy's hold (in Cleffy's own `factory.md`): `hold: { paths: ["src/**/*.tsx", "src/**/*.css", "src/view/**", "src/features/**/*.tsx", "public/**", "index.html"] }`.
- `finish_line` — `ready-for-review` or `merge` (issue #130). `ready-for-review` stops at the ship step: `handoff` marks the PR ready (and moves Aut0's Linear issue to Ready for Review); nothing updates or merges it. `merge` keeps watching the approved PR in `merge-queue` until it merges or closes: the poller updates it from base when it conflicts and merges approved PRs one at a time (TQ, TU). Omitted, it follows `ship`: `ship: merge` gives `merge`; `ship: handoff` and `ship: after:<approver>` give `ready-for-review`. `check-config` refuses any other value ("finish_line must be ready-for-review or merge") and refuses `ship: merge` with `finish_line: ready-for-review` as a contradiction. This repo sets `finish_line: merge`; Aut0 does not set it.
- `review.followup_from_round` — an integer of at least 2 (issue #259). From that review round on, a variant of a rule an earlier round already raised is a `[follow-up]` finding, not a blocker, and the poller files a trusted verdict's `[follow-up]` findings as one new ticket (section 8). Absent, the policy is off and review briefs and verdict handling are unchanged. `check-config` refuses any other value ("review.followup_from_round must be an integer of at least 2"; the poller, feeder and waiter only warn and treat it as off) and refuses it with `tickets: linear`, which has no filer. This repo sets `followup_from_round: 4`.
- `review.auto_extra_rounds` — a non-negative integer, default 0 (issue #263). At the effective cap, a trusted REVISE gets one more round from the poller itself while `cap_extra` is below it (section 8); after that the ticket waits for Max's own words as before. `check-config` refuses any other value ("review.auto_extra_rounds must be a non-negative integer"; the poller, feeder and waiter only warn and treat it as 0). Under `review.stop_on: convergence` the key is ignored and `check-config` warns ("review.auto_extra_rounds is ignored under review.stop_on: convergence; remove it"). This repo does not set it.
- `review.stop_on` is optional (issues #1110, #1112): `rounds` (the default) or `convergence`. `rounds` keeps today's caps, `review.auto_extra_rounds` and review briefs byte for byte. `convergence` lets a REVISE that `converge()` calls `Continue` (it cuts the open blocking findings to a new low, or it is the first flat round) go on past the cap, stops the review as `capped` after two flat rounds in a row, parks a flat round that carries a blocker as a repeat, and ignores `review.auto_extra_rounds`, which draws a `check-config` warning when set (T3, section 4.2). The review brief then says rounds continue while the open blocking findings shrink, that one flat round may still continue, and that two flat rounds in a row or a flat round carrying a blocker from the round before stop the review, instead of telling the reviewer to ask Max and stop. `check-config` refuses any other value ("review.stop_on must be rounds or convergence"). This repo sets `stop_on: convergence` (issue #1112).
- `rule_engine` is optional (issue #1320): `on` or `off`, default `off`. `on` lets the rule engine rule at the cap, repeat and moved-head sites once later parts read it; nothing reads it yet. A bare YAML `on` or `off` is accepted (YAML 1.1 loads them as booleans), as are the strings `"on"` and `"off"`. `check-config` refuses any other value, a quoted `"true"` or `1` included ("rule_engine must be on or off"); the poller, feeder and waiter only warn and treat it as `off`. It is a trust key (`TRUST_KEYS`, T4H), so a PR that flips it in the repo-root `factory.md` is held. This repo sets `rule_engine: on`.
- `routing` is optional (E2-4): `inherit` or a mapping with optional `budget` (`unlimited`, `large`, `medium`, `small`) and `slots` overriding role preference pools from `config/routing.yml` (`lib/role_router.py`). `config/routing.yml` assigns ordered `[{harness, model, effort}]` preference pools across `claude`, `codex`, `gemini`, and `cursor`, mechanically filters same-family candidates for `review` (failing closed if none is eligible), skips refused/unavailable harnesses, and falls back to legacy `builder:` / `reviewer:` front matter when absent or `inherit`. A repo whose factory.md sets a `routing` mapping has its build, review and fix jobs queued for the harness the table picks, and the job detail's `routing` block carries each side's `model` and `effort`, which `orch job run` adds to the argv when its binary is the one that harness's driver runs (`claude`, `codex`, `cursor-agent` or `agent`, or `agy`): `--model` for each, effort as `--effort` for `claude` and `agy` and as `-c model_reasoning_effort=` for `codex` (Cursor takes no effort flag), inserted before `--` or before a trailing `-` (and before agy's `-p`, `--print` or `--prompt` when `-` is its value). A go naming `builder=`/`reviewer=` keeps those harnesses and takes the table's best pick for each. When the table's pools cannot pick a pair and no earlier step recorded one, a pending trusted go that names a cross-family `builder=`/`reviewer=` still routes that pair; any other comment, a `ready` included, marks the ticket stuck (`route-same-family`) with no job queued. `config/routing.yml` also ships `shares.gemini` (issue #1830, Max at 7:23 PM ET on 2026-11-27: "Maybe throw 20 to 30% of build load at Gemini and 20 to 30% of the review load. Let's have Gemini build some of the harder tickets."): `build: 0.25`, `review: 0.25`, `min_headroom: 0.15` and `max_builds_in_flight: 2`. When a ticket is first routed, each side whose pool comes from the table draws once, seeded by `sha256("<repo>#<ticket>:<role>")`, and a won draw moves Gemini to the front of that pool. The build chance is `build` tilted toward harder tickets by a weight from `Risk: high`, `Plan first: yes`, 4 or more `Touches:` paths and a non-bug type, normalised so the long-run build share stays near `build`; the review chance is raised by the build chance, because a Gemini-built ticket never reviews on Gemini. `roles.review` lists Codex first, then Claude, Gemini and Cursor, so the list is the default and a won draw is the only thing that puts Gemini first. A go that names `builder=` or `reviewer=` takes no draw for either side. A refused, signed-out, usage-held or low-headroom Gemini, or `max_builds_in_flight` Gemini builds in flight, skips the draw, and the job detail's `routing.sample` records each draw and any `skipped_reason`; later steps reuse the stored route. Set `shares.gemini.build` or `shares.gemini.review` to `0`, or remove the block, to turn that share off; Gemini stays a fallback in the lists, so `refused_harnesses` is what keeps it off every job. Decision `docs/decisions/1830-gemini-shares.md`. Max can override these shares from the dashboard (issue #1833, Max at 7:30 PM ET on 2026-11-27: "Can a long-term fix to be to allow us to configure the model preference selection algorithm from the UI, ideally for each model type? We can select the allowed roles and percentage distribution across those roles, all adding up to a hundred."). The editor is a net-new Routing shares panel on the System page, beside the read-only Role routing table, where Max sets each harness's build and review share, turns it on or off for each role and picks `prefer hard`, `any` or `prefer easy` for its builds; the shares of the harnesses turned on total 100 for each role. The Role routing panel is unchanged. A saved override lives in `orch.db` (`routing_audit`), outside tracked `config/routing.yml`, which nothing writes. A save applies at the next settings pass, with no restart. It reaches the next ticket routed for the first time. Reset to defaults returns to the tracked defaults in `config/routing.yml`. Only repos whose `factory.md` has a `routing:` block are affected. A `fix` follows the stored build route, not the shares. Decision `docs/decisions/1833-routing-shares-editor.md`. `orch check-config` validates `config/routing.yml` (or `--routing PATH`). `routing` is a trust key (`TRUST_KEYS`, T4H).
- `review.start_before_ci` is an optional boolean (issue #262), default false. True queues the review as soon as a trusted builder `ready` lands at the PR head while CI on that head is still pending, and the review brief tells the reviewer to read CI only if it has finished. Ship still needs a covered APPROVE plus green CI on that head, so T3 and T4 read CI at the verdict head (section 4.2, section 8). False or absent, review briefs and dispatch are unchanged. `check-config` refuses any value that is not a YAML boolean ("review.start_before_ci must be true or false"). The poller, feeder and waiter only warn and treat it as off. This repo sets `start_before_ci: true`.
- `review.pre_ready` is an optional mapping (issue #503) with exactly `command`, a non-empty string, and `timeout_seconds`, an integer from 1 to 900. `check-config` refuses any other shape. When it is set, `orch job done --handoff` for a build or fix job whose handoff is a `ready` runs `sh -c <command>` at the ready's head, after the handoff checks pass. On the box it runs in a throwaway detached worktree of the ready's head, added from the job's worktree (`ORCH_JOB_WORKTREE`) under a new temporary directory and removed when the command ends (issue #1463). For a remote job the waiter runs it in a throwaway detached worktree of its shared clone at that head. Either way the command sees only the committed head. The builder's uncommitted edits and untracked files are not there, so they neither refuse the handoff nor make a check pass. Nor are git-ignored files: installed dependencies (`node_modules`, a virtualenv), build output and generated files the builder made in its worktree. A command that needs them installs or generates them itself, inside its timeout, or uses a tool from outside the checkout such as `ORCH_PYTHON` below. The job's worktree must hold the head's commit, and its own checked-out files are never read or changed. The command always comes from `factory.md` at orch.yml's `factory_ref`, never from the PR head. It runs with the harness environment rules (token variables and the approver gh profile dropped) and without `ORCH_JOB_PROOF` or `ORCH_DB`. It also gets `ORCH_PYTHON`, the interpreter orch itself runs under (the install venv, which `deploy/install.sh` fills from `requirements.txt`), so a check can name the factory's own Python instead of whichever `python3` the host's PATH finds. A non-zero exit, a timeout, or a checkout that cannot be made at the head refuses the handoff: the job event is `pre-ready-failed`, it counts toward the invalid-handoff cap like `submitted-invalid`, the command's output tail (its last 40 lines, at most 4,000 characters) is printed, and the job is not done. The whole output is redacted (URLs, hosts, tokens and secret assignments) before it is cut, so a secret the cut would split is never half-shown. T6 never registers a `ready` with a `pre-ready-failed` event for its job. A base `factory.md` that cannot be read exits 1 and records nothing. A `questions` handoff, a plan or review job, or an unset key runs nothing.
- `review.block_on` is optional (issue #490): `any-failure` (the default) or `user-impact`. `any-failure` keeps today's review briefs and verdict handling byte for byte. `user-impact` gives the review brief pstack's blocking bar from round 1, has the poller file `[follow-up]` findings from round 1, and limits a later round to a check of the fix (section 8). `followup_from_round` keeps its own meaning for variants and the `repeat=` stop. `check-config` refuses any other value ("review.block_on must be any-failure or user-impact"; the poller, feeder and waiter only warn and use `any-failure`) and refuses `user-impact` with `tickets: linear`, which has no filer. This repo sets `block_on: user-impact` (issue #499).
- `review.verify_unavailable` is an optional boolean (issue #596), default false. True says the `review.verify` skill may not be on the reviewed base yet. The review brief then tells the reviewer to list that skill as not run when it is not on the base, and a missing or unreadable result from it is not `verdict=BLOCKED`. When the skill is on the base, the reviewer runs it, and a result they cannot read is still `verdict=BLOCKED`. The brief reads only this key, never the **Review** prose, so prose that says to list a check as not run changes nothing. `check-config` refuses any value but true or false.
- `plan` — an optional mapping (issue #502). `max_lines`, default 400, and `max_criteria`, default 5, are the size line for a plan: a mapped plan that expects more changed lines, or a ticket with more acceptance criteria, queues no build. On a GitHub-ticket repo with an intake label a split that parses is filed as tickets. Otherwise the plan waits at `waiting-max` for Max (T1P). The plan brief prints both numbers. `check-config` refuses a `plan` that is not a mapping and a value that is not a positive integer ("plan.max_lines must be a positive integer"); the poller, feeder and waiter use the default for a bad value. An unknown key under `plan` follows the strict/warning rule. This repo sets neither.
- `ci` — an optional mapping (issue #615). `branches` is a non-empty list of the base branches CI runs on for a pull request; `local_checks` is a list of short labels for the checks a builder runs by hand, default none. A head with no check run and no commit status on a PR whose base is not in `branches` is CI `not-run`: T2, T3, T4 and TQ do not wait on it and never record it as green, the dashboard shows `no CI on this base`, and, without `local_gate`, the build and fix briefs ask the builder to run the `local_checks` and paste each command and result in the ready, and the review brief makes a missing paste a `[blocking]` finding. `required_checks` (issue #1278) is a list of non-empty job-name globs, such as `ci-ok`, default none. When set, it is the whole PR CI gate on a CI base (issue #1279). A head's CI fails when a matching latest check run concluded with any `CHECK_FAILED` conclusion, clears when every glob matched a `success` run and no matching run is still pending, and is pending otherwise, a skipped or neutral match alone included. Check runs that match no glob and commit statuses are ignored. On a base outside `branches` the `not-run` rule applies instead. With `required_checks` given, `branches` may be omitted, and every base is a CI base. It is independent of `feeder.required_checks`. `force_rerun_paths` (issue #1285) is a list of repo-relative paths or globs, checked like `shared_paths`. Omitted, or with `ci` absent, it is `.github/workflows/**`, and `[]` turns it off. A green head whose diff touches one of these paths does not clear on check runs that started before its head commit's committer date (issue #1286). A commit status counts by when it was posted. A glob newly added to `required_checks` does not clear on runs that started before the poller first saw it, and switching `required_checks` back to none, the all-checks gate, holds every check on runs that started before the poller saw the switch. The first set a poller sees is a baseline. Such a head stays `pending` until a run starts after the change. A ship or merge-queue read (a fresh read) also holds a green head that does not contain the newest commit on its PR base that touches one of these paths (issue #1287), read with the compare API. No run on such a head clears it: a commit's date is not when it reached the base, and a rerun keeps its run's original merge ref, so neither a start time nor a rerun proves a run took the changed workflow. Only a head that contains the commit is not held. A glob is read by its literal directory. The factory asks for one fresh run per head and set of changes (issue #1287), and never `rerun-failed-jobs` for it. After a path or required-set change it reruns the stale units' Actions workflow runs in full, recorded in `ci_fresh_runs`, once the build is over: in `review` or later, or in `building` once a trusted ready names the head, with no harness job open. A glob newly added to `required_checks` that never reported on a head whose finished checks all started before the change is such a stale unit, with no run to rerun. An approved merge-queue head behind a base workflow change gets an `update-from-main` job even when it is `clean`, and its approval carries over a trivial update as for a conflict. A stale unit with no Actions run, or a rerun GitHub refuses, is recorded `refused`, flagged `ci-rerun-refused` with a Grok wake, and the head stays pending. `[]` turns off only the path triggers. With `force_rerun_paths` given, `branches` may also be omitted, and every base is a CI base. `local_gate` (issue #1447) is an optional mapping with exactly `command`, a non-empty string, and `timeout_seconds`, an integer from 1 to 1800. It names the project's local check command for a PR whose base is not in `branches`, so its heads are CI `not-run`. It runs like `review.pre_ready`, through the same runner and the same redacted output tail, at the ready's head, with the command read from `factory.md` at `factory_ref`, never from the PR head. Exit 75 or a command that cannot start means the gate is unavailable on that device (issue #1464). It is recorded as `local-gate-unavailable` at the head, and the job finishes with its ready without using an invalid-handoff slot. T2 holds that ready as `local-gate-waiting`, shown as "gate unavailable", and never passes it. The waiter reruns the gate at most every 600 seconds: it records `local-gate-retry` before it checks out or runs the gate, so a retry that dies or cannot check out waits the same 600 seconds. A pass lets review queue. A failure queues a CI fix. `review.pre_ready` exit 75 still fails. Any other non-zero exit, exit 127 and a timeout refuse the handoff. A pass is recorded for the head, never as GitHub green. `orch job done --handoff` and the waiter run it after `review.pre_ready`, and only once that passed. A pass is job event `local-gate-passed` at the head. A failure is `local-gate-failed` and counts toward the invalid-handoff cap. T6 settles a failed job from its ready only once the gate passed for that ready (issue #1463), or was unavailable there, since T2 then holds the ready (issue #1464). With it set, the dashboard adds `local gate passed` and the first 12 characters of the ticket's newest head with a recorded pass (issue #1465). The build and fix briefs name the gate in place of the paste rule. The review brief reads a pass recorded at its head as that head's CI result, and no pass at its head is a `[blocking]` finding. The dispatcher writes the gate and its newest recorded pass into the job detail, so a brief rendered after a failed `factory.md` lookup still names the gate. Absent, the `local_checks` paste rule stands. The cap is 1800, twice `pre_ready`'s 900, because the gate stands in for a whole CI run (section 4.4). `check-config` refuses a `ci` that is not a mapping, a missing `branches` when both `required_checks` and `force_rerun_paths` are absent, an empty or non-list `branches`, a bad branch name, a bad `local_checks`, a `required_checks` that is not a list, a `required_checks` item that is not a non-empty string, a `force_rerun_paths` that is not a list (`null` included), a `force_rerun_paths` item that is not a repo-relative path or glob, a `local_gate` of any other shape, and an unknown key. `ci` is a trust section (T4H). Absent, every base is a CI base. This repo sets none.
- `shared_paths` — a list of repo-relative paths or globs (issue #261), for shared docs that many tickets add a few lines to. Globs follow `hold.paths`: `*` and `?` stay inside one directory and `**` spans directories. A trailing `/` names a directory and everything under it. Default none. A `Touches:` path that matches never causes a feeder collision wait (a `Conflicts with` edge still holds). In a matching file, an update from base whose conflict hunk is resolved to both sides, ours then theirs or theirs then ours, byte for byte with nothing added, still counts as trivial and keeps the approval. Absent, the feeder and the update check behave exactly as before. `check-config` refuses a value that is not a list and any item that is not a repo-relative path or glob. This repo sets `shared_paths: [docs/SPEC.md, docs/decisions/, docs/plans/, README.md]`.
- `human_reviewers` — an optional list of GitHub logins (issue #1198), default none. On a `ship: handoff` ticket handed off after an APPROVE, a CHANGES_REQUESTED PR review from one of these logins or from an approver reopens the ticket as an approver's go does (section 8). `check-config` refuses a value that is not a list, an item that is not a GitHub login, and a login listed twice (case-insensitive). It is a trust field: a PR that changes it holds under `hold.paths` like `ship` does. Aut0 sets `human_reviewers: [olivermillard, KonstantineBiganashvili]`.
- `feeder` — an optional mapping (issue #269). `max_holders_per_path` is how many tickets in flight may hold one `Touches:` path at once, an integer of at least 1, default 2. `exclusive_paths` is a list of paths or globs, matched like `shared_paths`, that keep one holder; default none. A path in `shared_paths` never collides, even when `exclusive_paths` lists it too. `check-config` refuses a `feeder` that is not a mapping, an unknown key under it, a `max_holders_per_path` that is not an integer of at least 1 and an `exclusive_paths` item that is not a repo-relative path or glob. The poller, feeder and waiter read a bad `max_holders_per_path` as a warning and use 1. This repo sets `max_holders_per_path: 4` (issue #405) and `exclusive_paths: [model/, lib/dispatch/qa.py, lib/brief/review.py]`, so the statechart keeps one writer and the QA lane and review brief files build one ticket at a time (issue #1051). `required_checks` (issue #1025) is a list of non-empty job-name globs, such as `test (*)`, matched against the base branch's checks; default none. While one is red the feeder starts no new ticket (section 7, `intake`). This repo sets `required_checks: ["test (*)"]`.
- `qa` is an optional mapping (issue #759). It says what a project's QA lane must run: which cloud runners drive the real UI, what the lane loads, and how to boot it. The dispatcher queues `qa` jobs from it (section 4.2.1). Absent, or with `enabled: false`, a project behaves exactly as without it.

  | Key | Type | Default | Meaning |
  |---|---|---|---|
  | `qa.enabled` | boolean | required | False keeps QA off. The other keys are still checked. |
  | `qa.gate` | `report` \| `block` | `report` | `report` posts the result and never gates a ship. `block` gates the ship. |
  | `qa.visual_hold` | boolean | true | When true on `ship: merge` or `ship: handoff`, a passing primary QA run with stored screenshot or video evidence (`.png`, `.jpg`, `.jpeg`, `.webp`, `.webm`, `.mp4`) automatically holds the PR in `awaiting-ok` (`reason: visual-qa-review`) until an approver posts `/ok <sha>` or `kind=ok`. The hold belongs to the ticket, not the head: once any primary PASS stored visuals (`qa_runs.visual`), every later head stays held under either `qa.gate`, even after recycling deletes the files. An ok at an older head covers a newer one only for the same stable patch id or a clean merge from base with no hand-merged file. |
  | `qa.runners` | list of `claude-cloud`, `cursor-cloud`, `local-docker` | required when enabled | One or two runners, no repeat. The first is the primary. |
  | `qa.claude_cloud`, `qa.cursor_cloud`, `qa.local_docker` | mapping | none | One block for each listed runner, and none for an unlisted one. `environment` is a required token. `model` is an optional model hint, checked like `builder.model`. |
  | `qa.shootout` | boolean | false | True sends every run to every listed runner, for comparison. It needs two runners and `gate: report`. |
  | `qa.profile` | `full-stack` \| `supabase` \| `none` | required when enabled | The `env=` label on the QA result comment. The factory starts no service for any profile: `qa.lane.boot` starts whatever the app needs. |
  | `qa.lanes` | integer, 1 to 3 | 1 | The number of QA lanes. |
  | `qa.paths` | list of repo-relative globs | none | Matched like `hold.paths`. |
  | `qa.full_rerun_lines` | positive integer | 400 | The changed-line size at which a run covers the whole app. |
  | `qa.setup` | command | none | The cloud environment's setup script. |
  | `qa.lane.boot` | command | required when enabled | Starts the lane. |
  | `qa.lane.base_url` | `http://` or `https://` URL | required when enabled | Where the lane serves the app. |
  | `qa.lane.doctor` | list of commands | none | Health checks for a booted lane. |
  | `qa.lane.recover` | command | none | Brings a broken lane back. |
  | `qa.fixtures.load` | command | none | Loads the test data. |
  | `qa.outside` | list of setting names | none | Outside services the lane needs. Names only: an entry with `=`, `://` or whitespace is refused. |
  | `qa.secrets` | list of secret names | none | Secrets the lane needs. Names only, under the same rule. |
  | `qa.verify` | skill name | none | The verify skill a QA run uses. |
  | `qa.timeout_minutes` | integer, 5 to 120 | 60 | The most one run may take. |
  | `qa.evidence.video` | `multi-step` \| `always` \| `never` | `multi-step` | When a run records video. |
  | `qa.evidence.trace` | `on-failure` \| `always` \| `never` | `on-failure` | When a run keeps a trace. |

  `check-config` refuses an unknown key anywhere in `qa`, any value outside its row, and a `qa` that is not a mapping. The poller, feeder and waiter read a bad block as warnings plus `qa is off: its block is invalid`, and treat QA as off. `qa` is a trust section (T4H). This repo sets none.

Free-text sections after the front block:

- **Review** — who gives the verdict, what the reviewer runs.
- **Ship** — what happens on APPROVE, including any external OK or Aut0 Ready-for-Review handoff.
- **Context** — repo-specific facts that do not belong in the YAML (branch naming, CI caveats, domain skills, human reviewers).

`orch check-config` refuses a file that is missing a required field, names a same-family reviewer as required, or sets `tickets: linear` while also asking the orchestrator to create GitHub issues or labels. It warns on an unknown optional model name and does not fail the check for that alone.

Generic example (GitHub-issue repo, merge on approval):

```markdown
---
base_branch: main
tickets: github
builder:
  harness: claude
reviewer:
  harness: codex
review:
  rounds:
    low: 1
    high: 3
  verify: verify-cleffy
  # followup_from_round: 4  # optional; from this round, variants of an earlier finding become a follow-up ticket
  # auto_extra_rounds: 0  # optional; the poller grants this many extra rounds at the cap itself
  # start_before_ci: true  # optional; review starts when the ready lands, ship still needs green CI
  # pre_ready:  # optional; a check the factory runs before a builder's ready counts
  #   command: pytest -q tests/fast
  #   timeout_seconds: 300
  # block_on: any-failure  # optional; user-impact uses pstack's blocking bar and files follow-ups from round 1
  # stop_on: rounds  # optional; convergence goes on while blocking findings reach a new low, through one flat round
  # verify_unavailable: true  # optional; the verify skill may not be on the base yet, so the reviewer lists it as not run
ship: merge
# finish_line: merge  # optional; omitted, it follows ship
# rule_engine: off  # optional; on lets the rule engine rule at the cap, repeat and moved-head sites
# ci:  # optional; the bases CI runs on. A PR into another base gets no CI wait, and briefs ask for local results
#   branches: [main]
#   local_checks: [pytest]
#   required_checks: [ci-ok]  # optional; when set, only these checks decide PR CI
#   force_rerun_paths: [.github/workflows/**]  # optional; the default. A green head touching these waits for runs started after its commit; [] turns it off
# qa:  # optional; what the QA lane must run. The dispatcher queues qa jobs from it (section 4.2.1)
#   enabled: true
#   gate: report  # report posts the result; block gates the ship
#   runners: [claude-cloud, cursor-cloud]  # one or two; the first is the primary
#   shootout: true  # every run goes to both runners; needs gate: report
#   profile: full-stack  # full-stack | supabase | none
#   lanes: 1  # 1 to 3
#   paths: [src/**]
#   setup: scripts/qa/cloud-setup.sh
#   claude_cloud:
#     environment: qa-example
#   cursor_cloud:
#     environment: qa-example
#   lane:
#     boot: bash scripts/qa/boot-lane.sh
#     doctor: [bash scripts/qa/doctor.sh]
#     base_url: http://127.0.0.1:8080
#   fixtures:
#     load: node scripts/qa/load-fixtures.mjs
#   outside: [EXAMPLE_SERVICE_URL]  # setting names, never values
#   secrets: [EXAMPLE_API_KEY]  # secret names, never values
#   timeout_minutes: 60
skills:
  - verify-cleffy
---

## Review
One reviewer from a different model family than the builder gives the final verdict and runs `verify-cleffy` (UI and database checks). Low-risk changes get one round; leftover minors are batched into a follow-up issue. High-risk changes get up to three rounds; every extra round needs Max's own words.

## Ship
On APPROVE of the covered head, squash-merge with `--match-head-commit`.

## Context
PRs target `main`. Mention any repo-specific gotchas here, not in the YAML.
```

A Tracy-style file would set `ship: after:tracy-site` and describe the Site OK in **Ship**. The Aut0 draft (`tickets: linear`, `ship: handoff`, `verify: verify-aut0`, Ready for Review, Max merges) is in [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md). Until `verify-aut0` merges to Aut0 `dev` (#1305), reviewers list that check as not run.

**F1-15 migrates Cleffy and Tracy to this schema.** Today neither repo has a `factory.md`. Each still has an old-plan `## Factory` block in `AGENTS.md` (Cleffy on `dev`, lines 5–50, from PRs #77 and #81; Tracy on `main`, from line 11, from PRs #2 and #3). Those blocks contradict today's decisions (`reviewers: a+b` or `review: none`, a judge, `qa: browser:click-through` or `qa: none`, `fixer: codex-local`). F1-15 is one cleanup PR per repo (Cleffy targets `dev`, Tracy targets `main`): add a slim root `factory.md`, move the still-valid Context notes, replace the `## Factory` block with a pointer, and keep the pstack router. Do not open those PRs until that to-do is started. Still-valid Context to carry over:

- **Cleffy:** risky areas (migrations, RLS, Edge Functions under `supabase/`, and billing/Stripe); never apply migrations or change config on a hosted Supabase project from an agent session; privacy policy forbids tracking pixels; marketing surfaces use public-domain repertoire only and the primary CTA is always "Start free"; PRs target `dev`; never push to `dev` or `main` directly; `dev` → `main` is Max's merge. Name the repo's verify skill if one exists, otherwise `review.verify: none` (the old block had `verify: off`). The existing `ui-check` skill can stay in Context for UI changes. `ship: merge` applies to PRs into `dev`.
- **Tracy:** small static marketing site; a push to `main` deploys production on Vercel and other branches get previews; Tracy approves the preview, then `main` is fast-forwarded to that exact SHA (no force-push, no merge commit); work runs on the box; before ship, run lint, typecheck and build plus the "Never ship" grep in `CLAUDE.md`; copy, pricing, photo and motion rules in `CLAUDE.md` stay. `ship: after:tracy-site`. Drop `review: none`; the new review rules apply.

Fields from the old Aut0 Factory block that this schema drops on purpose: `owner_bot`, `stages`, `reviewers: a+b`, `judge` / `judge_session`, fixer lanes and cloud overflow, `tests_gate`, `small_ticket` path lists, and cloud env IDs. Those are not part of this factory. Cloud env IDs may come back later if a real run needs them; that is open.

## 7. `orch.yml` schema

`orch.yml` lives in the factory repo, not in each project. It lists which projects to poll and the dispatcher settings. It does not repeat per-repo policy.

Decided content:

```yaml
# 30 or 60: the sleep after each cycle (GitHub every cycle; Linear
# keeps its own 60-second cadence and budget).
poll_seconds: 30
# Default job timeout. A project may set job_timeout (minutes) to override.
# job_timeout: 60
linear:
  api_key_env: LINEAR_API_KEY
grok:
  webhook_url_env: FACTORY_WEBHOOK_URL
  webhook_auth_env: FACTORY_WEBHOOK_AUTH
  webhook_key_env: FACTORY_WEBHOOK_KEY
# driver: grok                      # or claude; absent means grok
# claude:                           # required when driver is claude
#   fire_url_env: FACTORY_CLAUDE_FIRE_URL
#   fire_token_env: FACTORY_CLAUDE_FIRE_TOKEN
trusted_logins:
  maxharris1: [grok-bot, claude-bot, codex-bot, cursor-bot]
# Before install, Max adds the confirmed stable Linear user ID:
# trusted_linear_users:
#   stable-user-id: [grok-bot]
projects:
  - repo: owner/name
    factory_ref: main
    # Required when this repo's tickets are in Linear:
    # linear_project_id: REPLACE_WITH_LINEAR_PROJECT_ID
    # or, for tickets in several Linear projects:
    # linear_project_ids: [PROJECT_ID_A, PROJECT_ID_B]
    # grok_bot: project-bot
    # linear_ready_for_review: false
    # linear_handoff_states: [Ready for Review, In Review]  # Linear projects; default shown (issue #749)
    # linear_rework_states: [Changes Requested]  # Linear projects; default none (issue #895)
    # ready_starts_review: false
    # driver_inbox: owner/name#123    # optional: copy each Grok wake to this issue
    # grok_webhook: true              # false only with driver_inbox
    # qa_storage: {...}               # host value in orch.local.yml; see "QA storage" below
    # devices: [pc]                   # optional; omitted means every device; see "Project devices" below
    # optional job_timeout: 60
    # Optional backlog feeder intake (issue #85). Absent: not fed.
    # intake:
    #   label: factory:ready          # GitHub projects; default shown
    #   natural_label: factory:idea   # optional GitHub rough-ticket label -> intake-clarify (E3-2)
    #   linear_state: In Progress     # Linear projects (required there)
    #   natural_linear_state: Triage  # optional Linear rough-ticket state -> intake-clarify (E3-2)
    #   trusted: [login-or-user-id]   # default: trusted_logins / trusted_linear_users keys
    #   priority_labels: [priority:p0, priority:p1]  # build order tiers (#258); default none
    #   priority_from_linear: false   # Linear projects: priority Urgent..Low as tiers 0-3
    #   critical_path_order: true     # inside a tier, the ticket that unblocks most first
    #   capacity_share: 0.5           # 0 to 1, all projects sum to at most 1 (#1050); default none
    #   base_branches:                # Linear projects: a project's base in place of factory_ref
    #     PROJECT_ID_B: feature/name
# Optional Linear webhook listener (issue #55). Absent means none, and the
# poller behaves as it did before the listener existed.
# linear_webhook:
#   bind: 127.0.0.1:8787            # IP:port; --bind overrides
#   path: /linear-webhook           # the one path served; default shown
#   secret_file: ~/.config/factory/linear-webhook.secret  # mode 600
#   reconcile_seconds: 900          # 60 to 3600; default shown
#   tunnel_alert_minutes: 30        # tunnel down longer: needs attention; default shown
# Optional job states (issue #75), whole minutes, defaults shown.
# job_states:
#   stale_minutes: 2                # no heartbeat this long: stale
#   release_claimed_minutes: 5      # claimed, never started: requeued
#   unreachable_lost_minutes: 10    # device failed every check this long: its jobs are lost
#   driver_wake_minutes: 20         # clarify wake unanswered this long: re-wake, then needs attention
# Optional (issue #107): harnesses whose jobs are refused; health expects
# no waiter for them.
# refused_harnesses: [cursor]
# Optional (issue #784): the QA worker's limits (section 4.2.2).
# qa:
#   max_cloud_lanes: 10             # open cloud QA lanes per runner, at least 1; default shown
#   shares_usage_with: {claude-cloud: claude}  # QA runner -> harness on the same account; QA waits first
# Approval credential (issue #122, docs/decisions/122-approver-credential.md)
# and one GitHub App per bot (issue #170, docs/decisions/170-four-github-apps.md).
# approver_logins: [maxharris1]     # capped-ticket go and hold ok, once enabled
#                                   # check-config warns (issue #127) when a trusted_logins key carrying a harness bot (claude-bot, codex-bot, cursor-bot) is in approver_logins or is hold.approver: that bot could lift its own cap or clear its own hold
# approver_gh_config_dir: /home/grok/.config/factory/gh-approver  # absolute, outside every harness HOME
# github_app:
#   enabled: false                  # the switch; false keeps today's trusted_logins trust
#   apps:                           # keyed by bot: grok-bot (required when enabled), claude-bot, codex-bot, cursor-bot
#     grok-bot:
#       bot_login: factory-grok[bot]  # when enabled: a trusted_logins key for [grok-bot] alone
#       app_id: 111111
#       installations: {maxharris1: 1000001}  # when enabled: every project owner
#       private_key_file: /home/box/.config/factory/apps/factory.pem  # never opened by orch
# poller_reads_app: claude-bot  # issue #1128, optional, box poller only: its gh reads run through the lib/github_app_token.py gh helper with this bot's App token (ORCH_APP_TOKEN_ROOT, default ${ORCH_STATE_DIR}/app-tokens like deploy/app-token-service.sh, ORCH_STATE_DIR defaulting to ~/.local/state/factory); writes stay on the gh login. Needs github_app.apps.<bot>; absent means every call uses the login
```

Phase 1 polls from the box, using the existing `gh` login and the Linear key
named by `linear.api_key_env`. The key name is configuration; the key value is
only read from that environment variable at request time. A missing key fails
with the variable name, never its value. `trusted_logins` maps GitHub authors
to sets of accepted `from=` bot labels. `trusted_linear_users` separately
maps immutable Linear user IDs to those sets. The expected `from=` and
`role=` are mandatory. With one shared GitHub login, the marker is a routing
label, not an identity or signature; no signing secret is added. The shipped
file records the known shared GitHub login and leaves the stable Linear ID for
Max to confirm. Max approved that GitHub map at 3:09 PM ET on November 11,
2026: "Yes, the factory may trust maxharris1 for comments on factory PRs".
That approval does not make the marker an identity. While a configured Linear
project has no trusted Linear-user map, `orch poll` refuses to start at all,
including for GitHub projects.

`factory_ref` is the trusted base branch from which the poller reads
`factory.md`; it never discovers policy through the repository's default
branch. `linear_project_id` is an immutable Linear project ID, not its
renameable display name.

One repo can take tickets from several Linear projects (issue #132):
`linear_project_ids` lists their IDs, and `linear_project_id: X` means the
same as `linear_project_ids: [X]`. A project sets one key or the other, never
both. An empty list, an ID listed twice in one project, and an ID that
another project already names are errors, so every Linear project ID maps to
exactly one repo. Intake, discovery, tracked-ticket polling and the webhook
accept a ticket in any of a repo's projects. The factory never stores which
project a ticket is in: a tracked ticket that moves between two projects of
its repo keeps its job and state, and one that moves to an unconfigured
project fails with "Linear issue is not in its configured project", as
before. An `orch.local.yml` overlay replaces a nested list whole, so an
overlay that sets `linear_project_ids` over a base `linear_project_id` is
refused as setting both.

`intake.base_branches` (issue #614) gives one Linear project of a repo its
own base branch. It maps a Linear project ID that the entry watches to a
plain branch name. A ticket in that project opens its draft PR on that
branch, is built, reviewed and updated against it, and ships to it. Every
other project of the repo keeps `factory_ref`. `factory.md` is still read
from `factory_ref`, and its `base_branch` must still equal `factory_ref`.
An unwatched ID, a branch that is not a plain name, an empty mapping, and
the key on a project with no Linear ID are errors. `check-config` names the
key an `orch.local.yml` overlay sets, never its IDs or branches. A PR whose
live base differs from its ticket's base is flagged `base-mismatch` in
needs-attention and starts no job, and a ship refuses it, until someone
retargets the PR. The factory retargets a PR only for a stacked child,
only to the branch its parent merged into, and only after GitHub reports
the parent merged (Max, 2026-11-23 4:21 PM ET, section 4.4). Any other base
change keeps `base-mismatch`. The feeder records a ticket's base until its
feed begins and keeps it from then on, through holds, retries and a lost
label, so a later config edit never moves a branch or PR it opened. The one
exception is a stacked child's retarget (section 4.4), which moves its
recorded base to the branch its parent merged into, whether the factory or
GitHub moved the PR. A base branch missing
on GitHub, or a Linear issue with no project on a repo that sets `base_branches`, holds the
ticket in `waiting-blocked` with that reason, and opens nothing.

The Grok webhook fields also contain environment-variable names, not values.
Delivery sends one JSON object containing the job fields and `logical_key`,
with the existing routine's bearer/key headers. The dispatcher never prints
or includes either webhook value in an exception.

Before install, Max must confirm that `LINEAR_API_KEY` names an existing,
Max-provisioned key on the box. This work does not create one. A read-only
Linear introspection and known-comment search must also confirm
`includeComments`, preservation of the `<!-- orch:v1 ... -->` body, and that
both the ID-only search query and direct issue query are accepted without a
complexity error. Brief and go use separate searches; the poller does not
depend on full-text `OR` semantics.

Linear's API-key limits are shared per user: 2,500 requests/hour and
3,000,000 complexity points/hour. Factory owns the named
`LINEAR_SHARE = 0.5`; the other half remains available to Max's other API
keys. Linear work runs in windows of `P = 60` seconds (`LINEAR_POLL_SECONDS`),
whatever `poll_seconds` is. One window is capped at
`floor(2500 × LINEAR_SHARE × P / 3600)` requests and
`floor(3,000,000 × LINEAR_SHARE × P / 3600)` complexity: 20 requests and
25,000 complexity per window, or at most 1,200 requests and 1,500,000
complexity per hour. With `poll_seconds: 60` every cycle opens a window, as
before. With `poll_seconds: 30` only every second cycle does: it runs the
discovery search, dirty-row reads and tracked Linear reads, and the cycle
between makes no Linear read for them (tracked Linear tickets wait for the
next Linear cycle; GitHub tickets are read every cycle). The sleeps alone put
Linear cycles at least 60 seconds apart. The window's counters reset only
when a window opens, so a direct read between Linear cycles (the fresh read
before a ship or T4/T8 write, the Ready for Review move) counts against the
same window. A 30-second poller therefore makes the same Linear calls per
hour as a 60-second one.

Brief and go each run a filtered search over configured project IDs and
workflow states other than `completed` and `canceled`. A page contains 50
hits, costs about 116 complexity, and each term is limited to two pages. The
normal one-page-per-term case uses two requests, leaves two requests for a
same-cycle handoff, and permits up to 16 direct issue reads: at most 1,200
requests and about 726,720 complexity per hour if all process headroom is
used. Every additional search page is counted against both budgets and
reduces direct reads. A page-limit or budget cutoff is recorded as a
non-error deferral, at most one aggregated row per cycle. A budget cutoff
names its path: `Linear poll budget deferred discovery (search)` for the
search and its hit reads, `Linear poll budget deferred discovery (dirty)` for
dirty rows.
Tracked reads and discovery fair-share the remaining budget, and tracked
reads rotate across cycles so a deferred ticket is served later. Search hits
already tracked are not fetched directly again, and a direct issue read is
reused throughout its cycle. HTTP 429 or GraphQL `RATELIMITED` pauses Linear
requests for `Retry-After`; T4 and T8 pre-write deferrals retry next cycle.
Each Linear cycle also reads the workflow state of every tracked Linear
ticket that is not finished (issue #749): one batched `FactoryStates`
GraphQL request per team page, filtered by issue number. That is about one
request and 250 complexity per 60-second window, counted against the same
window budget; a budget cutoff defers the rest unread. The result is stored
in the `linear_states` table of `orch.db` (state name and type, read time,
read error) for TL (section 4.2). A failed read keeps the last stored value
and is logged once per failure streak.

**GitHub budget (issue #108, #42 N4).** `gh` allows 5,000 requests an hour.
Each cycle reads the open-issue list once per GitHub project (120 an hour at
`poll_seconds: 30`); an open PR already tracked is skipped there unread, so
discovery reads only PRs that may start tracking. A tracked ticket read in a cycle costs about four
requests: its pull request and `factory.md` (both through `gh`'s 60-second
cache, so about every second cycle), its comment pages (one per 100
comments) and its CI (check runs and the commit status). An active ticket is
read every cycle, so it costs up to about 480 requests an hour at 30
seconds; a stopped one (section 4.2) is read every 300 seconds, about 48 an
hour. Ten active tickets with any reasonable number of stopped ones stay
under the limit. Comment and CI reads retry with backoff, and a rate-limit
403 or 429 backs every GitHub read off.

The dashboard's CI board (`lib/dispatch/ci_board.py`, issue #717) adds at
most 4 requests a cycle, each a single `gh api` request with no
`--paginate`. Its rows come from the check runs `ci_status` already read,
at no cost, one per check per workflow at the ticket's head. Runner names
and queue times take at most 3 `actions/runs/{id}/jobs` reads a cycle,
each run read until every started job's runner is saved. Failing tests
take at most 1 `actions/jobs/{id}/logs` read a cycle, once per failed job
attempt, as soon as that job completes. GitHub answers it with a redirect
to the log blob, which is not an API request. It passes
`--allow-escape-sequences` (gh 2.97 or later), since gh refuses a coloured
pytest log without it. A read that fails is not retried, so the job shows
its log link without test names. At about 20 runs an hour that is
about 60 to 80 requests an hour; the worst case is 480 an hour at
`poll_seconds: 30`. Recent failures are listed for 24 hours from the time
the job completed, and only at the ticket's current head: a new head, a
merge, `done`, `abandoned` or an untracked ticket clears them (issue #973).
The board is written after `merge-queue`, `verify-handoffs` and
`reconcile-jobs`, from each ticket's last read that cycle, so a head, merge
or close those phases read clears the old head's failures in the same cycle.

**State backup (issue #108, #66).** After every cycle `orch poll` backs
`orch.db` up with SQLite's online backup API to `$ORCH_DB_BACKUP`, default
`~/.local/share/factory/backup/orch.db` (beside the venv, outside the state
directory a reboot lost), written to a temp file, fsynced and renamed into
place. A backup path in the database's own directory is refused. A failed
backup is one `poll_errors` row (`backup:<ErrorClass>`) and polling goes on.
`orch restore-db` restores a missing database after `PRAGMA
integrity_check`, with its queued plans, builds, fixes and reviews held
until the poller reads their threads (section 4.2); `orch backup-db` takes
one by hand. Before any manual write to `orch.db`, run `orch db-backup
<label>` (issue #654). It copies the database the same way to
`manual/orch-<UTC stamp>-<label>.db` beside the cycle backup, then keeps
the newest 5 labelled backups plus any under 48 hours old and deletes the
rest with their `-wal` and `-shm` files. The poller prunes them the same way
once a day; a failed prune is one `poll_errors` row
(`labelled-prune:<ErrorClass>`).
The same hook keeps a weekly snapshot beside the backup, in
`weekly/orch-<Monday>.db` (issue #545): the first cycle of each week in
America/New_York takes it with the same online backup, so a running poller
has it soon after midnight Monday, and a poller down over Monday takes it
on its first later cycle that week. Snapshots dated more than four weeks
before the current Monday are deleted, and the newest is always kept. A
failed snapshot is one `poll_errors` row (`weekly-snapshot:<ErrorClass>`).
These are the `--baseline` inputs for `orch eval-report --db`.

**Linear webhook (optional, issue #55).** `linear_webhook` turns on
`orch linear-webhook serve`, a small stdlib HTTP server on `bind` (an IP
literal and port). It accepts POST on `path` only, refuses a Content-Length
over 1 MiB before reading the body, verifies `Linear-Signature` (hex
HMAC-SHA256 of the raw body under the signing secret) with a constant-time
compare, and refuses a `webhookTimestamp` more than 60 seconds from now. When
it can see the client address (the TCP peer, or the last `X-Forwarded-For`
hop when the peer is a local proxy) it must be one of Linear's published
source IPs. A signed, fresh Issue event for a configured
project of `linear_project_ids` (or one just moved out of it), or a Comment on a tracked
issue, or a Comment carrying an `orch:v1` marker on an issue a signed Issue
event last placed in a configured project (Comment payloads do not carry the
issue's project, and a marker is text anyone can type), upserts one row in
`linear_dirty(issue_id, identifier, event, received_at)` in `orch.db`; every
other signed event gets 200 and is ignored (a handoff on an issue the
listener has not seen is found by the reconcile search). At most 8 requests
are worked on at once (a further connection is closed unread) and each must
arrive in full within 10 seconds in total. It never runs handoff logic and never calls Linear. Log lines carry
the outcome, event type and issue identifier only. `secret_file` names the
signing-secret file Max saves (mode 600; a group- or world-readable file is
refused); only the listener reads it, once at startup, and the value is never
logged, printed or put in an error. `check-config` validates the keys and
does not read the file. `linear_webhook` needs at least one Linear project.

With the webhook configured, each Linear cycle (every cycle at
`poll_seconds: 60`, every second cycle at 30) reads the dirty rows and the
tickets with queued or running jobs; a GitHub-only cycle leaves the dirty
queue untouched. Dirty untracked issues are read
directly (oldest first, under the same budget) instead of searching; an
issue outside the configured projects, completed, canceled or deleted is
dropped quietly. A tracked ticket is reread in full only when it is dirty,
has an active job, or its last read is `reconcile_seconds` old; otherwise its
last read is reused and the ticket is still rebuilt each cycle, so its
GitHub PR head, CI and PR comments stay current. Dirty rows are read before
the full brief/go search, which runs at startup and then every
`reconcile_seconds` (default 900; it stays due until its pass has read every
hit it listed), so a missed webhook costs about one reconcile interval. A
dirty row is deleted only after its issue was read in that cycle and only if
no newer event replaced it; a tracked ticket the dispatcher no longer polls (merged, done or abandoned,
with nothing left to replay or settle) is not read with or without a
webhook, so its row is deleted unread; a handed-off one is still polled
(issue #108). A read that finds the issue gone drops the reused read too. If the
dirty queue cannot be read, the cycle records the error and runs as a full
cycle. With no `linear_webhook` the poller is unchanged, and the dispatcher
creates no webhook tables (the listener creates them; a webhook-mode poller
records `linear_webhook_polling`).
`orch status` and the dashboard show the last delivery, the dirty-queue
depth and a warning after more than an hour with no delivery while Linear
tickets are active, once a listener or a webhook-mode poller has run on the
database (a listener that never started shows as `never`).

The default job timeout is 60 minutes of no heartbeat or progress. A project may override it with `job_timeout` in this file (Factory decided (technical), 10:19 AM ET; 60 minutes since Nov 11). Phase 2 device inventory (Tailscale names, slot maximums, harness eligibility) lives in `machines.yml`, not here (section 13). Runner labels do not: they go in each repo's `factory.md` as `ci_runner:` (Factory decided (technical), 10:19 AM ET). Log path and Linear access details may be added as placeholders in the F1-01 skeleton; do not invent new required fields.

`grok_bot` routes stops and successful handoffs to the owning project bot. If
the webhook's `target_bot` is set, only that project bot handles the wake. If
it is `null`, Grok Bot handles the wake for the repo's project.
`linear_ready_for_review` defaults to `false` and controls only the Linear
Ready for Review move after a covered cross-family APPROVE. Aut0 enables it;
no other Linear state transition is written. The move is made only from a
state before Ready for Review (Backlog, Triage, unstarted, or started before
it), never from Ready for Review itself or a state a human moved the issue on
to (completed, canceled, or started after it). On a team with no Ready for
Review state the handoff still completes and the `done` wake reports that the
issue was not moved.
`linear_handoff_states` (issue #749) names the Linear workflow states that
mean Max took a ticket past the factory's handoff point by hand. It needs a
Linear project, and must be a non-empty list of state names; the default is
`[Ready for Review, In Review]`. A ticket the factory is still working that
Max moves to one of them is `handed-off-externally` until Linear moves it
again (TL, section 4.2). The factory never writes these states, except the
Ready for Review move above, whose target is the first name in this list.
`linear_rework_states` (issue #895) names the Linear states a reviewer uses
to send an issue back for rework, such as `Changes Requested`. It needs a
Linear project, must be a list of state names, and may not share a name
with `linear_handoff_states`; the default is none. The Ready for Review move
also moves an issue in one of these states, wherever it sits in the team's
order.
`intake` (issue #85) turns on the backlog feeder for a project (section 4).
A GitHub project names `label` (default `factory:ready`); a Linear project
must name `linear_state` and may not name a label. An optional
`natural_label` (GitHub projects, convention `factory:idea`, must differ from
`label`) or `natural_linear_state` (Linear projects, e.g. `Backlog` or `Triage`,
must differ from `linear_state`) enables natural D31 clarifying intake (E3-2):
a rough issue carrying that signal from a trusted login/user is never refused
under `refused-intake`. On GitHub the feeder opens its draft PR on
`factory/issue-<n>` labelled `orch:state/intake` (on Linear it writes no
GitHub label), and enqueues one deduplicated `intake-clarify` orchestrator wake
naming that PR or Linear ticket. A trusted orchestrator `questions` handoff
starts tracking a labelled PR, like a brief or go, so a D31 product question
holds it at `waiting-max` before any brief exists, while `label` / `linear_state` keeps enforcing the strict
`#204` fast-path (an issue carrying both labels goes straight to strict intake).
`lib/natural_intake.py` (`NaturalIntakeSession`) enforces D31 discipline:
`observable` and `default-able` questions record decisions without pausing, only
`product` questions enter `waiting-max` one call at a time, and promotion posts
the structured brief (`Goal`, `Acceptance criteria`, `Likely files`, optional
`Out of scope`, `Risk`, `Done-evidence`) plus `kind=go`. `trusted` lists the
GitHub logins or Linear user IDs who may apply the signal; it defaults to
the keys of `trusted_logins` or `trusted_linear_users`. The feeder reads who
applied it (the actor of the latest `labeled` event, or of the latest move
to the state; every page of the Linear intake state is read) and ignores
anyone else. On a retry it reuses only the open PR on the ticket's branch
(a recorded PR closed or merged meanwhile ends the feed with nothing posted),
and only a brief or go posted by an author orch.yml trusts as `grok-bot`. It feeds a ticket for harness h only
while the jobs queued for h, plus tickets it fed for h in the last 10
minutes whose job is not queued yet, are fewer than the free slots on enabled devices that list h,
so the queue never floods. The queued jobs counted are those of every harness
listed on a device that lists h, not only h's own (issue #1050), because a
queued review or fix for another harness needs a slot on the same devices; a ticket whose feed failed midway resumes first
under the same bound. It feeds in build order (issue #258). First the
priority tier: `priority_labels` is an ordered list of label names, a
ticket's tier is the index of the first one it carries (case-insensitive),
and with `priority_from_linear: true` (Linear projects only; `check-config`
refuses it elsewhere) a ticket with no listed label takes Linear priority
1-4 as tier 0-3. A ticket that is urgent (an `urgent` label or Linear
priority Urgent) and has no tier from either key is tier 0; an explicit tier
wins. The rank uses the effective tier (issue #1050, decision
`docs/decisions/1050-global-rank-v2.md`): the best tier among the ticket's own
and every candidate it unblocks through `Blocked by` or `Depends on`, directly
or transitively, from the same gate lines, so a blocker of a p0 ticket ranks
as p0 (with `critical_path_order: false` too). Every candidate the poll reads
passes its tier on, a fed or failed one included, so a `Blocked by` line added
after a ticket was fed still promotes its blocker. Any other ticket with no tier
sorts after every tier, so a project with neither key orders as before.
Inside a tier: urgent tickets (an
`urgent` label or Linear priority Urgent), then `bug`, then the ticket that
unblocks the most open intake tickets (`critical_path_order`, default
`true`: those whose `Blocked by` names it or its PR, the unstarted ones in
its repo that share a `Touches:` path with it outside `shared_paths`, and
every ticket blocked by one of those, transitively; counted from the gate
lines and feeder rows the poll already read, with no extra tracker call),
then the oldest. It refreshes the claim order of tickets already fed each
poll with the same effective tier and count, and the queue claims in that
order with one more key after the tier: a finishing job (`review`, `fix`,
`update-from-main` or `qa`, all on a ticket already past intake) goes before a
starting one (`plan` or `build`) of the same tier, and so before any starting
job of a worse tier; then urgent, a resumed paused step, bug, unblocks and age
as before. A project may set `intake.capacity_share`, a fraction from 0 to 1
(the shares of all projects sum to at most 1). While such a project holds
fewer in-flight tickets (a queued or running harness job, or fed in the last
10 minutes with no job yet) than its share of the schedulable slots of its
builder harness, the feeder feeds that project's best eligible ticket before
any other project's. With no share set the order is unchanged. `orch status` and the
dashboard feeder block and queue rail show a ticket's tier as `tier N`, or
`tier 0 (own 1)` when the effective tier is better than its own. A ticket not fed yet is
gated by its own lines (issue #156): every `Blocked by` ref (and, on Linear,
every blocks relation) must be done (a PR merged; an issue closed completed or
with a merged linked PR; a Linear issue completed), fewer than the
project's `feeder.max_holders_per_path` tickets in flight in the same repo
(default 2, issue #269) may hold each of its `Touches:` paths (a path
matching the project's `shared_paths` never counts), and none may share a
`Conflicts with` edge with it (across repos too), the earlier
tickets in feed order keeping the spots. The limit counts holders on both
sides of a collision: a ticket on `lib/y.py` waits while `lib/` and
`lib/x.py` already have two holders between them, so a held directory
never goes over the limit. A path matching `feeder.exclusive_paths` and a
`Conflicts with` edge keep one holder, and so do two directory declarations
whose overlap holds an exclusive path: with `exclusive_paths: [lib/model/]`,
two `Touches: lib/` tickets keep one holder. The reason names every holder that
fills the limit, `waiting on file lib/x.py held by #1, #2` (one holder reads
`held by #1`, as before). A ticket fed onto a path others hold logs
`feeder: owner/app#3 shares lib/x.py with #1`, one line per extra holder,
and the serial merge queue plus the existing base update resolve the
overlap at merge. A ticket in flight whose round is `capped`
(`ticket_state.workflow_state`, read-only; not one marked stuck) holds only
its `Conflicts with` edges while it waits for a go, so a ticket waiting on
one of its paths is fed on the next poll (issue #270). That holds while the
feeder retries its own row too (`error` or `feeding`, as after a go whose
response was lost). When a go resumes the
round, it holds its paths again from the next poll; a ticket fed on a shared
path meanwhile keeps running, and the PR that merges second takes the
existing base update. The poller log says `feeder: released locks of
<repo>#<n> (capped)` and `feeder: re-held locks of <repo>#<n>`, once each
per change. Stop the line (issue #1025): for a project with
`feeder.required_checks`, a ticket whose feed has not begun (no branch
recorded yet, whatever its state, a failed first attempt included) also
waits while a required check is red on the latest completed push run of
its base, or that read failed, unless it is labelled `factory:main-fix`; the reason is
`main is red at <sha>: <checks>`. One read per base per poll, none for a
project without the key. A begun feed goes on. The first red read of a
streak files one main-fix issue (issue #1061), labelled with the intake
label and `factory:main-fix`, `Risk: high`, carrying the red checks, their
failing tests and their log tails cut to fit the 20,000-character body
limit; the same poll feeds it as `building`. A `feeder_main_fix` row per
streak and a marker line in the issue body keep it to one issue across
crashes and two feeders. The row stores the title and body rendered from
the streak's first red read, so a retry posts that head's logs. A feeder
posts or retires a filing row only while it holds the row's claim, which a
failed post releases and a crash leaves to lapse after 15 minutes. The claim
is stamped when the row is written, after the logs are read, and each claim
gets its own token. Right before the POST the holder renews it with a
compare-and-swap on that token and an unexpired lease, and posts nothing if
that fails. After a POST the feeder lists the issues carrying the marker,
keeps the lowest, closes any other as its duplicate and records the kept one
in the row, which covers a POST still in flight when its lease ran out. A green
read ends the streak; an issue closed while main is still red starts a new
one. While the issue is open, each later red head adds one comment to it
carrying that head's red checks, failing tests and log tails, cut to the same
limit. A head marker in the comment and the row's claim keep it to one comment
per head, and a crash after the post finds the marker and posts nothing more.
A head whose log read fails posts nothing that poll and is retried on the
next, and a feeder clears the row's claim only while it still holds it.
The streak's first head gets no comment. When the green read comes and no feed
of the issue has begun (no branch recorded and not feeding or fed), the feeder
moves the row to `closing` in the same write that checks no feed has begun,
then closes the issue with one comment saying the base is green, kept to one by
a close marker, so a crash between the comment and the close posts nothing more
on the retry. A `closing` row is closed on every later poll until the close
lands, then ends as `closed-unfed`. A feed starts only in a write that finds
no `closing` or `closed-unfed` row for its issue, so a feed and a close of one
issue never both begin. No write moves a row out of `closing` except to
`closed-unfed`, and none moves it out of `closed-unfed`, so a stale retire or a
late filer cannot clear that barrier. A fed issue stays open and only its row ends. While
the issue's state cannot be read, the green read keeps the row and the next
poll tries again. Split parents (issue #1260): each poll the feeder reads
the issues closed in each `tickets: github` intake repo since a per-repo
cursor (`feeder_split_cursor`; with none it reads from the last poll less
120 seconds, and a first poll reads nothing, so parents closed before are
never read). A part
closed completed whose body has an unfenced `Split from #<parent>` line
triggers its parent. So does a part whose ticket turns `merged` in orch
while its issue stays open (a stacked PR merged into a non-default base):
the feeder reads each newly merged issue's body once and marks its row
`split_noted`. The schema upgrade that adds `split_noted` marks every row
already `merged` then, so merges from before the upgrade are never read, and
a poll writes nothing to start its cursor. A triggered parent looks up the full sibling set: every issue
in the repo whose body says `Split from #<parent>`, the auto-split parts and
any later follow-up alike, found by issue search or by the parent's timeline
cross-references. The search index can lag a new or changed issue, and the
timeline cannot omit an issue that mentions the parent, so an open follow-up
the index has not caught still keeps the parent open; the timeline's copy of
an issue wins over the search's. A part's PR says only `Fixes #<part>`; the
parent is never in it. Once every sibling is closed completed or its ticket
is `merged` in orch, the feeder posts one comment on the parent that all
parts have merged (kept to one by a marker), removes the intake label and
`orch:state/abandoned` (a label already gone counts as removed), and closes
it as completed, last, so a failed step leaves it open. An open or
`not_planned` sibling keeps the parent open. A parent already closed gets no
write. A parent whose check did not close it, or failed, stays in
`feeder_split_unsettled` and is checked again every 120 seconds until it is
closed, by the feeder or a person, so a stale read is never a permanent miss;
the 120 seconds keep the sibling search under GitHub's 30 searches a minute,
and a close the cursor overlap reads again waits for that recheck. The cursor
moves to the poll start less 120 seconds when the poll read a close, checked
a parent or noted a merged part, and is not written otherwise; the overlap is
safe because each step converges. A ticket that waits is
`waiting-blocked` with its reason, takes no room and is re-checked every poll; a blocker cycle, a blocker closed without finishing and a blocker that
does not exist are flagged needs-attention (`blocker-cycle`,
`blocker-closed`, `blocker-missing`). An open issue in a tracked repo that a
candidate names in `Blocked by` or `Depends on` but that is not itself a
candidate (an operator ticket with no intake label) raises one
needs-attention flag per blocker, `critical-path-blocker` with the detail
`gates N candidates, best tier T`. A fed or failed candidate still counts.
The flag clears when a poll reads the blocker closed or no candidate names
it; a failed status read or a failed intake read keeps it. `orch status`
lists them under `Critical-path blockers`, and the feeder's `idle-blocked-ready`
flags, each a blocked ticket with its open blockers (`waiting on #18`), under
`Idle-blocked-ready`; the dashboard's Needs attention lists both by their reason.
`orch status` and the dashboard show
the feeder's last poll, even an empty one: eligible, fed, waiting for
capacity and waiting on blockers or files. With no `intake` anywhere the
poller runs no feeder.

**Dashboard snapshot fields (issue #1751).** Each item in status.json's
`feeder.items` carries `title`, the feeder's recorded title redacted and cut to
120 characters. Each `tickets` row carries `title` too, from the feeder row
with the same repo, compared without case, and the same issue: the row's
recorded source without its `#`, else its ticket id. The lookup reads every
feeder row, not only those seen at the last poll, so a merged ticket keeps its
title. A ticket with no feeder row, or a database without the feeder's table,
has a null `title`. No page shows it yet.

Each `feeder.items` item in a waiting state (`waiting-blocked` or
`waiting-capacity`) also carries `blocked_by` (issue #1757). It is a list of
`{kind, ref, path}`, read from the item's stored waiting reason before the
reason is cut. `kind` is `ticket` or `file`. `ref` is a full ref. A `#N`
label takes the item's repo, so `#12` reads as `owner/repo#12`. `path` is the
held file for a `file` entry and null for a `ticket` entry. Three reason
forms are read:

- `waiting on <labels>` gives one `ticket` entry per label. A bracket note
  after a label, such as `(not found)`, is dropped.
- `waiting on file <path> held by <labels>` gives one `file` entry per
  holder, each with `path` set.
- `waiting on a blocker cycle: A -> B -> A` gives one `ticket` entry per
  ticket on the loop, in loop order, without the item itself.

Any other reason, a null one or one that does not match a form whole, gives
an empty list. Other items have no `blocked_by` key. No page shows it yet.

`ready_starts_review` defaults to `false`. When `true`, a trusted `ready` from
`factory.md`'s builder (`from=<builder>-bot role=builder`, by a
`trusted_logins` author) whose head names the PR head starts tracking an
open PR with no Grok `brief` or `go`, and starts the first review even with
no build job, for a project whose PRs are built outside the queue (the
factory repo itself). Such a PR needs no `orch:state/` label to be
discovered: an open PR with a parseable `kind=ready` comment is a candidate,
the trust and head rules above decide, and the poller writes the label once
it tracks the PR (issue #59). Only that trusted `ready` admits an unlabelled
PR: a Grok `brief`, `go` or `questions` on it starts nothing until the PR is labelled. With the flag off, only a trusted Grok `brief`,
`go` or `questions` on a labelled PR starts tracking.

`driver_inbox` (optional, issue #737) names one GitHub issue as
`owner/name#<n>`. Its repo must be a configured project. With it set, each
Grok wake for the project's tickets is also posted on that issue as one
comment: the wake kind, repo, ticket, PR link, cause link and detail. A wake
from another repo than the inbox's carries IDs and links only, never its
detail text, and a Linear link loses its title slug; a same-repo detail is
redacted. A comment is posted once per
wake job, across restarts. The post runs after Grok delivery, at most 10 per
poll; a failed post stops that poll's posts, is recorded as a
`driver-inbox:` poll error and is retried on the next poll, and never holds
up a Grok wake. `grok_webhook` defaults to `true`. `false` (allowed only
with `driver_inbox`) finishes each wake with an `inbox:` receipt and sends
nothing to Grok's webhook. The top-level `grok` block is needed only while a
project keeps `grok_webhook` on.

`driver` (optional, issue #760) names the agent that receives wakes. It is
`grok` or `claude`. `grok` is the default and means the same as no `driver`
key. With `claude`, a top-level `claude:` block is required. It names two
environment variables, `fire_url_env` and `fire_token_env`, and never holds
their values. A `claude` wake POSTs the scheduled task's API-trigger fire URL
with the token as a Bearer credential. The body is `{"text": ...}`, where
`text` is the same JSON body a Grok wake sends, as a string. A wake goes to
exactly one driver. There is no fan-out, and with `claude` nothing goes to
Grok's webhook. A failed fire is recorded as a `grok-delivery:` poll error and
retried on the next poll, like a failed Grok POST. That includes HTTP 429 from
the routine limits of 30 fires per hour per task and 100 per hour per account.
`grok_webhook: false` with `driver_inbox` keeps its meaning under either
driver. Heal and deploy escalations still use the `grok:` webhook.

Setting `driver: pull` (E3-1) decouples orchestration from external webhooks
altogether: the poller writes each wake job directly into `driver_inbox`
(one row per job, with `pull_state = 'queued'`) and requires neither a
`grok:` nor `claude:` block. A row a webhook driver left unposted becomes
claimable when the driver changes to `pull`, and a backstop re-wake is a new
job sharing the first wake's `logical_key`, so it is claimable too. Any AI orchestrator (Claude, Codex,
Gemini, Grok, or Cursor) blocks at zero idle token cost with
`orch wait orchestrator`, acknowledges and extends its lease with
`orch orchestrator ack` / `heartbeat`, and finishes with
`orch orchestrator finish` (adding each attempt's token usage and USD
spend, released attempts included, to `job_telemetry` under
`bot = 'orchestrator'`). Expired leases are reclaimed
automatically back to `'queued'`. The vendor-neutral skill lives at
`skills/factory/orchestrator/SKILL.md` (pinned in `skills/skills.lock`).
`deploy/orch-orchestrator.service` runs `orch wait orchestrator --autostart`,
which hands each claimed wake to the harness argv in
`~/.config/factory/waiter-orchestrator.yml`
(`config/orchestrator-runner.example.yml`), renews the lease while it runs,
and finishes the wake on exit 0 or releases it for retry otherwise, unless the
harness finished it itself. Stopping the runner ends its harness and releases
the wake.

### Project devices

`projects[].devices` (optional, issue #1171) lists the machines.yml device
names a project's jobs may run on, for example `devices: [pc]`. Omitted
means every device, as before the key existed. `orch check-config` checks it
in two steps:

- Shape, wherever orch.yml loads. The value must be a non-empty list of
  non-empty strings. Any other value (a bare string, `[]`, a number, an
  empty string) is an error, and the file does not load. Duplicate names
  count once.
- Names, only when check-config also checks machines.yml (`--machines`, or
  neither `--orch` nor `--machines`). A name machines.yml does not list is an
  error. A name whose device has `enabled: false` is a warning. Names match
  exactly, case included.

Placement honours the key (issue #1172). Every harness job of a pinned
project, whatever its action, is placed only on a listed device: the claim
picks the least-loaded device among the listed ones, by the same rule as for
any job, and never falls back to an unlisted one. When no listed device has a
free slot for the job's harness, the job stays queued and the claim moves on
to the next job in the global rank, so a waiting pinned job never holds back
other projects' jobs. While it waits, its queue wait restarts on each poll,
as for a busy bot, so the dispatcher does not time it out. That holds while
some listed device lists its harness, even one that is disabled, draining or
has a placeholder: the job waits until that device takes work again. A pin
whose devices all lack the harness never places the job, and the job times
out as a job with no eligible device does. Repo names match case-blind.

A pinned project's `qa` job (recipient `qa`) runs its lanes on the cloud
runner and also holds a slot on a listed device. `orch qa-worker` takes the
slot (a row in `qa_device_slots`, on a device free for some harness) in the
transaction that moves the job to running, so no harness claim can take
that slot in between. The slot counts with the device slots while the job
runs and is free once the job leaves running, with no release. While no
listed device has a free slot, the worker leaves the job queued and restarts
its queue wait on each tick, as for the lane cap, so the job waits and is
never timed out for it. An unpinned project's `qa` job holds no slot and is
claimed as before.

`orch wait`, `orch poll` and `orch qa-worker` each read orch.yml (their
`--orch`, else the checkout's `orch.yml`) with its overlay on each claim or
poll, so an edit to `devices` takes effect at the next claim, and the
dispatcher's timeout check uses the same pins as placement, with no restart.
A missing orch.yml pins nothing. An orch.yml that fails to load keeps the
last map that loaded, and a waiter or QA worker whose orch.yml has never
loaded claims nothing, so a broken file never drops a pin. Projects without
`devices` are placed exactly as before.

## 8. Review and merge rules

- **One reviewer**, from a **different model family** than the builder, gives the **final factory verdict**.
- That reviewer checks code and logic and **never boots or drives the app**: `review.verify` is `none` for the reviewer, and the QA lane owns every live app check (issue #1023). The dispatcher names one review mode in the brief, with its reason (issue #1036). A `full` review runs interrogate and blast-radius. A `fix-check`, round 2 on under `review.block_on: user-impact`, runs neither. They may run code in a throwaway copy. They block only on a demonstrated failure.
- There is no second factory reviewer and no factory Judge. Aut0 Judge, if it still runs, is Oliver's flow after handoff.
- **Risk class**, assigned at intake:
  - `low` — docs, cleanup, monitoring. One review round. Leftover minors are batched into a follow-up ticket (a GitHub issue, or a Linear ticket on Aut0).
  - `high` — ship, merge, sign-off, credential, or isolation code. Up to three rounds. Every extra round needs Max's own words, except the first `review.auto_extra_rounds` (issue #263), or, under `review.stop_on: convergence`, each round `converge()` lets continue (issues #1110, #1112).
  - An extra round is recorded as `cap_extra` on the ticket. Each of these adds one: a trusted Grok go or an approver `/go` on a `capped` ticket, a trusted Grok go on a `handed-off` ticket at the cap (issue #118), an approver go that releases a repeat stop at the cap (issue #189), an approver's `state=building` go that releases an `unsat=` REVISE at the cap (issue #611), and a poller auto-grant at the cap while `cap_extra` is below factory.md `review.auto_extra_rounds` (issue #263). Nothing else raises the cap. A go that names `Overrule the finding` raises none: it re-reviews the head at the stopped round, with `review_round` set one below it, so that round is not spent (issues #1328, #1420). The poller never auto-grants on BLOCKED, a repeat stop or a stuck ticket, and an `unsat=` or repeat REVISE parks at `waiting-max` before the cap is checked (issues #190, #189). A ready after the cap with no recorded extra round queues nothing (issue #105).
  - If the class is unclear, ask Max. Do not invent a third class.
- Gate retries (CI red, then fix) do **not** count as review rounds. Three CI-red cycles in a row mark the ticket `stuck`.
- An unmet criterion does not cap a ticket by itself. A REVISE that blocks again on an earlier round's rule is the repeat stop that T3 (section 4.2) describes.
- **Follow-up findings (`review.followup_from_round`, issue #259).** From that round on, the reviewer brief adds a third finding tag, `[follow-up]`: a variant of a rule an earlier round already raised, a finding in code the PR did not change in the last round, or an edge case outside the acceptance criteria. Each finding names the rule it breaks. Variants of an already-raised rule are follow-ups, not blockers; a real new failure still blocks at any round. A verdict whose only findings are `[follow-up]` or `[minor]` is `APPROVE` with `ac=met`, and builders do not fix `[follow-up]` findings. Before that round, or with the key absent, nothing changes. When a trusted verdict that T3 or T4 accepts lists `[follow-up]` items from that round on, or from round 1 under `review.block_on: user-impact` (on T4, only an APPROVE that reaches the ship step), the poller parks them on one GitHub issue per PR (issue #492). The PR's first such verdict files the issue with no labels: title `Follow-ups from #<pr> r<round>`, a link to the verdict, `Blocked by: #<pr>`, the intake template lines (`Plan first: no`, `Depends on: #<pr>`, `Risk:` with the ticket's risk, `Conflicts with: none`, and `Touches:` with the files the findings cite), one acceptance criterion per finding, and each finding quoted verbatim (a `> ` prefix, so no line of a finding is a feeder gate line). The issue waits outside the queue: adding the intake label later makes it a ticket the feeder accepts. A later verdict adds its findings as a comment on the PR's newest follow-up issue while that issue is open and lacks the intake label; otherwise it files a new issue the same way. The poller then posts one PR comment per verdict linking the issue, and the `done` wake names the PR's newest follow-up issue as `followup_issue`. While a filing is still pending, the `done` wake waits for it, so a failed filing delays the wake until a later poll parks it. Each write carries a hidden marker keyed on the verdict comment id and is checked against the repo's issues, the issue's comments or the PR's comments first, and the choice between adding to an issue and filing a new one is stored before either write, so repeated polls and a restart write once. A failed filing is retried on the next poll and never blocks a ship or a fix.
- **Review before CI (`review.start_before_ci`, issue #262).** With the key true, the review starts when a trusted builder `ready` lands, without waiting for CI on that head. The reviewer reads CI if it has finished and does not block or REVISE on its status alone. Ship still needs a covered APPROVE plus green CI on that head. A red result at verdict time is a gate retry, not a review round. An APPROVE on red does not ship. It queues the CI fix, whose ready the next rule handles. A REVISE on red queues one fix job that carries both the findings and the CI log. A REVISE with CI still pending waits for the result. Three CI-red cycles in a row still mark the ticket `stuck` (`ci-red-3`), and each head counts once as before. With the key absent or false, nothing changes.
- **A `ready` at an approved head (issues #108, #130, #493).** On a `handed-off` or `merge-queue` ticket, a ready at the shipped or approved commit is `ready-already-shipped` and changes nothing. A ready there at any other commit re-enters review as T2 describes, even when its stable patch id equals the approved head's. Only the CI-fix path skips the review of an equal patch. With `review.start_before_ci`, after an APPROVE on red CI (T4's `approve-ci-red-fix`), the CI fix's ready at a head that APPROVE covers (same commit, or equal stable patch id) queues no review and moves neither `review_round` nor `cap_extra`. With CI pending there it waits (`approved-ci-pending`); green ships the APPROVE as T4 does (`approval-covers:<ship outcome>`); red takes T2's red path, so three reds in a row still mark the ticket `stuck`. If a hold parks it at `awaiting-ok`, each poll rechecks it as T4 rechecks a held APPROVE, at the current PR head: a dirty or behind PR gets a merge-only base update before any ship, and CI that is pending or red keeps it waiting. A held CI fix's ready at a covered head is `held-ci-fix-ready` and waits for green CI there (T4H). A ready at a head whose patch differs is reviewed again at the same round.
- **Blocking bar (`review.block_on`, issue #490).** With `user-impact`, the round-1 review brief quotes pstack's `autopilot-full.md` step 4 and says: REVISE only for an unmet acceptance criterion, a failed gate (a test, check or build that fails on this head), a bug a user or the factory would hit in normal operation on a path this PR changed, or a shipped doc this PR made wrong. Every other finding is `[follow-up]`, and `[minor]` is not used. A problem the base already has does not block unless the PR copies it or newly reaches it. A `[blocking]` finding still needs a run the reviewer saw fail. The poller files a trusted verdict's `[follow-up]` findings from round 1, as the follow-up findings rule above describes. From round 2, the brief names the mode `fix-check`: say whether each earlier finding and unmet criterion is closed, rerun the gates on this head (the tests for the files the fix touched, and CI), read the fix delta for a bug the fix introduced, and do not boot the app or run interrogate or blast-radius. `ac=` and `verdict=` keep their meanings. With `followup_from_round` absent, a later blocker that breaks an earlier blocker's rule still sets `repeat=`. With `any-failure` or the key absent, nothing changes. `check-config` refuses `user-impact` with `tickets: linear`, which has no follow-up filer.
- **Ship is pinned to the covered head.** `ship: merge` first marks a draft PR ready (GitHub refuses to merge a draft), then uses `gh pr merge --squash --match-head-commit <sha>`. If the PR head has moved, the approval carries only when `git patch-id --stable` is equal; otherwise the dispatcher queues a re-review. The patch id is `git patch-id --stable` of the PR's three-dot `base...head` diff, read from GitHub's compare API, so an old head and a rebased head each diff against their own fork point (issue #127). An APPROVE may name its head by a 7 to 39 character prefix, as the handoff parser allows; the patch id is then read for the one registered review head of the ticket that the prefix names, and a prefix naming none or several re-reviews. Any failure to compute it (a gh error, an empty diff, a diff naming a binary file, whose content GitHub's diff omits, or a git failure) re-reviews. A merge that fails with a retryable error (not yet mergeable, a GitHub 5xx, a timeout, including on the merged-state read before the merge, a mark-ready that did not land) is re-driven once on a later poll, after the same checks as the handoff re-drive and a check that the PR is not already merged; any other failure, or a failed re-drive, flags the ticket needs-attention (issue #83).
- **Human hold (`hold:`, `ship: merge` or `ship: handoff`).** A PR that carries `hold.label`, or whose diff against base touches a `hold.paths` glob, waits in `orch:state/awaiting-ok` after a covered APPROVE with green CI. Auto-hold is checked again at every new head. It ships (merge, ready-mark or merge queue) only after a trusted `<!-- orch:v1 kind=ok head=<sha> -->` from `hold.approver` whose head covers the current head by the rule above, or, on a label-only hold, after the approver removes the label (a removal by anyone else keeps the hold). The approver may post `/ok <sha>` instead (section 5). Grok Bot may post that `ok` only when it quotes Max's own words for that PR and head. An `ok` from anyone else is refused and wakes Grok Bot once. A ship re-drive (issue #83) is held the same way: it waits while the hold applies at its head.
- `ship: handoff` (Aut0): on APPROVE, mark the linked PR ready. The
  per-project `linear_ready_for_review` flag alone controls the Linear Ready
  for Review move; it defaults off and Aut0 enables it. Never merge, request
  `maxharris1` as a reviewer, or make any other Linear state change. With
  `finish_line: merge` (this repo, issue #130) the merge queue merges the PR
  after the handoff instead.
- `ship: after:<approver>`: wait for `ok head=<sha>` on the previewed SHA, or `decline` (fix; third decline is `stuck`).
- **Merge queue (`finish_line: merge`, issue #130).** An approved PR waits in `merge-queue` and is merged only by TQ, under the same pin: the APPROVE must cover the current head (same commit or equal patch-id), CI on that head is green and GitHub says it is mergeable. An update from base keeps the APPROVE only when the poller finds it trivial: a two-parent merge of the approved head and a commit on base, every path but the conflicted ones exactly git's own merge, and every conflict a text content conflict whose resolved content is git's merged text with each hunk replaced by exactly its ours or exactly its theirs side, or, in a file matching `factory.md`'s `shared_paths` (issue #261), by both sides, ours then theirs or theirs then ours, byte for byte. The carried approval then names the new head, keeps its queue place, and is noted as `approval-carried:<old>-><new>`. Any other update, or any doubt, clears the approval: a cross-family re-review of the new head runs at the approved round, and ship waits for a new APPROVE. `after:` repos still need the approver's `ok`, and `hold:` still applies on `ship: merge`.
- **No ship into a parent (issue #1447).** A `ship: merge` project never merges a stacked child while its base is its parent's branch. A `ship: handoff` stacked child is handed off only after its retarget to the default branch and green GitHub CI there. Section 4.4 has the lifecycle.
- **Stacked re-review and approval carry (issue #1447).** Review of a stacked child covers only its own diff, `git diff <base>...<head>`, and a parent push never queues a child review. After the retarget rebase, the approval carries with no review when the child's stable patch id is unchanged, CI is green and no file in its diff overlaps the parent's final delta. Otherwise one scoped review runs over `git range-diff <old-base>..<old-head> <new-base>..<new-head>`, the child's own commits only, and it spends no round. Section 4.4 has the full rule.
- Another agent's approval is never treated as Max's.
- **QA gate (`qa.gate: block`, issue #765).** Only a project whose `factory.md` has `qa.enabled: true` and `qa.gate: block` gates on QA. Under `gate: report`, or with QA off, nothing here reads anything and every outcome is as before. A round is the pair (review, QA) at one head. The dispatcher acts when both are in, or when the review alone already blocks the ticket. A verdict that waits stays unhandled and is read again on the next poll, so whichever result lands second decides. The pure `decide_gate` in `lib/dispatch/qa.py` holds the table, over the newest primary `qa_runs` row at the head (section 4.2.1):

  | Review \ QA | PASS, carried PASS, or `qa-not-required` | FAIL, cause `product` (a carried FAIL too) | FAIL, cause `drift` | Environment failure (`BLOCKED`, or a failed or cancelled job) | Still running | No row |
  |---|---|---|---|---|---|---|
  | APPROVE | Ship, once CI is green | Spend the round: queue one fix with the QA findings and the evidence link | Park for Max and wake `qa-skill-drift`; no round, no fix | Retry QA once at the head, then park | Wait (`approve-qa-running`) | Decide QA for the head, then wait (`approve-qa-pending`) |
  | REVISE | Queue one fix with the review findings | Queue one fix with both sets of findings | Queue one fix with the review findings, and wake `qa-skill-drift` | Queue one fix with the review findings | Wait (`revise-qa-running`) until `qa.timeout_minutes` after the verdict, then as PASS | As PASS |
  | BLOCKED | Blocked, as today | Blocked | Blocked | Blocked | Blocked, and the open QA runs are cancelled (reason `blocked`) | Blocked |

  T4's ship guard checks QA after CI and coverage and before the hold, in `_ship_approval`: T4, a held APPROVE, and T2's covered CI-fix ready. The merge queue checks it again before every merge (`_queue_head_wait_reason`), because a carried approval names a new head: with no row at that head it decides QA for it (a PASS at an equal patch-id carries), and it merges only once a covering result is recorded. A red CI still takes the CI-fix path first. A QA FAIL on an APPROVE spends the round exactly as a REVISE does, through the same `_record_revise`: the same cap, `capped-review`, auto-extra rule and dedupe, with the APPROVE as the source. The fix job's `instruction` links the QA report, and its detail adds `qa_findings` (`link`, `evidence_link`, and the `failed` scenario ids). A REVISE with a QA FAIL keeps the verdict as its `instruction` and adds the same `qa_findings`, so the fix brief quotes both. QA findings take part in the repeat block: a failed scenario id `qa-<n>` joins the round's blocking ids, read back from that round's fix job, and the same id blocking again in the next round takes the repeat-block path (`waiting-max-repeat`). The `failed` ids are only the report's `Failed` rows, never its `Drift` rows. A drift failure is not a product bug, so it never spends a round and never asks the builder for a product-code fix. An APPROVE with a `cause=drift` FAIL (`MaintainSkill`) parks the ticket at `waiting-max` with `paused_action` `qa` on the same path as the environment park below, and queues one `qa-skill-drift` job for Grok Bot, keyed on the QA comment, naming the verify skill, the drift lines, the evidence link and the report link, and asking for a `maintain-verification-skill` run on the base branch; the APPROVE then waits (`waiting-max-qa`). A mixed report is `cause=product`: it takes the fix path above with only the product ids, and the same `qa-skill-drift` wake also fires once for it. A REVISE whose QA report has `[drift]` lines wakes it too. An environment failure never spends a round. A `BLOCKED` QA result is one, a lane's failed boot or doctor included, so it never takes the QA FAIL fix path above and adds no `qa_findings`. The first at a head sets that row `cancelled` with reason `env-retry` and queues one more `qa` job at the head, with `attempt` raised by one. The second parks the ticket at `waiting-max` with `paused_action` `qa` and queues one `qa-env-failed` job for Grok Bot (recipient `grok`); the APPROVE then waits (`waiting-max-qa`). Under `block` the `qa-failed` wake (section 4.2.1) is not queued, because the fix replaces it.

The builder brief (`lib/brief/`) names the router, `skills/factory/factory-builder/SKILL.md`, and the pstack files it routes to, by absolute path in the deployed factory checkout, with one helper model line per pstack role. The router picks the playbook that fits the ticket (feature; bug fix, repro first; refactoring). A plan job starts with an architect scaffold and puts the criterion-to-work map in its `plan` handoff, never in a repo file. A build or fix job tests first, runs only the tests for the files it touched plus a short smoke set in the foreground, brings the base in, pushes, and posts `ready`; CI after `ready` is the full-suite gate, and the job never runs, polls or waits on the whole suite. Before `ready`, the builder runs the router's steps: deslop, no-comments, and prove-it-works. With `review.pre_ready` (section 6), the factory runs that command at the pushed head and does not accept the `ready` until it passes.

**Usage (D35/D44).** Before starting a job, each owning bot checks its harness's usage. At the last 20% of the cycle, non-urgent jobs go to the next-best fit. Urgent jobs (a resumed paused step, past-ship work, or anything Max marks urgent) may use the reserve. Phase 1 routes on best fit only, plus each owning bot's own reserve check. A verified usage source is added per harness when its bot can report one. That is not a Phase 1 blocker (Factory decided (technical), 10:19 AM ET).

## 10. Security

- The factory never creates logins or credentials without Max's OK. Max provisions harness logins and registers self-hosted runners himself.
- A bot process can write only to a job whose claim it holds (issue #127). Every claim records the SHA-256 of a per-claim token on the job, and a running job's `orch job heartbeat`, `orch job done` and `orch job run` need that token, or the autostart run's token (issue #96), in `ORCH_JOB_PROOF`. The token is printed once, on the `orch wait` line, and never stored, logged or sent to a remote device; telemetry scrubs `ORCH_JOB_PROOF`. Like the run token, it stops a process that was never handed it, not a hostile process of the same Unix user that reads another's environment.
- Never read credentials, runner tokens, `FACTORY_WEBHOOK_*` or `FACTORY_CLAUDE_FIRE_*` values. Never `cat` `.credentials*`, `.runner`, `auth.json`, or `.env`.
- Component heartbeat rows (issue #92, `orch.health.db`) hold only a fixed component name, a plain device name, a bot name, a pid, times and a short git SHA; anything else is refused before it is written, so no argv, environment value, path, URL or token reaches a row or the Health tab. A tunnel-down needs-attention item (issue #581) is derived from those rows and the tunnel's held record and is never stored; it carries only the component's label and reason (at most the held port and the ssh alias the service checked), times and its anchor. A `bad-job-time` needs-attention item (issue #1787) is read from orch.db by `orch health` alone and is never stored. It carries only the slugged job id, cut to 64 characters, the column name and the stored kind, never the stored value.
- Self-deploy (issue #219) runs git with no webhook, Linear or GitHub token variables and logs only a failed fetch's exit code, never its output or the remote URL.
- The device deploy (issue #297) runs ssh and the remote git with no webhook, Linear or GitHub token variables in the environment, and logs only exit codes and its own fixed reasons, never git output or the remote URL.
- Self-heal (issue #107) reads the Factory webhook URL and auth only from the environment and logs neither; the service scripts it runs get that environment without the webhook and Linear key variables. A poll_errors row holds an exception's message only after URLs, host paths, token shapes, credential assignments and bodies are cut; a poll source error also has the values of its configured secret variables replaced; a poll cycle error keeps a repo or ticket name that is a plain identifier with no URL, host or token shape as written, even one with a credential-like word such as acme/token-service, while each source error's reason is cut and redacted.
- The Linear webhook signing secret lives only in the file `linear_webhook.secret_file` names, which Max creates mode 600. Only `orch linear-webhook serve` reads it, and it never logs, prints, stores or echoes it in an error. The listener's public exposure is a Tailscale Funnel on its one path, owned by Tailscale Network.
- Dashboard sign-in (issue #1067) keeps the CLI's output in the broker's memory. The sign-in link, the Codex code, the Claude paste code and any token or email the CLI prints never reach a factory log, `settings-audit.jsonl`, `status.json`, `orch.db`, `orch.health.db` or a job file. Only the 0640 relay files carry the link and code. The broker replaces `<id>.relay` with only the result when the attempt ends, though a broker that stops mid-attempt leaves it, and the server removes an untaken paste code after 120 seconds. The CLI's own credential files in `~/.factory-accounts/<id>` and the macOS Keychain entries it writes are the CLI's, as after a CLI sign-in. [docs/ACCOUNTS.md](ACCOUNTS.md#what-is-never-stored) has the list.
- For `maxharris1/*` and `aut0-code/aut0`, run GitHub as `env -u GH_TOKEN gh`.
- The dispatcher uses the existing `gh` login, configured Linear access, and
  the existing Grok routine webhook. `orch.yml`, documentation, unit files,
  errors, and logs contain only environment-variable names, never credential
  values.
- Credential-holding deploy workflows stay on hosted runners (D21). Phase 2 self-hosted CI is for non-credential checks. The plan never touches runner tokens.
- The dispatcher and `orch poll` never exec `claude`, `codex`, or `cursor-agent`, and plain `orch wait` starts nothing. A harness runs only under `orch job run`, for a running job its bot owns, with the command passed after `--`: by the bot itself, or by that bot's waiter (`orch wait <bot> --autostart`), which runs as the bot's own user and login and passes the command from that bot's own harness config, with the standard brief plus `factory.md` on stdin. `orch` never names a harness itself, and no job, PR or comment text reaches a command line (section 4.3). The only change `orch job run` makes to the command is the fixed telemetry output flags (issue #93, section 11).
- Job telemetry (issue #93): the raw event stream of a harness run stays in `events.jsonl` (mode 600, in a mode-700 directory) on the machine that runs `orch job run`, and is never copied into `orch.db`, the dashboard or a comment. Everything that leaves that machine's process (the `job_telemetry` row and so the dashboard) is scrubbed first: the values of the harness's environment variables on the runner whose names look secret, and always the run's `ORCH_JOB_PROOF` and `ORCH_WORKER_TAG`, are replaced (for a remote run, also those of the harness's own environment on the worker, after its login profile: the start reports it as the first line of the harness's stdout, with the login profile's stdout sent to stderr and any shell tracing it turned on (`set -x`, `set -v`, a DEBUG trap) switched off before the start reads an environment value, never logged or copied, and until a whole report arrives every text is stored as `[redacted-env]`), whatever their length, quoting or escaping (a value written with shell quoting or with JSON, Python or C string escapes such as `\t`, `\u00e9` or `\x01`, up to three layers deep, goes with the quoting around it, and a value made only of quotes and backslashes takes every run of quoting in the text; boolean flag values such as `1` or `true`, and the XDG_SESSION_* and DESKTOP_SESSION descriptors, are kept), then the dashboard's `redact` removes token-shaped strings, auth headers, key assignments, URLs and email addresses, and only then is each text cut to one short line (a text longer than 16 KiB is hidden whole). The free text it sees is the harness's tool names and, since issue #147 (Max, Nov 13), the live run's task-list text, current task and sub-agent description and type, with an absolute path and the rest of the text after it cut to `[path]` first, and each capped at 120 characters (40 for a type); step labels and exit reasons are fixed, and command lines, tool arguments and paths, error messages, prompts, tool results, task summaries and assistant text are never stored. `ORCH_TELEMETRY=counters` stores none of the live run text. The dashboard redacts every string once more.
- `factory.md` and `orch.yml` are read from the relevant base branch, not from an untrusted PR head, when deciding whether a project may run and how it ships.
- An `orch:v1` comment edited before the dispatcher handled it is refused (`rejected-edited`) and, from a trusted login, flags the ticket `edited-comment`: a header must not change after someone read it, so a trusted author posts a new comment instead. A comment already handled is never read again. Builder and reviewer briefs say never to edit a posted handoff and to put any correction in a new comment. The `edited-comment` flag shows in `orch status` and on the dashboard, and clears when a clean ready or verdict from that ticket is acted on (issue #236). Only GitHub comments carry an edit time today.
- Once per job, the poll after a job finished `done` checks its handoff comment: it must be on the ticket, carry an `orch:v1` header and come from a login trusted for the job's recipient. Otherwise the ticket is flagged `unverified-handoff` for a person to look; the job stays `done`, since failing it would start a T6 retry and duplicate work (issue #109). A ticket that has left the poll loop (shipped or abandoned) is still read for this, newest job first and at most 5 tickets a poll, until its `done` jobs are checked.
- The factory does not create GitHub issues or labels on Aut0.

## 11. Measuring and evals

`statechart` is a core pstack skill (pstack plugin README and `docs/guide/06-verify-and-ship.md`). Max wants it kept so we can measure the factory.

- Keep the orchestrator's loop as a TLA+ model plus a Mermaid statechart in this repo, under `model/`.
- Check it with pstack `/statechart`.
- Re-run that check in CI whenever the dispatcher's transition table changes, so the picture, the model and the code cannot drift apart.
- The evaluation compares real runs against the chart's states, using `orch:` comment headers and the dispatcher log.
- It measures: time in each state, wasted agent wakes, review rounds per PR, stuck jobs, and the rule breaks the model finds.
- A small weekly report is built from that data (to-do F1-13 and F1-14). The report may run against fixtures until live tickets exist.
- This is not the retired self-improvement routine list.

Job telemetry (issue #93, `lib/telemetry.py`, `lib/dashboard_telemetry.py`). `orch job run` hands the harness's stdout to a telemetry session. Every line goes to `events.jsonl` in the job's state directory: the waiter's job directory (`ORCH_JOB_STATE_DIR`), else `telemetry-<bot>/<job-id>` beside `orch.db`. A write that would take the file past 20 MB first renames it to `events.jsonl.1`, so at most two files are kept per job. Lines that are not JSON go on to the waiter's `run.log` as before; JSON events do not. The one exception keeps a remote run's handoff (#87): when the CLI's final message (Claude Code's `result`, Codex's last `agent_message`) ends with an `ORCH-HANDOFF: ...` line, that line alone is copied to `run.log` at the CLI's end event (`result`, `turn.completed`), else when the stream ends, once, so the waiter on the box still reads it as the run's last line. Each event updates the job's summary: turns, tool calls by type, files touched, commands run, the last test run's pass and fail counts (pytest, jest/vitest and cargo forms), tokens in (all input, cached included) and of them cached, tokens out, cost when the CLI reports it (Claude Code does, Codex does not), elapsed time, last activity, the CLI's own exit reason and the last 20 steps (tool calls and commands with their status, and errors). A step is its time, kind, status and a fixed label: `command` for a shell command, the harness's tool name for a tool call, `edit <n> files` for a Codex file change, and the error kind (`error`, `turn failed`, `max turns reached`, ...) for an error. Max, on #100 round 9: "Hide those fields in the job modal instead". So no command line, tool argument, pattern, path, query or error message is stored or published, and file paths are only counted. The exit reason is likewise a fixed label (`success; exit 0`, `turn failed; exit 1`). `orch job run` writes the summary to the `job_telemetry` table (one row per job) right after each heartbeat and once more when the harness exits, with the exit status. So `job_telemetry.updated_at` moves with `jobs.last_activity_at` while the harness runs, and `telemetry.last_seen(connection, job_id)` reads it for the stale and health checks (#91, #92). The live run (issue #147) goes in four more columns: `plan`, the agent's own checklist (Claude Code's `TodoWrite` list, or its `TaskCreate`/`TaskUpdate` tasks; Codex's `todo_list`, whose first item not completed counts as in progress), up to 12 `{text, status}` with status `pending`, `in_progress` or `done`, the window starting up to two items before the one in progress; `current_task`, the in-progress item's text (Claude Code's active form when it gives one), else the newest running sub-agent's description, else empty; `last_finished`, the item that last turned done; and `subagents`, up to 8 Claude Code `Agent` (formerly `Task`) calls, running ones first then the most recently finished, each `{kind, description, status, started_at, finished_at}` with status `running`, `finished` or `failed`. A background sub-agent finishes on its `system` `task_notification` event (`completed`, else failed), a foreground one on its tool result, and a resumed one runs again. Times are the runner's clock. `NULL` means not recorded (`ORCH_TELEMETRY=counters`, or a row an older runner wrote); `[]` or an empty string means the harness reported none. Codex's sub-agent calls (`collab_tool_call`) carry only a prompt and agent messages, so they are not recorded. A remote job's stream reaches the box over its ssh session, so its raw log is kept on the box, where its run log already was. A telemetry failure (an unwritable log, a locked database, a malformed event) is one log line and never stops the job or its heartbeat.

The dashboard reads `job_telemetry` read-only. Each job's article (the job page and the lanes page's job modal) ends with its telemetry: the CLI and the time since its last event, counters, tool calls by type, and the most recent steps, newest first, each a fixed label with its status (the dashboard shows a stored label or exit reason only when it has the shape such a label has); a finished job shows its exit reason; a job with no row shows "no telemetry" (and one with a row but no events yet, "no telemetry yet"). A modal left open on a job that has just finished shows its final summary from the rollup. The Efficiency page's "Cost, last 7 days" panel rolls up the last 7 days: totals, then tokens and cost per harness and per repo, and the 12 most recently finished jobs with their exit reasons.

On Aut0, the `statechart` skill, `create-formal-verification-skill`, and the install/preflight scripts stay vendored so those skills can run there. They are not removed in the cleanup PR.

## 13. Phase 2 (later add-ons)

Start only after Phase 1 works.

- **Device pool.** `machines.yml` with the box, PC and Mac (Tailscale names), a declared safe maximum of slots per device, and each harness eligible only where Max has provisioned its login under that bot's user (`claude-bot`, `codex-bot`, `cursor-bot`).
  Each device has `name`, `tailscale_name`, `slot_max`, `harnesses` (each eligible harness mapped to its own bot user), `workdir_root`, `enabled` (default `true`) and `drain` (default `false`; issue #777: a draining device takes no new placement and its running jobs finish untouched, unlike `enabled: false`, which loses them). `test_suite_max` (default 1, a positive integer) is the most whole local test suites that host runs at once; it is set only in `machines.local.yml`, the tracked file refuses it, and `orch job run` passes the placed device's value to the job as `ORCH_TEST_SUITE_MAX`. The top-level `orch_host` names the device that runs `orch`. It must be a listed device, and a `local: true` device must be it. Without `orch_host`, the one local device is the orch host; with no local device, `orch_host` is required. The local device omits `tailscale_name` and `workdir_root`. Every remote device names an absolute `workdir_root` that is not under `/mnt/`, so a WSL node never works on a Windows drive; a whole path component may be `{bot}`, resolved to the harness's bot user (the PC uses `/home/{bot}/factory-work`). Every remote device also names an `ssh_alias`, the Host alias in the orch host's own SSH config, containing `{bot}` so each bot logs in through its own alias (the PC's `pc-wsl-{bot}`); it is never a key path, `user@` or option. A remote device may name an `ssh_user`, the login (`ssh -l`) used for it in place of the job's bot user; it is refused on the local device. It changes only the login: the bot user stays the job's identity (the slot owner, `Placement.os_user` and every `{bot}` path). Every remote device also names a `factory_root` (issue #161): the absolute path of that device's deployed factory checkout (`skills/`, `bin/orch`), under the same path rules as `workdir_root` and never equal to it or inside it, since `workdir_root` is where job worktrees are made and is empty at job start. The local device may name one too. `MachinesConfig.factory_root(device, harness)` returns it with `{bot}` resolved, so a brief rendered on the box can name paths that exist on the placed device. The shipped file sets `orch_host: pc`, with the PC (10 slots) and the box as a remote device (6 slots, per-bot SSH logins `claude-bot`, `codex-bot`, `cursor-bot` via `box-{bot}`) enabled; the Mac stays `enabled: false` until Max turns it on. A device schedules only when it is enabled, has no `REPLACE_WITH_` value, and lists the harness. `orch check-config` skips a device with a placeholder: it warns, naming the device and the field, and still passes, while any other error fails the check. It always names a disabled device. Scheduling holds one slot per job on an (account, device) pair (issues #1315, #1316 and #1317), in the same transaction that claims the job, so two claims cannot take the same last slot; any free slot takes any harness. Free devices rank by utilization (slots held over `slot_max`; a tie goes to a remote device before the local box, remotes in `machines.yml` order; issue #223). Among the accounts signed in on a free device, the one with the highest score takes the job on its best-ranked free device. The score is the account's fresh headroom less a pending charge of 0.02 for each running job placed since its newest reading with a number, and an account whose fresh headroom is under the floor of 0.05 takes no job. "Placement" under "Usage accounts" below has the full rule. A job of a project with `projects[].devices` is placed only on a listed device, and waits in the queue while none has a free slot (issue #1172, "Project devices"). The claim takes the queued job for that harness in the global rank (issues #258 and #1050, `docs/decisions/1050-global-rank-v2.md`): the ticket's effective tier first (an untiered ticket after every tier), then a finishing job (`review`, `fix`, `update-from-main` or `qa`) before a starting one, then a ticket marked urgent, then a job resuming a paused step, then a ticket marked bug, then the ticket that unblocks the most, then the oldest. A queued job never holds a slot: requeueing a claimed job frees its slot in the same transaction. A job's slot is not freed when it finishes, fails or times out, only by an explicit release once the worker is gone. No two devices may share a `tailscale_name`. Nothing assumes a device is reachable. Every harness claim goes through placement (issue #90): a claim with no device pool is refused, and a running harness job that holds no slot (claimed by an older `orch wait`, or whose worker already ended) counts as one slot on the orch host (`orch_host`; the PC in the shipped file), so the orch host never starts more than its `slot_max`. `orch status` and the dashboard show one slot count per device: `orch status` lists each device's harnesses, slots in use over `slot_max`, its running jobs (a job with no placement is listed under the orch host, marked `no-placement`), and whether it is disabled, draining or a placeholder.
- **Settings apply path (issue #777).** Max changes a device's `enabled`, `slot_max` (1 to 64) or `drain` from the Mission Control Settings page. The :8090 dashboard server never touches `machines.yml`: it writes each request as one `<id>.json` file into its spool directory. `orch settings apply`, which `deploy/self-heal.sh once` runs as the checkout owner before each health step, reads that spool (on `dashboard.push.host` over the push's BatchMode SSH login when the push is ssh, else locally) and trusts a file only when the configured `dashboard.settings.spool_owner` owns it and neither it nor the spool directory is group- or world-writable. A request is refused, leaving `machines.yml` byte-identical with no backup, unless its actor is `dashboard.settings.approver` (never a bot login), the device and field exist, the value is valid, `machines.local.yml` does not set that field for that device, the value the page showed still holds, and it does not disable a device that holds a running job (drain it first). That check and the file write hold orch.db's write lock, and every claim reads the file under the same lock, so no job lands on the device in between. Placement reads the switches from the shared settings row (#852), so a disable, a drain or a lower `slot_max` reaches every claim at once, and an enable, a cleared drain or a higher `slot_max` once the poller adopts the new file. The applier edits that one line, parses the old and new files and requires that exactly that field of that device changed, writes `machines.yml.bak-settings-<UTC stamp>` beside the file, replaces it atomically and restarts the poller, then each waiter this account owns, through their service scripts with self-heal's scrubbed environment; a waiter another account runs is recorded as pending, and the result is then `pending`, not `applied`. A failed restart restores the backup, restarts again and records `failed`. Every outcome is one line in `<state dir>/settings-audit.jsonl`, and an id already there is never applied again. Without the orch.yml `dashboard.settings` block the command does nothing. A body with `target: "account"` adds, changes or removes an account, or prepares and checks one account on one device (issue #1066). It takes this same path with its own checks. "Settings" under "Usage accounts" below summarizes it, and [docs/ACCOUNTS.md](ACCOUNTS.md) has the requests, the refusals and when each change takes effect. A body with `target: "routing"` saves or resets the routing shares override (issue #1833). `lib/routing_settings.py` applies it against `config/routing.yml` and `orch.db`; it reads no `machines.yml` and restarts nothing, takes no claim lock, and `docs/decisions/1833-routing-shares-editor.md` lists its refusals.
- **Remote start.** Each owning bot starts its harness on a device over Tailscale SSH as its own user. A slot stays held until the worker is confirmed gone, or until its device is unreachable past the limit and the job is lost.
  `orch wait` claims through the device pool and prints the job's `device` and `remote` (and, on a remote device, its `workdir`). `orch job run` refuses a job that holds no slot, whose slot is another bot's, that another live `orch job run` already runs, or whose earlier worker (left by a runner that died) is not confirmed gone. On the box the command's pid is recorded on the slot before the command may run. On a remote device it runs the command as `ssh -o BatchMode=yes ... -l <login> -- <ssh_alias> <script>` (the login is the device's `ssh_user`, else the bot user) under a fresh worker tag recorded on the slot first; the script makes `<workdir_root>/jobs/<job-id>`, records the worker's process group and boot id there, and runs the command with `ORCH_JOB_ID`, `ORCH_JOB_BOT`, `ORCH_TEST_SUITE_MAX`, `ORCH_JOB_DEVICE`, `ORCH_JOB_WORKDIR` and `ORCH_WORKER_TAG`, exiting with its status. The command runs under the bot's login shell (`bash -lc`), so the bot's own PATH (`gh`, `claude`, `codex`) is loaded, and stdin is forwarded to it. `--worktree` runs the command in the job's checkout on whichever device the job is placed (issue #94), exported as `ORCH_JOB_WORKTREE`: on the box a git worktree of one shared clone per repo, as before; on a remote device, before any worker is recorded, one SSH call checks that `git`, `gh` and the command's binary exist under `bash -lc`, and a second clones or fetches the repo into `<workdir_root>/jobs/<job-id>` at the job's head (on the job's `gitBranchName` when that branch's tip is the head, else detached; with no head, the base branch or the remote's default), keeps orch's worker records out of `git status`, and copies `$ORCH_JOB_BRIEF`, if set, to `<workdir_root>/jobs/<job-id>.brief.md`, which `ORCH_JOB_BRIEF` then names on the device. An existing checkout is reused as is; a remote checkout is never removed. If the check or the checkout fails (a missing tool, an unreachable device, a failed clone or fetch), nothing is started: the job goes back to `queued` with its queue-wait clock restarted and its slot freed in one transaction, guarded on this runner and no recorded worker, so no round or attempt is charged and the job is never left `running` with no slot; a `requeued-unstarted` job event records the one-line reason, which `orch job run` also logs before exiting 75. Harnesses never build their own remote command. When the command ends (done, failed or killed) the slot is released once the worker is confirmed gone: on the box, the command has exited; on a remote device, an SSH check finds no process carrying the tag and no process left in the recorded group, after a SIGTERM to the tagged processes if any were left running. An unreachable device keeps the slot; each poll then releases slots whose job is no longer running and whose worker is confirmed gone (stopping an orphaned remote worker first; on the box, only once the run's tree has no live member, killing the tree of a finished job with a dead runner first, issue #1232), and settles jobs on a device unreachable past the limit as lost (section 9).
  Connection reuse (issue #222): every SSH call to a remote device (probe, preflight, checkout, launch, poll, check, stop) goes through one OpenSSH ControlMaster per configured `ssh_alias` and bot user, so a device sees one login, not one per call. The control socket is named by a hash of the alias and user in a directory only the box user can use (`$ORCH_SSH_CONTROL_DIR`, else `/tmp/orch-ssh-<uid>`, mode 0700, never a symlink; otherwise the call runs without reuse), and an idle master exits after 10 minutes (`ControlPersist=600`). Stale-socket rule: before each call `ssh -O check` asks the master whether it is alive, then a no-op session through it (10-second limit) proves its connection to the device still works, since `-O check` only reaches the local master process, which outlives a TCP connection lost across a box VM pause. A dead or stale master (a pause, a reboot, a killed master, a deleted socket) is told to exit, its socket is removed and one new master is started inside that same call, before the command is sent, so the command runs once. That rebuild is not a failed call: it records no job event, no `run-died`, and never counts toward `job-failed-2` or the device-lost check. Unreachable rule: a device that cannot be reached still ends 255 (`SSH_UNREACHABLE`) as before. When no master can be started the call runs once as a plain login; a call that ends 255 or times out through a master is returned as it is and that master is stopped, so the next call builds a new one. Nothing is retried: a session the master refuses falls back to ssh's own plain login. `ORCH_SSH_MUX=off` turns reuse off.
- **Self-hosted CI.** Runner labels live in each repo's `factory.md` as `ci_runner:`. The device inventory lives in `orch.yml` (or `machines.yml`). Plus a registration checklist for Max. Max registers the runners himself. Credential-holding deploy workflows stay hosted.
- **`orch status`.** A read-only text summary of queue, slots and paused items, generated from the tracker and the local job list. Since issue #92 it ends with a Health section (component heartbeats, and "no waiter for <harness>" on a queued job no live waiter can take). Since issue #115 a ticket is shown by its source issue first and its PR second (`owner/repo#115 (PR #116)`), here and on the dashboard.
- **Usage accounts (issue #772).** A usage account is one subscription. `machines.yml`'s top-level `accounts` lists them: `id` (`[A-Za-z0-9._-]{1,64}`, not `.` or `..`, a stable name, never an email, org ID or token), `harness` (`claude`, `codex`, `cursor`, or `external` for a plan no factory process runs, such as Grok's), and optional free-text `plan` and `label`. A device's harness value is its bot user (the account `<harness>-default`, the CLI's own login there, which needs no entry). Issue #1063: an account also lists `signed_in_on`, the devices Max signed it in on, and an optional `max_jobs` (a positive integer; placement gives an account no new job while it runs that many jobs across every device). Issue #1357: an optional `paused` (true or false, default false) gives the account no new job while its running jobs finish. Placement reads both from the shared settings row (`account_live`, beside #852's `device_live`), so a pause or a lower `max_jobs` reaches placement at once, and a resume or a higher `max_jobs` once the poller adopts the file. A device that some `signed_in_on` names must give `home`, the bot's home folder there (an absolute path following the `workdir_root` rules; `{bot}` is refused beside `ssh_user`), and the account's folder on it is `<home>/.factory-accounts/<id>`. `MachinesConfig.accounts_on(device, harness)` is the device's own login account, then each account signed in there; `account_home` is that folder, or none for the device's own login; `serving(harness)` is every account signed in on a device that takes new work. The #772 value `{bot: <bot user>, account: <id>}` still loads as the device's own login account and is reported as deprecated. Still, keep {bot, account} until account placement (#1063 parts 2 and 3, then #1064) runs on every device. Until then a bare bot runs and is attributed as `<harness>-default`, so moving to `signed_in_on` plus a bare bot moves the device's jobs and pauses to the default account. `machines.yml` refuses a duplicate or badly formed id, an undeclared account, an account of another harness, a device mapped to an `external` account, a device named `external` (that name is reserved for external readings), a `signed_in_on` device that is unknown, does not list the account's harness, has no `home` or already uses the account as its own login, `signed_in_on` on an `external`, `cursor` or `gemini` account, a `max_jobs` that is not a positive integer, a `paused` that is not true or false, and a declared Claude or Codex account no device lists.
  Account homes (issues #1183 and #1184). One bot user on one device can run several accounts of its harness, each from its own folder. A job placed on an account that is not the device's own login runs with `CLAUDE_CONFIG_DIR` (Claude) or `CODEX_HOME` (Codex) set to `<home>/.factory-accounts/<id>`. The token rule: that job's token variables (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` for Claude; `OPENAI_API_KEY` and `CODEX_API_KEY` for Codex) are dropped by name after the login profile runs, so the harness signs in from the folder and never from a variable, and their values never reach the run log, the telemetry or the job detail. The usage probe of that job and `skill-probe run --account <id>` run the same way, and the skill probe reads the run's transcript from that folder. A job on the device's own login runs unchanged. The rule lives in one table, `lib/harness_env.py` `ACCOUNT_ISOLATION`. The sign-in procedure, `orch accounts doctor` statuses and the `account-signin` flag are in [docs/ACCOUNTS.md](ACCOUNTS.md).
  Cursor accounts (issue #1411). Cursor has no folder setting for its login. `CURSOR_CONFIG_DIR` moves only `cli-config.json`; the login stays in `~/.config/cursor/auth.json` on Linux and in the `cursor-user`, `cursor-access-token` and `cursor-refresh-token` keychain items on macOS. So `ACCOUNT_ISOLATION` has no Cursor entry and a Cursor account is each device's `cursor-bot` login, named inline (`cursor: {bot: cursor-bot, account: <id>}`, not deprecated for Cursor, `machines_yml.DEVICE_LOGIN_ONLY`). `orch accounts doctor` runs `cursor-agent status --format json` with `CURSOR_API_KEY`, `CURSOR_AUTH_TOKEN` and `CURSOR_CONFIG_DIR` unset: `authenticated` is signed in, `unauthenticated` or `partially-authenticated` is `signed-out`, and the fingerprint hashes the reply's user id when it names one, never the email. No probe reads Cursor usage (`NOT_TRACKED` in `lib/usage_readings.py`): its weekly used and reset are recorded on the Cursor account itself with `orch usage record`, and an account with no reading shows `not tracked` with the reason on System and Settings. There is no pooled Efficiency row. Max allowed Cursor as a build and review harness, so the shipped `orch.yml` does not refuse `cursor` (`docs/decisions/1411-cursor-accounts.md`); `gemini` starts in `refused_harnesses` until authenticated on devices (`docs/decisions/1412-gemini-harness.md`).
  Gemini accounts (issue #1641). Only a different `HOME` moves the Antigravity `agy` login, so `ACCOUNT_ISOLATION` has no Gemini entry and a Gemini account is each device's `gemini-bot` login, named inline (`gemini: {bot: gemini-bot, account: <id>}`, in `machines_yml.DEVICE_LOGIN_ONLY` beside Cursor). `orch accounts doctor` runs `agy models` with `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_CLOUD_ACCESS_TOKEN`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_GENAI_USE_GCA`, `GOOGLE_GENAI_USE_VERTEXAI`, `GEMINI_CLI_USE_COMPUTE_ADC`, `CLOUD_SHELL`, `GOOGLE_GEMINI_BASE_URL`, `GEMINI_CLI_CUSTOM_HEADERS` and `GEMINI_CLI_HOME` unset in the probe command itself, so the job preflight on the device's login unsets them too. Exit 0 with a model list is signed in, exit 1 with `Please sign in to view available models` is `signed-out`, and any other reply is not understood. The sign-in is interactive `agy` with the same variables unset, and a run whose error carries that sign-in text holds the lane like any other runtime sign-out. Usage is tracked (source `agy /usage`): at a gemini job's start `orch job run` runs `agy -p /usage --output-format json` as the job's bot on its device with the same variables unset (no prompt, no model turn), and `GeminiDriver.probe_usage` keeps only the `Gemini Models` group, mapping `5h` and `weekly` to `five_hour` and `seven_day` with `used = 1 - remaining_fraction`. A bucket whose `reset_time` is missing, not an ISO time with its zone, or outside `RESET_HORIZON_SECONDS` is an explicit no-reading for that window (`used` and `resets_at` None), as for `get_usage` and Codex. A failed or empty probe logs one line and never fails the job.
  Readings. `usage_readings` gains an `account` column. Its primary key stays `(harness, bot, device, window)`, so older code's upsert still runs against the table; this departs from the ticket's design point 3 for that reason (see `docs/decisions/772-usage-accounts.md`). `orch job run` stores the account of the job's placed device. Four account-keyed tables replace the harness-and-bot ones for new code: `usage_account_readings`, `usage_account_observations`, `lane_account_evidence` and `lane_account_limits`. The old tables stay for older binaries until a later cleanup. A reader treats a NULL account as `<harness>-default`.
  Account readings (#1248). `usage_account_readings` holds one row per `(account, device, window)`, with the same columns as `usage_readings` (`harness`, `bot`, `used`, `resets_at`, `observed_at`, `job_id`, `absent`, `source_at`). A row replaces the stored one only when it was written later. A row was written at its source time, or at its `observed_at` when that is later: a historical binary's upsert advances `observed_at` but leaves `source_at` as it was. So two accounts signed in on one device keep their own readings. `usage_readings.store` writes this table once the migration has created it. It writes the old `usage_readings` row only for the device's own login account (`own_login`: the placed run has no account folder). A side account's reading would otherwise overwrite the login's row under the old `(harness, bot, device, window)` key, which older binaries still read and write during the rollout. Before the migration a side account's readings are not stored. `orch usage record` writes both tables. Readers (`lane_limit.readings`, `TelemetryUsage` and the dashboard usage read) all go through one helper, `usage_readings.stored`. It reads both tables and keeps one row per `(account, device, window)`: the `usage_account_readings` row, unless an older binary's `usage_readings` row was written later.
  Probe pass (#1249). Each probe pass reads every account in `accounts_on(device, harness)` for the job's device and harness, the placed account first, each under its own home. The passes are the Claude `get_usage` at a Claude job's start and the Codex rollout read when a Codex job ends. The Gemini `agy /usage` probe at a gemini job's start reads only the placed account, the device's one `gemini-bot` login. An account that is not the device's own login runs with `CLAUDE_CONFIG_DIR` or `CODEX_HOME` set to `<home>/.factory-accounts/<id>` and its token variables dropped by name, as the job itself does. One helper, `lib/harness_env.py` `account_environ`, builds that environment for the job and for each box probe. A remote probe sends the same rule in its login script. Each Claude account gets its own probe on its own thread, and the run's end waits for all of them together, at most 30 seconds. The placed Codex account is read from the job's own thread rollout, as before. Any other Codex account has no thread of its own, so it is read from the newest rollout under its home (`codex_rollout.newest`): only the last `token_count` event's numeric rate-limit fields and its time, never token totals. Its readings carry the event's own time, so an old rollout reads as stale. An account whose home is an install placeholder is skipped with one log line. A failed probe logs one line and never touches the job: a Claude probe that fails or gets no reply, and an idle Codex read whose SSH or read fails (`failed (<reason>)`) or that finds no rollout (`no rollout`). The placed account's lines are unchanged, and another account's lines name it (`usage probe (<id>): ...`). `lib/usage_probe.py` `read_idle_codex` runs the idle Codex reads, so `lib/cli.py` names no harness. Each reading is stored under its own account in the same guarded write as the job's telemetry. Only the device's own login account writes the old `usage_readings` row.
  Migration. `usage_readings.migrate` runs at poller start and from `orch usage migrate [--db]`. When the column, its backfill and the four tables are already in place it returns without a backup or a write, so a second run changes nothing. Otherwise it first takes a labelled backup of `orch.db` (`usage-accounts`, the online backup API; a failed backup aborts with no write), then in one `BEGIN IMMEDIATE` adds the column, creates the tables, sets `account = harness || '-default'` where it is NULL, seeds `usage_account_readings` from `usage_readings` (the row of each `(account, device, window)` written last wins), and seeds the account observations and evidence from the old tables. It never rebuilds a table: it only adds a column and creates missing tables. A database migrated before #1248 has no `usage_account_readings`, so the next run takes a new backup and creates and seeds it. `orch job run` never adds the column itself; before the migration it writes the old row shape. Rollback: deploy the older code, which ignores the column and the new tables; optionally `ALTER TABLE usage_readings DROP COLUMN account` (SQLite 3.35 or later) and drop the four tables; as a last resort `orch restore-db` from the labelled backup, which loses later readings.
  Placement (issues #1315, #1316 and #1317). `DevicePool.claim` places each harness job on an (account, device) pair. A free device schedules for the harness, is not draining, has a free slot, is not blocked by its checkout, a backoff or a memory hold, and, for a project with `projects[].devices`, is a listed device. Its candidate accounts are `accounts_on(device, harness)`, which lists the device's own login first, then each account whose `signed_in_on` names the device. An account takes no job while it is paused, while it is usage-limited (`lane_account_limits`), while it runs `max_jobs` jobs across every device, or while its fresh headroom is under `FLOOR` (0.05). Fresh headroom is the least `1 - used` over the fresh windows of the account's reading per window (`usage_readings.headroom`). The account's reading for a window (`usage_readings.account_reading`) is the newest of its devices' rows for that window, with two exceptions. While some device's row holds a fresh number (`ok`: within `STALE_SECONDS` and before its reset), a later row with no number never replaces it: an empty or unavailable reply, a window without a usable reset, or a historical row with an omission count. Only a Codex plan omission (`PLAN_INFERRED`, the row's `absent` count) still replaces it, so `not on plan` keeps working. At equal times a row with a number wins over one without. The score is fresh headroom, or `UNREAD_HEADROOM` (0.5) when the account has no fresh reading, less `PENDING_CHARGE` (0.02) for each running job placed on the account after its newest reading with a number (`usage_readings.measured_at`), rounded to 6 places. A reply with no number measures no job, so it never retires a charge. The charge stands in for the usage of jobs the newest reading has not seen, so a burst of claims spreads across accounts before new readings arrive. `choose_pair` (`lib/device_pool.py`) orders the open accounts by whether the account's best free device is one the job should avoid (issue #218), which goes last, then the higher score, then fewer running jobs, then the rank of that best free device, then the account id in sort order. The winner takes that best free device. Once the `account_signins` table exists (`orch accounts doctor`, `lib/account_doctor.py`), an account other than the device's own login places on a device only with an `ok` row for that account and device. The device's own login places with no row. Without the table, placement skips this check. `placement_blocked` applies the same rules, so a device and harness where no account can take a job counts as blocked. A queued job whose candidate account is limited or under the floor, and that has no free placement, restarts its queue wait instead of timing out. `docs/decisions/1064-account-placement.md` records the defaults and the tie-break order.
  Pauses. A usage limit pauses only the account that hit it (`lane_account_limits`). Placement skips a limited account, so a second account of the same harness keeps taking jobs on the same device or another. A recipient's lane is paused only when every account serving it (on devices that take new work) is limited, or while an older binary's harness-wide `lane_limits` row holds. That row is the pause of its harness's default account (`<harness>-default`), so that account's newer readings move it as they move the account's own pause, before or after the migration. A healthy reading of one account never shortens another account's pause. The cross-family reviewer rule still uses the harness family, never the account. Usage readings feed account placement through the score and the floor (Placement, above). They do not feed `choose_route`: Grok Bot calls it with no `usage`, so the pair it picks does not depend on usage. The dispatcher's Gemini share draw does (`routing`, section 6): it reads the Gemini accounts' sign-in and usage holds and their freshest headroom, and a held account or headroom under `shares.gemini.min_headroom` skips the draw, so the ticket keeps the list order instead of moving Gemini first.
  External readings. `orch usage record --account <id> --window <five_hour|seven_day|weekly> --used <0-1> --resets-at <epoch> [--observed-at <epoch>]` stores one reading for a declared account with `harness: external` or with a harness no probe reads (`NOT_TRACKED`: today `cursor`), under that account's own harness, its id as the bot and the reserved device `external`. It refuses any other account (Claude, Codex and Gemini have automatic sources), a used fraction outside 0 to 1, a reset that is not an integer epoch within 30 days, a bad window, and an `--observed-at` more than 5 minutes ahead. An older reading never replaces a newer one. It takes no credential, cookie or token and stores only numbers and names. A scheduled Grok Bot routine that calls `orch usage record` is a separate step that needs Max's approval. This ticket does not create it.
  Dashboard. The Efficiency page (`efficiency.html`) has one row per account with its windows, headroom, reset, plan, source (`get_usage`, `rollout`, `agy /usage`, `usage record` or `external`), age and devices. Each window is the account's reading for it, chosen as placement chooses it (`account_reading`, Placement above), and the source and age are those of the newest window with a number. The Settings card lists each device the account is signed in on with its reading state and age, and, when that device's last reply left a window without a usable number, the reason (`<source> replied without a usable <window> limit`, or `<source> replied without usable rate limits` when it gave no number at all). A declared external account with no reading shows `no reading`. A Cursor account with a reading from `orch usage record` shows it like any other account, with the devices and bots of its machines.yml logins (the reserved device `external` is never listed). A Cursor account with no reading, declared or default, shows `not tracked` with its reason (`NOT_TRACKED` in `lib/usage_readings.py`) on its own muted row with its plan, jobs and devices. The Settings card of a Cursor account shows its plan and the window numbers, or the same reason when it has no reading, and Add account refuses harness `cursor` with the machines.yml step.
  Daily Cockpit & Visual QA Gate (E4-1). `index.html` includes a **Needs Max · Product Inbox** panel listing tracked `waiting-max` and `awaiting-ok` tickets, and `ticket.html` shows the same cockpit card above the run log when a ticket waits on Max. Tickets held with `visual-qa-review` (`wait.why == "visual-qa-review"`) render inline screenshots and videos from `/qa/runs/<run_id>/lane-<n>/<path>` under the strict `script-src 'self'; img-src 'self'; media-src 'self'` CSP and expose head-bound actions `ok` (**Approve & Ship**), `request-changes` (`kind=go from=approver role=approver state=building`, clearing the hold, superseding the held `APPROVE`, and returning to the builder), and `rerun-qa` (`kind=retry from=approver role=approver` with `**Re-run QA**`, re-queueing primary live QA at the held head). Tickets in `waiting-max` carry redacted open questions from `ticket_state.paused_question_text` and accept inline `answer` replies via `POST /api/act`, guarded by optional `expect_comment_id` (returning HTTP 409 `already-answered` when the question comment has changed) alongside head-bound `head-changed` 409 conflict protection and JSONL action auditing.
  Settings (issue #1066). The Accounts panel on the Settings page shows one card per account. Signed in, the approver's controls POST `/api/settings` with `{target: "account", op, account, ...}`. The ops are `add`, `set` (of `max_jobs`, `signed_in_on` or `paused`), `remove`, `prepare`, `doctor`, `signout` and `signin`. `orch settings apply` applies `add`, `set` and `remove` by the settings apply path above. `prepare` and `doctor` each run `orch accounts prepare` for the pair over the doctor's ssh path, then a doctor pass, and edit nothing. `signout` runs the harness's logout for the pair as the bot with the five token variables and `CLAUDE_SECURESTORAGE_CONFIG_DIR` unset, then a doctor pass, and records `signed-out`, `failed`, or `refused` with `running-job` while the pair runs a job. `signin` is posted to `/api/accounts/signin`, not `/api/settings`, and goes to the sign-in broker (`orch accounts signin-broker`, issues #1067 and #1398) on the orch host, not the applier. The broker re-checks the pair, holds it off placement, runs the harness's own login on the device with `ssh -tt` as the bot with the same variables unset, relays only the allowlisted link and Codex code to the page through `dashboard.settings.relay`, and ends with a doctor pass and one audit line. It is off without the relay. [docs/ACCOUNTS.md](ACCOUNTS.md#sign-in-from-settings) ("Sign in from Settings") has the flow, the setup and the refusals, and `docs/decisions/1067-dashboard-signin.md` records the 15-minute window, the 2-at-once cap, the 120-second code expiry and the allowlist. Remove needs the account paused with no running job on any device, and keeps `<home>/.factory-accounts/<id>`. Default (`<harness>-default`) and `external` accounts are read-only. A pause, a lower `max_jobs` or a dropped device reaches placement at once. A resume, a higher `max_jobs`, an added device or a new account waits until the poller adopts the file. Running jobs keep running either way. [docs/ACCOUNTS.md](ACCOUNTS.md) ("Manage accounts from Settings") has the request shapes, every refusal and when each change takes effect. `docs/decisions/1066-settings-accounts.md` records the three defaults.

About two more days, plus Max's runner and login setup. Exact device names, slot counts and which logins are provisioned where are open until Max provides them (Q8).

## 15. Repo layout

This is [maxharris1/factory](https://github.com/maxharris1/factory) (private).

```
factory/
  README.md
  bin/orch               # CLI: poll, wait, job, check-config, install-skills, doctor, status
  lib/                   # handoff.py, transitions.py, gh.py, usage.py
  deploy/                # reviewed systemd user unit; never auto-installed
  skills/                # pinned pstack + skills.lock
  grok/orchestrate-project/SKILL.md
  bots/                  # short "orch jobs" sections for Claude/Codex/Cursor Bot skills
  config/orch.example.yml
  config/machines.example.yml
  machines.yml           # Phase 2 device pool (F2-01) and SSH aliases (F2-02)
  model/                 # TLA+ model + Mermaid statechart of the orchestrator loop
  docs/SPEC.md           # this file
  docs/archive/PLAN-2026-11.md  # archived shorter plan
  docs/AUT0-CLEANUP.md
  docs/factory.example.md
  tests/                 # fake GitHub + fake bots, one test per transition row
```

The current pstack pin named in the plan is 0.15.36. Aut0's existing vendor pin is pstack 0.15.34 at `cursor/plugins` commit `519d36aa98955bf680db01bcde5fdfba686dc901`. A bump of Aut0's pin is not part of the cleanup PR.

## 16. Open questions

Do not invent answers. Ask Max when the work needs one. The only items still open are:

1. **Which three tickets** run as live acceptance (F1-10)? Max said he will pick them when the build is ready.
2. **When to schedule T9** (Cleffy's deployed QA and post-merge audit) after Phase 1.
3. **Phase 2 inventory:** the Mac `workdir_root` path, and which harness logins exist on the Mac. Max gave the Tailscale names, slot maximums and PC logins on November 11; Factory set the PC `workdir_root` the same day (Decisions table).
