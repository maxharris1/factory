# F2-03 self-hosted runner checklist (for Max)

This is the registration checklist from docs/SPEC.md F2-03 and docs/archive/PLAN-2026-11.md
Phase 2 item 17, updated for #711 (see
[docs/decisions/711-self-hosted-runners.md](decisions/711-self-hosted-runners.md)).
**Max does every step that touches a token.** The factory never creates,
requests, reads, stores or passes a runner registration or removal token,
never reads a runner's `.runner`, `.credentials*` or `.env` files, and never
registers or removes a runner through the API (SPEC section 10 "Security":
Max registers self-hosted runners himself; never read runner tokens).
This document contains no token and no placeholder for one. The token only
ever appears on GitHub's "New self-hosted runner" page and in the terminal
where Max pastes the command from that page.

**Registered on 2026-11-17 by Grok Bot, at Max's direction.** Max, 10:47 AM
ET: "Do whatever you need to do on either of my machines to set up the
runners and get them wired into the factory, so we default to the local
runners before we overflow to GitHub." Grok Bot registered the runners
below with short-lived registration tokens piped straight into `config.sh`.
That was a one-time grant from Max. Any later registration or removal is
Max's again unless he says otherwise. The rule did not change: no token is
ever printed, stored, or pasted into git, an issue, a comment, a chat, a
file or orch config.

## What goes where

| Item | Where | Who |
|---|---|---|
| Runner registration and its token | GitHub UI and the runner host's terminal | Max only |
| Linux pool label for a repo | that repo's `factory.md` front matter as `ci_runner:` | a normal repo PR |
| Which jobs use it | that repo's workflow `runs-on:` | a normal repo PR |
| Online `factory-linux` pool size | repo Actions variable `FACTORY_LINUX_POOL` | `deploy/runner-pool-sync.sh` on the orch host (the PC), as the `factory` user |
| Which of a run's Linux jobs go hosted | output `hosted` of the hosted `changes` job, from `lib/ci_route.py` | the router, once per run (see "Overflow to hosted runners") |
| Device inventory (hosts, Tailscale names) | `machines.yml` (F2-01) | already there, unchanged |
| Credential-holding deploy workflows | GitHub-hosted runners, unchanged (D21) | nobody moves them |

Self-hosted runners are for non-credential checks only: tests, lint,
`check-config`, model checks. A workflow that holds a deploy credential,
cloud key or publish token stays on its hosted runner.
`tests/test_ci_workflow.py` fails if a self-hosted job references a
secret other than `GITHUB_TOKEN`, uses an `environment:`, or has
`id-token: write`.

## Labels

Every runner gets GitHub's automatic labels (`self-hosted`, the OS, the
architecture). Max adds a pool label and a host label at `config.sh` time:

| Host | `machines.yml` device | Runner names | Labels Max adds | Automatic labels |
|---|---|---|---|---|
| pc-wsl-bots (the PC's WSL Ubuntu node) | `pc` | `pc-wsl-bots-1`, `-2`, `-3` | `factory-linux,factory-pc-wsl` | `self-hosted`, `Linux`, `X64` |
| Max's Mac | `mac` | `maxs-macbook-pro` | `factory-mac` | `self-hosted`, `macOS`, `ARM64` (or `X64` on an Intel Mac) |

`factory-linux` is the Linux pool: the 3 PC instances, `pc-wsl-bots-1` to
`-3`. The Mac, `maxs-macbook-pro`, is not in it and runs only `macos`. A
repo names the pool in `factory.md`:

```yaml
ci_runner: factory-linux
```

`ci_runner` must be one token (letters, digits, `.`, `_`, `:`, `-`);
`orch check-config` validates it. Linux jobs select the pool with every
label, so a job can never land on some other self-hosted runner. Each Linux
job has `needs: changes` and looks up its own slot name in the `hosted`
output of the `changes` job:

```yaml
jobs:
  checks:
    needs: changes
    runs-on: ${{ contains(fromJSON(needs.changes.outputs.hosted || '[]'), 'checks') && 'ubuntu-latest' || fromJSON('["self-hosted","Linux","X64","factory-linux"]') }}
```

The test shards use `format('test-{0}', matrix.shard)` in place of
`'checks'`. A job whose slot is not in `hosted` runs on exactly the pool,
`[self-hosted, Linux, X64, factory-linux]`. An empty or missing output
means the pool, so local is the default. See "Overflow to hosted runners"
below for how `changes` fills `hosted`.

The one macOS job uses `[self-hosted, macOS, factory-mac]`. The host label
`factory-pc-wsl` is for pinning a job to the PC if that is ever needed. No
factory job pins today.

`ci_runner` is repo policy that `check-config` validates and humans and
bots read; the poller does not rewrite workflows. `tests/test_ci_workflow.py`
checks that every routed Linux job uses that `runs-on:` expression with its
own slot name and the `ci_runner` pool, that `changes` runs on
`ubuntu-latest`, and that `macos` stays on
`[self-hosted, macOS, factory-mac]`.

## Overflow to hosted runners

Max asked on 2026-11-17 that CI "default to the local runners before we
overflow to GitHub". On 2026-11-19 he asked to stop the repo-wide
flip-flop of `FACTORY_LINUX_RUNNER` (#996). The PC sync no longer writes
that variable. It publishes the pool size instead, and since #1012 each run
routes its own jobs from it.

Each Linux job takes a free local `factory-linux` runner first and runs on
`ubuntu-latest` only when no local slot is free. The hosted `changes` job
decides this once per run with `lib/ci_route.py`, and each Linux job reads
the answer in its `runs-on:`. Nothing reads `FACTORY_LINUX_RUNNER` any
more. Max deletes it with
`gh variable delete FACTORY_LINUX_RUNNER --repo maxharris1/factory`.

- **What the sync publishes.** `deploy/runner-pool-sync.sh` runs on the
  orch host (the PC) as the `factory` user, from the deployed checkout at
  `~/factory/deploy/runner-pool-sync.sh`. Every 30 s it lists the repo's
  runners and counts the online `factory-linux` ones. It publishes that
  count as the repo Actions variable `FACTORY_LINUX_POOL`, as
  `{"online":N}`. It writes `FACTORY_LINUX_POOL` only when the online
  count changes and the new count holds for two checks in a row, so a
  runner that drops for one check causes no write. It never reads whether
  a runner is busy. A busy or idle change never writes it. When the
  variable is unset, the first check writes it. A failed runner list
  writes nothing, and the next count must then hold for two checks again.
  It reads the runner list with the `factory` user's own `gh` (repo
  admin), so no secret is added to Actions.
- **Who reads it.** The `changes` job runs on `ubuntu-latest` on every
  event, with `actions: read` and `contents: read` and only `github.token`.
  It holds no secret. Its step `route` runs
  `python3 -I lib/ci_route.py`, which reads `vars.FACTORY_LINUX_POOL` and
  the Actions runs API. It writes the output `hosted`, a JSON list of slot
  names, and logs
  `ci_route: online=N claimed=C reserved=R free=F hosted=[...]`.
- **How it routes.** `SLOTS` in `lib/ci_route.py` ranks the slots:
  `test-1`, `test-2`, `test-3`, `statechart`, `checks`, `py311-compile`,
  `macos-pickup`. The router computes `free = online - claimed - reserved`.
  `claimed` counts other runs' pool jobs that are queued or in progress.
  After `route`, the `changes` job runs one step `local <slot>` per slot,
  and each step succeeds only when `route` kept its slot local. `reserved`
  covers each other run that lists `changes` but no slot jobs yet. A run
  whose `local <slot>` steps have all finished reserves the slots it kept
  local, so a run that sent every slot hosted reserves none. An earlier run
  whose steps have not all finished has not routed yet and reserves all 7
  slots. Jobs in the same run count by rank, so the first `free`
  slots run local and the rest go into `hosted`.
- **Stall guard.** If a pool job has been queued over 3 minutes and no pool
  job is running, `free` is 0 and every slot goes hosted. This catches a
  pool that is offline before `FACTORY_LINUX_POOL` says so.
- **Router failure.** If the router fails, for example on a missing
  environment variable or an API error, it writes `hosted=[]` and logs a
  warning, so every job stays local. If the `changes` job itself fails,
  GitHub skips every Linux job and the run goes red.
- **Reruns.** "Re-run failed jobs" reuses the earlier `changes` output, so
  each job goes back where it ran. A rerun local job waits for the pool
  even when the pool is full, because the stall guard runs only in
  `changes`. "Re-run all jobs" reruns `changes` and routes every job again.
- **macOS never overflows.** `macos` stays on `factory-mac`, and
  `macos-pickup` still cancels the run red once 10 minutes pass with no Mac
  and every other job in the run has finished.
  `macos-pickup` itself is routed like the other Linux jobs.
- **Billing.** `changes` is one billed hosted job per run, about 1 minute,
  or about 3,500 to 6,000 minutes a month at current volume. An overflowed
  job is a normal hosted job and uses included minutes too. While the
  account is billing-blocked, `changes` cannot start, so every run goes red
  even with the pool idle. Rerun failed jobs once billing works again,
  which reruns `changes` and routes the run.
- **Log.** `~/.local/state/factory/runner-pool-sync.log` on the PC, one
  line per write (`online=N -> {"online":N}`) and one per failed list.
- **Restarts.** `runner-pool-sync.sh ensure` starts the loop in the
  background unless a running loop holds its lock
  (`flock` on `~/.local/state/factory/runner-pool-sync.lock`). The kernel
  drops the lock when the loop exits, so a crash or restart never leaves a
  stale claim. A second loop waits up to 2 seconds for the lock, which
  outlasts `ensure`'s own brief probe, then exits 0 if a running loop still
  holds it. It is safe to run any time, so the `factory` user's crontab
  on the PC runs `~/factory/deploy/runner-pool-sync.sh ensure` to start the
  loop and restart it after a crash or a PC restart.
- **Hold it.** As the `factory` user on the PC,
  `touch ~/.config/factory/runner-pool-sync-hold` stops the
  loop at its next check and makes `ensure` a no-op. Remove the file and
  run `ensure` to resume.
- **Pin hosted by hand.** Set the pool size the router reads to 0:
  `env -u GH_TOKEN gh variable set FACTORY_LINUX_POOL --repo maxharris1/factory --body '{"online":0}'`.
  Every new run then sends every Linux job to `ubuntu-latest`. The PC sync
  overwrites the pin at its next held change of the online count, or
  about a minute after the loop restarts. Hold the sync first to keep the
  pin.

## Before registering (once)

1. **Repo visibility.** Use self-hosted runners only on private repos
   (`maxharris1/factory` is private). On a public repo any user can open a
   pull request and run code on the runner. If a repo ever goes public,
   remove its runner labels from its workflows first. Cleffy is public and
   stays on hosted runners.
2. **Fork pull request workflows stay off.** Repo > Settings > Actions >
   General > "Fork pull request workflows in private repositories": leave
   "Run workflows from fork pull requests" unchecked. This is the real
   control. Check it with
   `gh api repos/maxharris1/factory/actions/permissions/fork-pr-workflows-private-repos`;
   `run_workflows_from_fork_pull_requests` must be `false`. Every factory CI
   job also carries a fork guard `if:`, but a fork could edit that out of
   its own copy of the workflow, so the guard is only a backstop.
3. **No `pull_request_target` or `workflow_run`** in any workflow that
   runs on a self-hosted runner. The test enforces this.

## Per-host rules

- **A dedicated OS user per runner instance.** Never `claude-bot`,
  `codex-bot`, `cursor-bot`, `factory`, `box` or the orch login. The user
  holds no harness login, no `gh` login, no SSH key and no
  `~/.config/factory`.
- **No `docker` and no `sudo` group.** `docker` membership lets a job start a
  root container that mounts `/` and reads every bot's credentials. Factory
  CI needs no Docker.
- **Bot homes stay mode 700**, so a runner user cannot read them.
- **System packages.** The suite and `macos-pickup` call these tools, which
  hosted runners had preinstalled. Install them system-wide on each Linux
  host (Debian or Ubuntu):
  `sudo apt-get install -y git jq rsync openssh-client util-linux procps perl zsh dash curl tar`,
  plus `gh` from GitHub's apt repository
  (https://github.com/cli/cli/blob/trunk/docs/install_linux.md). `gh` must
  not be logged in for the runner user; the workflow passes the job's own
  token. Check: `sudo -u gha-runner-1 gh --version` prints a version.

## PC: pc-wsl-bots, 3 instances (Max)

Run these on the pc-wsl-bots WSL node, not on the Windows host and not on
the box. Do not move WSL or its VHDX.

1. **systemd on WSL.** Check `/etc/wsl.conf` has `[boot]` `systemd=true`
   (it does today).
2. **Create the users** (no password login), one per instance:
   `for n in 1 2 3; do sudo adduser --disabled-password --gecos "" gha-runner-$n; done`
3. **For each `n` in 1, 2, 3:**
   1. Open Repo > Settings > Actions > Runners > New self-hosted runner >
      Linux > x64. It shows the download, the checksum and a `./config.sh`
      command that carries a one-time registration token valid for about an
      hour. Open the page fresh for each instance.
   2. `sudo -iu gha-runner-$n`, then `mkdir actions-runner && cd actions-runner`,
      and run the page's `curl` and `tar` lines. Run its `shasum -a 256 -c`
      line and stop if the checksum does not match.
   3. Paste the page's `./config.sh` line **yourself**, in that terminal
      only, and add
      `--name pc-wsl-bots-$n --labels factory-linux,factory-pc-wsl --work _work --unattended`.
      Do not paste the line into chat, a ticket, a PR, a bot session or a
      file. Accept the default runner group.
   4. `exit` back to your sudo-capable user, then from
      `/home/gha-runner-$n/actions-runner`:
      `sudo ./svc.sh install gha-runner-$n`.
4. **Limits, so factory jobs win.** Find the VHDX's block device with
   `findmnt -no SOURCE /` (for example `/dev/sdc`). For each instance,
   create `/etc/systemd/system/actions.runner.maxharris1-factory.pc-wsl-bots-$n.service.d/limits.conf`:

   ```ini
   [Service]
   Nice=10
   CPUWeight=20
   CPUQuota=400%
   MemoryMax=6G
   IOReadIOPSMax=/dev/sdc 200
   IOWriteIOPSMax=/dev/sdc 200
   ```

   Use the device `findmnt` printed. Three instances then use at most 12 of
   the 24 cores and 18 of the 31 GB. `IOSchedulingClass=` is left out
   because the PC's disks use the `none` scheduler, where it does nothing.
   Then `sudo systemctl daemon-reload` and
   `sudo systemctl start actions.runner.maxharris1-factory.pc-wsl-bots-$n`
   for each `n`.
5. **Keep WSL up.** WSL stops when its last session ends. Keep the node
   running the same way the bot users' sessions are kept up; a stopped node
   leaves jobs queued, not failed.
6. **Optional, after the first week:** a 2 GB `tmpfs` for each instance's
   `_work` (not `_work/_tool`, which holds uv, the JDK and Node) to keep
   CI writes off the spinning disk. tmpfs pages count against `MemoryMax`,
   so raise it to `8G` if you do this.

## Mac: maxs-macbook-pro (Max)

Same rules, with these differences:

- The device stays `enabled: false` in `machines.yml`. The runner is
  independent of factory jobs; turning the Mac back on for jobs is a
  separate decision.
- Create a separate **standard (non-admin)** macOS user, `gharunner`.
- **State on 2026-11-17.** `maxs-macbook-pro` runs as `gharunner`. The
  `macos` job on head `25396e56` printed
  `runner maxs-macbook-pro as gharunner` in its "Runner identity" step.
  The Mac's isolation check below still needs Max's `id` output.
- No system Python is needed. CI installs Python with `astral-sh/setup-uv`
  into the runner user's home. `actions/setup-python` fails on self-hosted
  runners other than Ubuntu (on macOS it writes to `/Users/runner`).
- On GitHub's page pick macOS and the Mac's architecture (ARM64 on Apple
  silicon). Logged in as `gharunner`, run the download lines and paste the
  `./config.sh` line yourself with
  `--name maxs-macbook-pro --labels factory-mac --work _work --unattended`.
- `./svc.sh install` and `./svc.sh start` install a launchd agent for the
  logged-in runner user; the Mac must stay awake and that user logged in.
- If the Mac is asleep or offline, the `macos` job waits and `macos-pickup`
  cancels the run red once 10 minutes pass and every other job in the run has
  finished. A rerun of failed jobs retries it.

## Check isolation (Max, after registering)

Run on each Linux host and paste the output on the ticket. None of it shows
a token.

- `ps -o user= -C Runner.Listener | sort -u` prints only `gha-runner*` users.
- `id gha-runner-1` lists no `docker` or `sudo` group.
- `sudo -u gha-runner-1 ls /home/claude-bot` fails with "Permission denied".
- The `checks` job's "Runner identity" step prints `runner <name> as gha-runner*`.

On the Mac: `ps -axo user,comm | grep Runner.Listener` shows `gharunner`,
`id -Gn gharunner` lists no `admin` group, and the `macos` job's "Runner
identity" step shows `gharunner`.

Settings > Actions > Runners lists the four runners (`pc-wsl-bots-1` to
`-3` and `maxs-macbook-pro`) as Idle with the labels above.

## Network review on the PC (Max)

- Tailscale Funnel exposes `https://pc-wsl-bots.tail68624b.ts.net`. Check
  which local port it forwards (`tailscale funnel status`) and that a
  `gha-runner-*` user cannot bind it (a port below 1024, or a port a
  running service already holds).
- `sudo ss -ltnp` lists what listens on the PC. A CI job can reach every
  localhost and tailnet service the PC can. Check the tailnet ACL for what
  `pc-wsl-bots` may reach.

## Weekly cleanup (optional)

Runners are persistent, so a job can leave files for the next job on the
same instance. Once a week, per instance: stop the service, remove `_work`
except `_work/_tool`, remove
`~/.cache`, then start it again.

## First week

Report on the ticket, for one week after cutover:

- Median CI queue time (job `created_at` to `started_at`) and wall time per run.
- PC factory job durations, before and after.

If factory job times on the PC get worse by more than 20%, drop to 2 PC
instances. If the median queue time passes 5 minutes, raise it with Max
before adding instances.

## Remove or rotate a runner (Max)

- PC or Mac: `sudo ./svc.sh stop` then `sudo ./svc.sh uninstall`.
- Settings > Actions > Runners > the runner > Remove shows a
  `./config.sh remove` command carrying a one-time removal token. Paste it
  yourself in the runner's terminal, as above.
- If you remove every Linux runner, the sync loop publishes
  `{"online":0}` within about a minute, and the router then sends every
  new run's Linux jobs to `ubuntu-latest`. Before that, the stall guard
  sends a new run hosted once a pool job has been queued 3 minutes with
  none running. Jobs already routed to the pool stay queued. Cancel those
  runs and use "Re-run all jobs" to route them again. `macos` has no
  overflow. With the Mac runner removed, change its `runs-on:` in a PR.

## Acceptance (SPEC F2-03)

- Max can register runners from this checklist without the factory handling
  any token: every token step is his, in GitHub's UI and his own terminal.
  The one exception is the 2026-11-17 registration he directed (see the top).
- Credential-holding deploy workflows stay on hosted runners.
- Labels are read from each repo's `factory.md` (`ci_runner:`).
- The device inventory stays in `machines.yml`.
