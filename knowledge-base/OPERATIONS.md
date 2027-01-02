# Operations

[Guide](README.md) · Operator · Recheck when the deployment boundary or recovery process changes.

## Start a fresh investigation

1. Identify the project, task, trusted revision, permitted actions and observation
   cutoff. Confirm the active PR head before applying earlier findings.
2. Check the issue, PR and registered state through authorized read-only surfaces.
   Identify which facts require a host operator. A remote chat may see tracker
   receipts while the worker and database are reachable only on the host.
3. Record evidence on the relevant revision, what it covers and what remains
   unknown. Reuse a previous measurement only when its inputs still match.

## Release a bootstrap follow-up

For a GitHub project using [bootstrap](../docs/factory.example.md), switch
to `mode: hardening` and retain `follow_up.backlog_label`. The switch leaves
parked issues open. To release one, remove its backlog label (by default
`hardening-backlog`) and add the project's intake label (by default
`factory:ready`). While the backlog label remains, both [standard intake](../tests/test_feeder.py)
and [natural intake](../tests/test_natural_intake.py) skip the issue. The
[stale sweep](../tests/test_followups.py) checks the label recorded at filing.

With `follow_up.max_depth` set, the feeder parks an issue past the limit the first time it
gets the intake label or the natural intake label, even one whose backlog label you removed.
It comments with the depth and the limit. To build the issue anyway, have a trusted login
add the intake label after the park; the feeder then removes the backlog label itself. The
natural intake label releases nothing
([intake cases](../tests/test_followup_depth.py)).

## Protect the base while continuing development

For projects explicitly listing their target in `ci.branches`, Factory checks
the current branch restrictions, exact-tip push workflows and check runs on
both commits before merging. A check pinned to a GitHub App needs a success
from that app. External approval also checks the fast-forward target, even
when the configured finish line is ready for review. A blocked external ship
can raise the same alert without joining the queue. Such targets must publish push CI. Configure
`ci.required_checks` with names common to both revisions. An enforced update
restriction, incomplete read or missing evidence keeps the PR waiting. The
operator gets a `base-ci` flag and a deduplicated stale-CI wake after ten
minutes of continuous waiting. Keep branch protection active, investigate the
specific failed workflow and require owner authorization for exceptional
recovery. No approval overrides a red base. Development and QA continue.
See the [guard](../lib/protected_base.py) and [queue tests](../tests/test_protected_base.py).

## Read a held feed

When a feed fails after its PR opened and another ticket then takes its path or conflict, the
feeder parks the ticket and comments once on the PR with the reason it is held. When that
clears, it posts the missing go for the same PR ([parked feeds](../tests/test_feeder_resume_conflict.py)).
A `not fed yet` line in the poll log ends with `gh`'s scrubbed stderr summary when it left one
([log cases](../tests/test_feeder.py)).

## Check who may approve

An approval is a go that lifts a cap or sends a held PR back, a hold ok, a retry,
`from=approver` answers, or handed-off answers. While `approver_logins` is set in
`orch.yml`, it alone decides who may give one on GitHub, with `github_app.enabled`
on or off. A login that is only a `trusted_logins` key posts its bots' handoffs and
approves nothing. With `approver_logins` unset and the switch off, any
`trusted_logins` key may approve, except for the commands that always need the list
(`/go`, `/qa`, handed-off answers). `approver_linear_users` is the list for Linear
authors. While it is unset no Linear go lifts a cap, and `orch check-config` warns.
An ordinary go needs only trust for `grok-bot`. So do abandoning a ticket and
answering an unmeetable criterion, and starting a ticket needs only a login the
project's `intake.trusted` allows. `ship: after:<approver>` names its own approver:
the ok must come from a login that `trusted_logins` maps to that name.

A held PR's ok must also come from a login the project's `factory.md` lists:
`hold.approver`, or one of `hold.approvers` when several Factories share the repo.
Each Factory accepts only the listed logins its own `orch.yml` trusts, and
`orch check-config` refuses a file that lists none of them; a listed login it does
not trust approves nothing there and is a warning. The held PR asks the first listed
login that counts. Without `approver_logins`, a login that `hold.approvers` adds and
that carries a harness bot in `trusted_logins` does not count. The list is read from
the base branch, never from the PR, and a change to it is a change to a trust section.
Add `approvers` only after every Factory on the repo runs a version that knows it: an
older one accepts `approver` alone. The [list tests](../tests/test_hold_approvers.py)
cover each case, and the [approver rule tests](../tests/test_approver_rule.py) drive the dispatcher through
the rest.

At each start a waiter asks the operating system whether its account can read
`hosts.yml` in `approver_gh_config_dir`, or, with that unset, in the profile `gh`
would use, and logs one `warning:` line when it can. It never opens the file and
stops no job. The [profile check tests](../tests/test_approver_profile_check.py)
cover each case.

## Choose whose tickets a Factory takes

On a `shared_repo: true` project the feeder and discovery take only tickets
assigned to the people named in `orch.yml`. `intake.linear_assignees` must list
Linear user ids for every Linear project, and a repo with GitHub issue intake must
list logins in `intake.github_assignees`; `orch check-config` refuses the file
otherwise. An unassigned ticket is taken by nobody. A GitHub issue with several
assignees is taken by nobody either, even when all of them are listed, because every
Factory must reach the same answer from the issue alone. The poll log says once to
leave one assignee. An issue the Factory files itself is assigned to one of
`github_assignees`.

[Several Factories in one repo](../docs/architecture/ownership.md) covers the setup,
the upgrade order, and handing a ticket from one Factory to another.

Linear is asked only for matching tickets, in one search for all projects, so other
people's tickets cost no issue read. The Linear webhook queue does not
record who a ticket is assigned to, so an event on someone else's ticket still costs
one read.
Without `shared_repo`, both settings are optional filters on the feeder alone. The
[intake](../tests/test_intake_assignees.py) and
[discovery](../tests/test_assignee_discovery.py) tests cover each case and count
the requests.

## Share caches between a Mac's bot accounts

Mac jobs share the caches under `/Users/Shared/factory-cache`. The bot accounts need no
new group: macOS puts every local account in `staff`. An operator makes the root once:

```sh
sudo install -d -m 2775 -g staff /Users/Shared/factory-cache
```

Check a bot account with `dseditgroup -o checkmember -m codex-bot staff`. A root that all
the accounts can already write needs no change.

Each job start makes any missing cache with group `staff`, group read, write and search,
the setgid bit and an ACL that new files and folders inherit, so a tool's own umask cannot
lock the other accounts out. The account's umask still sets the bits for everyone else. It
also adds those grants to whatever its own account owns in an older cache and keeps the
ACL entries already there. It then checks every file and folder in the cache. It cannot
repair another account's. Until that account's next job does, the start logs
`shared cache: <path> is not writable` and the tool uses its per-user cache. To repair
sooner, start any job as the account `ls -ld <path>` names.

`node-compile` is the exception: only its top folder is repaired and checked. Node makes a
private folder in it for each account, so another account's locked folder there is normal.

A link is never followed for repair. The start logs `<path> is a link` and falls back when
a cache is a link, or when a link inside one would take a tool's writes out of it, such as
`npm/_cacache` linked to another disk. Replace that link with a real folder. Links that
stay inside the cache, links in `node_modules` and deep links to files a tool only reads
are fine.

On Linux a start changes no permissions; it logs a line and falls back when a cache's top
folder is not writable ([code](../lib/harness_env.py), [cases](../tests/test_harness_env.py)).

## Compare a draft with a QA brief

Run `orch check-ticket --repo owner/name --draft draft.md --existing-brief brief.md`
locally. In [the comparison](../lib/ticket_check.py), `drift` means a journey keeps
its frozen pass test despite a wording edit. `edited-tag` identifies changes to
QA assignments. Resolve missing, malformed or ambiguous inputs before relying on
the comparison. It leaves the live QA plan unchanged.

The [CLI](../tests/test_ticket_check_cli.py) shows scrubbed wording for changed
pass tests. It omits criterion prose from the general preview and the rendered
brief from combined `--handoffs` output. Run `--handoffs` on the draft alone
to inspect the full proposed brief locally.

## Qualify a disposable CRM runner

After human review and merge, manually dispatch
[Disposable CRM verification](../.github/workflows/crm-verification.yml)
on Factory main. The trial uses a new GitHub-hosted Ubuntu VM and a
separate non-admin account with private rootless Docker. It uses no
provider login or deployment environment. It never enrolls a machine,
selects a reviewer, retries QA or changes a merge hold.

Ubuntu supplies RootlessKit. The unprivileged account downloads only
[Moby's rootless launcher](https://github.com/moby/moby/blob/v28.0.4/contrib/dockerd-rootless.sh).
The workflow checks its SHA-256 before execution. The hosted image supplies
the engine. A missing package or failed digest check stops the job.

The workflow starts a systemd user manager for the disposable account.
Its transient rootless Docker service requires a working user bus, delegated
cgroups and the systemd driver on cgroup v2. The checkout retains its
private Docker socket under the account home. On exit, the pilot stops
the service and the workflow stops the manager and runtime directory.
Only a successful proof and cleanup emit the final pass marker.
See the [session tests](../tests/test_crm_pilot.py).

Before starting Docker, the [pilot](../scripts/crm_pilot/prove.sh) creates
a new private data root and points the daemon at it with `--data-root`.
A default ACL on the account home can name IDs outside the rootless user
namespace. Docker's usual data root inherits that ACL, and so do unpacked
image directories. Copying it onto a fresh named volume then fails with
`invalid argument` before Postgres starts. The pilot removes the inherited
default from the new data root only. It never changes the home ACL.
It stops with `data_root=failed` if the directory already exists, the ACL
tools are missing or the access ACL changes. It also stops if Docker reports
a different root. The fixed labels `home_default_acl` and `storage_driver`
record conditions on the VM without names or IDs. A failed query stops the
run and prints `failed` for that label, never a guessed value. The pilot
discards its own stderr because tool errors can name paths. See the
[kernel check](../tests/test_crm_pilot.py).

The [pilot](../scripts/crm_pilot/prove.sh) pins a public CRM revision
containing the offline Edge dependencies. Changing that pin requires
review of the exact source. The [exercise](../scripts/crm_pilot/exercise.sh)
requires both Edge Functions to reach their own authentication code,
16 browser checks, a local database reset with readback, two more checks
and teardown. Treat a missing final pass marker as unverified. Use the
last stage and supervisor exit code to identify setup, boot, exercise
or cleanup failures. No raw browser output belongs in the public log.

The [image preparation step](../scripts/crm_pilot/prepare-images.sh)
uses Supabase's public GitHub container registry, with Linux amd64
manifest digests from [images.lock](../scripts/crm_pilot/images.lock).
Keep the image set aligned with the pinned CRM Supabase CLI. A failed
pull stops before creating the stack. Start and reset use the same
registry and private daemon. Before fetching CRM, the pilot executes
only `/bin/true` from the pinned Postgres image without networking or
capabilities. This checks container execution separately from image pulls.
The container mounts a disposable named volume at the Postgres data path, so
Docker makes the same copy as it does for the database. The probe never
touches the real database volume. A failed copy reports `probe_error=volume`.
The probe runs volume create, then container create, start and wait separately
within one 60-second budget. Each stage reports its command exit code. The wait command returns
the container's exit code on stdout, which the probe checks separately.
A pass requires a zero container exit and confirmed cleanup of the container
and volume. The parent
checks for leftover containers and volumes before fetching CRM. A probe
pass does not prove database health. See the [failure cases](../tests/test_crm_pilot.py).

If the supervisor exits with code 4, the [boot report](../scripts/crm_pilot/boot-status.sh)
shows whether Supabase returned successfully, its last recognized phase
and the furthest observed lifecycle event for each service. The event cutoff
includes fractional seconds. On failed startup the [container classifier](../scripts/crm_pilot/container-error.awk)
reports the first recognized Supabase operation and cause. It also checks
the fresh daemon for a failed create or start request. These signals can
differ. A missing label means no matching error was seen. Only fixed
categories leave the VM. See the [diagnostic tests](../tests/test_crm_pilot.py).

Docker keeps a limited history. An unobserved event
does not prove a service failed or never started. Teardown stops healthy
containers too, so a stop by itself is not a diagnosis.

The pilot uses a [narrow launch wrapper](../scripts/crm_pilot/bin/npx)
for the pinned supervisor. It skips Studio, Postgres Meta, image processing,
logging and pooling services. It retains Supabase health checks, Edge,
API, database, auth, storage, realtime and the local test mailbox. The
[diagnostic summary](../scripts/crm_pilot/diagnose.sh) reports the startup
stage, API and app readiness, and a bounded stack category. A stopped
stack still needs an empty daemon and the final pass marker. A successful
run proves this exact CRM revision only. Do not use it as an approval
or as proof of Claude connectivity.

This measures one VM and one commit. A pass does not cover hosted QA on
a different PR, parallel operation or a provider account. See the
[boundary checks](../tests/test_crm_pilot.py).

## Check retained full-stack proof before reusing a lane

Run the [audit](../scripts/qa_lane_audit.py) on a private, read-only copy with
the original owner/repo/ticket/run/lane directory structure. The generic
[Claude probe](../lib/qa_runners/claude_cloud.py) skips service and datastore
probes when it recognizes direct Docker commands. That limitation describes
probe coverage, and cannot establish what ran on a specific hosted machine.
Keep the reduced
operator export local. Run
`python3 scripts/qa_lane_audit.py --evidence-root "$ABSOLUTE_ROOT" < receipt.json`.
See the [synthetic export](../tests/test_qa_lane_audit.py) for an example.
Each verified scenario must list its screenshot and pass output once. The
screenshot must match the retained size and digest. Scrubbing can change the
text, so the audit checks retained text against the post-scrub manifest.

* Supply a JSON object with `target` and a `runs` list, up to 20 observations.
  Set the target from the requested report. Include `repo`, `ticket` (string),
  full `head`, `run_id`, actual `runner`, `account` alias, `environment` revision
  alias and full `worker` commit. Match the first run to the report and compare
  later natural runs on the same configuration.
* For each run independently copy those fields from the dispatch record,
  selected account and hosted session. Include `lane` (integer), `source`
  (dispatched), `scope` (full), `report` (PASS), assigned `method` and
  `scenarios` (lane IDs such as s-1). Only mark `account_confirmed` true
  with attempt-bound evidence. Check the actual hosted identity after fallback.
* In that same lane record `node` from node --version. Use true only for observed
  `cold_start`, `playwright_chromium`, `browser_assertion`, `private_docker`,
  `supabase_reset_readback` and `cleanup`. Inspect the screenshot and assertion,
  daemon isolation, disposable reset, seed readback and teardown. Record
  `shared_host_socket` and `production_access` as false only if excluded.
* Use integer epoch seconds for `started` and `ended` from actual execution.
  Use consistent private aliases for `sandbox`, `workspace`, `ports` (namespace
  and allocation) and `database`. Only mark `cross_read_denied` true with
  observed isolation from the concurrent lane. Leave unknown facts null.

The audit checks retained bytes against the post-scrub manifest and compares
the head, result and required scenario files with the export. Runtime facts
are operator observations. The audit cannot authenticate those observations
or judge screenshot contents. A single PASS can have intact evidence while
reuse remains BLOCKED (exit 2). CORROBORATED requires distinct cold runs
with overlapping isolation proof. Neither outcome modifies QA, scheduling,
or the [promotion criteria](../lib/project_readiness.py).

## Explain a QA runner choice

Use the [routing explainer](../scripts/qa_routing_explain.py) with a trusted
`factory.md` and a standalone SQLite snapshot. It compares requested QA shares
with the project gate and predicted primary for a new ticket. Without an
active mix or `qa.allocation`, the first runner in `qa.runners` takes priority even when
[another harness has a larger saved share](../tests/test_qa_routing_explain.py).
A prediction cannot establish which runner or model actually served a lane.

For an enabled `qa.mix`, add `--mix-evidence FILE` to preview the mix alongside
the project policy. Supply a JSON object with `saved_mix`, `readiness`, `readers`,
`workers` and `now` as in the [offline fixture](../tests/test_qa_routing_explain.py).
The preview shows the selected runner and profile or the refusal codes and
current policy. Only new tickets can take a fresh assignment. If the snapshot
cannot establish prior dispatch, the explainer marks that status unreadable.
Without the file, the explainer skips the preview.

Use [`--audit`](../docs/architecture/qa-routing-explain.md#audit-observed-mixed-shares)
to compare recorded mixed assignments with actual runners across the repository,
counting each ticket once per policy even after rollback.

For a queued retry, [pass the snapshot's UTC cutoff](../docs/architecture/qa-routing-explain.md#check-a-queued-retry)
with `--as-of`. The [claim tests](../tests/test_qa_routing_explain.py) distinguish
a runner-wide pause from this project's active circuit. With project order,
only the latter allows the worker to consider a second cloud runner for an
unstarted primary. A persisted assignment can allow its own fallback at claim.
Recheck at expiry. A runner-wide pause alone cannot identify its cause.

To explain an earlier launch requeue, call [`requeue_decisions(connection, job_id)`](../lib/qa_cloud.py)
on the snapshot. For a primary job using project order, each `qa-unserved`
record preserves the launch and skip reasons, the scope of each pause and
its known expiry in Unix seconds. A missing expiry stays unknown. Count
`qa-requeued` events for the number of requeues. As the
[worker tests](../tests/test_qa_cloud.py) show, polls with unchanged reasons
and scopes keep the first recorded expiry, even across a restart. A change
in reason or scope, or a runner move, starts a new record on the next requeue.

After five consecutive failures, the [worker](../lib/qa_cloud.py) pauses only
that repository and runner for an hour when every failure in the streak belongs
to one project-scoped family: either runner-tagged project setup refusals or
verified unattached `claude-cloud` `launch-unresolved:RunnerOutage` gaps with
clean `LAUNCH_CALLED` milestone records. Mixing those families, any confirmed
provider outage, accepted failure, mixed-lane outcome, other runner, or missing
or contradictory milestone record keeps the pause runner-wide across all
repositories. Both scopes persist in SQLite across worker restarts. When a
project pause and a shared runner-wide backoff overlap, the worker waits until
the later expiry (`requeue_decisions` reports the later scope, with `runner`
winning ties). With `--as-of`, the explainer shows this project's pause beside
the shared backoff without exposing private causes, other repository details or
provider data (showing `cause: unknown` for an unresolved-launch pause alongside
the dashboard circuit flag). A snapshot from before project pauses shows
`project setup pause unknown`. An operator reviews a refused workspace trust
prompt by hand; Factory never accepts it. A passing run clears the pause. The
[explainer tests](../tests/test_qa_routing_explain.py) and
[project-unresolved tests](../tests/test_qa_project_unresolved.py) check each
answer against the worker.

The count excludes local Cursor refusals. When metered Cursor launches
are disabled and no personal CLI is attached, the [runner](../lib/qa_runners/cursor_cloud.py)
refuses a fresh launch locally, after its receipt checks rule out an earlier
send, and raises `MeteredApiLaunchDisabled`. The worker keeps the usual
five-minute backoff, fallback and `RunnerOutage` labels, but neither adds to nor
clears the failure streak. Recovery refusals, uncertain submissions and genuine
provider outages are handled as before.

A personal CLI preflight refusal on a fresh launch also preserves the streak
when the sender has no record of a possible submission. This includes a local
quota hold, missing billing proof, disabled opt-in or incompatible CLI contract.
At startup the [worker](../lib/commands/qa.py) logs the selected Cursor transport
and any missing static prerequisite. A ready transport still checks each lane.
The [trusted launcher](../lib/qa_runners/grok_cli.py) can pass
`read_status=profile_status_reader(lifecycles)` to `PersonalCliSource` with the
same per-account lifecycle map. On 2.0.25 the [reader](../lib/qa_runners/grok_cli_lifecycle.py)
runs only `grok whoami --format json` in the matching isolated profile.
It returns sign-in flags only. Identity bindings and included-only spend
protection still need independent proof.
See the [subscription worker tests](../tests/test_qa_grok_cli_worker.py).
The [disabled launch tests](../tests/test_qa_cloud.py) cover five refusals in a row
and a genuine streak on either side of them.

For one personal Cursor Cloud run, start with the primary direct-CLI
[subscription check](../docs/qa-cursor-subscription.md) to verify preflight
controls and checkout boundaries, distinguish `preflight`,
`uncertain-acceptance`, `hosted-completion` and `confirmed-remote-stop`,
enforce reconciliation before further action without duplicate sends or retries,
and reconcile transport-bound execution, settled included-only billing and
retained browser proof for that same run. Each direct CLI
snapshot must separately confirm that overages, paid credit use and automatic
top-ups are blocked on the same account. Legacy automation packets remain
readable as `automation` without upgrading to direct-CLI proof, and the
[offline tests](../tests/test_qa_cursor_subscription.py) keep a verified pilot
separate from automatic cutover, production authorization and model judgment.

The [one-shot browser control](../docs/qa-cursor-subscription.md#one-disposable-browser-control-with-monitoring)
can follow a single personal CLI run without a remote stop when authorized.
The [launcher](../scripts/qa_cursor_once.py) reserves one attempt across profiles
under one PC user. Its [tests](../tests/test_qa_cursor_subscription.py) cover
uncertain replies and refusal of a second send. It leaves dispatch unchanged.

Temporary spending blocks require both the provider cutoff (`spend_blocked_until`
in Unix seconds) and a confirmed upper bound on time through final billing
(`max_billable_seconds`). Omit both only for durable blocks. A local timeout
does not establish a hosted billing bound. All three spending checks still
apply. The [planner](../lib/qa_runners/grok_cli_plan.py) reserves the full
interval. The [sender](../lib/qa_runners/grok_cli_send.py) checks again before
submission and can still [recognize an existing run](../tests/test_qa_grok_cli_send.py)
after its start window closes.

For [production proof verification](../lib/qa_runners/grok_cli.py), the included bill
and privately retained evidence must name the same control attempt as the
served-model receipt. Neither may predate that attempt. The
[offline tests](../tests/test_qa_grok_cli_worker.py) exercise simultaneous
controls on one revision. Recovery and cancellation can use separate controls.

The [offline revision check](../lib/qa_runners/grok_cli_qualification.py)
can prepare a different published head with a new lane ID. It requires a
separately authorized, unrevoked control and fresh selection under the same
login, subscription, repository, base branch, environment, CLI, policy and
model settings. Only the observation timestamp can change in a refreshed
[subscription snapshot](../lib/qa_runners/grok_cli_accounts.py).
The [two-revision tests](../tests/test_qa_grok_cli_revision.py) verify that
the new plan receives no earlier pass, bill or evidence.

The [transport](../lib/qa_runners/grok_cli.py) can submit that revision when its
operator supplies the control and its authority separately. Lane, pull request
and opt-in data never supply them. Just before the send it checks the control,
login, subscription, quota and checkout again, and refuses if the authorization
or any dated evidence expired during those checks. It also requires a complete
listing without the new attempt. The installed CLI must still offer the exact
cancellation command the control proved. A refused check leaves no receipt. A
saved receipt is adopted or reconciled after a restart, never sent again. Without a control, the transport still needs
proofs from the exact revision. This path grants no live opt-in.

## Claude QA account availability

The [worker](../lib/qa_cloud.py) checks sign-in and pause state for the
configured Claude environment before claiming fresh pooled work or moving
a lane to that pool. If every member is signed out or paused, the job can
wait for the next poll. A worker recovering an existing launch still consults
the runner for its receipt. [Queue tests](../tests/test_qa_claude_pool_wait.py)
cover account recovery, fallback and adoption after restart.

The worker also applies the device claim's usage forecast. If no usable member
has room for the job, the job stays queued with its attempt unchanged and its
wait note names the forecast. It never moves to another account or runner for
that, and nothing is backed off. A later lane of a run already going gives its
runner slot back while it waits and takes one again before it launches. Each
accepted pooled lane counts as a running job on its account. The launch receipts
on the worker and bot hosts record that account, so a lane adopted after a restart
counts before the next lane picks. A lane launched before receipts named accounts
counts on the pool member whose config directory it used. It is not counted if
several members share that directory. Only
environments written as an account list are paced: a bare path or `ccpool_...`
ID names no account ([forecast tests](../tests/test_headroom_placement.py)).

## Grok CLI checkout inspection

On Linux, Grok 2.0.25 can print a required `<ID>` with no description in
`cloud get --help`. The [help adapter](../lib/qa_runners/grok_cli_help.py)
accepts that row only in the matching get screen. A parsed screen grants no
launch permission. The [regression tests](../tests/test_qa_grok_cli_help.py)
check the capability set and reject missing, extra or repeated arguments.

The [launch planner](../lib/qa_runners/grok_cli_plan.py) accepts a clean
linked worktree on a published disposable branch. It refuses indexed gitlinks
and Git settings outside its allowlist, including configuration includes
and HTTP options. It accepts Git's macOS settings `core.ignoreCase` and
`core.precomposeUnicode` while checking for untracked files that differ
only in case. It ignores local grafts and commit graphs when checking ancestry
from the trusted base. The [checkout tests](../tests/test_qa_grok_cli_plan.py)
cover these checks before workspace trust.

The planner accepts an account label without verifying who signed in. The
separate [offline binding check](../lib/qa_runners/grok_cli_accounts.py)
matches both profile directories by device and inode to a fresh login observation.
An independent reader must also bind that login to one account and the exact
proof, repository, environment and model. If two fresh logins have fresh bindings
to the same account, neither can use it, even if one candidate fails a separate
check or presents a different account label. The [profile tests](../tests/test_qa_grok_cli_accounts.py)
use synthetic records to demonstrate swapped directories and conflicting aliases.
Admission grants no launch authority.

Its `select()` ranks admitted candidates offline. It keeps one entry per
login, so a second registration of the same login adds no capacity and cannot
stand in when the first fails. Each survivor needs a valid account state from
the reader: a missing, malformed, paused, signed-out or exhausted state
excludes it, with no healthy default. Spend-unprotected proofs fail binding.
Survivors that plan cleanly rank by the account pool's headroom order, after
the account on the lane's saved send receipt. The
[transport tests](../tests/test_qa_grok_cli_worker.py) recover a run after its
own load lowers that account's rank. The result reports only exclusion codes
and counts.

The [account selector](../lib/qa_runners/grok_cli_accounts.py) accepts
`whoami_gate(read)` as a post-gate. Use a fresh response for the exact profile
at selection and again immediately before sending. The
[account tests](../tests/test_qa_grok_cli_accounts.py) cover a zero exit with
a signed-out status, a changed directory and a healthy second account. A
positive status alone cannot establish identity or spending protection.

For a base comparison, the trusted host may supply `ProductionOptIn.base_checkout`
alongside the head checkout. Use a separate clean, published disposable branch
at the trusted base in the same environment. The [planner](../lib/qa_runners/grok_cli.py)
selects it only for a lane requesting that sole commit. Both lanes still need
their own approval checks and launch receipts. The [offline revision tests](../tests/test_qa_grok_cli_revision.py)
exercise both checkouts, a restart and refusals.

For the [registered worker](../lib/qa_runners/cursor_cloud.py), call
`subscription_inputs(opt_in, read_status)` for each new selection. This returns
a copy of the production inputs with the dispatcher's live account reader
in place of any supplied scores. An eligible account also needs a fresh
response from its original CLI profile. The [worker tests](../tests/test_qa_cursor_worker_accounts.py)
show that a signed-out first choice can yield to a healthy sibling, and that
a new quota hold takes effect on the next read. Selection alone cannot send
a job or move an accepted attempt to another login.

## Grok CLI run state

The [state file helpers](../lib/qa_runners/grok_cli_lifecycle.py) use the SHA-256
digest of the agent ID for the JSON and lock filenames under `work_root/runs`.
They reject symlinks at the work root, runs directory and both file entries.
The [offline tests](../tests/test_qa_grok_cli_lifecycle.py) distinguish two
failure points. A failed file sync or replacement leaves the previous bytes
intact. If the directory sync fails after replacement, the new bytes are
visible but may not survive a crash.

The [send probe](../lib/qa_runners/grok_cli_send.py) recognizes the 2.0.25
model option independently of private input. The [probe test](../tests/test_qa_grok_cli_send.py)
checks that a text-only message option still refuses a private assignment.

For a known 2.0.25 attempt, the [read-only observer](../lib/qa_runners/grok_cli_observer.py)
checks the worker profile and independent launch binding against the saved run.
Supply the original [measured directory identities](../lib/qa_runners/grok_cli_accounts.py)
and explicit Grok home. Reconfirm the login separately, since an account can
change within an unchanged directory. The observer reads one flat get reply and up to 20 list rows across all statuses, then
[checks the identifiers and status](../lib/qa_runners/grok_cli_records.py).
A match can confirm termination only. A missing row leaves the run unresolved.
The [offline replays](../tests/test_qa_grok_cli_observer.py) cover restarts and
receipt replacement during either read. No result permits a resend or proves
billing, QA success or cancellation.

Both ordinary polling and restart reconciliation in the
[personal CLI transport](../lib/qa_runners/grok_cli.py) run through the single
release-specific decoder (`observe_versioned_records`). Observing a
`0.0.0-synthetic` attempt requires a trusted `read_synthetic` hook, a matching
`SyntheticRunBinding`, and a matching lifecycle binding, full send receipt
binding, and login both before and after the read; without them it stays
non-terminal.

With several subscriptions, `PersonalCliSource.lifecycles` maps each account to
its own `GrokCliLifecycle`, each with a separate `work_root`. The account that
sent a run stays responsible for reading and stopping it after a restart or a
ranking change. A missing, changed or conflicting binding is refused without a
resend. The send receipt records the login digest and the identity of the `HOME`
and `GROK_HOME` directories. Ownership, description, polling, stops and recovery
all need the same run, directories and login. Trusted evidence must name that
login alone, and must bind it to the receipt's account alone: a new, second,
missing or unreadable login or account is refused. So is a run whose receipt is
missing, damaged or has no owner, because neither lifecycle state nor a launch
attempt records the login. Polls, stops and recovery check again before they
accept a result. A lifecycle's `home` and `GROK_HOME` must be its account's own.
This also applies to a single `lifecycle`. The
[pool worker tests](../tests/test_qa_grok_cli_pool_worker.py) cover this and the
recovery of a lost reply on an exhausted account.

[`cursor_cloud.for_host_factory`](../lib/qa_runners/cursor_cloud.py) builds a
`_FOR_HOST` runner factory from a `PersonalCliSource` without mutating the
global runner registry or enabling metered API launches. The
[offline worker round-trip tests](../tests/test_qa_grok_cli_worker.py) exercise
launch, polling, checkpoint, restart reconciliation, bundle validation, stop
confirmation and reporting for both `head` and `base-check` lanes alongside
`2.0.25` binding and mismatched-receipt checks.

## Cursor QA metered API launch refusal

The [registered Cursor runner](../lib/qa_runners/cursor_cloud.py) refuses new
QA launches and readiness probes before reading a key or calling the metered
API. A model pin or cap reset cannot enable launches. The [worker](../lib/qa_cloud.py)
treats this as `RunnerOutage` and records `launch-outage` when moving to an
approved alternative or reporting an unserved route. A fresh refusal backs
Cursor off for five minutes without counting toward the five-failure pause. If
all routes are unavailable, work stays queued. This covers a run's first lane. Once
a runner has accepted a lane, a refused later lane
[closes as a gap](../docs/qa-cursor-subscription.md#when-no-account-qualifies) instead.
Separate opt-in tools remain unchanged.

Keep the original REST transport and receipts available. After restart the
worker adopts only a completed REST receipt for the same lane. Both transports
can return a `bc-` identifier and an HTTPS URL. The [restart tests](../tests/test_qa_cursor_cloud.py)
cover personal CLI receipts, mismatched lanes and ambiguous records. The REST
runner must leave those attempts unresolved without polling, stopping or
resubmitting them. A pending or unreadable receipt blocks the lane as `launch-unresolved`
without retry or fallback. Preserve it for reconciliation.

The runner can instead send through the [personal CLI transport](../lib/qa_runners/grok_cli.py).
This needs a source attached at
[trusted host startup](../docs/qa-cursor-subscription.md#trusted-host-worker-startup),
an enabled opt-in inside it and `ORCH_QA_GROK_CLI=on`. No source is attached by default, so the variable alone
changes nothing. Just before each new send, the worker rechecks the account
binding, live policy and dated proofs. It also needs the approved stop command
in both the sending and the lifecycle CLI.

Any other value stops new sends at the next worker start and keeps status and
stop for runs already sent. Preserve the common Cursor work root and the
original CLI source. The [runner](../lib/qa_runners/cursor_cloud.py) records
personal ownership before sending and before returning an agent ID. Missing
personal receipts block fallback, and a plain worker cannot use REST to
control a marked personal run. With the source attached, a unique match can
recover a lost reply during rollback. An unresolved launch needs operator
reconciliation. Before detaching, confirm every remote stop and that the worker
has closed each lane. Follow the
[rollback steps](../docs/qa-cursor-subscription.md#roll-back-with-a-pending-receipt).
Keep the CLI and REST work roots separate. The [worker tests](../tests/test_qa_grok_cli_worker.py)
cover each missing proof, rollback, cancellation and old REST receipts.

`CursorCloudRunner.transport_status()` names the transport for new launches, its
state and the first missing proof, using only [fixed codes](../lib/qa_runners/grok_cli.py)
and a redacted CLI version. The state is `metered-disabled`, `rolled-back`, `refused`
or `ready`. Pass a lane to repeat its launch checks without sending. Without one it
returns the last refusal or a check of the opt-in and control record alone, so `ready`
there does not clear any particular lane. A version outside the known release forms shows
as `grok-cli-unknown`.

Neither form looks for an earlier submission of a lane, which leaves two limits:

- With a lane, `ready` does not promise a new send. A readable send receipt for that lane
  keeps its account eligible after the spend cutoff, so a launch can find the earlier run.
  The launch still refuses a new send after the cutoff. If the receipt is missing or
  damaged, the same check reports `spend-unprotected`.
- Without a lane, only the last refusal shows. A failed send or duplicate check stays at
  `one-send-recovery` until that lane's run is found, any lane's new send succeeds or another
  refusal replaces it. A lane refused for another reason can therefore hide an unrecovered
  run. Recover each affected lane even after the status stops naming it.

To check the rollout without starting work, record the worker cutover time in
Unix seconds. Bind that number to `:DEPLOY_TS` on a read-only SQLite snapshot.
Expect zero new accepted Cursor launches. Adoption can update `started_at`
while preserving the original launch time, as the [offline tests](../tests/test_qa_cursor_cloud.py) show.

```sql
SELECT count(*) FROM qa_lanes
WHERE runner = 'cursor-cloud' AND agent_id IS NOT NULL
  AND launch_called_at >= :DEPLOY_TS;
```

On each worker, count `${ORCH_QA_CURSOR_WORK_ROOT:-/tmp/factory-qa-cursor}/lanes/*.json`
files modified at or after cutover using file metadata only. Expect zero.
For naturally arriving work, check `job_events` for `launch-outage` in
`qa-runner-moved` or `qa-unserved` and `cursor-cloud:RunnerOutage` on Cursor
requeues. A `UsageLimit` from a new Cursor launch or a fresh receipt warrants
investigation. Missing snapshots or receipt history leave the count unverified.

## Reconcile an uncertain Claude Cloud launch

When the CLI times out awaiting output or a launch drops after SSH connects, Claude Cloud
may have accepted the session. The [worker](../lib/qa_cloud.py) closes that lane
as `launch-unresolved` on `claude-cloud`, keeps its `launch_called_at` and reports
BLOCKED. It does not infer a stop. The [adapter](../lib/qa_runners/claude_cloud.py)
and its SSH helper write a `.submitting` marker before each CLI call. After a
restart, a saved receipt is adopted; a marker without one stays unresolved and is
never sent again. A replay that fails before the helper can check stays unresolved
too. Examples are a lock, marker or configuration error, a lane the worker cannot
rebuild and a runner removed since the send. Until the original job's timeout after that launch, a retry for
the same repo, ticket, head and arm closes as `launch-unresolved:prior` on any
runner. A cancelled lane whose launch stays unresolved closes at that timeout too.
Git preparation timeouts still use normal fallback and requeue. The [offline tests](../tests/test_qa_claude_launch_uncertain.py)
cover the hold, restarts and isolation.

To list Claude Cloud launches that need reconciling, run this on a read-only SQLite snapshot:

```sql
SELECT lane_id, attempt, job_id, lane_no, launch_called_at FROM qa_lanes
WHERE runner = 'claude-cloud' AND reason LIKE 'launch-unresolved:%' AND launch_called_at IS NOT NULL
ORDER BY launch_called_at;
```

The queue host keeps a private cause for each of these lanes in the `qa-progress`
directory beside its queue database. List it there, matching `lane_id` and
`attempt` to the query, and do not copy it into comments or reports:

```sh
jq -c 'select(.unresolved_cause) | {lane_id, attempt, launched_at: .observed.LAUNCH_CALLED, unresolved_cause}' \
  qa-progress/*.json
```

| Cause | What the worker saw first |
| --- | --- |
| `cli-timeout` | The Claude CLI ran past its launch timeout, on this host or in the SSH helper |
| `transport-lost` | The SSH launch exchange timed out or dropped after connecting |
| `submission-unresolved` | An earlier send left a marker without a receipt, or the helper could not read or save the receipt |
| `unknown` | A failure the adapter did not classify |

A replay keeps the first cause. A lane without the key predates it or its private
record was not saved, so read it as `unknown`. Read the cause only for lanes the
query lists: a lane that later adopted its session can still hold one. No cause
shows that Claude Cloud accepted, refused or stopped the session.
The [cause tests](../tests/test_qa_unresolved_launch_cause.py) cover each value.

Five consecutive verified unattached `claude-cloud`
`launch-unresolved:RunnerOutage` runs on one repository pause only that
repository on `claude-cloud` for an hour (`launch-unresolved`) and raise a
redacted circuit flag without repeating uncertain sends or exposing private
causes; confirmed provider outages and unverified or mixed runs still apply a
shared runner-wide cooldown. The
[project-unresolved tests](../tests/test_qa_project_unresolved.py) verify
isolation, overlap precedence and redacted diagnostics across restarts.

## Recover a QA lane that started in the wrong repository

Before any fetch or checkout, each [QA brief](../lib/brief/qa.py) checks that the
starting clone belongs to the ticket's repository. It accepts a single GitHub
`origin` for that repository or the binding tag the factory writes into the clones
it prepares. A folder name or a commit SHA alone never counts. On failure the lane
prints `Repository check failed:`, hands over a BLOCKED result and never boots.
Read `setup` in that lane's `result.json`:

- **`repository-mismatch`:** the clone names another repository. Correct the
  repository mapping of the provider environment.
- **`repository-unverified`:** nothing proved the repository. The clone has no
  GitHub origin or binding tag, has two origin URLs or binding tags, or rewrites
  its origin with `insteadOf`. Check the form of the clone's origin. For
  `claude-cloud` and `local-docker`, also check that the prepared checkout on the
  host has one `refs/tags/factory-qa/repo-*` tag. If the host has it and the lane
  still reports this, the tag did not reach the provider's workspace.

After the fix, let the normal requeue start a new lane. Never add a remote or a tag
inside a lane's clone to pass the check. The result omits the origin URL, so inspect
the origin on the host or in the provider's settings.

The provider accepted and started this lane, and its `checkout-start` receipt can
confirm that. A `launch-unresolved` lane has no acknowledgment and no result. For
that, see [the section above](#reconcile-an-uncertain-claude-cloud-launch). The
[brief tests](../tests/test_qa_brief.py) cover both outcomes and the hand-over.

## Diagnose QA setup readiness and recover

Before launching another QA attempt or guessing from the latest pause, run the
read-only [QA setup readout](../scripts/qa_setup_readout.py) on a supplied
redacted JSON fixture with the project slug and UTC cutoff (following the
offline style of [`scripts/qa_routing_explain.py`](../scripts/qa_routing_explain.py)):

```sh
python3 scripts/qa_setup_readout.py --evidence snapshot.json \
  --project owner/repo --as-of 2026-12-19T12:00:00Z [--format json]
```

The command diagnoses every runner in the configured route order using the
[offline readiness engine](../lib/qa_setup_readout.py). For each runner it
reports the ordered route position, historical refusal category, current
evidence quality, pause and account scope, next retry (keeping the worker's
5-minute retry separate from a provider reset), separately known recovery, and
the next owner action. Persisted pause rows and replayed run ends accept
`launch-unresolved` alongside project setup tags, keep unresolved-launch and
setup-refusal streaks separate like `_runner_failed`, and report a
project-scoped pause (`reconcile-unresolved-launches`) without exposing private
causes ([readout tests](../tests/test_qa_setup_readout.py),
[project-unresolved tests](../tests/test_qa_project_unresolved.py)). Missing or
later-only records stay `unknown`. An
`unavailable` reader (`pause`, `usage`, or `progress`) downgrades evidence
quality and eligibility so it can never be silently interpreted as healthy. The
command never reads `$ORCH_DB`, runs a provider probe, writes files, or executes
a trust action.

### Identify `claude-cloud` bindings without sharing values

On the host, the authorized operator locates the exact launch binding from
[machine config](../lib/machines_yml.py), the
[`claude_cloud` runner](../lib/qa_runners/claude_cloud.py) and
[account pool](../lib/qa_runners/pool.py), keeping hostnames, usernames, local
paths, account IDs and `qa-cloud.env` values private on the host:

1. **Matching machine:** Resolve `orch_host` in `machines.yml` (with its local
   `machines.local.yml` overlay). When `remote_target_from_machines` returns
   `None` (`local: true`, no `claude` harness entry, or the worker already runs
   as `harnesses["claude"]`), launches run locally on `orch_host`. Otherwise
   they run on `orch_host` over SSH via `device.ssh_alias_for("claude")`.
2. **QA OS user:** The [worker service](../deploy/qa-worker-service.sh) loads
   mode-`0600` `~/.config/factory/qa-cloud.env` via [`lib/qa_env.py`](../lib/qa_env.py).
   When `remote_target_from_machines` is active, `claude-cloud` runs as
   `device.login_for("claude")` (`ssh_user` when set, else `harnesses["claude"]`);
   otherwise it runs as the QA worker's own OS user.
3. **Repo and base checkout:** Local launches use `ORCH_QA_CLAUDE_WORK_ROOT`
   (default `/tmp/factory-qa-claude`); SSH launches use
   `<workdir_root>/qa-claude` where `workdir_root` is
   `device.workdir_for("claude")`. Both [`checkout_path_for`](../lib/qa_runners/claude_cloud.py)
   and the [SSH exec helper](../lib/qa_runners/_claude_cloud_exec.py) prepare
   `<work_root>/checkouts/<owner>__<repo>/<branch_slug>` from the project's
   trusted `factory.md` base branch (`_branch_slug` keeps simple slugs verbatim
   and hashes other refs with an 8-hex SHA-256 suffix).
4. **Selected Claude profile:** Look up `qa.claude_cloud.environment` from
   trusted `factory.md` in `ORCH_QA_CLAUDE_ENVIRONMENTS`:
   - A `ccpool_...` ID (mapped or direct) passes `--environment <ccpool_id>` and
     uses `CLAUDE_CONFIG_DIR` from `ORCH_QA_CLAUDE_CONFIG_DIR`.
   - An absolute path runs with `CLAUDE_CONFIG_DIR` set to that dedicated
     `/remote-env` directory and no `--environment` flag.
   - A pooled account list uses [`AccountPool`](../lib/qa_runners/pool.py) with
     [`read_account_states`](../lib/qa_cloud.py) (`signed_in and not paused and
     not limited`) and its usage forecast, ranking the accounts that fit by
     headroom score, active lanes, recent placements, last placement time and
     list order, failing over to the next account on `UsageLimit`. Ambient Claude API/OAuth env vars are dropped
     and Factory never reads files inside `CLAUDE_CONFIG_DIR`.

### Attended workspace trust and stop-on-ambiguity boundary

The [launch diagnosis](../tests/test_qa_claude_signin.py) reports
`signin-refused` when the first Claude Cloud launch attempt exits with an
explicit requirement to sign in to claude.ai. Check that the selected profile
(`CLAUDE_CONFIG_DIR` for the lane’s environment) is signed in on the matching
host as the QA OS user. The attempt remains `possibly-submitted`. Check for an
existing session before considering another launch. This diagnosis grants no
automatic retry or fallback. For a pooled SSH launch the
[helper](../lib/qa_runners/_claude_cloud_exec.py) records whether the CLI
exited on the first account. A sign-in refusal after a usage limit stays
generic, as covered by the [pool tests](../tests/test_qa_claude_cloud.py).

Factory never accepts a Claude workspace trust prompt automatically; it ends the
PTY and fails closed with `workspace-refused`. Only the authorized host
operator, working interactively as the matching QA OS user with the exact
`CLAUDE_CONFIG_DIR`, may inspect the checkout (`origin` URL, branch and clean
tree) and manually accept **folder-specific** trust for that exact checkout
directory only — never a parent folder, home directory, `/tmp`, or any scripted
or automated trust action.

**Stop without accepting trust or launching work** when bindings are ambiguous:

- `machines.yml` and `machines.local.yml` disagree on `orch_host`, user, or
  `workdir_root`, or contain placeholders.
- A pooled `ORCH_QA_CLAUDE_ENVIRONMENTS` entry has multiple accounts and
  `refused-profile` below prints `unknown` for the refused attempt. A trust
  prompt after usage-limit failover is intentionally classified `unknown`, not
  `workspace-refused`. Never infer the profile from list order or a new ranking.
- The checkout path is missing, a symlink, overlaps a protected host directory,
  or has an unexpected `origin` URL or branch.
- The readout reports `binding=changed` or `binding=unknown`, `pause=unknown`
  (`no-history` or `window-overwritten`), or any `unavailable` reader.
- `qa-cloud.env` or `orch.local.yml` changed without a worker restart (the
  running worker loads them once at startup).

#### Identify the refused profile in a pool

With `ORCH_QA_CLAUDE_POOL_OBSERVATION=1`, a workspace refusal on the first
attempted account leaves a mode-`0600` record of keyed digests under
`<ORCH_QA_CLAUDE_WORK_ROOT>/refusals/` on the QA worker host, including for SSH
launches. With observation off nothing is recorded or resolved.

1. On the worker host, as the worker's own OS user and from its deployed factory
   checkout, run the following with the refused attempt's `lane_id` from
   `qa_lanes`, and the repo, base branch and `qa.claude_cloud.environment` from
   trusted `factory.md`:

   ```sh
   python3 -m lib.qa_env --optional-env ~/.config/factory/orch-poll.env exec -- \
     python3 -W ignore -m lib.qa_runners.claude_cloud refused-profile \
     --lane LANE_ID --repo owner/repo --base main --environment ENVIRONMENT
   ```

   It reads the checkout's `machines.yml` with its local overlay, as the worker
   does. Pass `--machines PATH` for another file.
2. If it prints an account ID, find that account's `target` in
   `ORCH_QA_CLAUDE_ENVIRONMENTS` and follow the attended trust procedure above
   for that profile and checkout only.
3. If it prints `unknown` (exit 1), stop. The record is missing or conflicting,
   the attempt has a session, or the pool, profile, host or checkout changed.

Keep the output on the host terminal. Never paste it into GitHub, logs or the
dashboard. The command reads local files only and starts no launch or trust
action. The [pool tests](../tests/test_qa_claude_cloud.py) cover local and SSH
launches and each `unknown` case.

### Usage refusal: wait for a confirmed reset vs owner spending decision

The worker's 5-minute retry backoff (`worker_retry_at`) is never a provider
reset, and an expired retry proves neither usable balance nor service.

- **Wait for a confirmed reset** only when trusted telemetry
  (`source=provider-usage`) reports a specific future `provider_reset_at` and
  window (`five-hour`, `weekly`, `monthly`), checking `account` scope (`shared`
  vs `runner`) before assuming only one runner is affected.
- **Escalate for an owner spending decision** for a `monthly-usage` cap, when
  `provider_reset_at` or `account` scope is `unknown` (`error-text` or an
  `unavailable` `usage` reader), or when waiting for the reset is unacceptable.
  Never run a live provider probe or spend an attempt to check balance.

### Verify end-to-end recovery on before and after snapshots

Check a frozen before/after snapshot pair offline before declaring recovery:

```sh
python3 scripts/qa_setup_readout.py --project owner/repo \
  --evidence before.json --as-of 2026-12-19T12:00:00Z \
  --after-evidence after.json --after-as-of 2026-12-19T13:00:00Z
```

End-to-end recovery requires all four gates on the same runner with available
readers ([readout and checklist tests](../tests/test_qa_setup_readout.py)):

1. A subsequent **naturally accepted** run on the right binding (never another
   project, another checkout, a synthetic probe, or a report without a matching
   launch receipt).
2. **Boot** reached (`BOOT_STARTED` or later).
3. **Scenario evidence** uploaded (`BUNDLE`).
4. **Settlement** (`pass` or `fail` outcome with no newer open refusal, active
   pause/cap, or unreceipted report).

If a subsequent run is naturally accepted on the right binding but fails to
reach boot, bundle, or settlement (including `blocked`), the checklist reports
`accepted-stall` with `escalate-accepted-stall`. Escalate an accepted stall
separately via [`scripts/qa_stage_watch.py`](../scripts/qa_stage_watch.py) and
the slow-lane triage table below rather than repeating setup or trust recovery.

## Read a paused account

A pause named `usage limit until <time>` lasts until the reset the CLI printed,
else until the account's full window resets, else one hour. A pause named
`provider outage until <time>` follows a run that ended on an overloaded or
unreachable provider. It lasts 5, 10, 20 and then 30 minutes while the outage goes
on. Neither charges the job an attempt, but each job row is free only six times
for the same thing: an outage, a limit held for the default hour, or a limit that
names the same reset again because its pause was lifted early. Then the usual
retry rule applies, and attempt 2 has six of its own. When one account serves the
lane, that is about 5.6 hours of outage or 14 of a limit with no reset before the
ticket is stuck; with more accounts it is less. A clock time without a zone or
date from another device is not used as a reset. The [message
list](../lib/lane_limit.py) covers Claude Code, Codex and Cursor. A Gemini outage
still counts as a failed attempt. The [tests](../tests/test_provider_outage.py)
hold the vendor texts and their dates.

## Triage a slow QA lane

Open the ticket card to see the [newest running or queued primary QA run](../tests/test_dashboard_ticket_view.py)
on the current head. A running or queued non-QA job takes precedence.
Use the run strip to inspect an earlier report. On a phone, open the
[runs menu](../tests/test_dashboard_qa_run_phone.py) beside the ticket breadcrumb.
Choose by state when two runs share a round. Polling keeps that selection.
Tap the ticket breadcrumb to return to the active run.

| Observed fact | Check next |
| --- | --- |
| No launch recorded | Eligibility, queue, cancellation and runner availability |
| Accepted, no checkpoint observed | Observer state, collection errors, last positive milestone and worker changes. Acceptance alone cannot prove execution. |
| Running lane with [waiting scenarios](../tests/test_dashboard_qa_lane_checkpoints.py) | A row waits for its own result. The previous checkpoint time cannot establish when another scenario started. |
| Checkpoint, no bundle | Last assigned scenario, result presence and collection status. Missing data cannot prove a failed upload. |
| Unconfirmed stop at the deadline | After five failed stops, the [worker](../lib/qa_cloud.py) flags the run and lane under `qa-runner-circuit-open` and retries every five minutes. Check provider shutdown. The [lane keeps its capacity](../tests/test_qa_cloud.py) until confirmation. Other launches can continue unless the flag also reports a launch pause. |
| Bundle, no report | Collection, evidence validation and publication time. Separate lane closure from tracker publication. |
| Browser check result | Read the journey's retained `pass-test-output.txt` for the verdict and allowed, unexpected and missing counts. The [verification recipe](../skills/factory/verify-factory/SKILL.md) uses `--summary` so the [collector preserves these fields](../tests/test_qa_evidence.py) without event details. |
| BLOCKED after a base timeout | Open the [completed head scenarios and proof](../tests/test_dashboard_qa_run.py) to inspect the failure. The timeout leaves the comparison unresolved. The [run and ticket actions](../tests/test_dashboard_qa_run_actions.py) omit Merge OK while viewing the blocked run. |
| QA FAIL with `[base-unresolved]` | Reproduce the head and base failures separately. The [worker](../tests/test_qa_cloud.py) identifies different observations by lane and short hash. A [follow-up](../lib/qa_attribution.py) requires matching, nonblank observations for the same product failure. Both findings keep the scenario failed. |
| QA PASS with review changes | Compare assigned scenario and head with the finding. Separate a code defect, a missing trusted scenario and a wrong QA judgment. |
| Missing dashboard playback | With [run detail access](../tests/test_dashboard_qa_lane.py), the lane still shows its state, runner and plan. A [playback problem](../tests/test_dashboard_qa_lane_checkpoints.py) means the stream could not be read. Check the installed build, progress mode, replay publication and evidence availability separately. Preserve access controls. |

The [replay readiness report](../scripts/qa_replay_readiness.py) checks measurement
separately from publication. An unavailable observer record means `missing-measurement`
unless the provider also has a readable scenario. Then the report shows
`partial-measurement` and [keeps the replay evidence](../tests/test_qa_replay_readiness.py).
Provider totals cannot identify which lane lost coverage. Check the counts before
interpreting silence. With no records at all, measurement still reads `available`.

To tell a long wait at one step from an observation outage, run the
read-only [stage watch](../scripts/qa_stage_watch.py) on a frozen snapshot
with an explicit experimental budget policy:

```sh
python3 scripts/qa_stage_watch.py --project maxharris1/factory \
  --observations qa_lanes.jsonl --progress qa-progress/ \
  --policy budgets.json --until 2026-12-10T12:00:00Z --stale-after-seconds 60
```

`budgets.json` names each budget, for example
`{"name": "experimental", "version": 1, "entries": [{"project": "maxharris1/factory",
"provider": "claude-cloud", "stage": ["CHECKOUT_DONE", "BOOT_STARTED"], "lane_role": "head",
"stratum": "first", "shadow_seconds": 120}]}`. Each attempt gets one row: its
ordinal, attempt, runner, last verified step, entry time, age, visibility,
budget source, status and reason. `overdue` counts observed seconds only, so
`unobserved` means the observer went blind, not that the lane stalled. Footers
reconcile the row and input counts. Use `--db` for a SQLite snapshot and
`--format json` for JSON. The [offline fixture](../tests/test_qa_stage_watch.py)
`cli_fixture` builds overdue, unobserved, ended and missing rows from
synthetic data. The command writes,
retries, stops and alerts nothing.

A row waiting at `CHECKPOINT` also carries `checked` in `--format json`. It
names what the result reads since the checkpoint reached, from the folded
intake reads already in the observation record:
`result` (a fresh read reached result storage: no result yet, or a verified
result awaiting its bundle), `result-unreadable` and `bundle-unreadable` (the
latest read failed on the result or on the bundle, even when an earlier read
in the same gap failed on the other), `not-polled` (the latest tick missed its
poll), `no-read` (no fresh read since the checkpoint) and `not-recorded`
(missing or legacy observation record, or an open gap in a record written
before the latest failure was kept). Every other row has
`null`. `result` never means the bundle was inspected. A cached lane result,
a heartbeat or activity read never counts as a read. `checked` does not change
status, so an unreadable or unread lane stays `unobserved`, never `overdue`.
The text table omits it. The [synthetic cases](../tests/test_qa_stage_watch.py)
pair export and database snapshots, and the
[worker test](../tests/test_qa_cloud.py) `test_private_stage_watch_after_checkpoint`
drives both private-mode cloud runners with no extra storage requests.

Use [QA architecture](../docs/architecture/qa.md), [the worker](../lib/qa_cloud.py)
and [the dispatcher](../lib/dispatch/qa.py) for the current contract. A process
health check establishes liveness only. A diagnostic threshold grants no authority
to cancel or retry work.

### Enable early checkout-stall failure

A Claude lane can check out the code and then go silent. With this policy
enforced, the [worker](../lib/qa_cloud.py) rechecks the lane after 15 observed
minutes of silence, stops it and closes it once as BLOCKED with the reason
`checkout-stall:checkout-without-boot observed=<seconds>s`. It never relaunches
the lane or starts a fallback. If the stop is unconfirmed, the lane keeps its
capacity, also past the deadline or after a cancel, and the worker retries the
stop within the ordinary retry limits until the runner confirms it. A local session marker that
only says `ended` does not confirm a stop. Refused evidence never starts another
attempt, even past the deadline or after a restart. A stop confirmed after the
deadline with no evidence closes as `timed-out` `no-result-in-time`.

The policy is off by default. Turning on enforcement for a project needs the
owner's approval. It acts only when all of these hold:

- The QA service uses private progress: `ORCH_QA_PROGRESS_ROOT` equals
  `ORCH_REPLAY_ROOT`.
- The project's `<owner/repo>` is in the comma-separated list for that mode.
- The lane runs on `claude-cloud` and its last verified step is `CHECKOUT_DONE`.

Other projects, runners and steps keep the ordinary deadline.

1. **Shadow first.** Set `ORCH_QA_CHECKOUT_STALL_SHADOW=<owner/repo>` on the QA
   service and restart it. Shadow records decisions and stops nothing.
2. **Read the shadow decisions of healthy controls.** Choose `claude-cloud`
   attempts that ran under shadow and later booted or returned a valid result.
   On each poll the worker evaluates the policy from the time of every heartbeat
   read and its outcome, which it keeps only in memory, and records each change
   of decision as a `qa-checkout-stall` event at the time of that poll. These
   events are the replay. Do not rebuild them from the saved progress files:
   those keep only the latest heartbeat read, not when each read happened, so
   two runs with the same files can reach different decisions. List each
   lane attempt's decisions in order on a SQLite snapshot opened read-only. The
   lane and attempt come from the event, so a retried lane shows each attempt
   separately:

   ```sh
   sqlite3 -readonly snapshot.db "
   WITH e AS (
     SELECT v.id, v.job_id, v.recorded_at,
       substr(v.detail, instr(v.detail, '(') + 1, instr(v.detail, ')') - instr(v.detail, '(') - 1) AS lane_id,
       CAST(substr(v.detail, instr(v.detail, ' attempt ') + 9) AS INTEGER) AS attempt,
       substr(v.detail, instr(v.detail, ': ') + 2) AS decision
     FROM job_events v WHERE v.event = 'qa-checkout-stall'
   )
   SELECT e.job_id, e.lane_id, e.attempt, l.runner, l.state, l.reason, e.recorded_at, e.decision
   FROM e LEFT JOIN qa_lanes l ON l.lane_id = e.lane_id AND l.attempt = e.attempt
   ORDER BY e.job_id, e.lane_id, e.attempt, e.id;"
   ```

3. **Check for premature stops.** The events are best effort: when the
   database write fails, the worker logs
   `qa lane <n> of <run>: qa-checkout-stall not recorded: <error>` and the
   decision is missing from the query, even if it was `candidate`. A lost
   decision can be followed by a passing result and no later event. Read the
   QA service log for the whole shadow window. Keep enforcement off if the log
   is missing for any part of the window, or if any line contains
   `qa-checkout-stall not recorded`, `qa-checkout-stall input unread` or
   `qa progress:`. Fix the cause and shadow again. Then judge each lane
   attempt on its own. Any `candidate` on a healthy control blocks activation.
   A control counts only if its events include a measured `wait` decision. A
   control with no events, or with only `abstain` and `defeated` events, had
   no usable inputs, for example after a service restart cleared the in-memory
   reads, and does not count. Keep enforcement off until at least one control
   counts and none reached `candidate`.
4. **Enforce.** Set `ORCH_QA_CHECKOUT_STALL_ENFORCE=<owner/repo>` and restart the
   service. Start with one project.

Count the recorded reasons on a SQLite snapshot opened read-only:

```sh
sqlite3 -readonly snapshot.db "
WITH e AS (
  SELECT j.repo, substr(v.detail, instr(v.detail, ' attempt ') + 9) AS rest
  FROM job_events v JOIN jobs j ON j.id = v.job_id
  WHERE v.event = 'qa-checkout-stall'
), d AS (SELECT repo, substr(rest, instr(rest, ': ') + 2) AS decision FROM e)
SELECT repo, substr(decision, 1, instr(decision, ' ') - 1) AS reason, COUNT(*)
FROM d GROUP BY repo, reason ORDER BY repo, reason;"
```

Each row counts changes of decision, not polls or lanes. Compare
`candidate:threshold-met` with the lanes closed for this reason. A candidate can
exceed the closures because the last check or an unconfirmed stop can defer to
the deadline:

```sh
sqlite3 -readonly snapshot.db "
SELECT j.repo, COUNT(*) FROM qa_lanes l JOIN jobs j ON j.id = l.job_id
WHERE l.state = 'gap' AND l.reason LIKE 'checkout-stall:%' GROUP BY j.repo;"
```

To disable, remove the project from `ORCH_QA_CHECKOUT_STALL_ENFORCE`, or unset
it, and restart the service. Unset `ORCH_QA_CHECKOUT_STALL_SHADOW` too if you no
longer need the decisions. A stop already in progress still finishes. Leave
`qa.timeout_minutes`, the retry limits and the QA gate as they are.

The [worker tests](../tests/test_qa_cloud.py) `test_checkout_stall_policy_scope`,
`test_checkout_stall_reconstructs_across_restart`,
`test_checkout_stall_acknowledged_or_local_exit_is_not_termination` and
`test_checkout_stall_refused_evidence_at_deadline_never_relaunches` cover scope,
restarts and stop confirmation.
`test_checkout_stall_guide_query_keeps_attempt_and_lost_write_is_logged` runs
the decision query above and shows that a lost write appears only in the log.

## Check Gemini trial shutdown offline

Run `python scripts/qa_gemini_stop_check.py --run` under the intended supervisor.
The [check](../scripts/qa_gemini_stop_check.py) uses a local stand-in and fresh
scratch. Exit 0 and `ready` mean that normal exit, group cancellation and replay
all confirmed teardown, with a single launch on replay. On `refused`, check the
case results. A supervisor that [delays reaping](../tests/test_qa_gemini_stop_check.py)
can leave the group present after its leader exits. This check makes no hosted
call and grants no launch permission. For a lane that serves an app, add `--app`.
A proof covers only the invocation shape it ran, with or without `QA_ORIGIN`.

## Choose an offline QA benchmark schedule

The authorized host operator inventories all launch paths and active writers
using the [benchmark runbook](../docs/architecture/qa-benchmark-ops.md).
With zero schedules, rehearse first installation. With one existing pair,
rehearse migration on a detached copy. Stop on conflicts or uncertainty.
The [schedule tests](../tests/test_qa_benchmark_schedule.py) exercise both
paths without a live manager. First installation requires a fresh manual
pass before separately authorized enablement. Verify the first timer-driven
sample independently and preserve weekly evaluation and benchmark history.

## Recover a parked QA repeat stop

When a ticket is parked in `waiting-max` at a QA repeat stop, ordinary polling
keeps it parked rather than auto-releasing the gate.

- **Post-migration stop (including a second repeat stop after an earlier overrule):**
  Confirm that the active PR head matches `paused_head` and the originating QA
  report is unchanged, then post a new head-specific overrule `go` naming that
  head and the failed scenario. [Resume handling](../lib/dispatch/caps/resume.py)
  queues one same-head independent review; its `APPROVE` honors the disposition
  once via `HonorOverrule` in [the QA coordinator](../lib/dispatch/qa.py) while
  keeping CI, holds, and the stored `FAIL` QA row unchanged.
- **Pre-migration stop (missing stop-origin columns after schema upgrade):**
  Rows recorded before origin binding have `NULL` report, head, run, and revision
  columns and stay untrusted; neither polling nor a fresh scenario selection
  creates a disposition or releases a gate. Never edit `review_events` or
  `qa_overrules` by hand or guess an origin. Post `/go` with `Another round` so
  the builder pushes a fresh head, QA records a uniquely bound primary report,
  and either the run passes or a newly bound stop receives a fresh head-specific
  overrule and independent review with all holds intact
  ([recovery tests](../tests/test_qa_overrule_disposition.py)).

## Recover a stranded independent review

The `unregistered-review` alert means that a ticket in `review` has at least two
trusted verdicts at its head that no review job registered, and no job is pending.
Polling alone does not recover it.

1. Read the alert. It names the head and the cause of each rejected verdict
   (`race`, `wrong-round`, `wrong-head`, `stale` or `missing`, from
   [`classify_unregistered`](../lib/dispatch/core.py)).
2. Check that no build, fix, review or QA job is queued, running or waiting for
   its retry, and that no finished QA job's report is still unread. The alert
   clears by itself while one is. If a report never lands, polling closes its run as
   `job-failed` `qa.timeout_minutes` after the job finished, and the alert returns.
   The next `APPROVE` then retries QA, or parks it once the retries are used up.
3. As a login in `approver_logins`, post a new comment that says only `/go`.

[The recovery](../lib/dispatch/comments.py) applies the alert's own rule again,
reads the PR again, then queues one review at the current head and round for the
configured reviewer. If GitHub does not answer that read, the next poll tries the
same `/go` again.
It writes one of these outcomes for the `/go` comment:

| Outcome | Meaning and next step |
| --- | --- |
| `queued-stranded-review` | One fresh review is queued and the alert clears. |
| `stranded-review-already-queued` | Another `/go` queued it first. Wait for that review. |
| `slash-go-no-target` | Nothing is stranded at this head, the head moved, or a job, a QA report or an unread verdict is pending. If the alert is still up once those settle, post `/go` again. |
| `rejected-stranded-review-spent` | This head and round already had its recovery. Report a bug with the alert's causes. Only a new head or round gets another recovery. |
| `rejected-stranded-review-cap` | The next round is past the review cap. The recovery never raises the cap. |
| `stranded-review-route-rejected` | The configured reviewer wrote part of this PR, so its review would not be independent. |

The recovery changes none of these:

- **Rejected verdicts:** they stay rejected. The reviewer posts a new verdict, and
  [`turned_down`](../lib/handoff_check.py) refuses a rejected comment's id.
- **Approval and QA:** `/go` approves nothing. The new `APPROVE` needs green CI and
  passes the same holds and QA gate as any other. A head with a QA run gets no
  second one.
- **Owner stops:** a stop stays in force when another approver posts the `/go`.
  A `/go` that the stop's own author posts after it, before the new `APPROVE`,
  lifts it as it does [everywhere else](../lib/dispatch/merge_queue.py). To keep
  your own stop, let another approver post the `/go`.

Never re-post, edit or replay a rejected verdict, and never edit
`handled_comments`, `jobs` or `orch.db` by hand. The
[recovery tests](../tests/test_verdict_recovery.py) cover repeated polling, two
dispatchers, a superseded head, owner stops and the QA transition.

## End a hung poller

[orch-poll.service](../deploy/orch-poll.service) restarts a poller that finished no
step for 30 minutes; `journalctl --user -u orch-poll` then shows the stack it hung in
([beats](../lib/watchdog.py), [tests](../tests/test_watchdog.py)). A poller started by
`deploy/poller-service.sh` has no such watchdog.

## Change settings from Mission Control

Mission Control writes only `orch.local.yml` and `machines.local.yml`, never the
base files, wherever the settings live. Every writer holds
[`config_move.settings_lock`](../lib/config_move.py), whose docstring gives the
order of all the locks involved.

The fields of `orch.yml` the page may change are the `EDITABLE` numbers in
[orch_yml.py](../lib/orch_yml.py). A new key must be listed there or in
`TERMINAL_ONLY`, which holds everything about trust, access and where code runs.
Such a change reads `applied` only once a restarted poller reports the settings
that were written; otherwise the [writer](../lib/orch_settings.py) puts the
previous overlay back, unless someone has edited it since, and records `failed`.
`changed` means the settings differ from the ones the page showed: reload and
ask again. Remove an account that `machines.yml` itself declares in the
terminal; an overlay cannot take it away. The
[writer tests](../tests/test_orch_settings.py) cover conflicts, rollback,
concurrent writers and a kill during the write.

## Read a dashboard route probe

Run the standalone read-only [route probe](../lib/commands/route_probe.py) with
`python3 -m lib.commands.route_probe --orch <orch.yml> --http-env <http.env>`
(or `--config <file>`, plus `--json` for `factory-route-probe/v3`). It prints
one classified row for each vantage and a summary line with
`remote_availability`, `local_health`, `diagnosis`, `next_action`, and
`stale_after_seconds` (180 seconds).

Exit 0 means `remote_availability=available` and every configured route gave a
fresh `valid_read` (`both_vantages_healthy` or `remote_only_healthy`); only an
HTTP 200 can. Exit 1 means a route fell short, and exit 2 means there is no
result (usage, config, origin, or internal refusal). A local 401 alone never
proves remote health: it reports `remote_availability=unverified`
(`local_auth_only_remote_unverified`) and exits 1. When both routes are probed,
only the remote result decides `remote_availability`; a local 401 still makes
the run exit 1, even beside `available`.

| Pair (`diagnosis`) | `next_action` | Operator move |
| --- | --- | --- |
| `both_vantages_healthy`, `remote_only_healthy` | `none` | Routes are healthy. |
| `remote_503_local_auth_challenge`, `remote_timeout_local_auth_challenge`, `remote_unavailable_local_auth_challenge` | `stop_do_not_resubmit_use_authenticated_fallback` | Stop without resubmitting; confirm the affected work via a supported authenticated fallback and check the remote row's `server_signal` (`dashboard_server` vs `proxy_or_other`). |
| `remote_503_local_stale_health`, `remote_unavailable_local_stale_health`, `remote_unavailable_local_unavailable`, `stale_health`, `local_only_unavailable_remote_unverified` | `stop_do_not_resubmit_inspect_host` | Stop without resubmitting; inspect the host service and poller. |
| `remote_503_local_fresh`, `remote_unavailable_local_fresh` | `use_authenticated_fallback_and_inspect_proxy` | Host reads are fresh; use an authenticated fallback and inspect the remote proxy or edge. |
| `remote_tls_error_local_auth_challenge` | `inspect_tls_or_proxy_config` | Stop without resubmitting; inspect TLS certificates or proxy config without disabling TLS or auth. |
| `local_auth_only_remote_unverified`, `local_only_remote_unverified` | `probe_remote_or_use_authenticated_fallback` | Probe the remote route or use an authenticated fallback; never infer remote health from local alone. |
| `remote_healthy_local_auth_challenge`, `remote_auth_gated` | `use_authenticated_fallback` | Route requires sign-in; use a supported authenticated fallback. |
| `remote_healthy_local_degraded`, `remote_auth_gated_local_unavailable` | `inspect_local_service` | Inspect the local HTTP service on the host. |
| `remote_503_local_unverified`, `remote_unavailable_local_unverified`, `remote_unverified`, `both_vantages_unverified` | `stop_do_not_resubmit_use_authenticated_fallback` | Stop without resubmitting; confirm the affected work via a supported authenticated fallback. |

**Supported authenticated fallbacks (confirm affected work before resubmitting):**
- Over the tailnet, sign in interactively in a browser from an allowlisted
  `DASHBOARD_ACTION_CLIENTS` address against
  [`factory-dashboard-http.py`](../deploy/factory-dashboard-http.py) (including
  when `DASHBOARD_REQUIRE_AUTH_READS` is enabled) and inspect a fresh signed-in
  view of the affected work. Preserve auth and TLS gates; never disable auth or
  reuse session cookies in scripts.
- On the dispatcher host, run read-only `orch trace 'owner/repo#123'`
  ([CLI](../lib/cli.py)) against the dispatcher database to inspect the
  affected ticket's job attempts and handoff verdicts.

**Host service diagnostics (not ticket confirmation):**
- Use [`dashboard-http-service.sh`](../deploy/dashboard-http-service.sh)
  `status` or `verify` and read-only `orch status` or `orch health` during
  `inspect_host` or `inspect_local_service` to check unit liveness, installed
  release identity, queue state, or component heartbeats.
- `dashboard-http-service.sh status` and `verify` send only an anonymous
  `GET /` and accept `Server: factory-dashboard` even on HTTP 503 without
  reading ticket state, so neither confirms affected work or clears a stop.

**When to stop without resubmitting:** Stop and do not resubmit tickets,
retries, or handoffs on exit `2`, on remote 503/timeout/TLS/transport errors
without a verified fresh view, on `stale` or `unknown` freshness (age over 180
seconds, future skew over 30 seconds, or `poller.health.state=stale`), or when
only a local 401 is observed (`remote_availability=unverified`). Confirm the
affected work through a fresh signed-in view or `orch trace 'owner/repo#123'`
on the dispatcher host first, and keep the stop in effect if the outcome
remains uncertain. The [probe tests](../tests/test_route_probe.py) cover the
synthetic pair matrix, loopback CLI reports, clock skew, and the 180-second
age limit.

## Refresh a live dashboard handler

For explicitly authorized maintenance, a host administrator can run
[`dashboard-http-service.sh`](../deploy/dashboard-http-service.sh) with
`refresh-preview <sha256>` to check an approved build, then `refresh <sha256>`
to replace the handler and restart only the HTTP unit. A verified current
build needs no restart. Both commands need read access to the service
environment file even with `DASHBOARD_PROBE_ADDR` set. An upgrade checks
for anonymous denial on QA detail only when direct mode and GitHub actions
are both enabled.

The command saves the prior handler as
`factory-dashboard-http.py.previous` beside the installed file and attempts
to restore it if restart or verification fails. Exit 6 means recovery failed.
For manual recovery, set `DASHBOARD_RELEASE_APP` to that saved file and
run `refresh` with its approved SHA-256. Recovery verifies health and release
identity even for older handlers without QA detail. It replaces the saved
file only after verification succeeds. The [service tests](../tests/test_dashboard_http_service.py)
cover both recovery paths.

## Dashboard sign-ins

A dashboard sign-in [survives a restart](../tests/test_dashboard_session_default_store.py)
and lasts 90 days from its last use. The session files live in the unit's
state directory, or in `DASHBOARD_SESSION_STORE` when that is set. `refresh`
replaces the handler but not the unit, so only `install` adds the state directory.

A session [belongs to its browser cookie](../tests/test_dashboard_session_devices.py)
and works from every address in `DASHBOARD_ACTION_CLIENTS`. `Sign out` ends it in
that browser. `Sign out all devices` ends every session and every sign-in still
under way. If the dashboard could not remove a session, the page says so.

To cut off a lost device, use `Sign out all devices`. Revoking the GitHub grant stops
its GitHub actions but [does not end its session](../tests/test_dashboard_github_token.py).
If an address was removed from `DASHBOARD_ACTION_CLIENTS`, also sign out all devices
before going back to an older server release.

## Hand off without losing evidence

The coordinator maintains intent, comparisons and decisions. A host operator
collects deployment and lane observations. The assigned worker retains its own
job contract. The product owner resolves product tradeoffs and reserved approvals.

- A redacted handoff can include the UTC cutoff, short revision, PR, scope, observed
  runner, first and last observed milestones, observer state, known outcome and
  worker change. Report missing facts as unknown.
- Reconcile attempts by project, job, run, lane and attempt inside the authorized
  system. A resume can reuse an attempt number. Publish aggregate totals or a
  redacted attempt ordinal. Preserve prior failures when a later run passes.
- For a read-only investigation, leave retries, settings, services, gates and
  tracker state untouched. Keep raw logs, access details, identifiers and private
  evidence on the host. Follow the current [operator contract](../skills/factory/orchestrator/SKILL.md)
  before acting on a stop.

## Close the loop

A repeated observation is a candidate for a scoped correction. Check source,
expiry, supersession and project identity with the [knowledge store](../docs/architecture/knowledge-store.md).
Promote a durable lesson only after independent confirmation and appropriate review.
Add a regression test where possible, then update the relevant guide page when the
contract changes.

## Draft CI waits

A builder handoff waiting ten minutes on a draft with only skipped or neutral
checks can raise one `ci-stale` wake per head. With `ci.required_checks`, an
unrelated green job cannot satisfy a missing required pattern. The repository
maintainer should run the required checks on draft PRs or mark the reviewed
handoff ready when appropriate. Factory retains the ordinary review and ship
gates. Project drift checks warn about common all-job draft guards on the
trusted ref before intake. See [regressions](../tests/test_draft_ci.py).

GitHub starts no `pull_request` CI on a head that conflicts with its base. When such
a head has no runnable CI, even if an optional check such as Bugbot reported, a waiting
build or fix handoff gets one merge-only repair per head. Until that repair settles, the
handoff starts no review or CI fix, even if CI or mergeability changes. Two consecutive
repairs that leave the PR conflicting stop the ticket as `base-update-failed-2`. That stop, or a
conflicting handoff that cannot be repaired automatically, raises one `ci-stale` item
after two hours. See [repairs](../tests/test_conflicting_ready.py) and
[escalation](../tests/test_ci_stale.py).

### Builder and reviewer evidence on the first CRM PR

The [reusable job](../.github/workflows/crm-pr-verification.yml) accepts no
inputs or secrets. A reviewed CRM caller pins its Factory commit. Only a
synchronize event from the same repository on the enrolled settings PR can
start a check. A builder push or host publication supplies the PR head.
A green check alone proves nothing, because the candidate controls its caller.
The [role brief](../lib/brief/crm_evidence.py) credits hosted evidence only when
the [provenance verifier](../lib/isolated_proof.py) prints `provenance=trusted`
and `credit=yes` for the exact PR head. The reviewer collects the bundle from
GitHub and never credits one the candidate or builder supplied. Both roles report
scenario, regression and cleanup separately, and the builder marks unpublished
proof pending. See the [scope and fault tests](../tests/test_crm_role_evidence.py).
Keep the full QA report, review and any release holds separate.

The caller's SHA identifies CRM, so the job checks the entire verifier tree
before executing it from Factory main. After editing the verifier, compare
the staged tree with the workflow pin using
`git write-tree --prefix=scripts/crm_pilot/`. The
[source check](../scripts/crm_pilot/check-source.sh) binds the live PR ref
to the event SHA and a reviewed integration tree before checkout. It checks
the caller template separately, allowing a full Factory commit ID in place
of its pin. Drift needs a new review. Never substitute a merge ref, latest
branch or builder-provided command.

The [exercise](../scripts/crm_pilot/exercise.sh) uses slot zero for the
loopback consent simulator. It checks [settings](../scripts/crm_pilot/settings.mjs)
at two widths, resets the local database between cases and runs the independent
roster and prospect regression even after an assertion fails. A failed reset
stops the exercise. Only bounded outcomes leave the machine. A successful job
summary requires the current head, both viewport checks, independent reads,
the regression and reseed counts, and cleanup. A skipped or missing job supplies
no evidence. See the [scope and fault tests](../tests/test_crm_role_evidence.py).
