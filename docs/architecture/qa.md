# QA runs, the QA worker, storage, evidence and receipts

### 4.2.1 QA runs (issue #763)

Only a project whose `factory.md` has `qa.enabled: true` gets QA runs. With QA absent or off, nothing here reads or writes anything. Under `gate: report` QA is queued only once the head has an accepted, covering `APPROVE` (or a carried approval), a result is recorded and shown, and no review, fix, round or ship waits on it. Under `gate: block` QA runs concurrently with review and the QA gate in section 8 applies.

The queue has the action `qa` and the recipient `qa`, the factory's own QA worker (section 4.2.2). A `qa` job's `detail` carries `head`, `scope`, `runner`, `arm`, `scenarios` (the scenario ids to run), `live` (each of those scenarios as the plan wrote it: `id`, `criterion`, `steps`, `passes`, `pack` and `saves`), `regression` (the plan's regression-lane ids among them), `run_id`, `pr_number`, and `base_commit` when known before merge (from `qa_diff`'s merge-base or `TrackedTicket.pr_base_sha`, preserved across retries and resumes). The worker reads its scenarios from `live` alone, so it reads no comment thread and repeats no trust check. Its dedupe key is `qa:<ticket scope>:<scope>:<head>:<runner>:<arm>`, and its timeout is `qa.timeout_minutes`.

The `qa_runs` table holds one row per QA decision and runner at a head: `run_id`, `repo`, `ticket_id`, `head`, `patch_id`, `round`, `attempt`, `scope` (`full`, `targeted`, `smoke` or `none`), `runner`, `arm` (`primary` or `shootout`), `job_id`, `state` (`queued`, `running`, `reported`, `cancelled` or `stale`), `result`, `cause` (`product` or `drift` on a `FAIL`, else null), `reason`, `comment_id`, `started_at`, `finished_at`, and Max's `/qa` ruling (section 5) in `ruling` (`right` or `wrong`), `ruled_by`, `ruled_at` and `ruling_reason`, all null until he rules, `evidence_dir`, the run's evidence folder (section 7, Recycling), and `visual`, 1 once a screenshot or video has been seen in that folder and never cleared. A row has a job exactly when its scope is not `none`. `lib/dispatch/qa.py` (`QaCoordinator`, held as `Dispatcher.qa`) writes every column but `evidence_dir`, which only `lib/qa_evidence.py` sets. `visual` is set by `record_evidence_dir` and by the dispatcher's own look at the folder. QA adds no workflow state.

Under `gate: block`, wherever the dispatcher queues a review for a head (T2, the patch review, the merge-queue re-review, and an approver's go on a BLOCKED ticket), it also decides QA for that head, once. Under `gate: report`, QA is not queued at review time; it is decided once the head has an accepted, covering `APPROVE` (in `_ship_approval`, `reconcile_handoff`, or `redrive_handoffs`) or a carried approval (`_carry_approval`, or `_carry_retarget_approval` only when an accepted covering approval stands, never a manual handoff). A head with a `qa_runs` row is never decided again, so a T6 retry or a resume at the same head queues no second run. The live scenario ids come from `lib/evidence/scenarios.py`, read over the trusted builder's `plan` and `ready` comments. The scope is decided by `decide_scope`, a pure function of facts the dispatcher gathers; the first match wins:

| # | Situation | Scope |
|---|---|---|
| 1 | The head's `git patch-id --stable` equals that of a head whose primary run recorded `PASS` | none: recorded `carried:<run_id>` with result `PASS` |
| 2 | There is a baseline, and the diff since it touches nothing under `qa.paths` | none: recorded `carried:<run_id>` with the baseline's result |
| 3 | The plan or ready has no live scenario, or its section is invalid | none: recorded `qa-no-scenarios` when the diff touches `qa.paths`, otherwise `qa-not-required` |
| 4 | There is no baseline: the ticket's first ready | `full`, with every live id |
| 5 | More than `qa.full_rerun_lines` lines changed under `qa.paths` since the baseline | `full` |
| 6 | Otherwise: a ready after a fix | `targeted`, with the live ids, in plan order, whose newest primary report did not mark them passed |

A scenario passes when a report's `| qa-<n> | ac-<n> | Result | Evidence |` row for it has a `Verified` cell. Each id is judged by the newest reported primary run whose comment has a row for it, and an id never reported has not passed. When every live id last passed, a targeted run carries them all. The baseline is the newest primary row at another head that recorded `PASS` or `FAIL`; a `BLOCKED` or cancelled run verified nothing, so the first full run is still owed after one. The diff is from the baseline to the head, or from the merge-base without a baseline. An empty `qa.paths` counts every file. A no-run decision is one primary row with scope `none` and state `reported`. `smoke` remains accepted for historical `qa_runs` rows and handoff comments. The git facts come from the injected `qa_diff` (`lib/update_check.py`): the head's patch id and each changed path with its added and deleted lines. When it is missing or raises, the facts are unknown and the decision runs more QA, never less: no row carries, every diff counts as touching `qa.paths`, and a fix runs `full`.

Runners: `qa.runners[0]` is the primary and gets `arm=primary`. With `shootout: true` every other runner gets its own row and job at the same head with `arm=shootout`. Without it, only the primary runs.

A `qa` job is not harness work. It holds no device slot and counts against no builder's or reviewer's slots, and it never blocks a retry (`_harness_job_active`), a handoff ship (`_has_open_factory_work`), the emptied-PR check or the handoff check: those read `recipient NOT IN ('grok', 'qa')`. Merge-time cancellation (`_enter_merged`) uses the observed `merged_head` on entry (with no fallback inference when absent), persists it to `ticket_state.merged_head`, and reuses that persisted `merged_head` across repeated merge observations so queued `qa` jobs for that merged head stay exempt (while still cancelling stale-head or non-`qa` queued jobs) and post-`APPROVE` report-mode QA finishes after an immediate merge; close, rebind and route cancels still cancel `qa` jobs with the rest. A failed or timed-out `qa` job is never retried and never marks the ticket stuck: T6 records `qa-no-retry`, marks the failure handled and cancels its row with reason `job-failed`.

Recording a result: a trusted `kind=qa` (`from=grok-bot`, a `trusted_logins` login for `grok-bot`, `role` absent or `qa`) whose `head` is the PR's current head sets the open row for its `runner` and `arm` to `reported` with its `result`, its `cause` and comment id (`qa-reported`). One that matches no open row changes nothing (`qa-unmatched`). One whose head is no longer current marks that head's row for its runner and arm `stale` and changes nothing else (`qa-stale`). An untrusted one is `qa-untrusted`. None of these outcomes wakes anyone.

A new head: once per poll, after the comment pass, every `queued` or `running` row at a head other than the PR's current head is set to `cancelled` with reason `new-head`, and its job is cancelled while it is still queued. The queue cannot cancel a running job, so a running lane keeps running until the worker stops it, and its late report is recorded `stale`. The same pass moves a `queued` row to `running` once its job is claimed, back to `queued` when the worker requeues the job, and cancels a row whose job was cancelled (`job-cancelled`).

One wake: the same pass checks every primary row reported `FAIL`. Under `gate: report`, when the report comment has a line starting `[blocking]` (after an optional list marker) and the same head has a trusted APPROVE, it queues one `qa-failed` job for Grok Bot (recipient `grok`, as the other wakes are), keyed on the QA comment, so a replay queues no second one (and an APPROVE that lands after an earlier fail still wakes once). The detail names the first blocking line (`finding`) and the report's `Evidence:` link (`evidence_link`). When the comment has a line starting `[drift]`, whether or not it has a `[blocking]` line and whatever the verdict at its head, the same pass also queues one `qa-skill-drift` job for Grok Bot, keyed on the QA comment, whose detail names the verify skill (`verify`), the drift lines (`drift`), `evidence_link`, the report `link` and an `ask` for a `maintain-verification-skill` run on the base branch. A shootout row never wakes anyone, and under `qa.gate: block` the gate wakes instead (section 8). `qa-failed` and `qa-skill-drift` are in `GROK_WAKE_REASONS` and the queue's actions. `qa-head-moved` (section 4.2.2, Finish) is in the queue's actions only, since the QA worker queues it itself.

### 4.2.2 The QA worker (issue #784)

`orch qa-worker` is a fixed program run by orch, never a model session. It claims jobs whose recipient is `qa`, holds no build slot and makes no model call. It ticks every 15 seconds (`--tick-seconds`, `--once` for one tick) under a lock beside the database, so one worker runs per `orch.db`. `deploy/orch-qa-worker.service` is a user unit in the waiter unit's style; nothing in the repo installs or starts it. All run state is in `jobs`, `qa_runs`, `qa_lanes` and `qa_runner_backoff`, so a restarted worker carries on from the rows. When a project's evidence root has less free space than its `qa_storage.min_free_gib`, the worker claims none of that project's QA jobs and logs the pause once (section 7, QA storage and evidence intake). The code is `lib/qa_cloud.py` (`QaWorker`).

**Runners.** A runner is one vendor, behind the interface in `lib/qa_runners/__init__.py`. `launch(lane)` starts one cloud agent and returns its id and link. Launching the same `lane_id` again returns the first agent, so a worker that crashed between a launch and its write never starts a second one. A `Lane` is the lane id, the rendered brief (`lib/brief/qa.py`), the repo, the base branch, the `qa.<runner>.environment` name (`environment_name`) and the model. It has no field that could hold a secret value. `status(agent_id)` is `running` or `ended`. `stop(agent_id)` ends an agent, and stopping an ended one is not an error. `describe(agent_id)` gives the machine size and the agent version. A launch raises `RunnerOutage`, `UsageLimit` or `LaunchFailed`, each a `LaunchError`. Runners register by name. The worker builds only the names in `factory_md.QA_RUNNERS` that are registered (`claude-cloud` in `lib/qa_runners/claude_cloud.py`, `cursor-cloud` in `lib/qa_runners/cursor_cloud.py`, `local-docker` in `lib/qa_runners/local_docker.py`). `lib/qa_runners/fake.py` registers `fake`, for tests; `factory.md` refuses that name.

**`claude-cloud` runner (issue #785).** Implements `Runner` against the scripted CLI behavior measured in issue #780 (recorded in [PR #1664](https://github.com/maxharris1/factory/pull/1664)). `launch(lane)` prepares a deterministic clean base-branch checkout under `ORCH_QA_CLAUDE_WORK_ROOT` (with `origin` set to the repo's remote URL and `HEAD` on `base_ref`, serialized per lane and per checkout with exclusive locks, resetting local drift before checkout) and runs `claude [--environment <ccpool_id>] [--model <model>] --cloud <brief>` inside a PTY (`pty.openpty()`), because `--cloud` requires an interactive terminal and cannot be combined with `-p`. The CLI uploads a git bundle of the checkout's branches and tags, and the cloud workspace has no `origin`. So the launch also stores each commit the lane tests as the tag `refs/tags/factory-qa/<sha>`, after deleting every `refs/tags/factory-qa` tag and child tag from the repo cache and the checkout, and fetches those tags with `--no-tags`, so a project tag named `factory-qa` or `factory-qa/*` can neither block the export nor leak into it. SSH mode does the same from the request's `commits` list. The brief's Exact commit block uses the commit already in the clone and fetches from `origin` only when it is missing. A lane that still cannot check it out reports `BLOCKED` and never waits for a reply. Claude Code 2.1.323's `--environment` flag accepts only self-hosted `ccpool_...` pool IDs; logical `qa.claude_cloud.environment` names are resolved through `ORCH_QA_CLAUDE_ENVIRONMENTS` to either a `ccpool_...` ID or a dedicated per-environment `CLAUDE_CONFIG_DIR` pre-configured with `/remote-env` (unmapped non-`ccpool_` names fail closed with `LaunchFailed`). Accepting Claude Code folder trust for that checkout path is a one-time host step; if the workspace-trust dialog appears, launch fails immediately with `LaunchFailed` and never accepts it. `stop(agent_id)` runs non-interactive `claude -p "stop" --cloud <session-id> --output-format json` (fire-and-forget); a second `stop` on an ended session is a no-op, while network/TLS errors remain retryable (`RunnerOutage`). Claude Code 2.1.322 exposes no non-interactive CLI command or flag to query a `--cloud` session's live status (#780; `claude cloud` and `claude sessions` do not exist, and `attach`/`logs`/`stop`/`rm`/`respawn` apply to background sessions only), so `status(agent_id)` reads the local session marker (`running` after `launch`, `ended` once `stop` delivers or observes an already-ended session), and a cloud session that ends silently without uploading a result relies on `qa.timeout_minutes` (which calls `stop()` and marks the lane `timed-out`). Lane and session markers (`agent_id`, `url`, `state`, `machine`, `config_dir` — never the brief or upload links) are persisted atomically under the per-lane lock in `ORCH_QA_CLAUDE_WORK_ROOT` so idempotent `launch` and restart recovery survive worker crashes and concurrent calls. `describe(agent_id)` returns the reported machine (or `"unknown"`) and `claude-<version>`. CLI and git network errors map to `UsageLimit` (usage/rate-limit/429), `RunnerOutage` (missing binary, timeout, API/git connectivity/TLS/5xx), or `LaunchFailed` (trust dialog, auth, unmapped environment, bad flags, or unparseable output) with URLs and tokens scrubbed from error messages. Host settings:

- `ORCH_QA_CLAUDE_CONFIG_DIR` (required): host path passed to `claude` as `CLAUDE_CONFIG_DIR` under an allowlisted child environment via `account_environ` (dropping ambient Claude API/OAuth tokens and worker secrets such as `LINEAR_API_KEY`, `GH_TOKEN`, or S3 keys). The runner never opens, reads, or lists files in this directory.
- `ORCH_QA_CLAUDE_ENVIRONMENTS` (optional): JSON object or comma-separated `name=target` map resolving logical `qa.claude_cloud.environment` names to a self-hosted `ccpool_...` ID or an absolute per-environment `CLAUDE_CONFIG_DIR` path pre-configured with `/remote-env`. A JSON value can also be a list with one entry per Claude account, as in `{"<environment>": [{"account": "<account-id>", "target": "<absolute-config-dir>"}, {"account": "<other-account-id>", "target": "<other-absolute-config-dir>"}]}`. The map is host-local: it lives in the worker's environment, never in tracked `orch.yml` or `machines.yml`. Each `account` is the factory account id (`claude-default` or an account declared in `machines.yml`), because usage readings, account limits and sign-ins are keyed on that id. The worker skips an id `machines.yml` does not declare, other than `claude-default`. Without `machines.yml`, it tries every mapped id that is not held or signing out (Pooled accounts, below). Each `target` is a `ccpool_...` ID or an absolute config directory. Only a config directory switches the login: the CLI runs under that directory's `CLAUDE_CONFIG_DIR`. A `ccpool_...` target picks the cloud environment but runs under `ORCH_QA_CLAUDE_CONFIG_DIR`, the same login for every such entry, so two `ccpool_...` entries in one list fall back to the same account. `launch` picks an account by the pooled-accounts rule below and moves to the next account on `UsageLimit`, preparing the checkout once. On a remote Claude host the ranked accounts travel in one helper launch request. The helper checks the lane's launch receipt before anything else, so a replayed launch adopts its session even when every account is now paused, then prepares the checkout once and falls back between accounts under the same checkout lock. The lane and session markers record the winning `config_dir`, and `stop` runs under it. When `ORCH_QA_CLAUDE_CONFIG_DIR` is unset, `ping` uses the first absolute config directory in this map. Malformed JSON fails with `LaunchFailed`.
- `ORCH_QA_CLAUDE_WORK_ROOT` (default `/tmp/factory-qa-claude`): base-branch checkouts, lock files, and lane/session state markers.
- `ORCH_QA_CLAUDE_REPO_CACHE` (default `/tmp/factory-qa-repos`): bare repo mirror cache.
- `ORCH_QA_CLAUDE_BINARY` (default `claude`): Claude Code CLI binary name or path.
- `ORCH_QA_CLAUDE_TIMEOUT_SECONDS` (default `180`): launch timeout in seconds.
- `ORCH_QA_CLAUDE_STOP_TIMEOUT_SECONDS` (default `30`): stop timeout in seconds.
- `ORCH_QA_REPO_URL_TEMPLATE` (default `https://github.com/{repo}.git`): git remote URL template (credentials embedded in the URL are refused).

**Pooled accounts (issue #2046).** `orch qa-worker` gives the `claude-cloud` runner a reader (`lib/qa_cloud.py:db_account_reader`) that ranks a pooled environment's accounts from `orch.db` and `machines.yml` alone. It makes no usage API call and never opens a config directory. It reads `machines.yml` again whenever the file changes, keeping the last valid version, and applies the adopted live switches on top, so an adopted account, pause or sign-in device governs the next launch without a worker restart. An account the file declares but the poller has not adopted yet stays closed. An account is eligible when it is signed in on `orch_host`, not paused by its live switch, and not limited. Limited means an active `lane_account_limits` row or a fresh headroom reading below the floor. Signed in follows the build placement rule (the device login, or an `ok` row in `account_signins`, minus `signin_holds` and sign-outs in progress). An account `machines.yml` does not declare is closed, as it is for placement, except the implicit `<harness>-default` account. So an account paused and then removed through Settings stays closed before and after the poller adopts the removal. Without `machines.yml`, every mapped account is open except one held or signing out on the default `orch_host`. Eligible accounts are tried in order of headroom score, then fewest running jobs, fewest recent placements, oldest last placement and list order. A `UsageLimit` moves the launch to the next eligible account. When none is left, the launch raises `UsageLimit` if any account was limited, and `LaunchFailed` otherwise. The `cursor-cloud` runner (#786) should reuse `AccountPool` in `lib/qa_runners/pool.py` when it pools accounts, rather than add a second single-account map.

**Adding an account to the pool.** For each Claude account:

1. Create a named cloud environment for the account with the network allowlist `storage.googleapis.com` and `registry.npmjs.org`. GitHub and the Anthropic API are reachable already, so do not list them.
2. Give the account its own absolute config directory, distinct from every other entry's and from `ORCH_QA_CLAUDE_CONFIG_DIR`. Run `CLAUDE_CONFIG_DIR=<absolute-config-dir> claude`, sign in as that account, and pick the environment with `/remote-env`.
3. Add `{"account": "<account-id>", "target": "<absolute-config-dir>"}` for the account to the environment's list in the host-local `ORCH_QA_CLAUDE_ENVIRONMENTS`, and restart `orch qa-worker`, which reads the map once at start. Do not use a `ccpool_...` target here: it selects the environment but keeps the shared login, so it adds no account.
4. Declare the account in the host's `machines.yml`, signed in on `orch_host`. The worker skips a mapped account the file does not declare, and picks up the declaration once the poller adopts the file, with no restart.

**`cursor-cloud` runner (issue #786).** Implements `Runner` against Cursor's Cloud Agents REST API, as measured in `docs/plans/qa-cloud-lane-measurements.md` (Scripted launch: Cursor). The code is `lib/qa_runners/cursor_cloud.py`. It is a QA runner only. It does not touch harness routing or `refused_harnesses`. `launch(lane)` sends `POST /v1/agents` with the brief as `prompt.text`, the repo as `https://github.com/<repo>` with the base branch as `startingRef`, `autoCreatePR: false`, and `model.id` when the lane names a model. It never sends `env`. The account has no environment named `factory`, so the named form fails with `400` (call 2), and the explicit-repo form resolves the repo's own environment by itself (call 3). `qa.cursor_cloud.environment` is still required by `check-config`, but it is not sent today. The repo must be `<owner>/<name>` and the base branch a plain ref name, or the launch fails before any call. The reply must carry an `agent.id` starting `bc-` and an `https://` `agent.url`. Agent and run ids are checked before they go into a URL path, and errors name the path template, never the ids. `status(agent_id)` reads the agent's `latestRunId` and then that run. `FINISHED`, `ERROR`, `CANCELLED` and `EXPIRED` are `ended`. `CREATING`, `RUNNING` and `WAITING_FOR_BACKGROUND_WORK` are `running`. An unknown run status, or an agent with no run yet, reads as `running`, so `qa.timeout_minutes` still reclaims it. `stop(agent_id)` cancels the latest run with `POST /v1/agents/{id}/runs/{runId}/cancel`. A `409 run_not_cancellable` means the run already ended, so `stop` returns (call 8). A cancel `200` is not proof the run stopped (call 7 ended `FINISHED`), so `status` always reads the run. A `404` on the agent or the run reads as `ended` in `status`, and `stop` returns, so a deleted or expired agent never stalls its siblings, the timeout or a cancel. `describe(agent_id)` gives the agent's resolved environment id as the machine, or `unknown`, and `cursor-api-v1`. Errors map to `UsageLimit` (HTTP 429, or a usage, quota or rate-limit message), `RunnerOutage` (5xx, network errors and timeouts) and `LaunchFailed` (everything else). Redirects are refused, never followed. The key is read from the environment on each call and is sent only as an unredirected `Authorization: Bearer` header. Error text is scrubbed of it. Lane markers hold only `lane_id`, `agent_id` and `url`, never the brief or the key. They are written atomically under a per-lane lock in the work root, so launching the same `lane_id` again returns the first agent with no API call. Host settings:

- `ORCH_QA_CURSOR_API_KEY_ENV` (default `CURSOR_API_KEY`): the name of the environment variable that holds the API key.
- `ORCH_QA_CURSOR_WORK_ROOT` (default `/tmp/factory-qa-cursor`): lane markers and lock files.
**`claude-cloud` SSH mode (issues #2030, #2054).** SSH mode runs when the runner is constructed with a `remote` target. One source is `remote_target_from_machines`, which returns a target when `machines.yml` names a non-local `orch_host` that lists a `claude` harness and the worker runs as another OS user. `orch qa-worker` and `orch qa smoke` build the runner through `create_for_host` with the checkout's `machines.yml`, so they get SSH mode under the rules `remote_target_from_machines` states. With a target, the runner reaches that bot over the build jobs' SSH path (`ssh_alias_for("claude")`, `login_for("claude")`, `workdir_for("claude")`, through `lib/remote.py:ssh_argv`). It runs `lib/qa_runners/_claude_cloud_exec.py` there under the bot's login shell. The SSH argv holds only the helper source. Each request travels as one JSON object on stdin, and the lane brief and its signed links travel nowhere else. `ping` and `describe` use the helper's `version` op, `launch` its `launch` op and `stop` its `stop` op. On the bot, checkouts go under `<workdir_root>/qa-claude/checkouts/` and bare mirrors under `<workdir_root>/qa-claude/repos/`, so `ORCH_QA_CLAUDE_REPO_CACHE` does not apply. The helper keeps one launch receipt per lane under `<workdir_root>/qa-claude/launches/`, with the session id, view URL, machine, checkout and launch `config_dir` but no brief. It writes one only for a launch that passed the shared failure checks, so a JSON `ok:false` reply is never replayed. A launch replayed after a lost reply returns the recorded session and its launch `config_dir`, and the session marker stores that account, not the replaying worker's. Lane and session markers stay under the local `ORCH_QA_CLAUDE_WORK_ROOT`. In this mode they also record the bot-side `checkout` and a `host` label (`<login>@<alias>`), and `stop` sends that `checkout` only when `host` matches the current target. A session-not-found reply counts as already ended only when `host` matches too. A session marker with a launch `config_dir` and no `host` records a local launch, such as a lane in flight when the worker restarted into SSH mode. `stop` runs that one locally under the recorded `config_dir`, whatever mode the runner is in now. `ORCH_QA_CLAUDE_CONFIG_DIR` and any absolute path in `ORCH_QA_CLAUDE_ENVIRONMENTS` name directories on the bot's host. The worker forwards them as the request's `config_dir` string and never opens, stats or lists them. `ORCH_QA_CLAUDE_BINARY` and both timeouts are forwarded in the request. Trust-prompt, JSON `ok:false`, launch-output parsing and already-ended handling are the same in both modes. SSH auth and host-key refusals raise `LaunchFailed`. An unreachable host or an SSH timeout raises `RunnerOutage`.

**Seams.** The worker is given `storage(repo)`, which returns the project's `Storage` (built in production from `projects[].qa_storage`), and `evidence`, each project's `qa_storage` entry. It reads lane results with the real intake, `qa_evidence.collect` over that storage, into the entry's `evidence_root` (Lane rules, Read). Before each launch the worker signs the lane's links with `links_for_lane`, for its run id, its lane number, the distinct packs its scenarios name and `qa.timeout_minutes` in seconds. The brief carries them. Without `storage` the worker claims nothing. A queued job whose plan cannot be built (its repo has no `evidence` entry, no `factory.md` `qa` block, or any other error from the plan) is failed at once, with no lane launched, and gets a `qa-no-plan` job event naming the repo and the error. A `Lane`'s repr leaves out the brief, and no log line or comment holds a link. The base commit uses any recorded lane `base_commit`, then the job detail's pre-merge `base_commit`, falling back to the merge-base of the head and the base branch from the waiter's fetched clone. The worker reads the project's `qa` block from `factory.md` at `projects[].factory_ref`. It is also given `head(repo, pr)`, which reads the PR's current head sha from GitHub (`pull_head`) at call time. Without `head` the worker claims nothing.

**`qa_lanes`.** One row per agent attempt: `lane_id`, `run_id`, `job_id`, `slice`, `kind` (`head`, `regression` or `base-check`), `lane_no` (the next unused number in its run when the row was reserved, 1 to 8), `scenarios` (the `qa-<n>` ids), `commit_sha` (the commit the lane tests), `base_commit`, `runner`, `agent_id`, `agent_url`, `state`, `attempt` (1 or 2), `reason`, `result` (the accepted result JSON), `started_at`, `finished_at`, `launch_called_at` (written before the first launch call) and `pack_keys` (section 7, Signed pack keys). States: `launching` (a reserved slot, no agent yet), `running`, `reported`, `dropped`, `gap`, `cancelled` and `timed-out`. `(run_id, slice, attempt)` is unique, so a replayed tick never launches twice. A slice's outcome is its newest row.

**Slicing.** The run's ids split into at most `qa.lanes` slices. When the plan named regression ids among them and `qa.lanes` is at least 2, one slice is the `regression` lane and tests the base commit. Every run id is also tested at the head, split into the remaining lanes as contiguous chunks whose sizes differ by at most one. Each `qa_lanes` row gets the next unused lane number in its run, in the order rows are reserved. When the cap has room, the slices take 1 to 3 and a relaunch or base-check takes the next number. Under a full cap, a relaunch can take a number before a later slice does. A lane's evidence key (`qa/<repo>/<run_id>/lane-<n>/`) is then never shared between two agents. The brief uses `s-<n>` for `qa-<n>`, and a `Saves:` phrase becomes a plain file name (`after screenshot` is `after-screenshot.png`). Every scenario also saves `after-screenshot.png` and `pass-test-output.txt`. A run with no scenarios (`smoke`) launches nothing and posts `BLOCKED` with the gap `no scenarios`.

**The tick.**

1. Claim. Walk `claim_order(conn, "qa")`. Skip a job whose runner is not registered, is backed off, yields to its shared account (below), or is at `qa.max_cloud_lanes`, or whose project is pinned to devices none of which has a free slot (section 7, Project devices); a skipped job blocks nothing behind it. A job skipped for the cap, a backed-off runner, a shared account or a full pin gets its queue-wait clock restarted, so waiting is not a timeout. The backoff check comes before the job's run plan (and its base commit fetch) is resolved, so a fetch failure during backoff still restarts the clock. A claimed job's first lane is reserved `launching`, and a pinned project's job takes its slot on a listed device, in the same transaction as the cap count. A job whose detail has no `live` (queued before this worker) is finished failed and never retried.
2. Advance. Check for cancel and launch reserved lanes, in lane number order. Then grant: a running job whose first lane has started takes its next slices, one lane each, while its runner has room after one lane for each job still waiting on that runner. Then read each running lane's result through the evidence intake (Lane rules, Read), so a slice the cap has room for is reserved before a relaunch takes a number. The job is heartbeated (`owner=qa`) only after a pass that raised nothing, so a run that fails every tick times out and is cancelled.
3. Finish. When every slice has a final row, or any slice is a gap and no lane is open, the run finishes in this order:
   1. Decide (Decision, below).
   2. Audit the receipts with `qa_audit.audit`. Each newest `reported` row gives one receipt: its lane number, the commit and method its result named, the stored result, and the lane's stored `manifest.json` (an unreadable manifest reads as empty, so it fails closed). Each run scenario asks for `s-<n>/after-screenshot.png` and `s-<n>/pass-test-output.txt`. The start commit is the job's `head`, and the current head is read live through `head(repo, pr)`. That read comes after every other call the finish makes before the audit, such as each lane's `describe` for the comment, so a push during those calls makes the run stale instead of posting the old head's decision. A failed read raises, the tick logs it, and the next tick tries again, so nothing posts on a failed read.
   3. Map the decision and the audit's verdict with `audited`, the only place the two meet. A clean audit keeps the decision as it is. A `head-moved` gap makes the run stale. Any other gap makes the result `BLOCKED` and adds one `Gaps:` line per gap kind and scenario, `qa-<n> (lane <k>): <kind>, <fixed phrase>`. The line holds no lane-controlled text; each gap's full detail goes to the worker log as `qa audit <run_id>: <detail>`. The audit can only turn a result into `BLOCKED`, never into `PASS`. It checks receipts only for scenarios a lane marked verified, so a mismatch on a failed scenario's artifact leaves a `FAIL` a `FAIL`.
   4. Stale: post nothing. In one transaction, `record_stale` sets the `qa_runs` row `stale` with reason `head-moved`, and one `qa-head-moved` job is queued for Grok Bot (recipient `grok`), with the dedupe key `qa-head-moved:<run_id>` and the detail `run_id`, `from`, `to` and `link` (the PR). Then the job finishes with no comment id, so T6 records `qa-no-retry` and leaves the `stale` row as it is.
   5. Otherwise post the mapped decision once and finish the job with the comment id.

**Lane rules.**

- Read. A running lane's result comes from `collect` (section 7), which stores its checked and scrubbed evidence at `lane_dir` under the project's `evidence_root`. When that folder already exists, as after a crash between intake and the `reported` write, the worker reads it back with `stored` and fetches nothing. Any stored result, accepted or not, records the run's `run_dir` as `evidence_dir`. `EvidenceRefused` is a miss with the reason `evidence-refused` (Drop). Its text names lane-controlled member names, so it goes only to the worker log, as `qa lane <n> of <run_id>: evidence refused: <text>`, never to a row or the comment. `StorageError` means no result this tick: the worker logs `qa lane <n> of <run_id>: StorageError: <text>` and fetches again next tick, and the timeout still applies. Neither text holds a signed link.
- Drop. A result is accepted only when its `run_id`, `lane`, `kind`, `commit`, `base_commit` and scenario ids match the brief, its `method` is the verify skill or `fallback-playwright` or `fallback-control-ui`, its `status` is `PASS`, `ISSUES` or `BLOCKED`, and each scenario result is `verified`, `failed`, `inconclusive` or `needs-human`, and each `failed` scenario, and only a failed one, carries a `cause`: `product`, or `drift` when the `method` is the verify skill (`wrong-cause` otherwise). A first miss stops the agent, writes the lane `dropped` and reserves its relaunch (attempt 2) in the same slot. A second miss writes it `gap`.
- Ended. `status` says ended and a fetch found no `result.json`: `gap` at once, with no relaunch. A `StorageError` is not such a fetch.
- Timeout. No result `qa.timeout_minutes` after the agent started: `stop()`, then `timed-out`, which counts as a gap.
- Base-check. When every slice reported and some head scenario that failed with cause `product` has no base result, exactly one `base-check` lane starts for those ids, at the base commit, in the last lane's slot, as the slice after the highest one written. It is the only extra lane a run may start.
- Launch failures. An outage or usage limit on the run's first launch falls back (below). Any other launch failure, and any failure of a later launch (an extra lane, a relaunch, the base-check), makes that slice a gap.

**Decision.** Any gap makes the run `BLOCKED`. So does a lane that reported `status: BLOCKED`, a head scenario that is `inconclusive`, and a run scenario no lane ran at the head: a gap is never a pass. A lane whose boot or health check (factory.md's doctor and the verify skill's own doctor) fails reports `status: BLOCKED`, so the run is `BLOCKED`, never `FAIL`. Otherwise any failed head scenario makes it `FAIL`, with one finding per failed scenario under its `qa-<n>` id. A product failure is `[follow-up]` when the same id failed on the base commit (in the regression or base-check lane), else `[blocking]`, and its table cell is `Failed`. A drift failure is `- [drift] qa-<n> (ac-<n>): the verify skill or its map no longer matches the app; maintain-verification-skill owns it, not a product change`, and its table cell is `Drift`. Otherwise `PASS`. `needs-human` is not a failure. A `FAIL` carries `cause=product` when any failure is a product failure, and `cause=drift` when every failure is drift. `PASS` and `BLOCKED` carry no cause.

**Comment.** One issue comment on the PR as the orchestrator: `<!-- orch:v1 kind=qa from=grok-bot role=qa head=<sha> result=<R> [cause=<product|drift>] scope=<S> lanes=<1..3> env=<qa.profile> runner=<runner that ran> arm=<arm> attempt=<n> -->` (`lanes` is absent when nothing launched), then the `| qa-<n> | ac-<n> | Result |` table, the findings, the gaps, each lane's agent link with its machine and agent version, and `<!-- qa-run <run_id> -->`. The findings carry no lane prose. The post finds an earlier comment by that marker first, so a crash between posting and finishing never posts twice. The dispatcher records the comment as section 4.2.1 says. A PR that merges mid-run still gets its result.

**The cap.** `qa.max_cloud_lanes` in `orch.yml` (default 10) bounds the open lanes (`launching` or `running`) per runner. Every job gets one lane before any job gets a second.

**Fallback.** When a job's first launch raises `RunnerOutage` or `UsageLimit`, the job is on arm `primary` and `qa.shootout` is off, its reserved lane and the run's `qa_runs.runner` (`record_runner_moved`) move to the next runner listed in `qa.runners` that is registered and has room, and it launches there, under the same rule. After a `UsageLimit`, a runner on the same shared account is not a fallback. A runner whose shared account is paused is not a fallback either. With no such runner, or on a shootout arm, the job goes back to `queued` with `qa_runs.runner` restored to the job's runner, with its `attempt` unchanged and a `qa-requeued` job event, and its runner is not claimed for 300 seconds. Each tick of that backoff restarts the job's queue-wait clock, as the cap wait does, and reads no `factory.md`: only a repo with no `evidence` entry fails during the backoff. The event's detail is `<runner>:<error>` for the last launch, after one `<runner>:UsageLimit` entry for each earlier mapped runner in the chain that raised `UsageLimit`, joined by commas.

**Shared accounts.** A QA runner can run on a vendor account that a builder harness also uses, so the two share one usage limit. When that limit bites, QA waits first, and a QA job never delays a build, fix or review job. `qa.shares_usage_with` in `orch.yml` maps a QA runner to that harness's recipient, as in `claude-cloud: claude`. It is empty by default, and an empty map changes nothing. A job whose runner is mapped is not claimed while the recipient's lane limit holds (`lane_limit.active`, #367). When the job's environment (its runner's `qa.<runner>.environment`) is a pooled list, only that list's accounts count. A limit on one of them does not hold the job while another account in the same list is free, and it waits only when every account in its list is limited. Another environment's pool never holds it or frees it. An environment mapped to a single target, or not mapped, keeps the recipient-wide rule, where any account limit for the recipient holds it. A job requeued after a `UsageLimit` on a runner of that account, at any step of its fallback chain, is also not claimed while `claim_order` has queued jobs for the recipient. That check uses the recipient's serving accounts from the adopted `machines.yml`, as a build claim does, so a build that one free account can take still goes first. A job that waits gets one `qa-yielded` job event per reason, with the reason as its detail. No new lane launches on a runner while its account is paused, whether a granted slice, a retry or a base-check. A lane reserved during the pause launches once the pause ends. Lanes already running run on. A runner on another account is still a fallback.

**Linear evidence.** People who review a Linear-tracked change read the Linear ticket, so the worker puts a small part of each primary-arm run's evidence there in one comment (issue #792). On a `tickets: linear` project, `_finish` inserts the run's `qa_linear` row (section 7) after the PR comment posts and before the job finishes. `INSERT OR IGNORE` on the run id means a replay adds no row. The row is decided right there. A shootout-arm run is `skipped` with reason `shootout-arm`. A primary run whose test data is not known clean is `skipped` with reason `pack-not-signed: <pack id>`: some newest `reported` head lane names a pack whose `packs/<id>` key is not in that lane's `qa_lanes.pack_keys` (a NULL counts as empty). A scenario with `pack: none` names no pack, so it passes. Any other run is `pending`. A `tickets: github` project gets no row. Each tick, before claiming, the worker's Linear pass reads each `pending` row with its `qa_runs` row. A `cancelled` or `stale` run is `skipped` with reason `run-<state>`. A run not yet `reported` waits, since the dispatcher marks it reported only after it reads the PR comment. For a reported run, the worker resolves the ticket's issue and looks for a comment holding the line `QA run <run_id>`. If one is found, the row is recorded `posted` with that comment's id, so a crash between posting and the ledger write never posts twice. Otherwise `linear_upload.subset` reads each newest reported head lane's stored `manifest.json` and considers only the files it lists. It picks each `<scenario>/after-screenshot.png` and each video (`.webm`, `.mp4`), never a trace, a log, `network.json` or a console capture. A path that is absolute or holds `..` is left out. A file over `UPLOAD_CAP_BYTES` (100 MiB, by its manifest size) is not opened or uploaded. Every other pick is opened without following a symlink and hashed again, and a missing file, or one whose size or sha256 differs from the manifest, is left out. The picks are uploaded, and one comment is posted. It holds the result line (`QA result: <R> at <short head>`), the same scenario table as the PR comment, each screenshot inline and each video as a link, a `Left out:` list naming each over-limit file with its size and each file left out with the reason, the link to the PR's QA comment, and the marker line. The row then becomes `posted` with the Linear comment id. A failed attempt logs `qa linear <run_id>: <error type>`, plus a `LinearError`'s text, which names the operation and an HTTP status at most. It adds one to `attempts`, and the third failure makes the row `failed`. Only the worker holds the Linear key. `orch qa-worker` builds `HttpLinear` from the variable named by `linear.api_key_env` in `orch.yml`, the one the poller reads. Without that block or that variable, the worker has no Linear client, and a reported row stays `pending` with one log line. No lane brief, log line, `repr`, row or comment holds the key, a signed upload URL, a header or a body.

**Cancel.** A run is cancelled when its `qa_runs` row is `cancelled` (a new head, or the job cancelled) or `stale` (Finish, step 4), or its job is no longer `running`. A worker that crashed after the stale transaction and before the finish takes this path on its next tick, so it never audits or posts again, and the dedupe key keeps the wake to one. Each open lane's agent is stopped, and its row becomes `cancelled` only once the stop succeeds. A stop failure keeps the row open and retries next tick. A lane whose launch was called but whose agent id was never saved first recovers the agent through the idempotent launch. A row whose launch was never called closes at once. A still-running job is finished failed, so T6 records `qa-no-retry`. QA adds no workflow state.

### QA storage and evidence intake

A QA lane runs pull-request code on a machine that is thrown away when the
lane ends, so it holds no storage key (issue #787). The factory signs
short-lived links for each lane, and fetches and stores what the lane
uploads. A signed link is a credential. No log line, error text, `repr` or
comment holds one.

`projects[].qa_storage` names the project's bucket. Its values are host
values: they go in the gitignored `orch.local.yml`, under the project's
`repo`, and tracked `orch.yml` carries comment lines only. There is one
bucket per owner, so company and personal data never share one (Max,
2026-11-17).

| Key | Required | Meaning |
| --- | --- | --- |
| `bucket` | yes | S3 bucket name (lowercase, 3 to 63 characters). |
| `region` | yes | Region name, used in the signature and the default endpoint. |
| `endpoint` | no | An `https` URL with no credentials, query or fragment. Default `https://s3.<region>.amazonaws.com`. Objects are addressed path-style, `<endpoint>/<bucket>/<key>`. |
| `access_key_env`, `secret_key_env` | yes | Names of the two environment variables that hold the key on the host. Never the values. A missing variable's error names the variable only. |
| `evidence_root` | yes | Absolute host path where intake stores evidence. |
| `evidence_budget_gib` | no | Whole GiB of evidence this repo may keep. Over it, recycling removes whole runs of closed tickets, oldest first. Left out, there is no budget. |
| `min_free_gib` | no | Whole GiB that must stay free on the disk holding `evidence_root`. Below it, the QA worker claims no job for this repo. Left out, there is no floor. |
| `lifecycle_days` | no | Whole days, default 30. `orch qa sweep` removes objects under `qa/<repo>/` older than this. It never touches `packs/`. |

`check-config` refuses an unknown key, a missing required key and any value
outside its row. A `factory.md` with `qa.enabled: true` needs its project's
entry. Pass the file as `--factory owner/name=PATH` so `check-config` knows
the project. It then refuses the file when that project has no `qa_storage`
entry, and refuses an unpaired path to a file with qa enabled. A plain
`--factory PATH` with qa off checks as before.
Under `--allow-placeholders` it warns instead of refusing on a missing
`qa_storage` entry or an unpaired path, since the entry is a host-local value.

**Key layout.** The bucket is per owner, so keys carry the repo name.
`run_id`, `pack_id` and `ticket` must match `[A-Za-z0-9._-]{1,64}` and must
not be `.` or `..`. Anything else is refused before signing.

| Key | Link | Cap |
| --- | --- | --- |
| `qa/<repo>/<run_id>/lane-<n>/result.json` | upload | 1 MiB |
| `qa/<repo>/<run_id>/lane-<n>/bundle.tar.gz` | upload | 500 MiB |
| `packs/<pack_id>` | download | none |

`lib/qa_storage.py` signs with AWS SigV4 using the standard library only.
`links_for_lane(run_id, lane, pack_ids, timeout, *, storage, repo)` signs
the two upload links and one download link per pack id, each expiring after
`timeout` seconds. An upload link is a POST policy with the exact key and a
`content-length-range` of 0 to the cap, so the bucket itself refuses a
larger upload. `fetch` caps the size a second time: it stops at the cap
plus one byte and keeps no partial file. A missing object is "not there
yet", not an error. The QA worker calls `links_for_lane` before each launch
(section 4.2.2), and the lane brief carries the links. No `repr`, log line
or comment holds one.

**Bucket sweep.** `orch qa sweep --repo OWNER/NAME [--dry-run]` lists
`qa/<repo>/` in the project's bucket and deletes each object whose
`LastModified`, as the store reports it, is older than `lifecycle_days`. It
prints one line per key and a count. `--dry-run` prints the keys and
deletes nothing. It lists no other prefix, so `packs/` is never touched.
Run it from cron or by hand.

**GCS lifecycle rule.** On Google Cloud Storage the bucket can expire the
same objects itself. Write `lifecycle.json`:

```json
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 30, "matchesPrefix": ["qa/"]}}]}
```

Then run `gcloud storage buckets update gs://BUCKET_NAME --lifecycle-file=lifecycle.json`.
`age` counts days since the object was created. Set it to the same value as
`lifecycle_days`. When one bucket holds several repos with different
values, use one rule per repo and narrow `matchesPrefix` to `qa/<repo>/`.
The rule never matches `packs/`.

**Signed pack keys.** `qa_lanes.pack_keys` is a JSON list of the
`packs/<pack_id>` keys that `links_for_lane` signed for the lane. The worker
writes it in the same update that records the lane's `agent_id`, so it lists
exactly the packs the launched agent got a link for (`[]` when its scenarios
name no pack). NULL means no record: the lane never launched, or it launched
before the column existed.

**Linear evidence ledger.** `qa_linear` holds one row per QA run whose
evidence goes to a Linear ticket (issue #792). `run_id` is the primary key,
so a replay adds no second row. The other columns are `repo`, `ticket_id`,
`state` (`pending`, `posted`, `skipped` or `failed`), `reason`, `comment_id`
(the Linear comment), `attempts` and `updated_at`. `ensure_qa_lanes` creates
it. The QA worker inserts the row when it finishes a run on a `tickets: linear`
project, and its Linear pass moves it on (section 4.2.2, Linear evidence).

**Intake.** `lib/qa_evidence.py`, `collect(run_id, lane, *, storage, repo,
ticket, root)`, treats everything in a bundle as untrusted:

1. Fetch `result.json` (1 MiB cap). If it is not there yet, return `None`.
   A result whose `run_id` or `lane` differs from the request is refused.
2. Refuse a lane whose destination already exists. Fetch the bundle
   (500 MiB cap) into a staging folder made under `<root>/.staging/`.
   Before anything is written, scan every member and refuse an absolute
   name, a `..` part, a symbolic or hard link, a device or any member that
   is not a regular file or directory, two members with one name, more than
   10,000 members, and a bundle whose sizes add up to more than twice its
   cap. Extraction then uses
   tarfile's `data` filter and a running byte count as second guards.
3. Check every artifact the result lists (`path`, `sha256`, `size`) against
   the uploaded bytes. Each missing file, sha256 difference or size
   difference is recorded as a mismatch.
4. Pass every `*.log` file through `scrub_detail`, line by line. In each
   `network.json`, drop request headers. A `network.json` that is not
   valid JSON is removed and recorded as a mismatch.
5. Store the fetched `result.json` in the folder, over any copy in the
   bundle. Write `manifest.json`: the run id, lane, commit, every file with
   its sha256 and size after scrubbing, and the mismatches.
6. Move the folder to `lane_dir(root, repo, ticket, run_id, lane)`,
   `<root>/<owner>/<repo>/<ticket>/<run_id>/lane-<n>/`, in one rename. An
   existing destination is refused, never replaced.
7. Return the parsed result with its mismatches.

`stored(folder)` reads a lane folder that intake already wrote and returns
what `collect` returned for it: the stored `result.json` with the
mismatches from `manifest.json`.

A refusal raises `EvidenceRefused`, whose text names the reason and the
scrubbed member, and nothing from that bundle reaches the evidence root.
Any other failure while unpacking, checking or scrubbing becomes an
`EvidenceRefused` that names only the exception type, with no chained
exception, so lane data never reaches error text. Intake
deletes only the staging folder it made. It does not judge whether a
result is acceptable or serve evidence to people. Recycling, below,
deletes old evidence.

**Recycling (issue #789).** `run_dir(root, repo, ticket, run_id)` is the
one place that builds a run's folder, `<root>/<owner>/<repo>/<ticket>/<run_id>`,
and `collect` uses it. `qa_runs.evidence_dir` holds that folder as an
absolute path with no link in it. `record_evidence_dir(connection, run_id,
folder)` sets it only while it is empty. A run with no folder recorded is
never recycled.

`recycle(connection, *, root, repo, now)` looks at every run of `repo` that
has a folder and is not `queued` or `running`. It gives each run a standing:

- `expired`: the ticket's workflow state is `merged`, `done` or
  `abandoned`, and its latest move into one of them is more than 7 days old.
- `superseded`: a newer `reported` run with its own scope (not `none`) exists
  on the same ticket and arm. A `carried:` row points at older evidence and
  never supersedes it.
  The primary and shootout arms are kept apart.
- `latest`: any other run.

Each file in a `lane-<n>` folder has a kind, taken from its name.

| Kind | Names |
| --- | --- |
| manifest | `manifest.json` or `result.json` at the lane root |
| log | `*.log` or `network.json` |
| screenshot | `*.png`, `*.jpg`, `*.jpeg`, `*.webp` |
| video | `*.webm`, `*.mp4` |
| trace | `*.zip`, or any other name that starts with `trace` |
| other | anything else |

A file's scenario is its top folder, read against the scenario ids in the
lane's `result.json`. The keep table decides what stays.

| Standing | Scenario result | Kept | Deleted |
| --- | --- | --- | --- |
| latest | `verified` | screenshot, video, manifest, other | trace, log |
| latest | `failed`, `needs-human`, `inconclusive`, or no scenario | everything | nothing |
| superseded | `failed` | everything | nothing |
| superseded | anything else, or no scenario | manifest | everything else |
| expired | any | manifest | everything else |

`inconclusive` counts as failed because a gap is never a pass. Both
`manifest.json` and `result.json` count as manifests, because the run's
scenario results live in `result.json`.

Recycling deletes by run id only, never by a path pattern. It reads the
run's folder from `evidence_dir` and skips the run, deleting nothing,
unless the folder is absolute, equals its own real path, sits exactly four
levels below the real evidence root and ends in the run's id. It then
opens each level with `O_NOFOLLOW`, walks the lanes by directory handle,
and unlinks only regular files. A symlink is never followed or deleted.
`recycle` returns `Recycled(deleted, skipped)`: the removed paths relative
to the root, and a `(run_id, reason)` pair for each skipped run and each
symlink it left in place. A run folder that does not exist is nothing to
do and is not reported.

**Budget, floor and the worker (issue #874).** `recycle` takes an optional
`budget_bytes`. After the keep table, it adds up the `lstat` sizes of the
files in every run folder this repo's rows name, walking by directory
handle and following no link. While the total is over the budget, it
removes the oldest run, by `started_at`, whose ticket is `merged`, `done`
or `abandoned` and which is not `queued` or `running`. The 7-day wait does
not apply. It removes the run whole, by its id, under its ticket folder's
handle, and adds the run folder to `Recycled.removed`. A run of an open ticket is
never removed, even when the repo stays over budget. A refused folder or a
failed removal is skipped with a reason. The row and its `evidence_dir`
stay.

Every QA worker tick starts by calling `recycle` for each repo with a
`qa_storage` entry, with `evidence_budget_gib` as the budget. It logs each
removed run and the count of deleted files. It logs each skip once per
worker process. An error is logged and the tick goes on. Before the worker
claims a job, it checks free space on the repo's `evidence_root`. Below
`min_free_gib`, the job stays `queued` with its wait clock restarted. The
worker logs `qa claim paused for <repo>` once when the repo's root drops
below that repo's floor and `qa claim resumed for <repo>` once when it
recovers. Pause state is per repo, so repos that share a root with different
floors pause and resume apart. A root whose free space cannot be read counts
as below the floor. When intake stores a lane's result, accepted or not,
the worker records the run's `run_dir` as `evidence_dir` before it closes
the lane.

### QA evidence page

People open a QA run's evidence from one link on the PC dashboard server
(issue #875; Max, 2026-11-18). Full evidence stays on the tailnet.

**Layout on the PC.** A run lives at `<DASHBOARD_DIR>/qa/<run_id>/`. It holds
the run's `lane-<n>/` folders exactly as `collect()` writes them
(`result.json`, `manifest.json`, `<scenario-id>/<file>`), plus one
`index.html`. #910 pushes this layout and removes runs from it (below).

**Page.** `lib/dashboard_pages/qa_evidence.py`, `run_page(run_folder,
run_id)`, builds `index.html` on the box before the push. It reads each
lane's `result.json` and `manifest.json` and no database. It lists each
lane's scenarios with their result. A scenario's files are the manifest
files under its folder: an image (`.png`, `.jpg`, `.jpeg`, `.webp`) shows as
`<img>`, a video (`.webm`, `.mp4`) as `<video>`, anything else as a link. A
lane whose `result.json` or `manifest.json` is missing or unreadable, a
listed file that is gone, and a run with no lanes each show "evidence
recycled or missing". The page has inline CSS and no script. Every link is
relative, `<run_id>/lane-<n>/<part>/...`, because the page is served at
`/qa/runs/<run_id>` with no trailing slash.

**Routes.** `deploy/factory-dashboard-http.py` answers `GET` and `HEAD` for:

| Path | File | Type |
| --- | --- | --- |
| `/qa/runs/<run_id>` | `qa/<run_id>/index.html` | `text/html` |
| `/qa/runs/<run_id>/lane-<n>/<path>` | `qa/<run_id>/lane-<n>/<path>` | from the table below |

The server splits the path on `/` before it decodes anything, then decodes
each part alone. Each of these is 404, as every unknown path is: a part that
is empty, `.` or `..`, starts with `.` (the push's temp names), or holds
`/`, `\` or NUL once decoded; a run id that `check_id` would refuse;
`lane-0`; a trailing slash; and any other shape under `/qa`. Files are
opened under the pinned `DASHBOARD_DIR` descriptor one part at a time with
`O_NOFOLLOW`, as snapshot files are, and served only when the last part is
a regular file with one link. So a symlink or a hard link is 404, and no
directory is listed. Evidence is streamed with its size from `fstat`, not
through the snapshot files' 8 MiB cap.

| Suffix | Content type |
| --- | --- |
| `.png` | `image/png` |
| `.jpg`, `.jpeg` | `image/jpeg` |
| `.webp` | `image/webp` |
| `.webm` | `video/webm` |
| `.mp4` | `video/mp4` |
| `.json` | `application/json` |
| anything else | `text/plain; charset=utf-8`, `Content-Disposition: attachment` |

Every response carries the snapshot's security headers. A `200` under
`/qa/runs/` adds `img-src 'self'; media-src 'self'` to the same
Content-Security-Policy so the page can show its images and videos. Video
seeking needs HTTP range requests, which the server does not answer, so a
video plays from the start.

**Pushing evidence to the PC (issue #910).** A full `orch dashboard push`
with `transport: ssh` sends the snapshot first, then QA evidence over the
same login, BatchMode and `-F` (`lib/qa_evidence_push.py`). `--status-only`
pushes and an unconfigured transport send no evidence. A run is sent when its
`qa_runs` row has an `evidence_dir`, its state is not `queued` or `running`,
and its repo has a `qa_storage` entry. Runs go newest first. The folder must
pass recycling's checks against that entry's `evidence_root` (absolute, its
own real path, exactly `<owner>/<name>/<ticket>/<run_id>` below the root).
The box walks each `lane-<n>/` folder by directory handle with `O_NOFOLLOW`
and accepts only folders and regular files with one link. A symlink, a hard
link or a folder outside the root refuses the run: the push logs
`dashboard push: qa run <run_id> refused: <reason>` and sends nothing of it.
A refusal is not a push failure.

The box renders the run's `index.html` with `run_page` and writes the files
into a tar spooled to a temporary file, reopening each file `O_NOFOLLOW` and
checking that it is still the file it walked. `index.html` is the last
member. One ssh step per run extracts the tar into `qa/.<run_id>.push-tmp`,
checks that `index.html` arrived, moves the live copy aside, renames the
temp folder to `qa/<run_id>` and removes the old copy. The server refuses
dot-named parts, so it never serves a half-written run. Each send may take
`SEND_TIMEOUT_SECONDS` plus one second per MiB. No new send starts after the
evidence step has run 120 seconds; the rest go out on the next push.

`<out>/.qa-push.json` on the box records one destination,
`<user>@<hostname>:<port>:<remote_dir>`, where user, hostname and port are what
`ssh -G` (with `-F <ssh_config>` when set) resolves `host` to, so a change of
ssh_config that points the alias at another PC is a new destination.
The store is version 3 and holds fingerprints only: for each run sent there,
a sha256 over each file's relative path, size and `mtime_ns`. The box rewrites
it after each send and after the removal step. A run that is on the PC and
whose fingerprint has not changed is not sent again. A changed run, such
as one the box's recycling trimmed, is sent whole again, so the files
recycling deleted disappear from the PC too. A store for another destination,
a lost or unreadable one, or one of an older version (such as the version 2
store of #921, which also recorded sizes) loads empty. Every run is then
sent to the current destination once, and nothing is removed from the old one.

**The PC's inventory (issue #927).** The store says what the box sent, not
what the PC still holds. Each evidence step therefore reads the PC's `qa`
folder in one ssh step before it plans:

```
cd -- <remote_dir>/qa 2>/dev/null || exit 0; set -- */; test -e "$1" || exit 0; du -sk -- "$@"
```

Each output line is `<KiB>\t<run_id>/`, the disk usage of one run folder.
The `*/` glob skips dot-named folders, such as the temp folders of an
interrupted send. A name that is not `check_id`-valid or starts with a dot is
dropped and never named. Empty output, from a missing or empty `qa` folder,
is an empty inventory. Any line that does not parse makes the whole
inventory unparsable. Before planning, the box drops the store's marks for
runs that are not in the inventory, so the store never claims more than the
PC holds.

**Recycling on the PC (issue #921).** Each evidence step first plans, then
acts. `plan()` is pure: it takes every `qa_runs` run id, each settled run's
state on the box, the PC's inventory, the store's fingerprints, and the
budget, and returns the run ids to remove, the run ids to
send and whether the PC stays over budget. A settled run on the box is
`Ready` (walked, with its fingerprint and file sizes), `Gone` (its ticket
folder opens but `<run_id>` is not in it: recycled whole) or `Held` (refused,
its repo has no `qa_storage`, or its evidence root cannot be opened).

- A run in the inventory is removed when its `qa_runs` row is gone or the
  box run is `Gone`, whether or not the store recorded it. A row that is no
  longer settled keeps its copy.
- A `Ready` run is sent when the inventory lacks it or its fingerprint is
  missing from the store or changed. A wiped PC (empty inventory) is
  therefore sent every `Ready` run again, even when the store still holds
  their fingerprints.
- `dashboard.push.qa_budget_gib` (ssh only, a positive integer, unset by
  default) caps the PC's evidence. The total counts each run on the PC
  after this push's removals, plus the runs it sends. A `Ready` run counts
  its file sizes on the box, which is what the PC holds once the push ends.
  Any other run on the PC counts its inventory size. A pending run and the
  copy it becomes count the same bytes, so with unchanged evidence and
  budget the next push removes and sends nothing. While that
  total is over the cap, the plan drops the oldest `Ready` run (by
  `started_at`, then rowid) of a ticket whose `ticket_state` is `merged`,
  `done` or `abandoned`. A dropped run on the PC is removed; a dropped run
  not yet there is not sent. A run of an open ticket is never dropped, even
  when the total stays over; the push then logs
  `dashboard push: qa evidence stays over qa_budget_gib; nothing more can be
  removed for budget`. Unset, nothing is removed for budget, so a run dropped
  earlier is sent again.

These cases remove nothing:

| Case | Why |
| --- | --- |
| The `qa_runs` read returns no rows | An empty read never counts a run as gone, and no budget eviction runs. |
| A repo with no `qa_storage`, or an evidence root missing or unmounted | Its runs are `Held`. |
| A refused run | It is `Held`. |
| A name that is not `check_id`-valid or starts with a dot | It is never named. |
| The PC's `qa` folder is missing or empty | The inventory is empty, so no run is on the PC to remove. Every `Ready` run is sent. |
| The inventory is unparsable, or the inventory ssh fails | The evidence step ends with one log line before it removes or sends anything. The next push reads it again. |

The removals run first, as one ssh step,
`rm -rf -- <remote_dir>/qa/<run_id> <remote_dir>/qa/<run_id>...`, then the
sends, newest first. The evidence step holds a non-blocking `flock` on
`<out>/.qa-push.lock`; a push that overlaps it, such as self-heal's or a
manual one, logs `dashboard push: qa evidence skipped: another push holds
the lock` and sends and removes nothing.

Any evidence error, such as a failed ssh, logs one redacted
`dashboard push: qa ...` line and ends the evidence step. The exit status
and the `dashboard-push` Health record stay the snapshot's.

### QA receipts audit

A QA lane reports on its own work, so no claim it makes is trusted until a
fixed program has checked its evidence (issue #788). `lib/qa_audit.py`,
`audit(lanes, asked, *, start_commit, current_head)`, does that check before
the factory posts a verdict. Each lane is a `LaneEvidence`: the lane number,
the commit and method its brief named, its parsed `result.json`, and its
`manifest.json` from intake. `asked` lists one `AskedScenario` per scenario
the job asked for: its id and the lane-folder paths of its after
screenshot, its pass test's recorded output, and its video when it asked
for one. The audit returns `"clean"`, or a tuple of gaps in check order.
Each gap has a kind, the scenario and lane it concerns (either may be
none), and a short detail.

1. Every lane's result names the commit and the method its brief named.
2. Every asked scenario appears in some lane's result as `verified`,
   `failed`, `inconclusive` or `needs-human`.
3. Every scenario a lane marks `verified` has its after screenshot, its
   pass test output and, when it asked for one, its video in that lane's
   manifest.
4. No manifest lists a mismatch for an artifact a verified scenario relies
   on: its required files and every artifact its own entry lists. A
   mismatch on an artifact of a scenario that is not verified, or on a file
   no verified scenario relies on, is not a gap.
5. The pull request's current head is still the commit the run started
   with.

| Kind | Check | Concerns | Meaning |
| --- | --- | --- | --- |
| `lane-commit` | 1 | lane | The result's commit is absent or is not the brief's commit. |
| `lane-method` | 1 | lane | The result's method is absent or is not the brief's method. |
| `scenario-missing` | 2 | scenario | No lane reports the scenario with one of the four results. |
| `artifact-missing` | 3 | scenario and lane | A required file of a verified scenario is not in the manifest. |
| `artifact-mismatch` | 4 | scenario and lane | The manifest lists a mismatch for a file a verified scenario relies on. |
| `evidence-malformed` | 4 | lane, or scenario and lane | The manifest's mismatch list, or a verified scenario's artifact list, is missing or not a list of entries that each name a path. Or the result's scenario list is missing or not a list of entries that each name an id and one of the four results. |
| `head-moved` | 5 | neither | The head moved after the run started. |

A file that is both missing and listed as a `missing` mismatch yields one
`artifact-missing` gap, and a run yields at most one gap of each kind per
lane, scenario and file. `head-moved` has its own kind because the caller
treats it differently: the evidence may be sound, but it covers an old
head.

The result and manifest are untrusted. Some malformed fields can only add
gaps when skipped. These are the commit, the method and the manifest's file
list, and the audit skips them. Skipping a malformed mismatch list, a
malformed scenario list or entry, or a verified scenario's malformed
artifact list, could hide a gap instead, for example when another lane
reports the same scenario. Each of these yields an `evidence-malformed`
gap, and the audit still checks any entry and path it can read in them. A
scenario entry is malformed when it is not a mapping, its id is not a
string, or its result is not one of the four. A manifest that is not a
mapping, or has no mismatch list, counts as a malformed mismatch list. A
lane yields one lane-wide `evidence-malformed` gap however many of its
lists are malformed. So no malformed input yields a false `"clean"`. The audit does no I/O, imports nothing that does, and never
changes a result. It checks that evidence exists and matches, not what a
screenshot shows. The QA worker calls it once per run, when the run
finishes and before anything posts (section 4.2.2, Finish).
