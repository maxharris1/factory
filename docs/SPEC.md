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
| 5 | [5. Handoff comment format](architecture/handoff-format.md#5-handoff-comment-format) | [architecture/handoff-format.md](architecture/handoff-format.md) |
| 8 | [8. Review and merge rules](architecture/handoff-format.md#8-review-and-merge-rules) | [architecture/handoff-format.md](architecture/handoff-format.md) |
| 10 | [10. Security](architecture/security.md#10-security) | [architecture/security.md](architecture/security.md) |
| 7 | [`grok_bot` routing](architecture/routing.md#grok_bot-routing) | [architecture/routing.md](architecture/routing.md) |
| 7 | [Intake and feeder ranking](architecture/routing.md#intake-and-feeder-ranking) | [architecture/routing.md](architecture/routing.md) |
| 7 | [Project devices](architecture/routing.md#project-devices) | [architecture/routing.md](architecture/routing.md) |
| 13 | [13. Phase 2 (later add-ons)](architecture/routing.md#13-phase-2-later-add-ons) | [architecture/routing.md](architecture/routing.md) |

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

In the example, "QA storage" is [QA storage and evidence intake](architecture/qa.md#qa-storage-and-evidence-intake), and "Project devices" is [Project devices](architecture/routing.md#project-devices).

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
