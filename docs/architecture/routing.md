# Routing, intake and devices

### `grok_bot` routing

`grok_bot` routes stops and successful handoffs to the owning project bot. If
the webhook's `target_bot` is set, only that project bot handles the wake. If
it is `null`, Grok Bot handles the wake for the repo's project.
`linear_ready_for_review` defaults to `false` and controls only the Linear
Ready for Review move after a covered cross-family APPROVE. Aut0 enables it;
no other Linear state transition is written. The move is made only from a
state before Ready for Review (Backlog, Triage, unstarted, or started before
it), never from Ready for Review itself or a state a human moved the issue on
to (completed, canceled, or started after it). On a team with no Ready for
Review state the handoff still completes and the `done` wake reports that the
issue was not moved.
`linear_handoff_states` (issue #749) names the Linear workflow states that
mean Max took a ticket past the factory's handoff point by hand. It needs a
Linear project, and must be a non-empty list of state names; the default is
`[Ready for Review, In Review]`. A ticket the factory is still working that
Max moves to one of them is `handed-off-externally` until Linear moves it
again (TL, section 4.2). The factory never writes these states, except the
Ready for Review move above, whose target is the first name in this list.
`linear_rework_states` (issue #895) names the Linear states a reviewer uses
to send an issue back for rework, such as `Changes Requested`. It needs a
Linear project, must be a list of state names, and may not share a name
with `linear_handoff_states`; the default is none. The Ready for Review move
also moves an issue in one of these states, wherever it sits in the team's
order.

### Intake and feeder ranking

`intake` (issue #85) turns on the backlog feeder for a project (section 4).
A GitHub project names `label` (default `factory:ready`); a Linear project
must name `linear_state` and may not name a label. An optional
`natural_label` (GitHub projects, convention `factory:idea`, must differ from
`label`) or `natural_linear_state` (Linear projects, e.g. `Backlog` or `Triage`,
must differ from `linear_state`) enables natural D31 clarifying intake (E3-2):
a rough issue carrying that signal from a trusted login/user is never refused
under `refused-intake`. On GitHub the feeder opens its draft PR on
`factory/issue-<n>` labelled `orch:state/intake` (on Linear it writes no
GitHub label), and enqueues one deduplicated `intake-clarify` orchestrator wake
naming that PR or Linear ticket. A trusted orchestrator `questions` handoff
starts tracking a labelled PR, like a brief or go, so a D31 product question
holds it at `waiting-max` before any brief exists, while `label` / `linear_state` keeps enforcing the strict
`#204` fast-path (an issue carrying both labels goes straight to strict intake).
`lib/natural_intake.py` (`NaturalIntakeSession`) enforces D31 discipline:
`observable` and `default-able` questions record decisions without pausing, only
`product` questions enter `waiting-max` one call at a time, and promotion posts
the structured brief (`Goal`, `Acceptance criteria`, `Likely files`, optional
`Out of scope`, `Risk`, `Done-evidence`) plus `kind=go`. `trusted` lists the
GitHub logins or Linear user IDs who may apply the signal; it defaults to
the keys of `trusted_logins` or `trusted_linear_users`. The feeder reads who
applied it (the actor of the latest `labeled` event, or of the latest move
to the state; every page of the Linear intake state is read) and ignores
anyone else. On a retry it reuses only the open PR on the ticket's branch
(a recorded PR closed or merged meanwhile ends the feed with nothing posted),
and only a brief or go posted by an author orch.yml trusts as `grok-bot`. It feeds a ticket for harness h only
while the jobs queued for h, plus tickets it fed for h in the last 10
minutes whose job is not queued yet, are fewer than the free slots on enabled devices that list h,
so the queue never floods. The queued jobs counted are those of every harness
listed on a device that lists h, not only h's own (issue #1050), because a
queued review or fix for another harness needs a slot on the same devices; a ticket whose feed failed midway resumes first
under the same bound. It feeds in build order (issue #258). First the
priority tier: `priority_labels` is an ordered list of label names, a
ticket's tier is the index of the first one it carries (case-insensitive),
and with `priority_from_linear: true` (Linear projects only; `check-config`
refuses it elsewhere) a ticket with no listed label takes Linear priority
1-4 as tier 0-3. A ticket that is urgent (an `urgent` label or Linear
priority Urgent) and has no tier from either key is tier 0; an explicit tier
wins. The rank uses the effective tier (issue #1050, decision
`docs/decisions/1050-global-rank-v2.md`): the best tier among the ticket's own
and every candidate it unblocks through `Blocked by` or `Depends on`, directly
or transitively, from the same gate lines, so a blocker of a p0 ticket ranks
as p0 (with `critical_path_order: false` too). Every candidate the poll reads
passes its tier on, a fed or failed one included, so a `Blocked by` line added
after a ticket was fed still promotes its blocker. Any other ticket with no tier
sorts after every tier, so a project with neither key orders as before.
Inside a tier: urgent tickets (an
`urgent` label or Linear priority Urgent), then `bug`, then the ticket that
unblocks the most open intake tickets (`critical_path_order`, default
`true`: those whose `Blocked by` names it or its PR, the unstarted ones in
its repo that share a `Touches:` path with it outside `shared_paths`, and
every ticket blocked by one of those, transitively; counted from the gate
lines and feeder rows the poll already read, with no extra tracker call),
then the oldest. It refreshes the claim order of tickets already fed each
poll with the same effective tier and count, and the queue claims in that
order with one more key after the tier: a finishing job (`review`, `fix`,
`update-from-main` or `qa`, all on a ticket already past intake) goes before a
starting one (`plan` or `build`) of the same tier, and so before any starting
job of a worse tier; then urgent, a resumed paused step, bug, unblocks and age
as before. A project may set `intake.capacity_share`, a fraction from 0 to 1
(the shares of all projects sum to at most 1). While such a project holds
fewer in-flight tickets (a queued or running harness job, or fed in the last
10 minutes with no job yet) than its share of the schedulable slots of its
builder harness, the feeder feeds that project's best eligible ticket before
any other project's. With no share set the order is unchanged. `orch status` and the
dashboard feeder block and queue rail show a ticket's tier as `tier N`, or
`tier 0 (own 1)` when the effective tier is better than its own. A ticket not fed yet is
gated by its own lines (issue #156): every `Blocked by` ref (and, on Linear,
every blocks relation) must be done (a PR merged; an issue closed completed or
with a merged linked PR; a Linear issue completed), fewer than the
project's `feeder.max_holders_per_path` tickets in flight in the same repo
(default 2, issue #269) may hold each of its `Touches:` paths (a path
matching the project's `shared_paths` never counts), and none may share a
`Conflicts with` edge with it (across repos too), the earlier
tickets in feed order keeping the spots. The limit counts holders on both
sides of a collision: a ticket on `lib/y.py` waits while `lib/` and
`lib/x.py` already have two holders between them, so a held directory
never goes over the limit. A path matching `feeder.exclusive_paths` and a
`Conflicts with` edge keep one holder, and so do two directory declarations
whose overlap holds an exclusive path: with `exclusive_paths: [lib/model/]`,
two `Touches: lib/` tickets keep one holder. The reason names every holder that
fills the limit, `waiting on file lib/x.py held by #1, #2` (one holder reads
`held by #1`, as before). A ticket fed onto a path others hold logs
`feeder: owner/app#3 shares lib/x.py with #1`, one line per extra holder,
and the serial merge queue plus the existing base update resolve the
overlap at merge. A ticket in flight whose round is `capped`
(`ticket_state.workflow_state`, read-only; not one marked stuck) holds only
its `Conflicts with` edges while it waits for a go, so a ticket waiting on
one of its paths is fed on the next poll (issue #270). That holds while the
feeder retries its own row too (`error` or `feeding`, as after a go whose
response was lost). When a go resumes the
round, it holds its paths again from the next poll; a ticket fed on a shared
path meanwhile keeps running, and the PR that merges second takes the
existing base update. The poller log says `feeder: released locks of
<repo>#<n> (capped)` and `feeder: re-held locks of <repo>#<n>`, once each
per change. Stop the line (issue #1025): for a project with
`feeder.required_checks`, a ticket whose feed has not begun (no branch
recorded yet, whatever its state, a failed first attempt included) also
waits while a required check is red on the latest completed push run of
its base, or that read failed, unless it is labelled `factory:main-fix`; the reason is
`main is red at <sha>: <checks>`. One read per base per poll, none for a
project without the key. A begun feed goes on. The first red read of a
streak files one main-fix issue (issue #1061), labelled with the intake
label and `factory:main-fix`, `Risk: high`, carrying the red checks, their
failing tests and their log tails cut to fit the 20,000-character body
limit; the same poll feeds it as `building`. A `feeder_main_fix` row per
streak and a marker line in the issue body keep it to one issue across
crashes and two feeders. The row stores the title and body rendered from
the streak's first red read, so a retry posts that head's logs. A feeder
posts or retires a filing row only while it holds the row's claim, which a
failed post releases and a crash leaves to lapse after 15 minutes. The claim
is stamped when the row is written, after the logs are read, and each claim
gets its own token. Right before the POST the holder renews it with a
compare-and-swap on that token and an unexpired lease, and posts nothing if
that fails. After a POST the feeder lists the issues carrying the marker,
keeps the lowest, closes any other as its duplicate and records the kept one
in the row, which covers a POST still in flight when its lease ran out. A green
read ends the streak; an issue closed while main is still red starts a new
one. While the issue is open, each later red head adds one comment to it
carrying that head's red checks, failing tests and log tails, cut to the same
limit. A head marker in the comment and the row's claim keep it to one comment
per head, and a crash after the post finds the marker and posts nothing more.
A head whose log read fails posts nothing that poll and is retried on the
next, and a feeder clears the row's claim only while it still holds it.
The streak's first head gets no comment. When the green read comes and no feed
of the issue has begun (no branch recorded and not feeding or fed), the feeder
moves the row to `closing` in the same write that checks no feed has begun,
then closes the issue with one comment saying the base is green, kept to one by
a close marker, so a crash between the comment and the close posts nothing more
on the retry. A `closing` row is closed on every later poll until the close
lands, then ends as `closed-unfed`. A feed starts only in a write that finds
no `closing` or `closed-unfed` row for its issue, so a feed and a close of one
issue never both begin. No write moves a row out of `closing` except to
`closed-unfed`, and none moves it out of `closed-unfed`, so a stale retire or a
late filer cannot clear that barrier. A fed issue stays open and only its row ends. While
the issue's state cannot be read, the green read keeps the row and the next
poll tries again. Split parents (issue #1260): each poll the feeder reads
the issues closed in each `tickets: github` intake repo since a per-repo
cursor (`feeder_split_cursor`; with none it reads from the last poll less
120 seconds, and a first poll reads nothing, so parents closed before are
never read). A part
closed completed whose body has an unfenced `Split from #<parent>` line
triggers its parent. So does a part whose ticket turns `merged` in orch
while its issue stays open (a stacked PR merged into a non-default base):
the feeder reads each newly merged issue's body once and marks its row
`split_noted`. The schema upgrade that adds `split_noted` marks every row
already `merged` then, so merges from before the upgrade are never read, and
a poll writes nothing to start its cursor. A triggered parent looks up the full sibling set: every issue
in the repo whose body says `Split from #<parent>`, the auto-split parts and
any later follow-up alike, found by issue search or by the parent's timeline
cross-references. The search index can lag a new or changed issue, and the
timeline cannot omit an issue that mentions the parent, so an open follow-up
the index has not caught still keeps the parent open; the timeline's copy of
an issue wins over the search's. A part's PR says only `Fixes #<part>`; the
parent is never in it. Once every sibling is closed completed or its ticket
is `merged` in orch, the feeder posts one comment on the parent that all
parts have merged (kept to one by a marker), removes the intake label and
`orch:state/abandoned` (a label already gone counts as removed), and closes
it as completed, last, so a failed step leaves it open. An open or
`not_planned` sibling keeps the parent open. A parent already closed gets no
write. A parent whose check did not close it, or failed, stays in
`feeder_split_unsettled` and is checked again every 120 seconds until it is
closed, by the feeder or a person, so a stale read is never a permanent miss;
the 120 seconds keep the sibling search under GitHub's 30 searches a minute,
and a close the cursor overlap reads again waits for that recheck. The cursor
moves to the poll start less 120 seconds when the poll read a close, checked
a parent or noted a merged part, and is not written otherwise; the overlap is
safe because each step converges. A ticket that waits is
`waiting-blocked` with its reason, takes no room and is re-checked every poll; a blocker cycle, a blocker closed without finishing and a blocker that
does not exist are flagged needs-attention (`blocker-cycle`,
`blocker-closed`, `blocker-missing`). An open issue in a tracked repo that a
candidate names in `Blocked by` or `Depends on` but that is not itself a
candidate (an operator ticket with no intake label) raises one
needs-attention flag per blocker, `critical-path-blocker` with the detail
`gates N candidates, best tier T`. A fed or failed candidate still counts.
The flag clears when a poll reads the blocker closed or no candidate names
it; a failed status read or a failed intake read keeps it. `orch status`
lists them under `Critical-path blockers`, and the feeder's `idle-blocked-ready`
flags, each a blocked ticket with its open blockers (`waiting on #18`), under
`Idle-blocked-ready`; the dashboard's Needs attention lists both by their reason.
`orch status` and the dashboard show
the feeder's last poll, even an empty one: eligible, fed, waiting for
capacity and waiting on blockers or files. With no `intake` anywhere the
poller runs no feeder.

### Project devices

`projects[].devices` (optional, issue #1171) lists the machines.yml device
names a project's jobs may run on, for example `devices: [pc]`. Omitted
means every device, as before the key existed. `orch check-config` checks it
in two steps:

- Shape, wherever orch.yml loads. The value must be a non-empty list of
  non-empty strings. Any other value (a bare string, `[]`, a number, an
  empty string) is an error, and the file does not load. Duplicate names
  count once.
- Names, only when check-config also checks machines.yml (`--machines`, or
  neither `--orch` nor `--machines`). A name machines.yml does not list is an
  error. A name whose device has `enabled: false` is a warning. Names match
  exactly, case included.

Placement honours the key (issue #1172). Every harness job of a pinned
project, whatever its action, is placed only on a listed device: the claim
picks the least-loaded device among the listed ones, by the same rule as for
any job, and never falls back to an unlisted one. When no listed device has a
free slot for the job's harness, the job stays queued and the claim moves on
to the next job in the global rank, so a waiting pinned job never holds back
other projects' jobs. While it waits, its queue wait restarts on each poll,
as for a busy bot, so the dispatcher does not time it out. That holds while
some listed device lists its harness, even one that is disabled, draining or
has a placeholder: the job waits until that device takes work again. A pin
whose devices all lack the harness never places the job, and the job times
out as a job with no eligible device does. Repo names match case-blind.

A pinned project's `qa` job (recipient `qa`) runs its lanes on the cloud
runner and also holds a slot on a listed device. `orch qa-worker` takes the
slot (a row in `qa_device_slots`, on a device free for some harness) in the
transaction that moves the job to running, so no harness claim can take
that slot in between. The slot counts with the device slots while the job
runs and is free once the job leaves running, with no release. While no
listed device has a free slot, the worker leaves the job queued and restarts
its queue wait on each tick, as for the lane cap, so the job waits and is
never timed out for it. An unpinned project's `qa` job holds no slot and is
claimed as before.

`orch wait`, `orch poll` and `orch qa-worker` each read orch.yml (their
`--orch`, else the checkout's `orch.yml`) with its overlay on each claim or
poll, so an edit to `devices` takes effect at the next claim, and the
dispatcher's timeout check uses the same pins as placement, with no restart.
A missing orch.yml pins nothing. An orch.yml that fails to load keeps the
last map that loaded, and a waiter or QA worker whose orch.yml has never
loaded claims nothing, so a broken file never drops a pin. Projects without
`devices` are placed exactly as before.

## 13. Phase 2 (later add-ons)

Start only after Phase 1 works.

- **Device pool.** `machines.yml` with the box, PC and Mac (Tailscale names), a declared safe maximum of slots per device, and each harness eligible only where Max has provisioned its login under that bot's user (`claude-bot`, `codex-bot`, `cursor-bot`).
  Each device has `name`, `tailscale_name`, `slot_max`, `harnesses` (each eligible harness mapped to its own bot user), `workdir_root`, `enabled` (default `true`) and `drain` (default `false`; issue #777: a draining device takes no new placement and its running jobs finish untouched, unlike `enabled: false`, which loses them). `test_suite_max` (default 1, a positive integer) is the most whole local test suites that host runs at once; it is set only in `machines.local.yml`, the tracked file refuses it, and `orch job run` passes the placed device's value to the job as `ORCH_TEST_SUITE_MAX`. The top-level `orch_host` names the device that runs `orch`. It must be a listed device, and a `local: true` device must be it. Without `orch_host`, the one local device is the orch host; with no local device, `orch_host` is required. The local device omits `tailscale_name` and `workdir_root`. Every remote device names an absolute `workdir_root` that is not under `/mnt/`, so a WSL node never works on a Windows drive; a whole path component may be `{bot}`, resolved to the harness's bot user (the PC uses `/home/{bot}/factory-work`). Every remote device also names an `ssh_alias`, the Host alias in the orch host's own SSH config, containing `{bot}` so each bot logs in through its own alias (the PC's `pc-wsl-{bot}`); it is never a key path, `user@` or option. A remote device may name an `ssh_user`, the login (`ssh -l`) used for it in place of the job's bot user; it is refused on the local device. It changes only the login: the bot user stays the job's identity (the slot owner, `Placement.os_user` and every `{bot}` path). Every remote device also names a `factory_root` (issue #161): the absolute path of that device's deployed factory checkout (`skills/`, `bin/orch`), under the same path rules as `workdir_root` and never equal to it or inside it, since `workdir_root` is where job worktrees are made and is empty at job start. The local device may name one too. `MachinesConfig.factory_root(device, harness)` returns it with `{bot}` resolved, so a brief rendered on the box can name paths that exist on the placed device. The shipped file sets `orch_host: pc`, with the PC (10 slots) and the box as a remote device (6 slots, per-bot SSH logins `claude-bot`, `codex-bot`, `cursor-bot` via `box-{bot}`) enabled; the Mac stays `enabled: false` until Max turns it on. A device schedules only when it is enabled, has no `REPLACE_WITH_` value, and lists the harness. `orch check-config` skips a device with a placeholder: it warns, naming the device and the field, and still passes, while any other error fails the check. It always names a disabled device. Scheduling holds one slot per job on an (account, device) pair (issues #1315, #1316 and #1317), in the same transaction that claims the job, so two claims cannot take the same last slot; any free slot takes any harness. Free devices rank by utilization (slots held over `slot_max`; a tie goes to a remote device before the local box, remotes in `machines.yml` order; issue #223). Among the accounts signed in on a free device, the one with the highest score takes the job on its best-ranked free device. The score is the account's fresh headroom less a pending charge of 0.02 for each running job placed since its newest reading with a number, and an account whose fresh headroom is under the floor of 0.05 takes no job. "Placement" under "Usage accounts" below has the full rule. A job of a project with `projects[].devices` is placed only on a listed device, and waits in the queue while none has a free slot (issue #1172, "Project devices"). The claim takes the queued job for that harness in the global rank (issues #258 and #1050, `docs/decisions/1050-global-rank-v2.md`): the ticket's effective tier first (an untiered ticket after every tier), then a finishing job (`review`, `fix`, `update-from-main` or `qa`) before a starting one, then a ticket marked urgent, then a job resuming a paused step, then a ticket marked bug, then the ticket that unblocks the most, then the oldest. A queued job never holds a slot: requeueing a claimed job frees its slot in the same transaction. A job's slot is not freed when it finishes, fails or times out, only by an explicit release once the worker is gone. No two devices may share a `tailscale_name`. Nothing assumes a device is reachable. Every harness claim goes through placement (issue #90): a claim with no device pool is refused, and a running harness job that holds no slot (claimed by an older `orch wait`, or whose worker already ended) counts as one slot on the orch host (`orch_host`; the PC in the shipped file), so the orch host never starts more than its `slot_max`. `orch status` and the dashboard show one slot count per device: `orch status` lists each device's harnesses, slots in use over `slot_max`, its running jobs (a job with no placement is listed under the orch host, marked `no-placement`), and whether it is disabled, draining or a placeholder.
- **Settings apply path (issue #777).** Max changes a device's `enabled`, `slot_max` (1 to 64) or `drain` from the Mission Control Settings page. The :8090 dashboard server never touches `machines.yml`: it writes each request as one `<id>.json` file into its spool directory. `orch settings apply`, which `deploy/self-heal.sh once` runs as the checkout owner before each health step, reads that spool (on `dashboard.push.host` over the push's BatchMode SSH login when the push is ssh, else locally) and trusts a file only when the configured `dashboard.settings.spool_owner` owns it and neither it nor the spool directory is group- or world-writable. A request is refused, leaving `machines.yml` byte-identical with no backup, unless its actor is `dashboard.settings.approver` (never a bot login), the device and field exist, the value is valid, `machines.local.yml` does not set that field for that device, the value the page showed still holds, and it does not disable a device that holds a running job (drain it first). That check and the file write hold orch.db's write lock, and every claim reads the file under the same lock, so no job lands on the device in between. Placement reads the switches from the shared settings row (#852), so a disable, a drain or a lower `slot_max` reaches every claim at once, and an enable, a cleared drain or a higher `slot_max` once the poller adopts the new file. The applier edits that one line, parses the old and new files and requires that exactly that field of that device changed, writes `machines.yml.bak-settings-<UTC stamp>` beside the file, replaces it atomically and restarts the poller, then each waiter this account owns, through their service scripts with self-heal's scrubbed environment; a waiter another account runs is recorded as pending, and the result is then `pending`, not `applied`. A failed restart restores the backup, restarts again and records `failed`. Every outcome is one line in `<state dir>/settings-audit.jsonl`, and an id already there is never applied again. Without the orch.yml `dashboard.settings` block the command does nothing. A body with `target: "account"` adds, changes or removes an account, or prepares and checks one account on one device (issue #1066). It takes this same path with its own checks. "Settings" under "Usage accounts" below summarizes it, and [docs/ACCOUNTS.md](../ACCOUNTS.md) has the requests, the refusals and when each change takes effect. A body with `target: "routing"` saves or resets the routing shares override (issue #1833). `lib/routing_settings.py` applies it against `config/routing.yml` and `orch.db`; it reads no `machines.yml` and restarts nothing, takes no claim lock, and `docs/decisions/1833-routing-shares-editor.md` lists its refusals.
- **Remote start.** Each owning bot starts its harness on a device over Tailscale SSH as its own user. A slot stays held until the worker is confirmed gone, or until its device is unreachable past the limit and the job is lost.
  `orch wait` claims through the device pool and prints the job's `device` and `remote` (and, on a remote device, its `workdir`). `orch job run` refuses a job that holds no slot, whose slot is another bot's, that another live `orch job run` already runs, or whose earlier worker (left by a runner that died) is not confirmed gone. On the box the command's pid is recorded on the slot before the command may run. On a remote device it runs the command as `ssh -o BatchMode=yes ... -l <login> -- <ssh_alias> <script>` (the login is the device's `ssh_user`, else the bot user) under a fresh worker tag recorded on the slot first; the script makes `<workdir_root>/jobs/<job-id>`, records the worker's process group and boot id there, and runs the command with `ORCH_JOB_ID`, `ORCH_JOB_BOT`, `ORCH_TEST_SUITE_MAX`, `ORCH_JOB_DEVICE`, `ORCH_JOB_WORKDIR` and `ORCH_WORKER_TAG`, exiting with its status. The command runs under the bot's login shell (`bash -lc`), so the bot's own PATH (`gh`, `claude`, `codex`) is loaded, and stdin is forwarded to it. `--worktree` runs the command in the job's checkout on whichever device the job is placed (issue #94), exported as `ORCH_JOB_WORKTREE`: on the box a git worktree of one shared clone per repo, as before; on a remote device, before any worker is recorded, one SSH call checks that `git`, `gh` and the command's binary exist under `bash -lc`, and a second clones or fetches the repo into `<workdir_root>/jobs/<job-id>` at the job's head (on the job's `gitBranchName` when that branch's tip is the head, else detached; with no head, the base branch or the remote's default), keeps orch's worker records out of `git status`, and copies `$ORCH_JOB_BRIEF`, if set, to `<workdir_root>/jobs/<job-id>.brief.md`, which `ORCH_JOB_BRIEF` then names on the device. The autostart waiter passes `--worktree` on every device. An existing checkout is reused as is; a remote checkout is never removed. If the check or the checkout fails (a missing tool, an unreachable device, a failed clone or fetch), nothing is started: the job goes back to `queued` with its queue-wait clock restarted and its slot freed in one transaction, guarded on this runner and no recorded worker, so no round or attempt is charged and the job is never left `running` with no slot; a `requeued-unstarted` job event records the one-line reason, which `orch job run` also logs before exiting 75. Harnesses never build their own remote command. When the command ends (done, failed or killed) the slot is released once the worker is confirmed gone: on the box, the command has exited; on a remote device, an SSH check finds no process carrying the tag and no process left in the recorded group, after a SIGTERM to the tagged processes if any were left running. An unreachable device keeps the slot; each poll then releases slots whose job is no longer running and whose worker is confirmed gone (stopping an orphaned remote worker first; on the box, only once the run's tree has no live member, killing the tree of a finished job with a dead runner first, issue #1232), and settles jobs on a device unreachable past the limit as lost (section 9).
  Connection reuse (issue #222): every SSH call to a remote device (probe, preflight, checkout, launch, poll, check, stop) goes through one OpenSSH ControlMaster per configured `ssh_alias` and bot user, so a device sees one login, not one per call. The control socket is named by a hash of the alias and user in a directory only the box user can use (`$ORCH_SSH_CONTROL_DIR`, else `/tmp/orch-ssh-<uid>`, mode 0700, never a symlink; otherwise the call runs without reuse), and an idle master exits after 10 minutes (`ControlPersist=600`). Stale-socket rule: before each call `ssh -O check` asks the master whether it is alive, then a no-op session through it (10-second limit) proves its connection to the device still works, since `-O check` only reaches the local master process, which outlives a TCP connection lost across a box VM pause. A dead or stale master (a pause, a reboot, a killed master, a deleted socket) is told to exit, its socket is removed and one new master is started inside that same call, before the command is sent, so the command runs once. That rebuild is not a failed call: it records no job event, no `run-died`, and never counts toward `job-failed-2` or the device-lost check. Unreachable rule: a device that cannot be reached still ends 255 (`SSH_UNREACHABLE`) as before. When no master can be started the call runs once as a plain login; a call that ends 255 or times out through a master is returned as it is and that master is stopped, so the next call builds a new one. Nothing is retried: a session the master refuses falls back to ssh's own plain login. `ORCH_SSH_MUX=off` turns reuse off.
- **Self-hosted CI.** Runner labels live in each repo's `factory.md` as `ci_runner:`. The device inventory lives in `orch.yml` (or `machines.yml`). Plus a registration checklist for Max. Max registers the runners himself. Credential-holding deploy workflows stay hosted.
- **`orch status`.** A read-only text summary of queue, slots and paused items, generated from the tracker and the local job list. Since issue #92 it ends with a Health section (component heartbeats, and "no waiter for <harness>" on a queued job no live waiter can take). Since issue #115 a ticket is shown by its source issue first and its PR second (`owner/repo#115 (PR #116)`), here and on the dashboard.
- **Usage accounts (issue #772).** A usage account is one subscription. `machines.yml`'s top-level `accounts` lists them: `id` (`[A-Za-z0-9._-]{1,64}`, not `.` or `..`, a stable name, never an email, org ID or token), `harness` (`claude`, `codex`, `cursor`, or `external` for a plan no factory process runs, such as Grok's), and optional free-text `plan` and `label`. A device's harness value is its bot user (the account `<harness>-default`, the CLI's own login there, which needs no entry). Issue #1063: an account also lists `signed_in_on`, the devices Max signed it in on, and an optional `max_jobs` (a positive integer; placement gives an account no new job while it runs that many jobs across every device). Issue #1357: an optional `paused` (true or false, default false) gives the account no new job while its running jobs finish. Placement reads both from the shared settings row (`account_live`, beside #852's `device_live`), so a pause or a lower `max_jobs` reaches placement at once, and a resume or a higher `max_jobs` once the poller adopts the file. A device that some `signed_in_on` names must give `home`, the bot's home folder there (an absolute path following the `workdir_root` rules; `{bot}` is refused beside `ssh_user`), and the account's folder on it is `<home>/.factory-accounts/<id>`. `MachinesConfig.accounts_on(device, harness)` is the device's own login account, then each account signed in there; `account_home` is that folder, or none for the device's own login; `serving(harness)` is every account signed in on a device that takes new work. The #772 value `{bot: <bot user>, account: <id>}` still loads as the device's own login account and is reported as deprecated. Still, keep {bot, account} until account placement (#1063 parts 2 and 3, then #1064) runs on every device. Until then a bare bot runs and is attributed as `<harness>-default`, so moving to `signed_in_on` plus a bare bot moves the device's jobs and pauses to the default account. `machines.yml` refuses a duplicate or badly formed id, an undeclared account, an account of another harness, a device mapped to an `external` account, a device named `external` (that name is reserved for external readings), a `signed_in_on` device that is unknown, does not list the account's harness, has no `home` or already uses the account as its own login, `signed_in_on` on an `external`, `cursor` or `gemini` account, a `max_jobs` that is not a positive integer, a `paused` that is not true or false, and a declared Claude or Codex account no device lists.
  Account homes (issues #1183 and #1184). One bot user on one device can run several accounts of its harness, each from its own folder. A job placed on an account that is not the device's own login runs with `CLAUDE_CONFIG_DIR` (Claude) or `CODEX_HOME` (Codex) set to `<home>/.factory-accounts/<id>`. The token rule: that job's token variables (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` for Claude; `OPENAI_API_KEY` and `CODEX_API_KEY` for Codex) are dropped by name after the login profile runs, so the harness signs in from the folder and never from a variable, and their values never reach the run log, the telemetry or the job detail. The usage probe of that job and `skill-probe run --account <id>` run the same way, and the skill probe reads the run's transcript from that folder. A job on the device's own login runs unchanged. The rule lives in one table, `lib/harness_env.py` `ACCOUNT_ISOLATION`. The sign-in procedure, `orch accounts doctor` statuses and the `account-signin` flag are in [docs/ACCOUNTS.md](../ACCOUNTS.md).
  Cursor accounts (issue #1411). Cursor has no folder setting for its login. `CURSOR_CONFIG_DIR` moves only `cli-config.json`; the login stays in `~/.config/cursor/auth.json` on Linux and in the `cursor-user`, `cursor-access-token` and `cursor-refresh-token` keychain items on macOS. So `ACCOUNT_ISOLATION` has no Cursor entry and a Cursor account is each device's `cursor-bot` login, named inline (`cursor: {bot: cursor-bot, account: <id>}`, not deprecated for Cursor, `machines_yml.DEVICE_LOGIN_ONLY`). `orch accounts doctor` runs `cursor-agent status --format json` with `CURSOR_API_KEY`, `CURSOR_AUTH_TOKEN` and `CURSOR_CONFIG_DIR` unset: `authenticated` is signed in, `unauthenticated` or `partially-authenticated` is `signed-out`, and the fingerprint hashes the reply's user id when it names one, never the email. No probe reads Cursor usage (`NOT_TRACKED` in `lib/usage_readings.py`): its weekly used and reset are recorded on the Cursor account itself with `orch usage record`, and an account with no reading shows `not tracked` with the reason on System and Settings. There is no pooled Efficiency row. Max allowed Cursor as a build and review harness, so the shipped `orch.yml` does not refuse `cursor` (`docs/decisions/1411-cursor-accounts.md`); `gemini` starts in `refused_harnesses` until authenticated on devices (`docs/decisions/1412-gemini-harness.md`).
  Gemini accounts (issue #1641). Only a different `HOME` moves the Antigravity `agy` login, so `ACCOUNT_ISOLATION` has no Gemini entry and a Gemini account is each device's `gemini-bot` login, named inline (`gemini: {bot: gemini-bot, account: <id>}`, in `machines_yml.DEVICE_LOGIN_ONLY` beside Cursor). `orch accounts doctor` runs `agy models` with `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_CLOUD_ACCESS_TOKEN`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_GENAI_USE_GCA`, `GOOGLE_GENAI_USE_VERTEXAI`, `GEMINI_CLI_USE_COMPUTE_ADC`, `CLOUD_SHELL`, `GOOGLE_GEMINI_BASE_URL`, `GEMINI_CLI_CUSTOM_HEADERS` and `GEMINI_CLI_HOME` unset in the probe command itself, so the job preflight on the device's login unsets them too. Exit 0 with a model list is signed in, exit 1 with `Please sign in to view available models` is `signed-out`, and any other reply is not understood. The sign-in is interactive `agy` with the same variables unset, and a run whose error carries that sign-in text holds the lane like any other runtime sign-out. Usage is tracked (source `agy /usage`): at a gemini job's start `orch job run` runs `agy -p /usage --output-format json` as the job's bot on its device with the same variables unset (no prompt, no model turn), and `GeminiDriver.probe_usage` keeps only the `Gemini Models` group, mapping `5h` and `weekly` to `five_hour` and `seven_day` with `used = 1 - remaining_fraction`. A bucket whose `reset_time` is missing, not an ISO time with its zone, or outside `RESET_HORIZON_SECONDS` is an explicit no-reading for that window (`used` and `resets_at` None), as for `get_usage` and Codex. A failed or empty probe logs one line and never fails the job.
  Readings. `usage_readings` gains an `account` column. Its primary key stays `(harness, bot, device, window)`, so older code's upsert still runs against the table; this departs from the ticket's design point 3 for that reason (see `docs/decisions/772-usage-accounts.md`). `orch job run` stores the account of the job's placed device. Four account-keyed tables replace the harness-and-bot ones for new code: `usage_account_readings`, `usage_account_observations`, `lane_account_evidence` and `lane_account_limits`. The old tables stay for older binaries until a later cleanup. A reader treats a NULL account as `<harness>-default`.
  Account readings (#1248). `usage_account_readings` holds one row per `(account, device, window)`, with the same columns as `usage_readings` (`harness`, `bot`, `used`, `resets_at`, `observed_at`, `job_id`, `absent`, `source_at`). A row replaces the stored one only when it was written later. A row was written at its source time, or at its `observed_at` when that is later: a historical binary's upsert advances `observed_at` but leaves `source_at` as it was. So two accounts signed in on one device keep their own readings. `usage_readings.store` writes this table once the migration has created it. It writes the old `usage_readings` row only for the device's own login account (`own_login`: the placed run has no account folder). A side account's reading would otherwise overwrite the login's row under the old `(harness, bot, device, window)` key, which older binaries still read and write during the rollout. Before the migration a side account's readings are not stored. `orch usage record` writes both tables. Readers (`lane_limit.readings`, `TelemetryUsage` and the dashboard usage read) all go through one helper, `usage_readings.stored`. It reads both tables and keeps one row per `(account, device, window)`: the `usage_account_readings` row, unless an older binary's `usage_readings` row was written later.
  Probe pass (#1249). Each probe pass reads every account in `accounts_on(device, harness)` for the job's device and harness, the placed account first, each under its own home. The passes are the Claude `get_usage` at a Claude job's start and the Codex rollout read when a Codex job ends. The Gemini `agy /usage` probe at a gemini job's start reads only the placed account, the device's one `gemini-bot` login. An account that is not the device's own login runs with `CLAUDE_CONFIG_DIR` or `CODEX_HOME` set to `<home>/.factory-accounts/<id>` and its token variables dropped by name, as the job itself does. One helper, `lib/harness_env.py` `account_environ`, builds that environment for the job and for each box probe. A remote probe sends the same rule in its login script. Each Claude account gets its own probe on its own thread, and the run's end waits for all of them together, at most 30 seconds. The placed Codex account is read from the job's own thread rollout, as before. Any other Codex account has no thread of its own, so it is read from the newest rollout under its home (`codex_rollout.newest`): only the last `token_count` event's numeric rate-limit fields and its time, never token totals. Its readings carry the event's own time, so an old rollout reads as stale. An account whose home is an install placeholder is skipped with one log line. A failed probe logs one line and never touches the job: a Claude probe that fails or gets no reply, and an idle Codex read whose SSH or read fails (`failed (<reason>)`) or that finds no rollout (`no rollout`). The placed account's lines are unchanged, and another account's lines name it (`usage probe (<id>): ...`). `lib/usage_probe.py` `read_idle_codex` runs the idle Codex reads, so `lib/cli.py` names no harness. Each reading is stored under its own account in the same guarded write as the job's telemetry. Only the device's own login account writes the old `usage_readings` row.
  Migration. `usage_readings.migrate` runs at poller start and from `orch usage migrate [--db]`. When the column, its backfill and the four tables are already in place it returns without a backup or a write, so a second run changes nothing. Otherwise it first takes a labelled backup of `orch.db` (`usage-accounts`, the online backup API; a failed backup aborts with no write), then in one `BEGIN IMMEDIATE` adds the column, creates the tables, sets `account = harness || '-default'` where it is NULL, seeds `usage_account_readings` from `usage_readings` (the row of each `(account, device, window)` written last wins), and seeds the account observations and evidence from the old tables. It never rebuilds a table: it only adds a column and creates missing tables. A database migrated before #1248 has no `usage_account_readings`, so the next run takes a new backup and creates and seeds it. `orch job run` never adds the column itself; before the migration it writes the old row shape. Rollback: deploy the older code, which ignores the column and the new tables; optionally `ALTER TABLE usage_readings DROP COLUMN account` (SQLite 3.35 or later) and drop the four tables; as a last resort `orch restore-db` from the labelled backup, which loses later readings.
  Placement (issues #1315, #1316 and #1317). `DevicePool.claim` places each harness job on an (account, device) pair. A free device schedules for the harness, is not draining, has a free slot, is not blocked by its checkout, a backoff or a memory hold, and, for a project with `projects[].devices`, is a listed device. Its candidate accounts are `accounts_on(device, harness)`, which lists the device's own login first, then each account whose `signed_in_on` names the device. An account takes no job while it is paused, while it is usage-limited (`lane_account_limits`), while it runs `max_jobs` jobs across every device, or while its fresh headroom is under `FLOOR` (0.05). Fresh headroom is the least `1 - used` over the fresh windows of the account's reading per window (`usage_readings.headroom`). The account's reading for a window (`usage_readings.account_reading`) is the newest of its devices' rows for that window, with two exceptions. While some device's row holds a fresh number (`ok`: within `STALE_SECONDS` and before its reset), a later row with no number never replaces it: an empty or unavailable reply, a window without a usable reset, or a historical row with an omission count. Only a Codex plan omission (`PLAN_INFERRED`, the row's `absent` count) still replaces it, so `not on plan` keeps working. At equal times a row with a number wins over one without. The score is fresh headroom, or `UNREAD_HEADROOM` (0.5) when the account has no fresh reading, less `PENDING_CHARGE` (0.02) for each running job placed on the account after its newest reading with a number (`usage_readings.measured_at`), rounded to 6 places. A reply with no number measures no job, so it never retires a charge. The charge stands in for the usage of jobs the newest reading has not seen, so a burst of claims spreads across accounts before new readings arrive. `choose_pair` (`lib/device_pool.py`) orders the open accounts by whether the account's best free device is one the job should avoid (issue #218), which goes last, then the higher score, then fewer running jobs, then the rank of that best free device, then the account id in sort order. The winner takes that best free device. Once the `account_signins` table exists (`orch accounts doctor`, `lib/account_doctor.py`), an account other than the device's own login places on a device only with an `ok` row for that account and device. The device's own login places with no row. Without the table, placement skips this check. `placement_blocked` applies the same rules, so a device and harness where no account can take a job counts as blocked. A queued job whose candidate account is limited or under the floor, and that has no free placement, restarts its queue wait instead of timing out. `docs/decisions/1064-account-placement.md` records the defaults and the tie-break order.
  Pauses. A usage limit pauses only the account that hit it (`lane_account_limits`). Placement skips a limited account, so a second account of the same harness keeps taking jobs on the same device or another. A recipient's lane is paused only when every account serving it (on devices that take new work) is limited, or while an older binary's harness-wide `lane_limits` row holds. That row is the pause of its harness's default account (`<harness>-default`), so that account's newer readings move it as they move the account's own pause, before or after the migration. A healthy reading of one account never shortens another account's pause. The cross-family reviewer rule still uses the harness family, never the account. Usage readings feed account placement through the score and the floor (Placement, above). They do not feed `choose_route`: Grok Bot calls it with no `usage`, so the pair it picks does not depend on usage. The dispatcher's Gemini share draw does (`routing`, section 6): it reads the Gemini accounts' sign-in and usage holds and their freshest headroom, and a held account or headroom under `shares.gemini.min_headroom` skips the draw, so the ticket keeps the list order instead of moving Gemini first.
  External readings. `orch usage record --account <id> --window <five_hour|seven_day|weekly> --used <0-1> --resets-at <epoch> [--observed-at <epoch>]` stores one reading for a declared account with `harness: external` or with a harness no probe reads (`NOT_TRACKED`: today `cursor`), under that account's own harness, its id as the bot and the reserved device `external`. It refuses any other account (Claude, Codex and Gemini have automatic sources), a used fraction outside 0 to 1, a reset that is not an integer epoch within 30 days, a bad window, and an `--observed-at` more than 5 minutes ahead. An older reading never replaces a newer one. It takes no credential, cookie or token and stores only numbers and names. A scheduled Grok Bot routine that calls `orch usage record` is a separate step that needs Max's approval. This ticket does not create it.
  Dashboard. The Efficiency page (`efficiency.html`) has one row per account with its windows, headroom, reset, plan, source (`get_usage`, `rollout`, `agy /usage`, `usage record` or `external`), age and devices. Each window is the account's reading for it, chosen as placement chooses it (`account_reading`, Placement above), and the source and age are those of the newest window with a number. The Settings card lists each device the account is signed in on with its reading state and age, and, when that device's last reply left a window without a usable number, the reason (`<source> replied without a usable <window> limit`, or `<source> replied without usable rate limits` when it gave no number at all). A declared external account with no reading shows `no reading`. A Cursor account with a reading from `orch usage record` shows it like any other account, with the devices and bots of its machines.yml logins (the reserved device `external` is never listed). A Cursor account with no reading, declared or default, shows `not tracked` with its reason (`NOT_TRACKED` in `lib/usage_readings.py`) on its own muted row with its plan, jobs and devices. The Settings card of a Cursor account shows its plan and the window numbers, or the same reason when it has no reading, and Add account refuses harness `cursor` with the machines.yml step.
  Daily Cockpit & Visual QA Gate (E4-1). `index.html` includes a **Needs Max · Product Inbox** panel listing tracked `waiting-max` and `awaiting-ok` tickets, and `ticket.html` shows the same cockpit card above the run log when a ticket waits on Max. Tickets held with `visual-qa-review` (`wait.why == "visual-qa-review"`) render inline screenshots and videos from `/qa/runs/<run_id>/lane-<n>/<path>` under the strict `script-src 'self'; img-src 'self'; media-src 'self'` CSP and expose head-bound actions `ok` (**Approve & Ship**), `request-changes` (`kind=go from=approver role=approver state=building`, clearing the hold, superseding the held `APPROVE`, and returning to the builder), and `rerun-qa` (`kind=retry from=approver role=approver` with `**Re-run QA**`, re-queueing primary live QA at the held head). Tickets in `waiting-max` carry redacted open questions from `ticket_state.paused_question_text` and accept inline `answer` replies via `POST /api/act`, guarded by optional `expect_comment_id` (returning HTTP 409 `already-answered` when the question comment has changed) alongside head-bound `head-changed` 409 conflict protection and JSONL action auditing.
  Settings (issue #1066). The Accounts panel on the Settings page shows one card per account. Signed in, the approver's controls POST `/api/settings` with `{target: "account", op, account, ...}`. The ops are `add`, `set` (of `max_jobs`, `signed_in_on` or `paused`), `remove`, `prepare`, `doctor`, `signout` and `signin`. `orch settings apply` applies `add`, `set` and `remove` by the settings apply path above. `prepare` and `doctor` each run `orch accounts prepare` for the pair over the doctor's ssh path, then a doctor pass, and edit nothing. `signout` runs the harness's logout for the pair as the bot with the five token variables and `CLAUDE_SECURESTORAGE_CONFIG_DIR` unset, then a doctor pass, and records `signed-out`, `failed`, or `refused` with `running-job` while the pair runs a job. `signin` is posted to `/api/accounts/signin`, not `/api/settings`, and goes to the sign-in broker (`orch accounts signin-broker`, issues #1067 and #1398) on the orch host, not the applier. The broker re-checks the pair, holds it off placement, runs the harness's own login on the device with `ssh -tt` as the bot with the same variables unset, relays only the allowlisted link and Codex code to the page through `dashboard.settings.relay`, and ends with a doctor pass and one audit line. It is off without the relay. [docs/ACCOUNTS.md](../ACCOUNTS.md#sign-in-from-settings) ("Sign in from Settings") has the flow, the setup and the refusals, and `docs/decisions/1067-dashboard-signin.md` records the 15-minute window, the 2-at-once cap, the 120-second code expiry and the allowlist. Remove needs the account paused with no running job on any device, and keeps `<home>/.factory-accounts/<id>`. Default (`<harness>-default`) and `external` accounts are read-only. A pause, a lower `max_jobs` or a dropped device reaches placement at once. A resume, a higher `max_jobs`, an added device or a new account waits until the poller adopts the file. Running jobs keep running either way. [docs/ACCOUNTS.md](../ACCOUNTS.md) ("Manage accounts from Settings") has the request shapes, every refusal and when each change takes effect. `docs/decisions/1066-settings-accounts.md` records the three defaults.

About two more days, plus Max's runner and login setup. Exact device names, slot counts and which logins are provisioned where are open until Max provides them (Q8).
