---
base_branch: main
tickets: github
builder:
  harness: claude
reviewer:
  harness: codex
routing:
  budget: medium
review:
  rounds:
    low: 1
    high: 3
  verify: none
  followup_from_round: 4
  block_on: user-impact
  stop_on: convergence
  start_before_ci: true
  pre_ready:
    command: '"$ORCH_PYTHON" bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders && "$ORCH_PYTHON" -m pytest -q -p no:cacheprovider tests/test_eval_report.py && "$ORCH_PYTHON" -m pytest -q -p no:cacheprovider -m fast'
    timeout_seconds: 300
ship: handoff
finish_line: merge
rule_engine: on
ci_runner: factory-linux
skills: []
shared_paths: [docs/SPEC.md, docs/architecture/, docs/archive/, docs/decisions/, docs/plans/, README.md, lib/dashboard_pages/README.md]
feeder:
  max_holders_per_path: 2
  exclusive_paths: [model/, lib/dispatch/qa.py, lib/brief/review.py, lib/dashboard_pages/shell.py, lib/dashboard_page.py]
  required_checks: ["test (*)"]
qa:
  enabled: true
  gate: report
  visual_hold: false
  runners: [claude-cloud, cursor-cloud]
  claude_cloud:
    environment: factory-qa
  cursor_cloud:
    environment: factory-qa
  profile: none
  verify: verify-factory
  paths:
    - deploy/factory-dashboard-http.py
    - deploy/qa-dashboard-lane.py
    - lib/dashboard*.py
    - lib/dashboard_pages/**
    - lib/dashboard_static/**
  lanes: 1
  lane:
    boot: python3 -m pip install -q --target /tmp/factory-qa-lane/pkgs -r requirements.txt && PYTHONPATH=/tmp/factory-qa-lane/pkgs python3 deploy/qa-dashboard-lane.py
    base_url: http://127.0.0.1:8787/
    doctor:
      - curl -fsS -o /dev/null http://127.0.0.1:8787/status.json
hold:
  approver: maxharris1
  paths:
    - orch.yml
    - lib/hold.py
    - lib/orch_yml.py
    - lib/harness_env.py
    - lib/dispatch/holds.py
    - lib/approver_commands.py
    - lib/github_app_token.py
    - .github/**
    - factory.md
---

## Review
One reviewer from a different model family than the builder (Codex Bot) gives the verdict. `review.verify` is `none`; the reviewer reads the diff. With `review.start_before_ci: true`, the review starts when the builder's `ready` lands, without waiting for CI. The reviewer reads the CI result if it has finished and does not block or REVISE on CI status alone. Low-risk changes get one round. High-risk changes (anything touching ship, handoff, trust or the poller install) start with three rounds. With `review.stop_on: convergence` (issue #1112, part 4 of #1035), rounds then continue while each round cuts the open blocking findings to a new low, and one flat round (no new low) may still continue; the poller grants each such round itself and posts an "Extra round k" comment. Two flat rounds in a row, or a flat round that carries a blocker from the round before, stop the review and ask Max, even below the cap. The poller never grants a round for BLOCKED, `unsat=` or a stuck ticket. When a build or fix job hands off a `ready`, `orch job done` first runs `review.pre_ready` at its head under a 300-second limit (issue #510, `docs/decisions/510-pre-ready-check.md`). That is the config check and `tests/test_eval_report.py`, which holds the chart-consistency tests. It then runs every test marked `fast`. The registry of those test files is `FAST_TEST_FILES` in `tests/conftest.py`. A failure or a timeout refuses the handoff, and the job is not done.

The blocking bar is `review.block_on: user-impact` (issue #490). A reviewer REVISEs only for an unmet acceptance criterion, a failed gate (a test, check or build that fails on this head), a bug a user or the factory would hit in normal operation on a path this PR changed, or a shipped doc this PR made wrong. From round 1, reviewers use `[follow-up]` only for a concrete non-blocking bug, a missing edge-case test, or architectural debt worth scheduling, and omit cosmetic naming, docstring and style-preference nits. From round 2, a round checks the fix. The poller parks a trusted verdict's `[follow-up]` findings on one unlabelled issue per PR (issue #492), blocked by the PR. Later rounds add a comment to that issue while it is open, has no intake label, and has not been auto-closed by the weekly 14-day stale follow-up sweep (previously auto-closed issues are never reused even if reopened and unlabelled). The `done` wake names it, so Grok Bot, the orchestrator, triages it. `review.followup_from_round: 4` still decides when a variant of a rule an earlier round raised stops blocking. From round 4, such a variant does not block and is tagged `[follow-up]` only if it fits those categories. In rounds 2 and 3, the brief still tells the reviewer that a blocker breaking an earlier blocker's rule sets `repeat=`. Review goes on while the open blocking findings shrink to a new low, and one flat round (no new low) may still continue. Two flat rounds in a row, or a flat round that carries a blocker from the round before, stop the review; a `repeat=` that names an older round does not stop it alone.

## Ship
`ship: handoff`, `finish_line: merge`. Nothing ships before CI is green on the approved head, even though the review may start before CI finishes. An APPROVE on red CI queues a CI fix instead, and that fix is a gate retry, not a review round. On APPROVE of the covered head with green CI, the poller marks a draft PR ready and labels it `orch:state/merge-queue`. It then keeps watching the PR until it merges or closes. When the PR conflicts with `main`, the poller queues a Claude `update-from-main` job; an update that only takes one side of each conflict (or both sides, in a `shared_paths` file) keeps the approval, and any other update goes back to Codex for review. The poller squash-merges approved PRs one at a time, oldest approval first, and wakes Grok Bot (Factory) with a `done` wake once a PR is merged. Do not merge these PRs by hand. Two failed updates mark the ticket stuck (`update-failed-2`) and ask Max. Live App QA runs in report mode on the `claude-cloud` and `cursor-cloud` runners for diffs touching `qa.paths` (the Mission Control dashboard surface), posts its result, and does not gate a ship or hold a PR for visual review.

## Context
- PRs target `main`. Tickets enter the queue like any other project's: the feeder picks up an issue labelled `factory:ready`, opens its PR on `factory/issue-<n>`, Grok Bot posts the `brief` and `go`, and the build, review and fix jobs go through `orch wait`.
- Factory PR titles start with the source issue number.
- `orch.yml` also sets `ready_starts_review: true`: a trusted builder `ready` naming the PR head (`<!-- orch:v1 kind=ready from=claude-bot role=builder head=<sha> -->`, posted by a `trusted_logins` login) starts tracking an open PR and, unless CI on that head is red, queues Codex's round-1 review (`review.start_before_ci`), even with no `orch:state/` label (issue #59). A `ready` naming another head, or from anyone else, does not start tracking.
- CI is `.github/workflows/ci.yml`: pytest, the `check-config` steps and the statechart check. CI runs the full suite; a job runs only the tests for the files it touched, with `env -u ORCH_DB`.
- Never read credentials, runner tokens or `FACTORY_WEBHOOK_*` values. Run GitHub as `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh`.
