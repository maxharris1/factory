---
base_branch: main
tickets: github
# mode: bootstrap
# follow_up:
#   backlog_label: hardening-backlog
#   max_depth: 1  # optional; recommended for a greenfield project. How many automatic follow-up promotions may chain from one original ticket, not counting any splits between them; 0 disables automatic promotion. Omitted, they may chain without limit. Follow-ups past the limit are parked under backlog_label, in any mode, and the done wake does not name them. Setting any value, 0 included, turns on depth tracking: before filing a follow-up, Factory reads the source issue and its ancestors as needed and stores the source issue's depths. If a read fails, the follow-up and the PR's done wake wait until a later poll succeeds
#
# For a new GitHub project, bootstrap defaults to 900 padded lines, 8 criteria
# and a padding factor of 1.2. The first review takes one focused pass. Only
# unmet core criteria, broken core behavior, failing required checks and security
# or data-isolation problems block. Later rounds check fixes for blockers.
# Factory parks polish and edge cases on a follow-up issue from round one.
# It creates the backlog label if missing. Choose a label distinct from both
# intake.label and intake.natural_label in orch.yml.
#
# To start production hardening, change mode to hardening and keep the same
# backlog label. This restores the usual review policy and defaults of 400
# padded lines, 5 criteria and a factor of 1.6. Each explicit plan field wins
# in either mode. Omit mode to keep existing repository behavior.
#
# Switching modes leaves parked issues open. In either mode the backlog label
# prevents intake and protects the issue from the 14-day stale sweep. Release
# one issue at a time by removing that label and adding factory:ready (or the
# project's custom intake label). QA, CI and hold requirements stay in force.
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
  # pre_ready:  # optional; a check the factory runs before a builder's ready counts, unless ci.required_checks already passed at that head; a clean update-from-main may leave it to the PR's own CI, whose green run at the pushed head then stands in for it, and it runs if that CI cannot decide; exit 75 means it could not run, so the ready waits and it is retried
  #   command: pytest -q tests/fast
  #   timeout_seconds: 300
  # block_on: any-failure  # optional; user-impact uses pstack's blocking bar and files follow-ups from round 1
  # stop_on: rounds  # optional; convergence goes on while blocking findings reach a new low, through one flat round
  # verify_unavailable: true  # optional; the verify skill may not be on the base yet, so the reviewer lists it as not run
ship: merge
# finish_line: merge  # optional; omitted, it follows ship. A Factory whose own orch.yml sets local_finish_line_cap stops at ready for review whatever ship and finish_line say
# min_factory_version: "1.0"  # optional; the oldest Factory that may work on this repo, quoted, N.N or N.N.N. `orch --version` prints yours. An older Factory, or one that cannot read the value, starts, posts and ships nothing here until it is updated; running jobs finish. Add it only after every Factory on the repo runs a version that knows it: an older one only warns about the key and carries on
# hold:  # optional; a PR with this label, or touching these paths, waits for an approver's ok
#   label: factory:hold
#   approver: alice  # one login; every Factory version reads it
#   approvers: [bob, carol]  # optional, beside approver, for a repo several Factories share. On each Factory only the listed logins its own orch.yml trusts may ok a held PR, and it needs at least one. Add it only after every Factory on the repo runs a version that knows it: an older one warns and accepts approver alone. Never turn approver into a list: an older Factory then refuses the whole file
#   paths: [factory.md, supabase/migrations/**]
# rule_engine: off  # optional; on lets the rule engine rule at the cap, repeat and moved-head sites
# plan:  # optional; the size line a plan must fit before its build starts
#   max_lines: 400
#   max_criteria: 5
#   padding_factor: 1.6  # estimate x factor, rounded up, must fit max_lines
# split:  # optional; omitted, automatic splits may nest without limit. At the limit, a ticket whose plan is over the size line keeps its PR open and waits for a decision, with a comment that says why
#   max_depth: 1  # recommended for a greenfield project. How many automatic splits may chain from one original ticket, not counting any follow-ups between them; 0 disables automatic splitting
# ci:  # optional; the bases CI runs on. A PR into another base gets no CI wait, and briefs ask for local results
#   branches: [main]  # must list base_branch; with local_gate set, a base not listed (a typo too) merges on that gate without waiting for CI
#   local_checks: [pytest]
#   silence_grace_minutes: 10
#   required_checks: [ci-ok]  # optional; when set, only these checks decide PR CI. A merge still waits for every workflow run of the PR to finish, optional jobs too; a failed optional job does not block
#   force_rerun_paths: [.github/workflows/**]  # optional; the default. A green head touching these waits for runs started after its commit; [] turns it off
# capabilities:  # optional; what a build or fix job's host must be able to use. A ticket line `Requires: docker` adds it for one ticket
#   docker:  # met only where the job's own bot user passes `docker info`; with no such host the job waits, flagged capability-unqualified
#     paths: [supabase/**]  # a build or fix whose Touches: paths or changed files match needs Docker, and never runs in a cloud sandbox
#     max_age_seconds: 1800  # 1-86400; how old that check may be. The poller repeats it every 10 minutes, so keep this above 600
# qa:  # optional; what the QA lane must run. The dispatcher queues qa jobs from it (section 4.2.1)
#   enabled: true
#   gate: report  # start here; move to gate: block only after the promotion bar in docs/architecture/qa.md. report posts the result and runs an advisory qa-evidence check on a QA PASS after APPROVE without holding ship; block gates ship and waits for the qa-evidence check
#   runners: [claude-cloud, cursor-cloud]  # one or two; the first is the primary
#   shootout: true  # every run goes to both runners; needs gate: report
#   # allocation:  # optional, not yet dispatched; a weighted split instead of shootout, cloud runners only
#   #   revision: 1  # integer 1-1000000000; bump when the weights change
#   #   weights:  # one entry per runner in runners; integers 0-100, total above 0. A weight of 0 is never chosen first but stays an eligible fallback
#   #     - {runner: claude-cloud, weight: 95}
#   #     - {runner: cursor-cloud, weight: 5}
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
#   timeout_minutes: 60  # 5-120. A queued QA job keeps the budget it was queued with;
#   # one whose stored budget is not 5-120 whole minutes gets 120.
skills:
  - verify-cleffy
---

## Context
PRs target `main`. Mention any repo-specific gotchas here, not in the YAML.
