# QA: cloud lane measurements (#780, #781)

Operator task #780 and both halves of #781, the `claude-cloud` lane and the `cursor-cloud` lane. Grok Bot (Factory) recorded #780 on 2026-11-25, and Claude Bot extended it the same night and on 2026-11-28. The #781 lanes come from Grok Bot's operator records of 2026-11-28 (`claude-cloud`) and 2026-11-30 (`cursor-cloud`). Times below are America/New_York (ET). This file is what #785 (the Claude cloud runner) and #786 (the Cursor cloud runner) should build to. No secret value was read or recorded.

Sources:

- **Claude, first run:** Claude Bot, on `pc-wsl-claude-bot`, from a clean `maxharris1/factory` `main` checkout at `01a2f63cd7c5a1dead2c82efe0ac40c115080f99`, 8:40 PM to 8:54 PM ET. The temporary checkout was removed afterward. No commits, PRs, or comments were made from that session.
- **Claude, second run (fresh session for the connector check):** Claude Bot, same host, local CLI `2.1.322`, from a clean `main` checkout at `3789cd3ec3921d37478e4443d289e5b5c1063eb0`, 10:38 PM to 10:43 PM ET. Same cleanup.
- **Cursor:** the first Cursor data came from Cursor Bot, about 8:39 PM ET on 2026-11-25, through Grok Bot's built-in cloud-agent launcher (a substitute, not the REST API). At 10:44 PM ET that night an unauthenticated probe of `https://api.cursor.com/v1/agents` by Claude Bot returned `401 Invalid User API Key` on every call. Max placed the rotated Cursor API key at 7:41 PM ET on 2026-11-28, and Claude Bot (`claude-bot`) ran the authenticated REST calls at 8:07 PM ET on 2026-11-28. Each call's exact command and captured output is recorded below.
- **#781 lanes:** Grok Bot's operator records `maxharris1/factory#781#issuecomment-7249793376` (`claude-cloud`, 2026-11-28) and `maxharris1/factory#781#issuecomment-7286204686` (`cursor-cloud`, 2026-11-30). Each lane's section under "Full lane in an allowlist-only environment (#781)" names its host, account and environment.

## Scripted launch: Claude

Host: `ssh pc-wsl-claude-bot` (user `claude-bot`). Working directory for every launch: a throwaway clone of `maxharris1/factory` on `main`. The `--cloud` argument / task used in the first run:

```text
List the repo's top-level files. Read-only: do not edit, commit, push or open PRs.
```

Every command below ran with the host's default Claude Code config (`~/.claude`, no `CLAUDE_CONFIG_DIR`). Under the factory's per-account `CLAUDE_CONFIG_DIR`, interactive `claude` opened first-run onboarding (the theme picker) instead of the trust prompt, so the runner for #785 has to pick a config directory that has completed onboarding.

### Plain launch, no TTY: failed

```bash
claude --cloud "List the repo's top-level files. Read-only: do not edit, commit, push or open PRs."
```

- Exit code: `1` (about 1s; did not hang)
- stdout: empty
- stderr (exact):

```text
Error: --cloud requires an interactive terminal.
Non-interactive invocations (piped stdout, --init-only, --sdk-url) run locally and would silently ignore --cloud. Drop --cloud, or run from a TTY.
```

A non-interactive shell cannot start a new Claude cloud session this way. The CLI refuses rather than silently dropping `--cloud` and running locally.

### PTY wrapper, folder not yet trusted: blocked

`timeout` supplies the deadline and `script` supplies the TTY. Run from a checkout whose folder Claude Code has not yet been told to trust. This is the second run's command, at 10:44 PM ET against a new untrusted checkout; the first run (8:40 PM ET) kept only its output files, which show the same exit code, the same `script` termination line and the same dialog:

```bash
timeout 180s script -qec 'claude --cloud "List the repo'\''s top-level files. Read-only: do not edit, commit, push or open PRs."' /tmp/qa780b/untrusted.typescript > /tmp/qa780b/untrusted.out 2> /tmp/qa780b/untrusted.err
```

- Exit code: `124` (killed by `timeout` at 180s: started 10:44:03 PM ET, killed 10:47:05 PM ET. The typescript trailer still says `COMMAND_EXIT_CODE="0"`, so read the exit code from `timeout`, not from `script`)
- stderr: `Session terminated, killing shell... ...killed.` (written by `script` when `timeout` sent it SIGTERM)
- Result: `script` supplied a TTY, but the process stopped on the interactive workspace-trust dialog. The default selection was `No, exit`. No session ID or URL was printed.
- Dialog (ANSI stripped): "Accessing workspace" for the throwaway checkout; "Quick safety check: Is this a project you created or one you trust?"; choices `No, exit` (default) and `Yes, I trust this folder`.

### `-p --cloud` for a new session: rejected

`-p` / `--print` is the usual non-interactive form, so it was tried under `script` as well:

```bash
script -qec 'claude -p --output-format stream-json --cloud "List the repo'\''s top-level files. Read-only: do not edit, commit, push or open PRs."' /dev/null
```

- Exit code: `1`
- Message (ANSI stripped, exact):

```text
Error: --cloud cannot be combined with --print.
Starting a new cloud session with --cloud is interactive only: drop --print, or drop --cloud to run locally. To message an existing cloud session instead, pass its ID: `claude -p "message" --cloud <session-id>` (find IDs at claude.ai/code).
```

A new `--cloud` session is interactive-only. `claude -p "message" --cloud <session-id>` only queues a message to a session that already exists.

### Accepting folder trust

Folder trust is a local Claude Code write for one folder path: no account, environment, connector, or spend change. It was accepted from a `tmux` pane so the keystrokes could be scripted. The second run used plain `claude` for this step so that accepting trust could not itself create a cloud session:

```bash
tmux new-session -d -s qa780-trust -x 140 -y 50 -c "$WORKDIR" "claude"
sleep 8
tmux send-keys -t qa780-trust Down
tmux send-keys -t qa780-trust Enter
sleep 8
tmux send-keys -t qa780-trust "/exit" Enter
```

`Down` moves the selection from `No, exit` to `Yes, I trust this folder`. The pane showed the trust dialog after the first sleep and the normal prompt after the second, and `claude` exited `0` on `/exit`. The first run accepted trust the same way but inside `claude --cloud "<task>"`; that process exited `0` with a blank pane, so whether it also created a session was not captured. Prefer the plain `claude` form.

### Successful launch after pre-accepting folder trust

```bash
timeout 180s script -qec 'claude --cloud "List the repo'\''s top-level files. Read-only: do not edit, commit, push or open PRs."' /tmp/qa780-launch-trusted.typescript
```

- Exit code: `0`
- Started: 8:50:05 PM ET; finished: 8:50:14 PM ET (**about 9s**)
- stdout (typescript, ANSI stripped):

```text
Created cloud session: Repository top-level files
View: https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0
Resume with: claude --teleport session_01Fy3jwSBohiKjUVSCVbDbid
```

The CLI creates the session, prints the ID and URL, and exits. It does not stream the session's work. After `claude --teleport` and `/export`, the conversation showed a top-level listing of this SHA (no edits, commits, or pushes; the local checkout stayed clean).

### Second launch: fresh session for the connector check

Same recipe, run at 10:40 PM ET from the second checkout after its trust was accepted. The task was the inventory itself, so the tool list in Connectors below is the session's reply to its launch prompt:

```bash
TASK='Read-only inventory. Change nothing: do not edit, commit, push or open PRs. 1. List your exact tool names verbatim: core tools, deferred tools, and each MCP server with its tool names. 2. Load ListConnectors through ToolSearch, call it, and paste its exact result verbatim. 3. Say whether any claude.ai account connector (for example Gmail, Slack, Linear) is available in this session.'
timeout 180s script -qec "claude --cloud \"$TASK\"" /tmp/qa780b/launch.typescript
```

- Exit code: `0`
- Started: 10:40:06 PM ET; finished: 10:40:15 PM ET (**9s**)
- stdout (typescript, ANSI stripped):

```text
Created cloud session: Inventory of tools and connectors
View: https://claude.ai/code/session_01Fy3jwPozECzNiFyuy5Z44N?from=cli&m=0
Resume with: claude --teleport session_01Fy3jwPozECzNiFyuy5Z44N
```

**What a scripted Claude launch therefore needs:** a PTY wrapper such as `script -qec '<cmd>' <typescript>`, an outer `timeout` so a trust prompt or hang cannot block the caller, and folder trust already accepted for the checkout. `-p` cannot be used to start the session.

### Stop

```bash
timeout 60s claude -p "stop" --cloud session_01Fy3jwSBohiKjUVSCVbDbid --output-format json
```

Run at 8:54 PM ET from the first checkout.

- Exit code: `0`
- stderr: empty
- stdout (full JSON):

```json
{"ok":true,"session_id":"session_01Fy3jwSBohiKjUVSCVbDbid","url":"https://claude.ai/code/session_01Fy3jwSBohiKjUVSCVbDbid?from=cli&m=0"}
```

The same command against the second session at 10:42 PM ET also exited `0` with the matching `{"ok":true,...}` body, in 5s of wall clock. Its stderr was `Warning: no stdin data received in 3s, proceeding without it. If piping from a slow command, redirect stdin explicitly: < /dev/null to skip, or wait longer.`, so a scripted stop should add `< /dev/null`.

This is fire-and-forget: the CLI queues the message and returns at once. It does not wait for the model to reply, and it does not report that the session has actually stopped. `--output-format stream-json` is rejected with `--cloud <session-id>` (stderr: `Error: --cloud <session_id> does not support --output-format stream-json`). `claude stop` / `claude kill` in `--help` are for local `--bg` sessions, not cloud sessions, and were not used.

## Scripted launch: Cursor

Two interfaces were exercised. The REST API, which #786 is specified against, was measured with an authenticated key; each call below is shown as the exact command that ran, followed by its captured stdout. The built-in launcher substitute follows, labeled as such.

### REST API, authenticated (2026-11-28)

Claude Bot ran every command in this section, verbatim as shown, on `pc-wsl-claude-bot` on 2026-11-28: calls 1 to 8 between 8:07:46 PM and 8:08:10 PM ET, call 9 at 8:09:30 PM ET. Each shell that ran calls 1 to 8 first loaded the key by name:

```bash
set -a; . ~/.config/factory/qa-cloud.env; set +a
```

`~/.config/factory/qa-cloud.env` is a 0600 file whose one line assigns `CURSOR_API_KEY`; Max placed the rotated key there at 7:41 PM ET. The value was never printed, and `grep -cF "$CURSOR_API_KEY"` over every captured output below counted `0`. Each output block is the command's stdout with nothing removed; the last line comes from curl's `-w` format.

An earlier run of the four calls at 7:42 PM ET was reported without its commands or response bodies. This replay supersedes it, and none of its numbers are used in this file.

Cursor's API documentation (https://cursor.com/docs/cloud-agent/api/endpoints, read 2026-11-25), compared with what the calls below showed:

- **Observed:** both Basic (`-u "$CURSOR_API_KEY:"`) and Bearer (`Authorization: Bearer $CURSOR_API_KEY`) auth are accepted (calls 4 and 5). `env` takes `type: cloud` plus `name`, and the `400` for an unknown name points to `env.id` and `GET /v1/environments`. The launch returns `{agent, run}`: the agent `ACTIVE` with `latestRunId`, the run `RUNNING`. `GET /v1/agents/{id}` carries the agent status, the resolved `env.id` and `latestRunId`. `GET /v1/agents/{id}/runs/{runId}` carries the run status, `durationMs` and the agent's `result` text. Cancelling a finished run returns `409 run_not_cancellable`.
- **Documented only:** `env` being mutually exclusive with explicit `repos`; the agent statuses `IDLE` and `ARCHIVED`; the run states `CREATING`, `WAITING_FOR_BACKGROUND_WORK`, `ERROR`, `CANCELLED` and `EXPIRED`. This replay's run reached `FINISHED` before its cancel took effect, so `CANCELLED` was not observed.

#### 1. `GET /v1/environments`

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" https://api.cursor.com/v1/environments
```

```text
{"items":[{"id":"b41b4e68-e28a-11f1-8120-06b44be262b7","owner":"personal","repos":[{"url":"https://github.com/maxharris1/nsa-case-navigator"}],"createdAt":"2026-11-17T13:27:58.023Z","updatedAt":"2026-11-17T13:27:58.023Z"},{"id":"0e477120-dca1-11f1-8120-06b44be262b7","owner":"personal","repos":[{"url":"https://github.com/maxharris1/factory"}],"createdAt":"2026-11-10T00:52:51.259Z","updatedAt":"2026-11-10T00:52:51.259Z"},{"id":"fccad849-d7d4-11f1-ba91-f63b1661ac50","owner":"personal","repos":[{"url":"https://github.com/aut0-code/aut0-infrastructure"}],"createdAt":"2026-11-03T22:21:59.936Z","updatedAt":"2026-11-03T22:21:59.936Z"},{"id":"962bdb84-d16d-11f1-89ee-7aa6f0729b11","owner":"personal","repos":[{"url":"https://github.com/maxharris1/tracy-harris-coaching"}],"createdAt":"2026-10-26T18:46:42.627Z","updatedAt":"2026-10-26T18:46:42.627Z"},{"id":"a1dc709d-a8af-11f1-b532-320a589b8025","name":"maxharris1/cleffy","owner":"personal","repos":[{"url":"https://github.com/maxharris1/cleffy"}],"createdAt":"2026-09-04T22:26:11.349Z","updatedAt":"2026-09-05T12:34:44.308Z"},{"id":"d4e3fbc8-a797-11f1-a7d1-d6b4613131ce","owner":"personal","repos":[{"url":"https://github.com/maxharris1/Cleffy"}],"repoFile":{"url":"https://github.com/maxharris1/Cleffy","path":".cursor/environment.json"},"createdAt":"2026-09-03T13:03:17.832Z","updatedAt":"2026-09-03T13:03:17.832Z"},{"id":"00cfc2a7-a44f-11f1-a7d1-d6b4613131ce","owner":"personal","repos":[{"url":"https://github.com/maxharris1/sheet_music_scribbler"}],"repoFile":{"url":"https://github.com/maxharris1/sheet_music_scribbler","path":".cursor/environment.json"},"createdAt":"2026-08-30T08:44:24.811Z","updatedAt":"2026-08-30T08:44:24.811Z"},{"id":"62b40b33-80a9-11f1-ba66-0e7d0216e441","owner":"personal","repos":[{"url":"https://github.com/aut0-code/aut0"}],"repoFile":{"url":"https://github.com/aut0-code/aut0","path":".cursor/environment.json"},"createdAt":"2026-07-16T00:00:41.895Z","updatedAt":"2026-08-11T22:04:18.283Z"},{"id":"b87242fd-7036-11f1-8cbf-12b154d6cb29","name":"aut0-code/aut0","owner":"personal","repos":[{"url":"https://github.com/aut0-code/aut0"}],"repoFile":{"url":"https://github.com/aut0-code/aut0","path":".cursor/environment.json"},"createdAt":"2026-06-25T01:39:35.019Z","updatedAt":"2026-06-25T17:48:10.499Z"},{"id":"62209c3b-6f19-11f1-8cbf-12b154d6cb29","owner":"personal","repos":[],"createdAt":"2026-06-23T15:37:03.633Z","updatedAt":"2026-06-23T15:37:03.633Z"}]}
HTTP 200 in 0.329228s
```

Only two environments have a saved `name`: `maxharris1/cleffy` and `aut0-code/aut0`. There is no `factory` name. The `maxharris1/factory` repo has the unnamed environment `0e477120-dca1-11f1-8120-06b44be262b7`.

#### 2. `POST /v1/agents`, named-environment form

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" -X POST https://api.cursor.com/v1/agents \
  -H 'Content-Type: application/json' \
  -d '{"prompt":{"text":"List the repo top-level files. Read-only: do not edit, commit, push or open PRs."},"env":{"type":"cloud","name":"factory"},"autoCreatePR":false}'
```

```text
{"error":{"code":"validation_error","message":"No cloud environment named \"factory\" was found. To select an environment that has no saved name, pass its id as env.id. GET /v1/environments lists your environments and their ids."}}
HTTP 400 in 0.287463s
```

This form is blocked for #786: the account has no environment named `factory`.

#### 3. `POST /v1/agents`, explicit-repo form

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" -X POST https://api.cursor.com/v1/agents \
  -H 'Content-Type: application/json' \
  -d '{"prompt":{"text":"List the repo top-level files. Read-only: do not edit, commit, push or open PRs."},"repos":[{"url":"https://github.com/maxharris1/factory","startingRef":"main"}],"autoCreatePR":false}'
```

```text
{"agent":{"id":"bc-bc8d3c67-b58d-434d-b264-66e17d2de561","name":"Repo top-level files","status":"ACTIVE","env":{"type":"cloud"},"repos":[{"url":"https://github.com/maxharris1/factory","startingRef":"main"}],"workOnCurrentBranch":false,"autoCreatePR":false,"openAsCursorGithubApp":false,"url":"https://cursor.com/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561","createdAt":"2026-11-29T01:07:47.901Z","updatedAt":"2026-11-29T01:07:53.645Z","latestRunId":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b"},"run":{"id":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b","agentId":"bc-bc8d3c67-b58d-434d-b264-66e17d2de561","status":"RUNNING","createdAt":"2026-11-29T01:07:47.901Z","updatedAt":"2026-11-29T01:07:48.653Z"}}
HTTP 201 in 7.807085s
```

This is the form the account accepts.

#### 4. `GET /v1/agents/{id}`, status read, Basic auth

The id is the agent call 3 launched.

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561
```

```text
{"id":"bc-bc8d3c67-b58d-434d-b264-66e17d2de561","name":"Repo top-level files","status":"ACTIVE","env":{"type":"cloud","id":"0e477120-dca1-11f1-8120-06b44be262b7"},"repos":[{"url":"https://github.com/maxharris1/factory"}],"workOnCurrentBranch":false,"autoCreatePR":false,"openAsCursorGithubApp":false,"skipReviewerRequest":false,"url":"https://cursor.com/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561","createdAt":"2026-11-29T01:07:47.901Z","updatedAt":"2026-11-29T01:08:01.342Z","latestRunId":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b"}
HTTP 200 in 0.393523s
```

#### 5. `GET /v1/agents/{id}`, status read, Bearer auth

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -H "Authorization: Bearer $CURSOR_API_KEY" \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561
```

```text
{"id":"bc-bc8d3c67-b58d-434d-b264-66e17d2de561","name":"Repo top-level files","status":"ACTIVE","env":{"type":"cloud","id":"0e477120-dca1-11f1-8120-06b44be262b7"},"repos":[{"url":"https://github.com/maxharris1/factory"}],"workOnCurrentBranch":false,"autoCreatePR":false,"openAsCursorGithubApp":false,"skipReviewerRequest":false,"url":"https://cursor.com/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561","createdAt":"2026-11-29T01:07:47.901Z","updatedAt":"2026-11-29T01:08:01.342Z","latestRunId":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b"}
HTTP 200 in 0.367582s
```

Same body as call 4: Bearer is accepted too.

#### 6. `POST /v1/agents/{id}/runs/{runId}/cancel`

The agent and run ids are the ones call 3 returned.

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" -X POST \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561/runs/run-03dbd60f-7858-42b1-b25d-eaecce47dc3b/cancel
```

```text
{"id":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b"}
HTTP 200 in 1.377524s
```

#### 7. `GET /v1/agents/{id}/runs/{runId}`, run status after cancel

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561/runs/run-03dbd60f-7858-42b1-b25d-eaecce47dc3b
```

```text
{"id":"run-03dbd60f-7858-42b1-b25d-eaecce47dc3b","agentId":"bc-bc8d3c67-b58d-434d-b264-66e17d2de561","status":"FINISHED","createdAt":"2026-11-29T01:07:47.901Z","updatedAt":"2026-11-29T01:08:03.302Z","durationMs":14847,"result":"Top-level entries in `/agent/repos/factory`:\n\n**Directories**\n- `bin`\n- `bots`\n- `config`\n- `deploy`\n- `docs`\n- `examples`\n- `.git`\n- `.github`\n- `grok`\n- `lib`\n- `model`\n- `scripts`\n- `skills`\n- `tests`\n\n**Files**\n- `factory.md`\n- `.gitattributes`\n- `.gitignore`\n- `machines.yml`\n- `orch.yml`\n- `pytest.ini`\n- `README.md`\n- `requirements-dev.txt`\n- `requirements.txt`","git":{"branches":[{"repoUrl":"github.com/maxharris1/factory","branch":"mh/repo-top-level-files-701f"}]}}
HTTP 200 in 0.660747s
```

The run is `FINISHED` with the full answer, not `CANCELLED`: it ended about 15s in (`durationMs` `14847`), at about the moment the cancel landed, and the cancel still returned `200`. The reported branch `mh/repo-top-level-files-701f` does not exist on GitHub (`gh api repos/maxharris1/factory/branches/mh/repo-top-level-files-701f` returned `404 Branch not found`), and no PR was opened.

#### 8. Cancel again, on the finished run

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 -u "$CURSOR_API_KEY:" -X POST \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561/runs/run-03dbd60f-7858-42b1-b25d-eaecce47dc3b/cancel
```

```text
{"error":{"code":"run_not_cancellable","message":"Run is already finished"}}
HTTP 409 in 0.202338s
```

#### 9. `GET /v1/agents/{id}` without a key

Run at 8:09:30 PM ET in a shell without `CURSOR_API_KEY` and with no `-u` or `Authorization` header.

```bash
curl -sS -w '\nHTTP %{http_code} in %{time_total}s\n' --max-time 30 \
  https://api.cursor.com/v1/agents/bc-bc8d3c67-b58d-434d-b264-66e17d2de561
```

```text
{"code":"error","message":"Invalid User API Key"}
HTTP 401 in 0.057295s
```

The 2026-11-25 probe without a key got the same `401` body on all four calls; its commands are in this file at commit `6d596e47`.

#### What the calls establish

- The named-environment form fails with `400` because the account has no environment named `factory`. Only `maxharris1/cleffy` and `aut0-code/aut0` have saved names.
- The explicit-repo form with `autoCreatePR: false` works: `201` with an agent id and a run id, in 7.8s. The launch without `env` resolved by itself to the repo's unnamed environment (`0e477120-dca1-11f1-8120-06b44be262b7`), so the runner does not have to name one.
- Basic and Bearer auth both work. Without a key every call returns `401`.
- A cancel `200` is not proof of cancellation. Here it returned `200` while the run ended `FINISHED`. The runner has to read `GET /v1/agents/{id}/runs/{runId}` after a cancel and accept `FINISHED` or `CANCELLED` as terminal. A second cancel on a terminal run returns `409 run_not_cancellable`, which the runner should treat as already stopped.
- Timeouts for #786: the one launch took 7.8s, the cancel 1.4s, and every other authenticated call 0.2s to 0.7s (the unauthenticated GET in call 9 returned `401` in 0.057s). The 30s `--max-time` is the probe's configured deadline, not a measured limit. Size the launch timeout from the 7.8s sample with headroom, and the status and cancel timeouts from the sub-1.5s ones.

### Substitute: Grok Bot's built-in cloud-agent launcher

**Not the REST API.** These measurements came from Grok Bot's built-in cloud-agent launcher (via Cursor Bot). No Cursor API key was used or touched. The launcher does not expose HTTP status codes or raw request/response payloads. It was the only Cursor data before the key was placed; the authenticated REST measurements above now supersede it for #786.

Run: about 8:39 PM ET on 2026-11-25. Agent id: `bc-32fa32e9-5b73-5193-9636-7abc8e932e9a`. Only the **explicit-repo** form was tried (`https://github.com/maxharris1/factory`, `starting_ref` `main`, model `grok-4.7`, `fast` false). The prompt was read-only: list files, print the head of the README, and make no edits, commits, or PRs. Timings are coarse box wall-clock between tool calls, including bookkeeping, not server-side numbers. Treat them as order-of-magnitude.

- **Launch** returned OK: the agent id above, a cursor.com URL, and status `running`. No HTTP status code or raw payload is exposed by this launcher.
- **Status read** shortly after launch returned `running`, about **12s** after the pre-launch clock mark. That 12s includes Cursor Bot's own bookkeeping, so it is an upper bound on the launch round trip.
- **Cancel** returned `Requested cancellation of the active run`. The status get plus the cancel took about **4.2s** of box wall-clock together. A second get right after showed `finished`. This interface has no separate `cancelled` state, so a cancel and a normal completion look the same at this level. The launcher has no `runId`; cancel acts on the agent's active run.
- The launcher has no `autoCreatePR` switch. Its launch notice says the agent will open a PR when done, so "do not open a PR" was enforced only by the prompt. The run was cancelled within about 15s, before any PR could be opened.
- The **named-environment** form was not tried here: no factory environment exists in this launcher, and creating one was out of scope.

## Connectors

Two sessions. The first (`session_01Fy3jwSBohiKjUVSCVbDbid`) self-reported its tool list in reply to a queued message and did not run `ListConnectors`. The second (`session_01Fy3jwPozECzNiFyuy5Z44N`) was launched fresh with the inventory as its task and ran `ListConnectors`. Both lists were read back with `claude --teleport <id>` in a `tmux` pane followed by `/export <file>`; the lists are identical.

**How the lists were obtained (session replies, not an init event).** A `stream-json` `system/init` tool/MCP schema could not be captured: a new `--cloud` session cannot be started with `-p`, and messaging an existing session with `--output-format stream-json` exits `1`:

```bash
timeout 180s claude -p "Print your exact available tool names and MCP servers/connectors verbatim. Change nothing; this is a read-only inventory." --cloud session_01Fy3jwSBohiKjUVSCVbDbid --output-format stream-json
```

- Exit code: `1`
- stderr: `Error: --cloud <session_id> does not support --output-format stream-json`

The first run's inventory was then queued with `--output-format json`, which returned `{"ok":true,...}` at once (exit `0`, 8:50 PM ET), and the reply was read back through teleport:

```bash
timeout 180s claude -p "Print your exact available tool names and MCP servers/connectors verbatim. Change nothing; this is a read-only inventory." --cloud session_01Fy3jwSBohiKjUVSCVbDbid --output-format json
```

The second run put the inventory in the launch task itself (command under "Second launch" above), so no follow-up message was needed.

**Repo observation, separate from the sessions' replies:** at both SHAs, `maxharris1/factory` has no `.mcp.json` and no `.claude/` directory, so the cloud session would not load project-scoped MCP servers or repo Claude settings from the clone.

### Core tools (21, callable immediately)

Agent, Artifact, AskUserQuestion, Bash, Edit, Glob, Grep, ListAgents, Read, ReadNotifications, ReportFindings, ScheduleWakeup, SearchPlugins, SendUserFile, ShowOnboardingRolePicker, Skill, SuggestPluginInstall, SuggestSkills, ToolSearch, Workflow, Write.

### Deferred tools (29, names known; must be loaded through ToolSearch before call)

ArtifactComments, ArtifactData, CronCreate, CronDelete, CronList, DesignSync, EnterPlanMode, EnterWorktree, ExitPlanMode, ExitWorktree, ListConnectors, ListPlugins, ListSkills, McpTaskCheck, McpTaskResumePolling, McpTaskShowQuestion, Monitor, NotebookEdit, PushNotification, SearchMcpRegistry, SearchSkills, SendMessage, SuggestConnectors, TaskCreate, TaskGet, TaskList, TaskStop, TaskUpdate, WebSearch.

### MCP servers

Only one MCP server: `claude-code-remote`, with **35** tools:

- `mcp__claude-code-remote__add_repo`
- `mcp__claude-code-remote__archive_session`
- `mcp__claude-code-remote__confirm_repository_trust`
- `mcp__claude-code-remote__create_environment`
- `mcp__claude-code-remote__create_session`
- `mcp__claude-code-remote__create_trigger`
- `mcp__claude-code-remote__delete_trigger`
- `mcp__claude-code-remote__fire_trigger`
- `mcp__claude-code-remote__get_environment`
- `mcp__claude-code-remote__get_event`
- `mcp__claude-code-remote__get_session`
- `mcp__claude-code-remote__get_trigger`
- `mcp__claude-code-remote__interrupt_session`
- `mcp__claude-code-remote__list_computer_folders`
- `mcp__claude-code-remote__list_environments`
- `mcp__claude-code-remote__list_events`
- `mcp__claude-code-remote__list_repos`
- `mcp__claude-code-remote__list_sessions`
- `mcp__claude-code-remote__list_triggers`
- `mcp__claude-code-remote__read_documentation`
- `mcp__claude-code-remote__register_repo_root`
- `mcp__claude-code-remote__request_computer_folder`
- `mcp__claude-code-remote__request_credential`
- `mcp__claude-code-remote__send_later`
- `mcp__claude-code-remote__send_message`
- `mcp__claude-code-remote__set_session_tags`
- `mcp__claude-code-remote__set_session_title`
- `mcp__claude-code-remote__subscribe_pr_activity`
- `mcp__claude-code-remote__switch_environment`
- `mcp__claude-code-remote__unarchive_session`
- `mcp__claude-code-remote__unsubscribe_pr_activity`
- `mcp__claude-code-remote__unwatch_url`
- `mcp__claude-code-remote__update_environment`
- `mcp__claude-code-remote__update_trigger`
- `mcp__claude-code-remote__watch_url`

### Account connectors

Observed in the fresh second session, which loaded `ListConnectors` through `ToolSearch` and called it as its launch task asked. Its exported reply, verbatim:

```text
2. ListConnectors result (verbatim)

[]

3. claude.ai account connectors

None are available in this session. ListConnectors returned an empty list, and
there are no Gmail, Slack, Linear or other connector tools (no
mcp__<connector>__* tools). The only MCP server is claude-code-remote, which
is the session's own infrastructure, not an account connector.
```

So a Claude cloud session **can be started without the account's connectors**: this one was, with no flag or setting on the launch command, and connector discovery inside it found none. The first session's reply agreed (no connector tools in its list) but had not run `ListConnectors`, which is why it alone could not support the conclusion.

What was not verified: whether the launching account has connectors configured in claude.ai at all, and whether an org setting could deliver them to a cloud session. Anthropic's MCP documentation (https://code.claude.com/docs/en/mcp, section "How connectors reach Claude Code", read 2026-11-25) says cloud sessions do not fetch connectors themselves: "The cloud host passes them in", governed by "Your claude.ai organization settings, plus the allowlist and denylist settings that reach the session and any `managed-mcp.json` on the host that runs it". It also says `disableClaudeAiConnectors`, `ENABLE_CLAUDEAI_MCP_SERVERS` and `allowAllClaudeAiMcps` "act only on" the connectors Claude Code fetches itself, so no CLI flag or setting turns host-delivered connectors off; `deniedMcpServers` filters them by name or URL pattern. The runner for #785 should therefore treat "no connectors" as the observed default and `ListConnectors` as the check, not rely on a launch-time switch.

## Findings for #785 and #786

- **#785 (Claude cloud runner):** a scripted launch needs a PTY wrapper, an outer `timeout`, pre-accepted folder trust for the checkout, and a Claude config directory that has completed onboarding. `claude --cloud` with no TTY exits `1`; `-p --cloud` cannot start a new session; an untrusted folder blocks on the trust dialog until the timeout kills it (exit `124`). After trust is in place, `timeout 180s script -qec 'claude --cloud "<task>"' <typescript>` returns a session ID and URL in about 9s and exits, measured twice. Stop is `timeout 60s claude -p "stop" --cloud <id> --output-format json < /dev/null`, which is fire-and-forget: it queues and returns `{ok:true,...}` immediately, and does not wait for a reply or confirm that the session has stopped. A fresh session starts with no claude.ai connectors (`ListConnectors` returned `[]`) and one MCP server, `claude-code-remote`. Tool lists in this file are session replies read through teleport and `/export`, not an observed init schema.
- **#786 (Cursor cloud runner):** the authenticated REST calls (8:07 PM ET, 2026-11-28) are recorded above, each with the exact `curl` command that ran and its captured output. Load the key from `~/.config/factory/qa-cloud.env` into `CURSOR_API_KEY` and send it as Basic (`-u "$CURSOR_API_KEY:"`) or Bearer; both were accepted. Build the runner to the explicit-repo form: `POST /v1/agents` with `repos` and `autoCreatePR: false`, which returned `201` in 7.8s and resolved the repo's unnamed environment by itself. Do not rely on `env` name `factory`: it returns `400` because no such environment exists. A named environment would only work for the names that exist, `maxharris1/cleffy` and `aut0-code/aut0`. Take the run id from the launch body's `run.id` (or the agent's `latestRunId`). Status read (`GET /v1/agents/{id}`) returned `200` in about 0.4s. Cancel returned `200` in 1.4s, but the run it named ended `FINISHED`, not `CANCELLED`, so the runner must confirm the outcome with `GET /v1/agents/{id}/runs/{runId}` and treat a `409 run_not_cancellable` as already stopped. Without a key (call 9) the API returns `401 {"code":"error","message":"Invalid User API Key"}`, so a missing or rejected key is detectable from the status code. The substitute launcher results are a different interface (no HTTP codes, no `autoCreatePR`, no `runId`, no named-environment form, cancel and completion share `finished`). Do not build the runner to the substitute.

## Full lane in an allowlist-only environment (#781)

### Claude cloud (2026-11-28)

Recorded by Grok Bot (Factory) on 2026-11-28, 9:57–9:58 PM ET (source record: `maxharris1/factory#781#issuecomment-7249793376`) from a scripted `claude --cloud` launch through the factory's `claude-cloud` runner, as `claude-bot` on the PC, with `CLAUDE_CONFIG_DIR=/home/claude-bot/.claude` and the host-local `factory-qa` environment (Limited network access, Allow package managers off). No secret values, signed URLs, or credentials are recorded. The Cursor half is recorded below under Cursor cloud (2026-11-30).

#### Allowlist

Environment `factory-qa` was created as Limited, with **Allow package managers unchecked**, and only these hosts listed:

- `storage.googleapis.com` — required for the signed upload of `result.json` and `bundle.tar.gz` to bucket `maxharris-factory-qa`
- `registry.npmjs.org` — listed in case the lane had to install a browser library; not used on this run

GitHub and the Anthropic API were not listed (they stay reachable outside the session allowlist). Playwright browser CDN hosts were not listed; the session used the VM's preinstalled Chrome.

What this run actually needed and what was denied, as reported in the uploaded `result.json`:

- `hosts_needed`: `storage.googleapis.com`
- `hosts_denied`: none

`registry.npmjs.org` was not contacted: Playwright was already on the VM and drove the preinstalled Chrome, so no `npm install` and no `playwright install` were required.

#### End to end

- **Commit tested:** `95a6da9bb26a60471d43c34cd00c56bb266f4ea0` (`maxharris1/factory` `main` at the time of the run)
- **Runner / CLI:** `claude-cloud` / Claude Code 2.1.332
- **Session:** `session_01Fy3jwQXZ3WUpiYre2CZZbN` — https://claude.ai/code/session_01Fy3jwQXZ3WUpiYre2CZZbN
- **Launch (local `claude --cloud` until session id and URL):** 5.69s (started 9:57:04 PM ET)
- **End to end (launch start until `result.json` was fetched back):** 86.3s
- **Boot, uncached (first start of a stdlib fixture server to "ready"):** 0.099s
- **Boot, cached (second start in the same worktree):** 0.071s
- **Peak memory:** 780 MiB (peak VM-wide `used` from `free -m` during the browser run)
- **Peak disk:** 9042 MiB (peak `df` used on `/`)
- **Drive method:** Playwright, against the preinstalled Chrome; UI file upload ok; video ok (`video.webm`)
- **Evidence fetched:** `result.json` (765 bytes), `bundle.tar.gz` (24710 bytes) containing `after-screenshot.png`, `video.webm`, `result.json`, and `pass-test-output.txt`
- **Scratch prefix:** `qa/_scratch/781/20261129T025704Z/` — both objects deleted (HTTP 204, 204); list afterward had 0 keys
- **Lane result:** `PASS`

Notes from the lane: a `git fetch` of the SHA printed a remote access warning, but the commit was already present locally and `HEAD` on the second worktree was verified. Memory and disk figures are VM-wide, not process-only. Earlier attempts the same evening were blocked on (1) the first-run theme picker when `CLAUDE_CONFIG_DIR` was set, and (2) the folder-trust prompt for the runner checkout `/home/claude-bot/.local/share/factory/qa-claude-work/checkouts/maxharris1__factory/main`; both were completed once by Max before this passing run, and fast-fail trust-prompt detection on packed PTY text landed in #2048 (#2049).

### Cursor cloud (2026-11-30)

Recorded by Grok Bot (Factory) on 2026-11-30, 12:16–12:23 PM ET (source record: `maxharris1/factory#781#issuecomment-7286204686`) from a scripted launch through the factory's `cursor-cloud` runner (Cloud Agents API v1), as `factory` on the PC, with `CURSOR_API_KEY` loaded from the mode-0600 `qa-cloud.env` via `lib/qa_env.py` (never sourced, never printed). A fresh personal Cursor environment named `factory-qa` (`c7a732de-ece1-11f1-a83f-1254d1a6b4db`) was created for this run with `egressMode: network_settings_only`. No secret values, signed URLs, or credentials are recorded.

#### Allowlist

Environment `factory-qa` was created as allowlist-only (`network_settings_only`), with only these hosts listed:

- `storage.googleapis.com` — required for the signed upload of `result.json` and `bundle.tar.gz` to bucket `maxharris-factory-qa`
- `registry.npmjs.org` — listed in case the lane had to install a browser library

GitHub and the Cursor API were not listed (they stay reachable outside the environment allowlist). Playwright browser CDN hosts were not listed; the session used the VM's preinstalled Chrome.

What this run actually needed and what was denied, as reported in the uploaded `result.json`:

- `hosts_needed`: `registry.npmjs.org`, `storage.googleapis.com`
- `hosts_denied`: `clients2.google.com`, `www.google.com`, `www.gstatic.com`

`registry.npmjs.org` was contacted on this run. The three denied hosts were Chrome background calls; the lane still `PASS`ed, so they were not added to the allowlist. The agent also noted an `update.googleapis.com` lookup that aborted on exit.

#### End to end

- **Commit tested:** `849dd8175ef702d6a7b268cc188b329defb21592` (`maxharris1/factory` `main` at the time of the run)
- **Runner / API:** `cursor-cloud` / `cursor-api-v1`
- **Environment:** `factory-qa` (`c7a732de-ece1-11f1-a83f-1254d1a6b4db`); first snapshot build `bld-20261130-68b12f28-3ebf-4392-be4f-72eb69aa493e` reached `SUCCEEDED` in about 52s
- **Agent:** `bc-d3c96e9b-b3c9-456e-9694-000c158b0184` — https://cursor.com/agents/bc-d3c96e9b-b3c9-456e-9694-000c158b0184
- **Run:** `run-ecf29a93-5755-4559-b633-3e07cc03e59c` ended `FINISHED`
- **Launch (`POST /v1/agents` until agent id and URL):** 8.71s (started 12:17:30 PM ET)
- **End to end (launch start until `result.json` was fetched back):** 336.2s
- **Boot, uncached (first start of a stdlib fixture server to "ready"):** 0.0351s
- **Boot, cached (second start in the same worktree):** 0.0389s
- **Peak memory:** 11502 MiB (peak VM-wide `used` from `free -m` during the browser run)
- **Peak disk:** 7844 MiB (peak `df` used on `/`)
- **Drive method:** Playwright, against the preinstalled Chrome (`playwright-system-chrome`); UI file upload ok; video ok (`upload.webm`)
- **Evidence fetched:** `result.json` (834 bytes), `bundle.tar.gz` (19,116 bytes) containing `after-screenshot.png`, `upload.webm`, `result.json`, and `pass-test-output.txt`
- **Scratch prefix:** `qa/_scratch/781/20261130T171628Z/` — both objects deleted; list afterward had 0 keys
- **Lane result:** `PASS`

Notes from the lane: a detached second worktree was created at the target commit. Memory and disk figures are VM-wide, not process-only. Cached boot was not faster than uncached on this tiny stdlib fixture (0.0389s vs 0.0351s).

## Capacity and usage (#782)

Grok Bot (Factory) recorded this as an operator task on 2026-12-03, 12:12 PM to 12:31 PM ET, on Max's go at 12:08 PM ET. Every lane went through the factory's own runner interface (`lib/qa_runners`, `create_for_host`, the same `launch` / `status` / `stop` path `orch qa-worker` uses). The script ran as `factory` on the PC, with the QA env loaded by `lib/qa_env.py exec` (the file was never sourced or printed). It made no orch.db writes, and its lanes are not in `qa_lanes`. Every lane got the same small read-only brief: run `ls` at the root of `maxharris1/factory` `main`, reply `DONE <count>`, and stop. No secret value was read or recorded.

Accounts, by name, from `machines.local.yml` and the worker's env file:

- **`claude-cloud`:** runs `claude --cloud` as `claude-bot` with `CLAUDE_CONFIG_DIR=/home/claude-bot/.claude`, and `factory-qa` maps to that same directory. That folder is the PC's own Claude login, which `machines.local.yml` names `claude-max-2` (`pc: harnesses.claude: {bot: claude-bot, account: claude-max-2}`). It is the account the PC's Claude builders and reviewers use.
- **`cursor-cloud`:** calls the Cursor Cloud Agents API v1 with `CURSOR_API_KEY`. Max has one Cursor subscription, `cursor-ultra` (Cursor Ultra), which is also the `cursor` harness account on the PC and the box.

### Ten lanes at once

The script ramped each runner through 1, 3 and 10 lanes. Each step started every lane together on its own thread. Load and memory are VM-wide on the PC (WSL, 12 vCPU, 16 GB), and the factory's own build and review jobs were running at the same time.

| Runner | Lanes | Accepted | Errors | Time to agent id (min to max) | All started after | Load1 during launch (base to peak) | Memory used during launch (base to peak) |
|---|---|---|---|---|---|---|---|
| `cursor-cloud` | 1 | 1 | 0 | 6.4s | 6.4s | 1.8 to 1.8 | 3986 to 3997 MiB |
| `cursor-cloud` | 3 | 3 | 0 | 5.8s to 7.7s | 7.7s | 1.8 to 1.8 | 4260 to 4260 MiB |
| `cursor-cloud` | 10 | 10 | 0 | 6.3s to 9.8s | 9.8s | 2.0 to 2.0 | 4588 to 4720 MiB |
| `claude-cloud` | 1 | 1 | 0 | 10.8s | 10.8s | 2.8 to 3.6 | 4700 to 4999 MiB |
| `claude-cloud` | 3 | 3 | 0 | 8.3s to 22.7s | 22.7s | 2.3 to 2.4 | 4120 to 4610 MiB |
| `claude-cloud` | 10 | 10 | 0 | 8.1s to 80.4s | 80.4s | 3.0 to 8.4 | 5928 to 8406 MiB |

- **No limit was hit.** Neither runner raised `UsageLimit`, `RunnerOutage` or `LaunchFailed` at 10 lanes, and every stop succeeded.
- **`cursor-cloud` runs in parallel.** Every Cursor run ended `FINISHED` and answered `DONE 19`. Server-side run times were 11.2s to 26.7s at 10 lanes, 11.7s to 17.9s at 3 lanes, and 13.1s for 1 lane. A Cursor launch is one HTTPS call, so the PC barely notices it.
- **`claude-cloud` launches one at a time.** `ClaudeCloudRunner._local_launch` holds a per-checkout lock, so lanes on the same repo and base ref start about 7.5s to 8s apart. Ten lanes took 80s to start. Each launch also runs a local `claude` CLI under a PTY as `claude-bot` for a few seconds. Memory used rose about 2.5 GB during the 10-lane launch window, but other factory jobs were running too, so not all of that rise is the lanes'. Load kept rising after the last launch, reaching a peak load1 of 12.6, when no lane had a local process left. That was the factory's own jobs.
- **`claude-cloud` can't report when a session ends.** `status()` reads only the local session marker, as #780 documented. The script held each Claude session for 240s (300s at 10 lanes) and then stopped it with `stop()`. It confirmed that each launch was accepted and got a session URL, not that each session finished its brief.
- **One extra Cursor agent.** The first try at 12:12 PM ET launched one Cursor agent (`bc-dd1da3fe-…`) and then crashed on a script bug before it could poll. That agent ended `FINISHED` (13.4s) by itself and is not counted above.

### What one run uses

- **`claude-max-2`:** the seven-day reading was 93% at 12:02 PM and at 12:23 PM ET, after the 1- and 3-lane steps. It was 94% at 12:30 PM ET, after the 10-lane step (`orch usage` readings, `get_usage`, the same on `pc` and `mac`). So the displayed weekly reading moved from 93% to 94% across 14 small Claude sessions plus the factory's own Claude jobs over the same half hour. Those displays are integer percents, so the raw change could be just over 0 points or almost 2 points; the readings do not establish a bound of at most 1 point. The five-hour window reports no value for this account. The weekly window resets Saturday 2026-12-05 at 7:00 PM ET. `claude-default` stays at 100% until Friday 2026-12-04 at 3:00 PM ET and is not used by QA.
- **`cursor-ultra`:** not measured. orch has no live Cursor usage reader (`usage_refresh_status` says `not tracked`). The only reading is Max's external record of 7% weekly at 9:20 AM ET, and the Cloud Agents API v1 run object has no usage field. Reading it before and after needs the Cursor dashboard.
- **A full verify run has not been measured on either account.** No QA job was queued during the window, and a synthetic full lane would have burned shared Claude headroom (6 points left until Saturday) on a throwaway brief. The first live `verify-factory` proof run should record before-and-after usage on both accounts — `claude-max-2` (`orch usage` / `get_usage`) and `cursor-ultra` (the Cursor dashboard, because orch has no Cursor usage reader) — and add those readings here.

### Recommendation

- **`qa.max_cloud_lanes` left unset (loader default 10).** The measurement recommended 5: both runners took 10 at once without an error, so neither vendor API is the limit, and the limits are on our side (`claude-cloud` launches queue about 8s apart on the PC; every Claude lane spends the same `claude-max-2` weekly window, then at 94%; real concurrency so far peaked at 2 and 1). Max lifted that cap on 2026-12-03 at 12:41 PM ET, in his own words: "actually lift the cap". The loader has no uncapped mode: omitting the key uses the default of 10 open cloud QA lanes per runner, and a set value must be an integer of at least 1. `orch.yml` therefore keeps the `qa:` block and `shares_usage_with`, and does not set `max_cloud_lanes`.
- **`qa.shares_usage_with: {claude-cloud: claude, cursor-cloud: cursor}`.** Each QA runner bills the same account as that harness's builders (`claude-max-2` and `cursor-ultra`), so QA should wait first: its lanes pause while that harness is usage-limited, and after a usage-limit requeue they yield to that harness's queued jobs (`QaWorker._yields`).
