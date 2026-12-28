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
    command: '"$ORCH_PYTHON" scripts/check_invariants.py --check-prose && "$ORCH_PYTHON" bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders && "$ORCH_PYTHON" -m pytest -q -p no:cacheprovider tests/test_eval_report.py && "$ORCH_PYTHON" scripts/run_fast_tests.py'
    timeout_seconds: 300
ship: handoff
finish_line: merge
rule_engine: on
ci_runner: factory-linux
skills: []
shared_paths: [README.md]
feeder:
  max_holders_per_path: 2
  exclusive_paths: [model/, lib/dispatch/qa.py, lib/brief/review.py, lib/dashboard_pages/mc_shell.py, lib/dashboard_page.py]
  required_checks: ["test (*)"]
qa:
  enabled: true
  gate: block
  visual_hold: false
  runners: [cursor-cloud, claude-cloud]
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
  timeout_minutes: 30
  fixtures:
    load: python3 scripts/qa_dashboard_reset.py reset --root /tmp/factory-qa-lane/run --lane lane-1 --run-id dashboard-qa-run
  exploration:
    enabled: true
    journeys: [dashboard-qa-run]
    minutes: 2
    actions: 3
  lane:
    boot: python3 -m pip install -q --require-hashes --target /tmp/factory-qa-lane/pkgs -r requirements.lock && PYTHONPATH=/tmp/factory-qa-lane/pkgs python3 deploy/qa-dashboard-lane.py
    base_url: http://127.0.0.1:8787/
    doctor:
      - curl -fsS -o /dev/null http://127.0.0.1:8787/status.json
hold:
  approver: maxharris1
  paths:
    - orch.yml
    - factory.md
    - AGENTS.md
    - CLAUDE.md
    - .github/**
    - skills/**
    - bin/guard/**
    - requirements*
    - pytest.ini
    - pyproject.toml
    - scripts/check_invariants.py
    - scripts/run_fast_tests.py
    - scripts/select_tests.py
    - scripts/shard_files.py
    - tests/conftest.py
    - tests/quarantine.py
    - tests/quarantine.txt
    - tests/shard.py
    - tests/test_factory_hold.py
    - lib/approve_rule.py
    - lib/approver_commands.py
    - lib/commands/ownership.py
    - lib/config_home.py
    - lib/config_move.py
    - lib/config_overlay.py
    - lib/dispatch/caps/**
    - lib/dispatch/comments.py
    - lib/dispatch/core.py
    - lib/dispatch/detail.py
    - lib/dispatch/helpers.py
    - lib/dispatch/holds.py
    - lib/dispatch/jobs.py
    - lib/dispatch/merge_queue.py
    - lib/dispatch/ownership.py
    - lib/dispatch/qa.py
    - lib/dispatch/ship.py
    - lib/dispatch/types.py
    - lib/dispatch/verdict/**
    - lib/factory_md.py
    - lib/feeder/runner.py
    - lib/github_actions.py
    - lib/github_app_token.py
    - lib/handoff.py
    - lib/harness_env.py
    - lib/hold.py
    - lib/hook_t8.py
    - lib/orch_settings.py
    - lib/orch_yml.py
    - lib/outbound.py
    - lib/ownership.py
    - lib/poll/linear.py
    - lib/poll/source.py
    - lib/pre_ready.py
    - lib/pre_ready_ci.py
    - lib/project_rules.py
    - lib/qa_cloud.py
    - lib/queue.py
    - lib/rule_engine.py
    - lib/secret_scan.py
    - lib/update_check.py
    - lib/version.py
    - lib/write_gate.py
---

## Context
- PRs target `main`; titles follow `#<issue>: <type>(<scope>): <subject>`.
- Run targeted tests for touched files with `env -u ORCH_DB`, plus `python scripts/check_invariants.py --check-prose`.
- Never read credentials, runner tokens, or `FACTORY_WEBHOOK_*` values. Exception: an account's own process may use its own login to read its usage, and the token does not leave that process (Max, 2:23 PM ET Dec 5, 2026: "lets proceed wit hthe cursor usage read fix").
- Run GitHub CLI as `env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN gh`.

## Risk & Invariants

Factory autonomously polls GitHub and Linear across repositories, dispatches
jobs to remote harnesses, runs live QA and publishes read-only snapshots to
the Mission Control dashboard. A retry can duplicate work if the poller
loses track of jobs it already dispatched.

Require human review for changes to trust roots, approver checks, credential
or token handling, redaction, GitHub Actions workflows, and merge or ship
gates (including `rule_engine`). A stale approval must never authorize new
work. SQLite schema migrations and changes to locking also need human
review because a stalled poller blocks every repository.

Isolated unit tests, documentation, and read-only metrics or UI tweaks can
merge without human sign-off when they preserve those boundaries and
redaction, no hold applies, and CI and required QA pass.

Ask Max before changing approval policy, switching enforcement gates on or
off, altering user-visible workflow states or adding paid providers or secrets.
