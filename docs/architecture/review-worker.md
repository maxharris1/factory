# Review worker

`lib/review_worker.py` runs a `claude` or `codex` CLI as a shadow reviewer for
`lib/reviewer_trial.py`. It is off by default and nothing in production code
turns it on. This page says what bounds a worker, how to validate it locally,
and what a human reviewer needs to see before enabling one.

## Isolation boundaries

- **Environment.** `build_worker_env` keeps only `PATH`, `LANG`, `TERM`, `TZ`,
  `HOME` and `LC_*`, adds the harness's own variables and the account home, and
  passes the result through `harness_environ`. That drops every token variable
  and refuses a run whose `HOME` can reach the approver `gh` profile
  (`approver_profile_exposed`).
- **Filesystem.** Each review gets a fresh 0700 scratch directory holding its
  cwd and `TMPDIR`, removed when the review ends. The bound probe gets its own
  temporary cwd.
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
py="$(command -v python3)"; home="$(mktemp -d)"
env -i PATH= HOME="$home" PYTHONUSERBASE="$("$py" -m site --user-base)" \
  "$py" -m pytest -q -p no:cacheprovider tests/test_review_worker.py
ls -A "$home"   # expect no output: nothing wrote to HOME
```

Run it from the repository root. `PYTHONUSERBASE` lets a user-installed pytest
load; it points at packages, not credentials. In a virtualenv or CI it changes
nothing.

## Enablement checklist

Enabling a worker means a change that builds `ReviewWorkerConfig` with
`reviewed=True, isolated=True` and calls `build_review_adapter` from production
code. Its PR must show:

1. The local validation command passing on the PR head, with `ls -A` printing
   nothing.
2. The `probe_worker_bounds` report for the exact CLI to be used, with
   `unmet == ()`, next to that CLI's `--version` output.
3. A dedicated `account_home` for the worker, and no `approver_profile_exposed`
   refusal from the production `approvals`.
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
  The worker keeps no state beyond its removed scratch directory, so there is
  nothing to clean up.
