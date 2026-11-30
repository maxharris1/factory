# Simple orchestrator plan (draft for Max, 2026-11-10)

Status: **draft in [maxharris1/factory](https://github.com/maxharris1/factory). Nothing is built yet.** Decisions through 10:19 AM ET on 2026-11-10 are folded in below. The old factory repo was wiped and recreated; see section 14.

## 1. Goal

Max, in his words: "I want to use the P-Stack skills to integrate into my Grok bot to be able to use it as an orchestrator to work on projects. I want to be able to develop across Cursor, Claude, and Codex using the Grok bot as my central orchestrator and handoff."

Done means Max can hand Grok Bot a ticket on any project, answer only product questions, and get back a merged (or handed-off) PR that one harness built and a different harness reviewed, with pstack driving how each session works.

## 2. Architecture (four parts, nothing else)

1. **pstack in every harness.** One pinned pstack source, installed natively where Claude Code, Codex and Cursor load skills. pstack (poteto-mode plus the principle skills) decides *how* work gets done. The orchestrator adds no work rules of its own.
2. **One handoff format.** Each piece of work is one ticket plus its PR. The brief, questions, answers, plan, verdicts and "done" are comments on the PR (and on the ticket when the tracker is GitHub), with one small machine-readable header (section 5). There is no other state store. The dispatcher's local job list can be rebuilt from the tracker at any time.
   - **Default (GitHub):** the long-term ticket is the GitHub issue. The
     poller discovers PRs; since issue #85 the backlog feeder turns an issue
     carrying the project's intake label into a draft PR plus brief and go
     by itself (SPEC section 4). Labels show the current state.
   - **Aut0, and any repo whose `factory.md` says `tickets: linear`:** Linear is the ticket source of truth. Every repo change goes through a PR. The orchestrator creates **no GitHub issues or labels** in that repo. State lives on the Linear ticket and in PR comments.
3. **One Grok Bot skill, `orchestrate-project`.** Grok Bot plans with Max, asks him product questions, decides technical ones, picks the builder and reviewer, and handles everything the dispatcher can't decide. It reads each project's `factory.md` for models, review policy, ship rule, ticket source, special skills and repo context (section 7).
4. **One dispatcher script, `orch`, a few hundred lines.** It polls the configured trackers, applies the table in section 4, and wakes an agent only when judgment is needed. Bots wait on it with a blocking `orch wait <role>` shell call. That costs no tokens, and the shell exiting wakes the bot. It accepts no inbound webhooks or new credentials; outbound Grok delivery uses the existing routine webhook. It uses the existing `gh` login (and Linear, for Aut0). The factory repo's `orch.yml` lists which projects to poll and the dispatcher settings. It does not repeat the per-repo policy; that lives in each project's `factory.md`.

Ownership stays as Max decided: **Claude Bot starts every Claude session, Codex Bot every Codex session, Cursor Bot every Cursor CLI job.** Grok Bot and `orch` only queue requests. They never run `claude`, `codex` or `cursor-agent` themselves.

## 3. State chart (simplified from v13.8 charts 1a, 1b, 1c, 1d, 1e, 1g, 1h)

```mermaid
stateDiagram-v2
  [*] --> Intake: Max gives Grok Bot a ticket
  Intake --> Refused: project config invalid
  Intake --> Questions: brief + AC posted on the issue
  Questions --> WaitingOnMax: a real product call (D31, D33-F)
  WaitingOnMax --> Questions: Max answers
  Questions --> Planning: no open product calls, ticket over 3 files (D36)
  Questions --> Building: no open product calls, 3 files or fewer
  Planning --> PlanCheck: plan.md maps each AC to code and a test
  PlanCheck --> Planning: an AC is unmapped (once)
  PlanCheck --> Building: every AC mapped
  PlanCheck --> Stuck: gaps a 2nd time
  Building --> Review: builder posts ready, CI green on that head
  Building --> Building: CI red, fix (gate retries don't count as rounds)
  Building --> Stuck: CI red 3 times in a row, or the job dies twice
  Review --> Fixing: REVISE, under the round cap
  Fixing --> Review: fixed head ready, CI green
  Review --> Capped: REVISE at the cap
  Review --> Blocked: BLOCKED
  Review --> Ship: APPROVE on the current head
  Ship --> Review: head changed and the patch differs (D33-D)
  Ship --> Merged: ship = merge
  Ship --> HandedOff: ship = handoff (Max merges, or the Aut0 RfR handoff)
  Ship --> WaitingExternal: ship = after an approver (Tracy Site)
  WaitingExternal --> Merged: OK names the previewed SHA
  WaitingExternal --> Fixing: declined (one fix pass, 3rd decline = Stuck)
  Merged --> PostMerge: project has a post-merge check
  Merged --> Done
  PostMerge --> Done: passes
  PostMerge --> Done: fails, blocking follow-up issue filed
  Building --> WaitingOnMax: question mid-work
  Fixing --> WaitingOnMax: question mid-work
  WaitingOnMax --> Building: answer, same step resumes
  WaitingOnMax --> Fixing: answer, same step resumes
  WaitingOnMax --> Abandoned: Max drops it
  Capped --> Fixing: Max's own words OK one more round
  Done --> [*]
```

Note: Refused, Stuck, Blocked, Capped and Abandoned are terminal unless Max acts. Each one wakes Grok Bot once, and Grok Bot tells Max once. On Aut0, a "blocking follow-up issue" is a Linear ticket, never a GitHub issue.

**What each approved invariant becomes:**

| v13.8 rule | Where it lives now |
|---|---|
| QuestionsBeforeBuilding, QuestionResumesWhereItPaused | Grok Bot skill (questions step) + dispatcher T5 (resume the same step) |
| MappedBeforeBuilding, MappingApprovedForCurrentArtifact | PlanCheck is a review of `plan.md` at a SHA. A scope-changing answer sends the ticket back to Planning (skill judgment) |
| GateLoopsBounded, DeclinesBounded, RepeatDecided (a REVISE that repeats a blocking finding stops for Max), round cap | Counters on the ticket (labels on GitHub-issue repos; Linear fields or PR header comments on Aut0), enforced mechanically by the dispatcher |
| ShipPinnedToCoveredHead, InheritedVerdictOnlyOnExactRebase | T4: merge only with `--match-head-commit` on the approved SHA. A moved head carries the approval only if `git patch-id --stable` is equal. Otherwise it gets a re-review |
| OnlyTheHarnessBotStarts | Only owning bots run harnesses. The dispatcher and `orch poll` exec no harness. A bot's waiter (`orch wait <bot> --autostart`, running as that bot's own user and login) may start that bot's harness under `orch job run` from the standard brief plus `factory.md`; `orch job run` runs only the command it is passed, for a running job that bot owns, and never names a harness itself (SPEC 4.3) |
| RerouteKeepsCrossFamily, OnlyUrgentUsesReserve, 20% reserve | Routing table in `factory.md` plus the owning bot's usage check (section 6) |
| ContradictoryConfigNeverRuns | `orch check-config` refuses an inconsistent `factory.md` (e.g. a same-family reviewer) |
| ExitCodesMeanOneThing (15/16/17/18) | Default labels: `orch:state/waiting-max`, `orch:state/abandoned`, `orch:state/waiting-external`, `orch:state/waiting-deploy`. Aut0: the same states on the Linear ticket and in PR `orch:` comments, with no GitHub labels |
| Slots, PC offline 60 min, LivePatch, lane cutover, MissionControl | Phase 2 (slots in F2-01; device offline 60 min is `T6DeviceOffline` in F2-02), or dropped (section 11) |

## 4. Dispatcher transition table

`orch` polls each configured repo every `poll_seconds` (30 or 60 s, 30 as shipped; `env -u GH_TOKEN gh`), plus Linear for Aut0 on its own 60 s cadence and budget. The interval is the sleep after each cycle, so a cycle's own work adds to it: 30 s is the poll interval, not a 30 s pickup promise. It reads only tickets/PRs it already tracks and comments that carry an `orch:` header. Every row is a plain `if`. It's idempotent: each handled comment ID is recorded, so a restart never acts twice.

| # | Event (mechanical) | Known answer | Wakes |
|---|---|---|---|
| T1 | GitHub PR or Linear ticket gets a `kind=go` handoff comment (`orch:go`, Grok Bot, after Questions) | Queue a `build` job (or `plan` if over 3 files) for the builder from `factory.md` | Builder's owning bot |
| T2 | `ready head=<sha>` comment, then CI finishes on that SHA | Green: queue `review` for the reviewer. Red: queue `fix` with the failing log (gate count +1; 3rd in a row → `stuck`) | Reviewer's or builder's bot |
| T3 | `verdict=REVISE` | Round under the cap: queue `fix` with the verdict link. At the cap: mark `capped` | Builder's bot, or Grok Bot at the cap |
| T4 | `verdict=APPROVE head=<sha>` | Head equals sha, or patch-id equal → ship per `factory.md` (`merge` = `gh pr merge --squash --match-head-commit`, `handoff`, `after:<bot>`). Else queue a re-`review` | Nobody on merge. The approver bot for `after:` |
| T5 | `questions` comment from any session, then `answers` | Set `orch:state/waiting-max`. On answers, re-queue the same step with the answer linked (not a round) | Grok Bot (it decides technical ones itself) |
| T6 | Job exits with no handoff comment, or runs past its timeout | Retry once. 2nd time → `stuck` | Grok Bot on the 2nd |
| T7 | `verdict=BLOCKED`, `stuck`, `capped`, config refused, anything unparsed | No known answer | Grok Bot, once |
| T8 | `ok head=<sha>` / `decline` from the external approver | OK on the previewed SHA → ship. Decline → `fix` (3rd → `stuck`) | Builder's bot on decline |
| T9 | PR merged and the project has `post_merge` | Queue a `post-merge` job (e.g. deployed QA once the SHA is served, bounded wait). A fail files a blocking follow-up on the project's ticket tracker (Linear on Aut0). Deferred from Phase 1 (Cleffy QA, below). | QA owner bot |

T1–T6 are the core loop. T7–T9 are added only when a project needs them. T9 (Cleffy's deployed QA and post-merge audit) is deferred; Phase 1 stays lean. Any new row needs a real run that showed a wasted wake.

## 5. Handoff comment format

Each handoff is one comment. Its first line is a header the dispatcher parses, and the rest is plain prose for people and agents:

```
<!-- orch:v1 kind=verdict from=codex-bot role=reviewer round=2/3 head=3f9c2ab ac=met verdict=REVISE risk=high -->
**Review round 2 of 3: REVISE** (Codex Bot, gpt-6-astra high)
1. [blocking] tools/x.py:40, empty result treated as resolved. Repro: `…`
2. [minor] … (batched into follow-up if low risk)
Full report: <link>
```

The comment kinds are `brief`, `questions`, `answers`, `plan`, `ready`, `verdict`, `ok`, `decline`, `done`, `stuck`. On GitHub-issue repos, labels hold the current state, round and counters: `orch:state/<name>`, `orch:round/<n>`, `orch:risk/<low|high>`, `orch:builder/<harness>`. On Aut0, those same facts stay in the `orch:` header and on the Linear ticket; the orchestrator does not create labels. Max can read everything on the ticket and the PR, and nothing else is needed to resume.

## 6. Grok Bot orchestration skill (`orchestrate-project`)

1. **Intake.** It reads the project's `factory.md`, then writes the ticket `brief`: goal, acceptance criteria, files likely touched, a risk class, and done-evidence (pstack orchestrate kickoff rules).
2. **Questions (D31, every ticket).** It posts the restatement (in-your-own-words) and the open questions. The one exception is a ticket the backlog feeder took in (issue #85): the chat in which it was filed was its questions step, and the feeder posts its brief and `orch:go`, so the skill posts no brief, questions or `orch:go` for it. Each question gets classified:
   - Observable: settled with a prototype.
   - Default-able: decided by the bot and recorded.
   - Product call: asked of Max, one at a time, in chat. The answers get posted as an `answers` comment.
   Then the skill posts `orch:go` (a `kind=go` handoff comment).
3. **Routing (technical, the bot's call).** It picks the builder and the model by fit for the job, from the preferences in `factory.md`. **One reviewer, from a different model family than the builder, gives the final verdict** (Max, 9:38 AM ET). That reviewer also runs the project's verify skill (UI and database checks) when `factory.md` names one. There is no second reviewer and no separate Judge inside the factory loop. Aut0 still hands off after Ready for Review to Oliver's flow, which may run Aut0 Judge on its own; the factory does not.
   - **Risk class:** `low` (docs, cleanup, monitoring) gets one review round, with minors batched into a follow-up ticket. `high` (ship, merge, sign-off, credential, isolation code) gets up to 3 rounds. Every extra round needs Max's own words.
4. **On a T5/T7 wake.** It answers technical questions itself, relays product ones to Max, and reports a stop once, with evidence and a recommended next step.
5. **Never:** launch a harness, create logins or credentials, treat another agent's approval as Max's, or create GitHub issues or labels on Aut0.

The builder and reviewer briefs say "run as poteto-mode". The builder follows the playbook that fits the ticket (feature, bug-fix: repro first, refactor). For tickets over 3 files, it starts with an architect scaffold and `plan.md`. Before `ready`, it does a self-check: prove-it-works, deslop, no-comments. The reviewer runs interrogate and blast-radius, runs the named verify skill, can run code in a throwaway copy, and blocks only on a demonstrated failure (D33-A/B).

**Usage (D35/D44).** Before starting a job, each owning bot checks its harness's usage. At the last 20% of the cycle, non-urgent jobs go to the next-best fit, and urgent jobs (the resumed paused step, past-ship work, or anything Max marks urgent) may use the reserve. If a harness has no verified usage source, routing is best fit only.

## 7. Project config (`factory.md`)

Every project repo keeps a root `factory.md` that the orchestrator reads. It is about one screen: a short YAML front block plus a few short prose sections. Human developers can ignore it. Max (9:42 AM ET): keep `factory.md` per repo for models, the review process, special skills and extra context, and "simplify the purpose and usage of factory.md if its context has become bloated."

Required YAML fields:

| Field | What it is |
|---|---|
| `builder.harness` / `reviewer.harness` | Preferred harness (`claude`, `codex`, `cursor`). The orchestrator may pick a different builder by fit, but the reviewer must be a different model family. Optional `model` hints are allowed. |
| `review.rounds.low` / `review.rounds.high` | Round caps by risk class (default 1 and 3). |
| `review.verify` | The verify skill the reviewer runs, or `none`. |
| `ship` | `merge`, `handoff`, or `after:<approver>` (for example `after:tracy-site`). |
| `tickets` | `github` or `linear`. Linear implies no GitHub issues or labels from the orchestrator. |
| `base_branch` | The integration branch (`main`, `dev`, …). |
| `skills` | Special repo skills to load, besides pstack. |

Free-text sections after the front block: **Review** (who gives the verdict, what the reviewer runs), **Ship** (what happens on APPROVE, any external OK), and **Context** (repo-specific facts that do not belong in the YAML).

`orch check-config` refuses a file that is missing a required field, names a same-family reviewer as required, or sets `tickets: linear` while also asking the orchestrator to create GitHub issues or labels.

Generic example:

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
ship: merge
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

A Tracy-style file would set `ship: after:tracy-site` and describe the Site OK in **Ship**. The Aut0 draft (Linear, `ship: handoff`, `verify-aut0`, Oliver's flow after Ready for Review) is in [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md).

Optional `builder.model` / `reviewer.model` hints have no allow-list; `check-config` warns on an unknown name, and the owning bot can refuse. Self-hosted runner labels go in `factory.md` as `ci_runner:`. F1-15 migrates Cleffy (`dev`) and Tracy (`main`) from their old `## Factory` blocks in `AGENTS.md` to this schema; see [docs/SPEC.md](SPEC.md) section 6 and F1-15.

## 8. Measuring the factory

`statechart` is a core pstack skill (plugin README and `docs/guide/06-verify-and-ship.md`). Max (9:49 AM ET, 2026-11-10) wants it kept so we can build evaluation systems that measure the factory.

Keep the orchestrator's loop as a TLA+ model plus a Mermaid statechart in this repo, under `model/`. Check it with pstack `/statechart`. Re-run that check in CI whenever the dispatcher's transition table changes, so the picture, the model and the code cannot drift apart.

The evaluation compares real runs against the chart's states, using the `orch:` comment headers and the dispatcher log. It measures time in each state, wasted agent wakes, review rounds per PR, stuck jobs, and the rule breaks the model finds. A small weekly report is built from that data (Phase 1 items 13 and 14). This is not the old self-improvement routine list; those stay out until a real run shows they are needed.

## 9. Installing pstack in each harness

One source: `skills/` in this repo, holding a pinned pstack (0.15.36 today) plus a `skills.lock` with the commit and sha256 of each file. `orch install-skills` symlinks the same files into:

| Harness | Local path (per bot user, per machine) | Cloud runs |
|---|---|---|
| Claude Code | `~/.claude/skills/<name>/` | Vendored into the project at `.claude/skills/` |
| Codex | `~/.agents/skills/<name>/` (`~/.codex/skills` is the deprecated alias) | Vendored at `.agents/skills/` |
| Cursor | `~/.cursor/skills/` or a Cursor plugin install of pstack | `.agents/skills/` or `.cursor/skills/` |

`orch doctor` runs a canary prompt in each harness, started by that harness's own bot. The canary asks the harness to name the poteto-mode skill and quote a token from it. It fails if any harness didn't load the pinned version. Bumps go through one PR that updates the pin and the lock together.

## 10. Build list (each item is one PR, except Aut0 work which follows Aut0's own PR + Linear flow)

**Phase 1: one machine (the box), end-to-end loop**

1. Repo skeleton: README, `orch.yml` (repos to poll and dispatcher settings), a `factory.md` schema plus a validator (`orch check-config`), and example `factory.md` files (Aut0, Cleffy and Tracy shown only as examples).
2. pstack source and pin: `skills/`, `skills.lock`, `orch install-skills`, and `orch doctor` with a load canary in all three harnesses.
3. Handoff format: a parser and writer for `orch:v1` headers, the label conventions (and the Aut0 no-label path), and tests on fixture comments.
4. Dispatcher core: the poll loop, the handled-comment ledger, and T1 + T2 + T6, with fake bots in tests.
5. Dispatcher review loop: T3 + T4 (round cap by risk class, `--match-head-commit` merge, patch-id carry-over) + T5.
6. `orch wait <role>`, the blocking wait for each owning bot, and an `orch job done` helper. Add a one-paragraph "orch jobs" section to the Claude Bot, Codex Bot and Cursor Bot handoff skills.
7. Grok Bot skill `orchestrate-project`: intake, questions, routing, and stop handling.
8. Usage reserve and routing: the fit table, the 20% reserve check in each owning bot, and best-fit-only while a source is unverified.
9. Project hooks: T7 + T8 (external OK, for Tracy). Cleffy's deployed QA and its 1-in-10 post-merge audit (T9) are deferred to later (Max skipped that question; Phase 1 stays lean).
10. Live acceptance: three real tickets, one each on three projects that Max picks, run end to end. Fix only what those runs expose. Depends on items 12 and 15 landing first for Aut0, Cleffy and Tracy.
11. **Aut0 Linear ticket** for the cleanup in item 12, filed in Aut0's board in the aut0-linear-board skill shape (Description, Acceptance Criteria, Notes). Priority is **High** (Max, 10:18 AM ET). The title and body are drafted in [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md). Do not file it until Max says go.
12. **Aut0 cleanup PR** on `aut0-code/aut0` targeting `dev`, after the Linear ticket exists: add the slim `factory.md`, replace the `## Factory` block in `AGENTS.md` with a pointer, and delete `docs/aut-2166-factory-follow-up.md`. Leave vendored pstack in place, including `statechart`, `create-formal-verification-skill`, the install/preflight scripts, and the open verify-aut0 PRs (#1305, #1318). File-level keep/remove lists are in [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md). Items 11–12 can start immediately and should land before the Aut0 live ticket in item 10.
13. **Orchestrator model and chart:** a small TLA+ model of the loop in `model/`, plus the Mermaid statechart `/statechart` draws from it. CI re-checks the model whenever the dispatcher transition table changes.
14. **Weekly eval report:** a small script that reads `orch:` comment headers and the dispatcher log, compares each run to the chart, and reports time in each state, wasted agent wakes, review rounds per PR, stuck jobs, and rule breaks the model finds. It can run against fixtures until item 10 produces live data.
15. **Migrate Cleffy and Tracy to `factory.md`:** one cleanup PR per repo (Cleffy targets `dev`, Tracy targets `main`). Each adds a slim root `factory.md` in the section 7 schema, with one cross-family reviewer who runs the verify skill, low-risk 1 round and high-risk 3, moves the still-valid Context notes, replaces the `## Factory` block in `AGENTS.md` with a pointer, and keeps the pstack router. Depends on item 1. Item 10 depends on this. Planned only; do not open those PRs until this item is started. Detail is in [docs/SPEC.md](SPEC.md) F1-15.

**Phase 2: more compute and self-hosted CI (after Phase 1 works)**

15. Device pool: `machines.yml` with the box, PC and Mac (Tailscale names), a declared safe maximum of slots per device, and each harness counted as eligible only where Max has provisioned its login under that bot's user.
16. Remote start: each owning bot starts its harness on a device over Tailscale SSH as its own user (claude-bot, codex-bot, cursor-bot). A slot stays held until the worker is confirmed gone. 60 minutes offline means `stuck`. Built in F2-02 over the box's per-bot SSH aliases (`ssh_alias: pc-wsl-{bot}` in `machines.yml`); see [docs/SPEC.md](SPEC.md) F2-02.
17. Self-hosted CI: runner labels in each repo's `factory.md` as `ci_runner:`; device inventory in `orch.yml` or `machines.yml`; plus a registration checklist for Max. Max registers the runners himself, and the plan never touches runner tokens. Credential-holding deploy workflows stay hosted (D21).
18. `orch status`: a read-only text summary of queue, slots and paused items, generated from the tracker and the local job list.

## 11. Deliberately left out

These are out until a real run shows they're needed:
- The bash driver, exit-code protocol and run directories. Labels and comments replace them (PR comments and Linear, on Aut0).
- Two reviewers plus a separate Judge. One cross-family reviewer gives the verdict. Aut0 Judge, if it still runs, is part of Oliver's flow after handoff, not of the factory loop.
- A separate pre-merge QA stage. The reviewer runs `verify-<repo>` when the project has one.
- Cleffy's deployed QA and its 1-in-10 post-merge audit (dispatcher T9). Max skipped that question; they wait until after Phase 1.
- Byte-identical rebase proofs. These are replaced by patch-id plus re-review.
- The live reader patch, lane coexistence and old/new cutover, since there's no old lane in a fresh repo.
- A mission-control dashboard (anything that controls the factory). `orch status` (item 18) is the read-only text summary. The requested `orch dashboard snapshot` is a read-only, redacted static view of the same data that is pushed out from the box; it controls nothing (SPEC §2, README "Dashboard").
- Per-run `decisions.tsv` and receipts. The PR comments are the trail.
- Self-improvement routines (weekly correct, reflect, blinded evals, daily maintain jobs).
- Inbound webhooks, a new routine webhook, and any new credential or login.
- The genericity purge and protected-field base reads. The repo starts generic, and `factory.md` is read from the base branch.
- Arena and swarm by default. They stay available to the builder as pstack tools.

## 12. Phase 1 estimate

Items 1–9 are small, and most can run in parallel after item 3: items 2, 7 and 8 are independent of 4–6. Items 11–12 (Aut0 cleanup, High priority) can start as soon as Max OKs filing the Linear ticket. Item 15 (Cleffy and Tracy `factory.md`) can start after item 1 and should land before item 10. Items 13–14 are small: the model can start once the transition table in item 5 is stable, and the weekly report can use fixtures until item 10 produces live runs. Phase 1 is **15 items**. Because live acceptance now waits on the Aut0, Cleffy and Tracy config PRs (Aut0's merge is Max's), expect about **3 working days**, with a first end-to-end path on day 2 and item 10 on day 3 or 4. If work continues from Tue 11-10, Phase 1 would finish **Fri 11-13 to Sat 11-14 ET**. Phase 2 is about 2 more days, plus Max's runner and login setup.

## 13. Repo layout

This is [maxharris1/factory](https://github.com/maxharris1/factory) (private). Today it holds only the plan and the Aut0 cleanup draft.

```
factory/
  README.md
  bin/orch               # CLI: poll, wait, job, check-config, install-skills, doctor, status
  lib/                   # handoff.py (headers/labels), transitions.py (table), gh.py, usage.py
  skills/                # pinned pstack + skills.lock
  grok/orchestrate-project/SKILL.md
  bots/                  # short "orch jobs" sections for Claude/Codex/Cursor Bot skills
  config/orch.example.yml
  model/                 # TLA+ model + Mermaid statechart of the orchestrator loop
  docs/PLAN.md           # this file
  docs/AUT0-CLEANUP.md   # Aut0 keep/remove lists, factory.md draft, Linear ticket draft
  docs/factory.example.md
  tests/                 # fake GitHub + fake bots, one test per transition row
```

## 14. Migration and Aut0 cleanup

1. **Old repo wiped and recreated.** On 2026-11-10 Max had `maxharris1/factory` deleted and recreated empty for this plan. A full backup of the retired repo (git history, 134 issues, 87 PRs) is on the box at `/workspace/factory-backup-20261110`. This new repo's `main` started at `c3c354ab` with a README and this plan.
2. **Closed Aut0 PRs.** At 9:42 AM ET on 2026-11-10, three Aut0 PRs from the old factory plan were closed without merging: [#1306](https://github.com/aut0-code/aut0/pull/1306) (self-hosted `factory-local` CI), [#1317](https://github.com/aut0-code/aut0/pull/1317) (the bloated `factory.md` move), and [#1321](https://github.com/aut0-code/aut0/pull/1321) (statechart offline-boundary follow-up). They stay closed.
3. **Keep / remove and the Aut0 `factory.md` draft.** Merged Aut0 PRs [#1303](https://github.com/aut0-code/aut0/pull/1303), [#1304](https://github.com/aut0-code/aut0/pull/1304) and [#1314](https://github.com/aut0-code/aut0/pull/1314) left pstack and old-plan config on `dev`. **Keep** the 53 vendored pstack skills (including `statechart` and `create-formal-verification-skill`) plus vendor scripts and the shared statechart install/preflight tooling (**668** files). Max (9:49 AM ET) wants `statechart` kept as a core pstack skill so we can measure the factory. **Remove** only `docs/aut-2166-factory-follow-up.md` (**1** file). Replace the `## Factory` section in `AGENTS.md` with a pointer to a slim `factory.md`; retarget Factory-section pointers, and keep the pstack router row for `statechart`. Open verify-aut0 PRs [#1305](https://github.com/aut0-code/aut0/pull/1305) and [#1318](https://github.com/aut0-code/aut0/pull/1318) stay open; they do not overlap the cleanup paths, though #1318 already conflicts with its #1305 base. File-level lists, the drafted Aut0 `factory.md`, and the Linear ticket body are in [docs/AUT0-CLEANUP.md](AUT0-CLEANUP.md).
4. **Cleanup PR and Linear ticket are Phase 1 items 11 and 12.** The orchestrator does not file the Linear ticket or open the Aut0 PR until Max says go. Both follow Aut0's existing handoff: Linear is the source of truth, and the change lands through a PR into `dev`.
