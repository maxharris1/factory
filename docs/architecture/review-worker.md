# Review worker

`lib/review_worker.py` runs a `claude` or `codex` CLI as a shadow reviewer for
`lib/reviewer_trial.py`. It is off by default and nothing in production code
turns it on. This page says what bounds a worker, how to validate it locally,
and what a human reviewer needs to see before enabling one.

## Isolation boundaries

- **Environment.** `build_worker_env` keeps only `PATH`, `LANG`, `TERM`, `TZ`,
  `HOME` and `LC_*`, adds the harness's own variables and the account home, and
  passes the result through `harness_environ`, which drops every token
  variable. `account_home` sets only the harness's config directory
  (`CLAUDE_CONFIG_DIR` or `CODEX_HOME`); the worker's `HOME` stays the
  service's own `HOME`.
- **Approver profile.** `harness_environ` refuses a run whose `HOME` can reach
  the approver `gh` profile (`approver_profile_exposed`) only when `approvals`
  has `app_trust=True` and a `gh_config_dir`. With `approvals=None`,
  `app_trust=False` or no `gh_config_dir`, no check runs and nothing keeps the
  worker away from a profile under the service's `HOME`.
- **Filesystem.** Each review gets a fresh 0700 scratch directory holding its
  cwd and `TMPDIR`, removed when the review ends. The bound probe gets its own
  temporary cwd. Anything the CLI writes under `account_home`, including
  during the probe, stays there.
- **Input.** The prompt is `build_review_prompt` over the frozen payload only.
  It goes in on stdin, never in argv. Private cases never reach the worker.
- **Tools.** Claude runs with `--tools ""`, `--strict-mcp-config`,
  `--setting-sources ""`, `--disable-slash-commands` and
  `--no-session-persistence`. Codex runs with `-s read-only`,
  `approval_policy="never"` and `--skip-git-repo-check` in the scratch cwd.
- **Cost and time.** `--max-budget-usd` carries the request's ceiling, which
  must not exceed `max_cost_usd`. `timeout_seconds` bounds the run and
  `kill_grace_seconds` bounds teardown.
- **Process tree.** The worker runs under a `PR_SET_CHILD_SUBREAPER` reaper, so
  its orphans stay reachable. Teardown signals the reaper, then runs
  `Tree.kill_round` until no tagged process or pipe holder is left, then
  `killpg`. A host without `/proc` cannot track the tree and fails closed.
- **Output.** Stdout is capped at 4 MiB and parsed strictly. A model the stream
  does not attest, an error event or a response off the schema is an error,
  not a verdict.

## Bound matrix

`REQUIRED_FLAGS` names the CLI flag that enforces each bound. Before the first
review, `probe_worker_bounds` reads the CLI's help (`claude --help`,
`codex exec --help`) and refuses the worker with `unmet_bound:<bound>` for
each flag it does not list. The probe is the gate; the status column records
what it found on 2026-12-14.

| Bound | Claude flag | Codex flag |
| --- | --- | --- |
| `model` | `--model` | `--model` |
| `cost_ceiling` | `--max-budget-usd` | `--max-budget-usd` |
| `schema` | `--json-schema` | `--output-schema` |
| `stream` | `--output-format` | `--json` |
| `no_tools` | `--tools` | n/a |
| `no_mcp` | `--strict-mcp-config` | n/a |
| `no_persistence` | `--no-session-persistence` | n/a |
| `no_slash` | `--disable-slash-commands` | n/a |
| `no_settings` | `--setting-sources` | n/a |
| `sandbox` | n/a | `--sandbox` |
| `cwd` | n/a | `--cd` |
| `no_repo` | n/a | `--skip-git-repo-check` |

| Harness | Version probed | Status |
| --- | --- | --- |
| Claude | 2.1.322 | All 9 bounds met. |
| Codex | stock CLI | `unmet_bound:cost_ceiling`: it has no `--max-budget-usd`, so the worker stays refused. |

Re-probe a CLI by running its help command yourself. Help needs no login and
no quota.

## Preflight refusals

`build_review_adapter` enables the adapter only when it collects no refusal.
Preflight runs before anything launches:

| Refusal | Cause |
| --- | --- |
| `isolation_required` | `isolated` is not `True`. |
| `unreviewed_config` | `reviewed` is not `True`. |
| `model_invalid` | The model id is not a valid model token. |
| `model_family_mismatch` | The model is not Anthropic for Claude or OpenAI for Codex. |
| `paid_provider_disabled` | The model descriptor is not `paid=False`. |
| `model_unavailable` | The model descriptor is not `available=True`. |
| `missing_limit:max_cost_usd` | No finite positive cost ceiling. |
| `missing_limit:timeout_seconds` | No finite positive timeout. |
| `missing_limit:kill_grace_seconds` | No finite positive teardown grace. |
| `approver_profile_exposed` | The worker's `HOME` reaches the approver `gh` profile. |
| `launch_blocked: <error>` | The environment or the bound probe could not be built or run. |
| `unmet_bound:<bound>` | The CLI's help does not list a flag from the bound matrix. |

## Local validation

This command runs every review-worker test with an empty `PATH` and a fresh
`HOME`. The tests launch only stand-in worker scripts by absolute path, so they
need no `claude` or `codex` install, no login and no quota:

```sh
test -r /proc/self/stat &&
py="$(command -v python3)" && home="$(mktemp -d)" &&
env -i PATH= HOME="$home" PYTHONUSERBASE="$("$py" -m site --user-base)" \
  "$py" -m pytest -q -rs -p no:cacheprovider tests/test_review_worker.py &&
test -z "$(ls -A "$home")" &&
echo "review-worker validation passed"
```

Run it from the repository root on Linux with a readable `/proc`; elsewhere
the first step fails and the test plugins cannot track child processes. The
run passes only when it exits 0 and prints `review-worker validation passed`.
Any other result is a failure: a missing pytest, a collection error, a failed
test or a file written to `HOME` each stop the chain with a nonzero status.
`-rs` lists every skipped test; a pass that skips the `@launches` tests does
not count for the checklist. `PYTHONUSERBASE` lets a user-installed pytest
load; it points at packages, not credentials. In a virtualenv or CI it changes
nothing.

## Enablement checklist

Enabling a worker means a change that builds `ReviewWorkerConfig` with
`reviewed=True, isolated=True` and calls `build_review_adapter` from production
code. Its PR must show:

1. The local validation command on the PR head: exit 0, the
   `review-worker validation passed` line, and no skipped test in the `-rs`
   summary.
2. The `probe_worker_bounds` report for the exact CLI to be used, with
   `unmet == ()`, next to that CLI's `--version` output.
3. The worker's effective `HOME`, read from `build_worker_env` with the
   production `base_env`, `account_home` and `approvals`. A dedicated
   `account_home` moves only the harness config directory, not `HOME`. Then
   either the production `approvals` has `app_trust=True` and the approver
   `gh_config_dir`, and the build returns without `approver_profile_exposed`,
   so the check actually ran; or evidence of equivalent separation: the
   effective `HOME` belongs to an account that cannot read the approver
   profile, and the profile is neither inside that `HOME` nor its
   `.config/gh`.
4. The model descriptor: the harness's family, `paid=False`, `available=True`.
5. Finite positive `max_cost_usd`, `timeout_seconds` and `kill_grace_seconds`,
   with `max_cost_usd` at or under the shadow spec's `max_budget_usd`.
6. The host has a readable `/proc` and can become a child subreaper; the
   `@launches` tests ran there rather than being skipped.
7. A human reviewer's approval of that PR, and Max's sign-off, because it
   switches an enforcement gate on.
8. The rollback step below, named in the PR.

## Default-off and rollback invariants

- `ReviewWorkerConfig` and `ReviewAdapter` default `reviewed` and `isolated`
  to `False`, and `max_cost_usd` to `None`. A default config refuses with
  `isolation_required` and launches nothing.
- No module in `lib/`, `bin/` or `scripts/` other than `lib/review_worker.py`
  calls `build_review_adapter`. No `orch.yml` or `factory.md` key enables a
  worker.
- `tests/test_review_worker.py` pins both. A PR that wires a worker in must
  change that test, which makes the change visible to review.
- Rollback: revert the enabling change, or set `reviewed=False`. The next
  `build_review_adapter` refuses with `unreviewed_config` before any launch.
- Rollback removes nothing. Each review's scratch directory is already gone
  when that review ends. `account_home` is the CLI's own config directory, and
  whatever the CLI wrote there while enabled, from the bound probe or a review
  (sessions, caches, `tmp/`, settings), stays after rollback. Inspect and
  delete it as a separate step if the account is retired.
