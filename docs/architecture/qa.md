# QA evidence on the dashboard

A direct host with DASHBOARD_QA_EVIDENCE_DIR set serves /qa/runs/<run_id> and its lane files without a copy. It looks the run up read-only in orch.db and reads the evidence root through serve_qa in lib/qa_evidence.py. No index.html is written. A host that leaves the variable unset serves the pushed qa/ tree under DASHBOARD_DIR as before. Setting the variable without direct mode is a configuration error. `--check` refuses a root that is missing, not a directory, or reached through a symlink. A database or root that cannot be opened answers 503 with snapshot-unavailable. When signed-in reads are required, a request without a session gets 401 before any evidence is touched.

## Local evidence retention

The QA worker recycles finished runs on every tick through `recycle()` in `lib/qa_evidence.py`. Once a run's ticket has been closed (`merged`, `done` or `abandoned`) for at least `projects[].qa_storage.lifecycle_days` (30 days by default, matching the bucket lifecycle), the run keeps only its lane manifests. Before that expiry, superseded runs keep only manifests except for failed scenarios, which keep all files. `projects[].qa_storage.evidence_budget_gib` (remove oldest closed-ticket runs when a repo's evidence exceeds the budget) and `projects[].qa_storage.min_free_gib` (pause claims when free space drops below the floor) are optional guards.

## Worker to dashboard replay readiness

Check each worker and provider before reporting silence or advertising playback.
On `/api/session`, `qa_detail` means the dashboard has a direct source and
`replay` means it pinned a replay root. Neither flag proves that a QA lane
reached it. The report separates `detail`, artifact `evidence`, worker
`collection` and `replay` for `claude-cloud` and `cursor-cloud`.

### Check offline

Start with a capabilities file or pass JSON on standard input. This example
models matching roots and sign-in with no observed lanes. Expect
`not-yet-observed` for both providers.

```bash
python3 -B scripts/qa_replay_readiness.py --capabilities /dev/stdin <<'JSON'
{"worker":{"replay_root":"set"},"dashboard":{"direct":true,"replay_pinned":true,"signin":true},"roots_match":true}
JSON
```

Use only booleans, enums and counts. The report trusts these inputs.
For the default offline host check, omit `--capabilities`.

1. Point `--state-dir` at worker state and `--db` at a consistent scratch
   snapshot of the dashboard's `orch.db`. SQLite can create WAL sidecars even
   on a read-only connection. Keep production mounts read-only and preserve
   the original replay paths.
2. Supply the actual `--worker-replay-root`, `--worker-progress-root` and
   `--dashboard-replay-root` values or their environment equivalents. Use
   `--service-default` to model the worker fallback when its roots are unset.
   An explicit `--worker-replay-root` or modeled fallback checks path rules
   without requiring the worker tree on this host. For local private directory
   checks, use the worker environment or let the report detect the service tree.
   Do not source service files or print secrets.
3. Set `--dashboard-direct` and `--dashboard-signin` only if confirmed.
   These flags describe the deployment. The check never contacts a provider
   or dashboard, launches work or changes QA verdicts.

Exit 0 means both providers are proven, 1 means at least one is unproven
and 2 means invalid input or a read error.

### Follow the first missing link

Read `state` and `first_missing` together. Recheck after each correction.

| State | First missing link | Next step |
| --- | --- | --- |
| `unset` or `progress-only` | `worker-collection` | Confirm the worker has an explicit publication root if playback is intended. Leave diagnostics private. |
| `refused` or `root-mismatch` | `publication-root` | Check the path and ownership policy below. Compare the exact worker and dashboard root strings. |
| `unset`, `refused` or `progress-only` | `dashboard-pin` | Check direct mode and the dashboard's separate read-only pin to the approved root. |
| `not-yet-observed` | `observed-lane` | Check the provider's QA telemetry and stream. Wait for a checkpoint on this route if none has arrived. |
| `unset` with `replay=unauthorized` | `authorized-read` | Confirm GitHub actions are enabled and the approver is signed in from an allowed client. Keep access restrictions intact. |

For `proven`, require a `job_telemetry` row with `bot=qa` for that provider
whose `replay_dir` points under the matching pin to a readable `stream.jsonl`
or `stream.jsonl.1` with a `scenario` record. An ordinary job or another
provider's lane cannot establish readiness. The offline check uses configured
sign-in. Before claiming live playback, confirm the signed-in approver sees
the expected scenario on `/api/jobs/<lane_id>/stream` for that same lane.
An unavailable observer means missing measurement. Never infer provider idle
time from it.

### Publication and rollback

The QA worker service defaults to `$STATE/qa-replay` with `ORCH_QA_PROGRESS_ROOT`
equal to `ORCH_REPLAY_ROOT`. Both `claude-cloud` and `cursor-cloud` report
`collection=progress-only`. The [worker](../../lib/qa_cloud.py) records the
first scenario checkpoint time in private lane progress. It skips activity
text and publishes no replay events, frames or lane telemetry. The service
creates `qa-replay` and `qa-replay/qa` with mode 0750. Neither may be a
symlink or writable by group or others. Their state directory can be group
writable (0775), but cannot be a symlink or world writable.
A missing or refused root or a failed checkpoint poll makes the observer
unavailable. With an available private observer, [lane health](../../lib/qa_lane_diagnosis.py)
uses the saved `activity_observable=false` flag to report a silent accepted
lane as `accepted-without-checkpoint` on both providers.

Playback stays `unset` without a dashboard pin. Even if the dashboard pins
the private root, [readiness](../../tests/test_qa_replay_readiness.py) reports
`replay=progress-only` for both providers. Never pin, copy or expose this
private store for playback, even if it contains a stream.

For approved publication, follow the [README replay policy](../../README.md#dashboard).
Use the same normalized absolute path for `ORCH_REPLAY_ROOT` and
`DASHBOARD_REPLAY_ROOT`. Choose a separate, symlink-free tree outside private
state and `DASHBOARD_DIR`, away from home directories. Use a root-owned
directory (0755). The worker owns `<root>/qa` with group `factory-dash`
(2750). Streams use 0640. Check that `factory-dash` can read and traverse the
path. Direct mode requires both `DASHBOARD_DB_PATH` and `DASHBOARD_FACTORY_DIR`.
During an approved deployment, `deploy/dashboard-http-service.sh install`
validates the root and binds it read-only. It refuses unsafe roots without
changing their permissions.

To roll back, restore the previous settings through the same deployment
process. Unset `DASHBOARD_REPLAY_ROOT` to disable dashboard replay for all
jobs, including retained streams. Unset the QA service's `ORCH_REPLAY_ROOT`
to resume private progress on its next start. Rerun the check after the
affected services restart.

#### Reading observation gaps privately

On the worker, inspect the exact lane and attempt under the queue's state
directory. Never copy or publish this private file.

```sh
jq '{first_gap_at, last_healthy_at, last_failure, gaps, gaps_dropped, counts}' \
  "$STATE/qa-progress/observation/$lane_id-$attempt.json"
```

The last gap is open while its `closed_at` is null. Its `cause` identifies
the first missed read. A listing failed (`list-failed`), a listed object
could not be read (`fetch-failed`), or the worker missed an owed database
poll (`poll-missed`). A valid receipt later in that poll can advance the
milestone without closing the gap. `last_failure` names the cause of the latest
read while the gap stays open and is null after a healthy read.

`closed_by` records the next successful poll. It found no new object to
read (`listed-empty`), rejected an invalid or oversized receipt (`rejected`),
or accepted evidence (`receipt`). Check `last_healthy_at` for the latest
such read. Recovery preserves `first_gap_at` and leaves the observer flag
unchanged. The [recorder](../../lib/qa_lane_progress.py) retains eight gaps.
`unknown:not-recorded` means earlier coverage loss has no reliable start
time. A missing file gives no evidence of healthy polling.

## Frozen QA provider evaluation

Before collecting jobs, use [`criteria_from_mapping`](../../lib/qa_provider_eval.py)
to record the UTC `frozen_at`, baseline and exploration runners, minimum
reliability and accuracy, noninferiority margin and minimum useful effect.
Include both expected baseline rates, significance level (`alpha`), power,
mean assignments per PR and within-PR correlation (`icc`). Keep the criteria,
their canonical SHA-256 `criteria_digest` and `prospective_sample_budget`
together in a dated record. The digest checks the inputs. The dated record
establishes when the team chose them.

Save the [analysis criteria](../../lib/qa_provider_eval.py) as a UTF-8 JSON
object. Run `budget` before collection and keep its output with that file.
For example, these commands use the saved digest to check a later replay.

```sh
python3 -B scripts/qa_provider_eval.py budget --criteria criteria.json --format json > budget.json
digest=$(python3 -c 'import json, sys; print(json.load(sys.stdin)["criteria_digest"])' < budget.json)
python3 -B scripts/qa_provider_eval.py report --criteria criteria.json --frozen-digest "$digest" \
  --fixture cohort.json --until 2026-12-15T00:00:00Z --limit 500 \
  --truth truth.json --evidence evidence.json --format json
```

The JSON groups the full SHA-256 into four colon-separated blocks so the
output passes the check for opaque secrets. `--frozen-digest` also accepts
64 contiguous hex digits. If you omit it, the command uses the current
criteria digest and cannot detect edits since collection. The default
`--min-useful-effect` comes from the criteria.

Use `--db snapshot.db` in place of `--fixture cohort.json` for SQLite.
Both sources use the inclusive UTC cutoff and the latest `--limit` QA jobs
per project (default 50). Fixtures contain `jobs`, `qa_runs`, `qa_lanes` and
optional `job_telemetry` row arrays with Unix timestamps. The two optional
input files are JSON arrays. Each row has an `identity` object with `repo`,
`run_id`, `head`, `base_commit` and `current_head`.

- `--truth` rows add `scenario_id`, `case_hash` (the scenario fingerprint),
  `result` (`PASS`, `FAIL` or null), `judged_by`, `judged_at` in Unix seconds
  and `in_assigned_scope` (true, false or null). A missing or null fingerprint
  cannot establish a match.
- `--evidence` rows add `runner`, `result`, `scenarios` and `audit`.
  Map each scenario ID to `"verified"`, null or an
  [attribution](../../lib/qa_attribution.py) with `cause`, `role` and
  `observation`. Use `"clean"` or an array of [audit gaps](../../lib/qa_audit.py)
  with `kind`, `scenario`, `lane` and `detail`. Private observations and judge
  names stay out of the aggregate report.

For each rate, the budget multiplies the two-proportion sample size per arm
by `1 + (mean_cluster_size - 1) * icc` and rounds up to whole assignments.
Divide by mean cluster size and round up to whole PRs. Use the larger PR
target for both rates in each arm. Repeated jobs on a PR cannot supply
additional PRs. See the [planning assumptions](../../knowledge-base/EVALUATIONS.md#how-much-qa-traffic-should-we-plan-for).

Build a `provider_report` from a frozen fixture or SQLite snapshot with
audited evidence, independent scenario truth and the frozen minimum useful
effect. Use the digest saved before collection when calling
`evaluate_exploration_retention(report, criteria, frozen_digest=saved_digest)`.
The decision includes the budget and
observed PR counts for first-assignment return (`first_return`) and
evidence-backed correctness (`accuracy`). A product FAIL can be a correct
return. A high PASS rate alone cannot justify exploration.

The result is `inconclusive` if the digest or minimum useful effect differs
(`criteria-mismatch`), or if `frozen_at` is at or after the earliest
eligible job's `created_at` (`criteria-after-collection`). A missing arm
or unscored rate (`no-traffic`) and too few PRs (`under-budget`) also
prevent either recommendation.

With sufficient data, check the report's 95% PR-clustered intervals for both
rates. For exploration minus baseline, the lower bound is
`exploration.low - baseline.high` and the upper bound is
`exploration.high - baseline.low`.

- `retain-exploration` requires both exploration lower bounds to reach their
  respective floors and both difference lower bounds to reach at least the
  negative noninferiority margin.
- `hold-exploration` means at least one upper bound falls below its requirement.
- Otherwise the intervals leave the decision `inconclusive` (`imprecise`).

Graded accuracy only counts the cases that came back with an independent
ruling. A provider can therefore lead on accuracy because it timed out or
because some of its returns were never graded. Each provider and stratum
also reports `verified_yield`, which counts each original eligible
assignment once, however many scenarios it holds:

- `eligible` counts first assignments, the same denominator as `first_return`.
  `first_returns` and `usable_evidence` count the first returns and the
  returns with valid evidence.
- `independently_graded` counts returns where every assigned scenario has an
  independent ruling. `verified_correct` counts returns with valid evidence
  where every assigned scenario is graded and correct.
- `ungraded_possible` counts returns with valid evidence and no known error
  where at least one ruling is missing.
- `confirmed` is the PR-clustered interval for `verified_correct / eligible`.
  `possible` also counts `ungraded_possible` assignments as successes.

A timeout, invalid proof, a lane retry or any incorrect scenario adds
nothing to either bound. Assignment retries, fallbacks, exclusions and
coverage gaps keep their existing counts. The report's `effects` add a
`verified_yield` difference of the `confirmed` rates next to the separate
graded `accuracy` difference.

When either arm has `ungraded_possible` assignments, the decision is also
made for the worst case (exploration `confirmed` against baseline `possible`)
and the best case (exploration `possible` against baseline `confirmed`). In
each case the accuracy floor uses the exploration yield bound when
exploration has ungraded returns, and the accuracy margin uses the two yield
bounds. When only the baseline has ungraded returns, the floor keeps the
exploration graded accuracy.

Each provider also reports `accuracy_confirmed` and `accuracy_possible`, the
scenario-level accuracy with every ungraded scenario counted wrong, or right
when the return supports that scenario's verdict, as graded accuracy credits
each supported check. The yield bounds still need the whole return valid. The decision is also made with
exploration `accuracy_confirmed` against baseline `accuracy_possible`, and
the reverse, for both the accuracy floor and margin. This catches missing
rulings on multi-scenario assignments that the yield bounds count only once.

The first-return checks keep their measured rates. If the graded decision
and any of these completions differ, the result is `inconclusive`
(`missing-grades`). Otherwise the graded decision and its reasons stand.

The `report` command also prints `comparison`, the read-only
`compare_unpaired` verdict for exploration against baseline. It needs a
graded accuracy difference, and then checks that the favored provider is not
behind on `first_return`, `evidence_valid` or `verified_yield`. If missing
grades could reverse the yield ordering or push its worst-case lower bound
below the negative minimum useful effect, it reports `inconclusive`
(`missing-grades`). If the favored provider is behind even in its best case,
it reports `verified_yield-behind`.

The [replay tests](../../tests/test_qa_provider_eval.py) check that the same
inputs give the same recommendation and leave the source unchanged. A human
decides whether to act. This analysis never selects a winner, changes
`qa.allocation` weights or switches `qa.gate`.

## Verification upkeep cadence and scope

Every seven days the poller queues one verification-upkeep pass for each registered project that is eligible, idle projects included. The inventory is the cycle's `factory_reads()`: every `projects[]` entry in orch.yml, read at its `factory_ref`, whether or not it has an active ticket or PR. A project is eligible when it has a `factory_ref` and its factory.md sets `qa.enabled: true` with a `qa.verify` skill that resolves on that ref. A project without `qa.verify` gets no scope read, no pass and no checkpoint. A due project's scope is read fresh at its `factory_ref` head before anything else, even when a pass is already open, so only a project that is eligible now consumes its week. Each due, eligible project then goes through the same `verify_upkeep` pass and `verify-upkeep` wake that a trusted ready or merge uses, so a due week joins an open pass instead of starting a second one, and a PR event joins an open weekly pass the same way. `verify_upkeep_cadence` holds one `last_at` per repo. It is written in the same transaction that creates or joins the pass, and set to the time of that run, so after downtime a project owes one overdue pass, not one per missed week. A failed read writes no checkpoint, so the next cycle retries it, and it does not hold back other projects. The failure is recorded in one of two places. When the inventory cannot read a project's factory.md at all, the project's `project_rules` row carries the reason, as for every factory read, and the project gets no scope read. When the scope read fails, because factory.md no longer parses at the head, its `qa.verify` skill does not resolve, or the skill tree cannot be read, the failure is a `verify-upkeep:` poll error under `<repo>/weekly`. A scope read that finds no `qa.verify` writes no checkpoint and no error. The pass brief limits edits to the resolved skill directory. Creating a verification skill and fixing product regressions are out of scope.

## Promoting qa.gate from report to block

Every project turns QA on at `gate: report`. `gate: block` is a later step, taken only after a real-lane proof. A real-lane proof is a QA run that the dispatcher queued on one of the runners `qa.runners` names, at a real PR head, in that runner's configured lane environment (the runner's `environment` setting, or the runner's default image when none is set), that drove live scenarios, and that posted a `kind=qa result=PASS` comment with stored evidence. Because the dispatcher queued it, such a run still counts when the lane verifies through `verify-factory` against the lane's own scratch state. A stand-in proof does not count. Stand-ins are a standalone rehearsal that no dispatcher queued (a local or manual run, in any image), a run in an environment or image other than the configured one, a test fake, a PR that recorded `qa-no-scenarios`, and a `PARTIAL` result. The default bar is one real-lane proof followed by three clean lane runs in a row. A clean run is a dispatcher-queued run on the configured lane that drove live scenarios and posted `result=PASS`, with no `qa-env-failed` and no `FAIL`, `BLOCKED` or `PARTIAL` result. Max may set a different number when he flips a project, and the flip PR records the number used. The flip is not automatic. No dispatcher, poller or job changes `qa.gate`. The flip is a `factory.md` edit in a PR that cites the proof and the clean runs, and it needs Max's own words. `docs/plans/qa-phase3-product-rollout.md` (rule 3 and checklist step 6) applies this rule repo by repo.

## Waiving parked QA

When QA exhausts its environment retries, the dispatcher parks the ticket in `waiting-max` and holds the APPROVE. The dispatcher accepts `/qa waive <head>` only as a plain, unedited PR comment from an approver. Use the full 40-digit hexadecimal commit SHA on the first line and an optional reason on the following lines. The SHA must match both the paused head and the current PR head. An open primary QA run, an evidence check, or a pause for verification skill drift prevents a waiver.

`QaCoordinator.waive()` records the head, comment, author, time and reason in `qa_waivers` and clears the pause. Both a waiver and a `kind=answers` reply restore the workflow state the ticket was in when QA paused it. Older pauses without a saved state resume in `review`. An answer queues a new QA run. With a waiver, the dispatcher can ship the pending APPROVE on the next poll without another QA job. A ship hold still requires its own OK. The waiver covers only that commit. Pushing a new head restores the usual QA checks.

## Opt-in real Claude lane capability check

Default test runs never contact Claude cloud and skip `test_live_claude_lane_capabilities` in `tests/test_claude_qa_capabilities.py`. Operators can opt in on a host that already has a signed-in `claude` CLI and an existing `ORCH_QA_CLAUDE_ENVIRONMENTS` mapping (plus `ORCH_QA_CLAUDE_CONFIG_DIR` when targeting a `ccpool_...` environment); no new account, secret, or paid service is needed:

```bash
ORCH_LIVE_QA_CLAUDE=1 \
ORCH_QA_CLAUDE_ENVIRONMENTS='{"qa-prod":"ccpool_..."}' \
ORCH_QA_CLAUDE_CONFIG_DIR="$HOME/.claude" \
pytest tests/test_claude_qa_capabilities.py -k test_live_claude_lane_capabilities -q
```

Optional overrides: `ORCH_LIVE_QA_CLAUDE_OBSERVATIONS` (path to a recorded JSONL observation stream to parse against the live run), `ORCH_LIVE_QA_CLAUDE_ENV` (environment key in `ORCH_QA_CLAUDE_ENVIRONMENTS`; defaults to the first mapped key), `ORCH_LIVE_QA_REPO` (defaults to `maxharris1/factory`), and `ORCH_LIVE_QA_BASE_REF` (defaults to `main`). The check validates the configured environment, runs `runner.ping()` and `runner.launch(lane)`, passes either `ORCH_LIVE_QA_CLAUDE_OBSERVATIONS` or an immediate-EOF stream into `collect_observations`, and verifies that `collect_observations`'s `finally` cleanup stops the cloud session (`runner.status(launched.agent_id) == "ended"`) with no `cleanup failed` diagnostic.

## Interrupted Cursor collection and the opt-in real lane check

`collect_cursor_observations` in `lib/qa_runners/cursor_cloud.py` polls a Cursor agent. Each poll reads the run status first, then the whole conversation. Cursor has no stream, so every read returns the full redacted conversation, and only a non-empty read replaces the records collected so far. A deleted agent, a missing conversation or an oversized reply cannot erase evidence an earlier poll returned. Collection stops when the `done` record arrives. It is interrupted when the run ends without one, when the deadline passes (default 600 s, polled every 5 s), or when a status or conversation read fails. A `done` record read after the deadline counts as a timeout. An interrupted result keeps every probe, data record, browser report and parse diagnostic that already arrived, sets `complete` to false and adds one `collection interrupted: <cause>; inspect the agent conversation and re-run the lane` diagnostic. Requested probes that never reported stay `unverified` with their remedy. `runner.stop` always runs, even on `KeyboardInterrupt` or invalid bounds, and is followed by `runner.status`. A deleted agent or an ended run counts as stopped. When the cancel fails or the agent is still running, the result gets a `cleanup failed for agent <id>: <detail>; cancel it from the Cursor agents dashboard` diagnostic. If an exception is already propagating, the same text is added to it as a note and the exception is re-raised. Error text passes through the runner's key redaction and `lib.redact` before it reaches a diagnostic.

Default test runs never contact Cursor and skip `test_live_cursor_lane_capabilities` in `tests/test_cursor_qa_capabilities.py`. Operators can opt in on a host that already has `CURSOR_API_KEY` set (or the variable that `ORCH_QA_CURSOR_API_KEY_ENV` names) and a target repo with its own `.cursor/environment.json`. No new account, secret or paid service is needed, but each run uses one real Cursor agent run:

```bash
ORCH_LIVE_QA_CURSOR=1 pytest tests/test_cursor_qa_capabilities.py -k test_live_cursor_lane_capabilities -q
```

Optional overrides: `ORCH_LIVE_QA_CURSOR_TIMEOUT` (collection deadline in seconds, default 30), `ORCH_LIVE_QA_REPO` (default `maxharris1/factory`) and `ORCH_LIVE_QA_BASE_REF` (default `main`). The check rejects a timeout that is not a finite number >= 0 before it contacts Cursor. It then runs `runner.ping()`, launches `cursor_probe_prompt` as the lane brief and collects with the live deadline. It then asserts that the agent run has ended (`runner.status(agent_id) == "ended"`) and that there is no `cleanup failed` diagnostic. A run that finished within the deadline must report all five capabilities in the common shape. A run that did not must come back with `complete` false and a `collection interrupted` diagnostic, which is the result to expect at the 30 s default. Raise `ORCH_LIVE_QA_CURSOR_TIMEOUT` to see a complete run.

## Dashboard HTTP release verification

On the dashboard host, run `deploy/dashboard-http-service.sh verify` from a trusted checkout before relying on the QA detail API. The check is read-only. It never installs a handler, restarts a unit, switches to the static server or changes accounts. Keep using `status` for liveness alone (0 live, 3 unavailable).

`responsive` means the units and the `Server: factory-dashboard` header passed the existing liveness check. The only HTTP request is an unauthenticated `GET /`. A 401, 403 or 404 with that header still counts as responsive. Use `DASHBOARD_PROBE_ADDR=host:port` if the listener address in `http.env` is unavailable.

By default the check compares the SHA-256 of `deploy/factory-dashboard-http.py` with the installed copy under `/usr/local/lib/factory-dashboard` (override with `DASHBOARD_LIB_DIR`). Set `DASHBOARD_RELEASE_APP` to another trusted script or `DASHBOARD_RELEASE_META` to a trusted text file containing `sha256=<64 hex digits>` and an optional `release=<label>` on separate lines. Metadata takes precedence, even if unreadable.

For an intentional hold, the check reads `release-pin` in the installation directory or the file named by `DASHBOARD_RELEASE_PIN_FILE`. Use the same digest format with an optional `reason=<public explanation>` in place of the label. The reason appears in the output. An explicit pin file must exist.

| Result | Exit | Operator action |
| --- | --- | --- |
| `verified current` | 0 | The installation matches the trusted release and the process checks passed. |
| `pinned` | 0 | The installation and process match the pin. Review the hold and the difference from the trusted release, which may be unavailable. |
| `not live` | 3 | Check `systemctl status factory-dashboard-http.service` and the listener. |
| `drift` | 4 | Diff the installed handler against the expected release or pin. If the file matches, inspect the unit command and start time. A restart alone cannot copy an updated handler. Obtain approval before installing or restarting, then rerun `verify`. |
| `unknown` | 5 | Follow the printed `next:` step. Check the release and pin files and rerun with read access to the installed app, `systemctl show` and `/proc/<MainPID>/cmdline`. |

The process check looks for the installed path in the main process arguments and compares `ExecMainStartTimestamp` with the later of the script’s modification and metadata change times. This is a timestamp check. A change within the same second can go undetected when systemd reports only whole seconds. A metadata-only change after startup can also flag drift. For a fixture, `DASHBOARD_PROC_DIR` can point to a temporary proc tree.

## Refreshing the live dashboard handler

A handler refresh is maintenance that an authorized host administrator runs only on an explicit request. It replaces `factory-dashboard-http.py` under `DASHBOARD_LIB_DIR` with an approved build and restarts only `factory-dashboard-http.service`. It does not reinstall, cut over the port, or change the unit, drop-in, environment file, accounts, storage, queue, workers or replay. None of the other verbs replaces only the handler. `restart` does not copy a file. `install` rewrites the service setup and moves the port. `rollback` returns the port to the static server. Those contracts are unchanged.

1. **Preview.** From a trusted checkout of the approved build, run `deploy/dashboard-http-service.sh refresh-preview <sha256>` with the build's SHA-256. The preview changes nothing and runs no handler code. Exit 0 ends in `would refresh` or `no-op`. Exit 3 prints `refused:` and `next:`. Follow the `next:` step and do not run `refresh`.
2. **Refresh.** Run `deploy/dashboard-http-service.sh refresh <sha256>`. It saves the running handler as `factory-dashboard-http.py.previous`, swaps in the approved build, restarts the HTTP unit and requires `verify` to report it current. It may also probe the QA detail route again, as described under the probe table below. Exit 0 is `refreshed` or `no-op`. Exit 3 means it refused before writing, including when another refresh holds the lock.
3. **Verify.** Run `deploy/dashboard-http-service.sh verify` and expect `verified current`. Then sign in as the approver and open `/api/qa/runs/<run id>` for a known run. Expect HTTP 200 with that run's lanes. Open the run on the Ticket page and confirm that the proof panel renders.
4. **Recover.** Read the `refresh failed at <step>` line to learn which step failed: `stage`, `backup`, `swap`, `restart` or `postcheck`. Exit 1 means it failed before the swap, or failed after it and restored the previous handler and found the service live. Exit 6 means the restore failed. The `RECOVERY FAILED at restore-<step>` line names the restore step that failed and the handler left on disk, which may still be the approved build. Inspect the saved `.previous` file and `systemctl status factory-dashboard-http.service`. To restore that saved handler, set `DASHBOARD_RELEASE_APP` to the `.previous` file and run `refresh` with its SHA-256. Recovery does not require the QA detail route, because older handlers lack it. Do not use `rollback` to recover a refresh. It replaces the HTTP service with the static server.

### A denied probe is not a working feature

The preview sends one anonymous `GET` to `/api/qa/runs/00000000000000000000000000000000` and prints one of three readings. `refresh` runs the same preview first, so its reading describes the handler that is running before the refresh, not the approved build.

| Preview line | Anonymous status | Meaning |
| --- | --- | --- |
| `qa detail: present (denied without a session)` | 401 or 403 | The route exists and refused the request. Its access gate runs before the database opens, so the feature itself was not exercised. |
| `qa detail: route absent (...)` | 404 | An older handler, or direct mode or GitHub actions is off. |
| `qa detail: broken or unreachable` | anything else | The handler failed or did not answer. |

When the service environment file sets both `DASHBOARD_DB_PATH` and `DASHBOARD_GITHUB_CLIENT_ID`, `refresh` probes again after the restart, when the new handler is running. That probe must return 401 or 403. Any other status fails the refresh with `refresh failed at postcheck: anonymous QA detail probe did not return 401 or 403`, and `refresh` tries to restore the previous handler. It exits 1 when the restore brings the previous handler back live, and exits 6 when the restore fails, after `RECOVERY FAILED at restore-<step>`. The restore does not probe the route, because older handlers lack it. So a `route absent` preview line is expected when upgrading from an older handler. Exit 0 means the new handler answered 401 or 403. Exit 1 or 6 alone does not say that the probe failed, because a failed swap, restart or live check ends the same way, sometimes before the second probe runs. The `refresh failed at <step>` line names the step, and only `refresh failed at postcheck: anonymous QA detail probe did not return 401 or 403` means the new handler was probed and did not answer 401 or 403. Without both settings, `refresh` skips the second probe.

A `present` reading proves only that the route and its gate exist. A detail route that cannot read the database still returns the same denial to the anonymous probe, while a signed-in approver gets 503 `unavailable`. Only the signed-in check in step 3 can tell a working feature from a broken one. [The service tests](../../tests/test_dashboard_http_service.py) (`test_refresh_rehearsal_tells_a_denied_probe_from_a_broken_feature`) rehearse this against the current handler in the signed-in session-drawer fixture from `deploy/qa-dashboard-lane.py`, serving a held QA run with two lanes on loopback. The preview reports `present` in both cases. The signed-in request returns 503 when the database is unreadable and 200 with both lanes once it is readable again.

To rehearse the current client with that handler, follow "Read the held run on maxharris1/factory#7" in [the QA Run journey](../../skills/factory/verify-factory/features/dashboard-qa-run.md). Run `deploy/qa-dashboard-lane.py`, open `/session-drawer/` and sign in. Then open `/ticket.html#t=maxharris1%2Ffactory%237`, pick the held QA run in the strip of runs, and check that `#qa-proof` shows the selected scenario's proof, starting with `qa-2 · ac-2`. `python3 scripts/verify_dashboard.py --timeout 120 --out-dir "$EVIDENCE"` drives the same steps in Chromium on a scratch lane and exits 0 with `ok: true` when the proof renders.
