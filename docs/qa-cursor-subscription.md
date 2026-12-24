# Check one personal Cursor Cloud run

The [checker](../scripts/qa_cursor_subscription.py) reads redacted JSON on stdin.
It cannot launch work, verify the origin of receipts or authorize a route change.

## Direct CLI run (primary), only with separate authorization

This path evaluates one direct cloud run using an existing personal sign-in.
No native automation, webhook, separate API key or additional spend is required.
The unified 2.0.25 CLI advertises `grok cloud send` with `--model`, `--message`
(aliased by `-m` under `cloud send`, whereas top-level `-m` means model) and
`--format json`, plus `cloud list` and `cloud get`, and lacks a `cloud stop`
command. Always use unambiguous long flags (`--model`, `--message`, `--format`)
so the model pin is never sent in the message slot. CLI availability alone
establishes neither account coverage nor cancellation.

1. Freeze a reviewed commit in an isolated disposable repository with an existing
   GitHub connection. Record the full 40-character SHA. Check out that exact
   reviewed revision on a named published branch identical to its remote, with a
   clean working tree including no untracked files. Refuse dirty, unpushed,
   detached, wrong-revision or unknown checkout states.
2. Use the existing personal sign-in with no API-key override. Confirm verified
   included-only spend protection for this model and cloud runs, covering
   on-demand charges, paid credits and top-ups. Reopen the effective settings
   and retain proof. A balance, alert or soft limit is insufficient.
3. Confirm cloud eligibility for the account, confirm that no silent substitution
   outside the approved Grok choices can occur (never Auto, a fallback or a new
   key), and locate an attended remote stop control (such as the hosted run UI)
   plus execution history, final itemized usage and private evidence export.
4. Run `python3 scripts/qa_cursor_subscription.py select < "$private/plan.json"`
   with `"transport": "direct-cli"`, `cli` controls and `checkout` facts (no
   automation fields). **If any control, checkout condition or evidence source
   is unavailable or unknown, stop before sending and record the gap privately.**
5. Send one **fresh disposable message only** via
   `grok cloud send --model '<pin>' --message '<message>' --format json` using
   the exact approved Grok pin at the returned one-based rank for `<pin>` and
   the reviewed disposable task for `<message>`, instructing the hosted run to
   verify `git rev-parse HEAD` equals the frozen SHA before running the
   [hosted control](#hosted-control). Keep `<message>` single-quoted as one
   complete argument and never use `-m` here (under `grok cloud send`, `-m`
   aliases `--message` rather than `--model`). Do not transfer or continue an
   existing session, do not use any push or temporary-branch upload option (see
   the [cloud-send guide](https://docs.grok.com/build/features/cloud-send)), and
   never include private material, credentials, logs, identifiers, screenshots
   or archives in the message or on GitHub.
6. Because `grok cloud send` can return uncertain acceptance and the CLI has no
   `cloud stop` command, inspect `cloud list`/`cloud get` and the attended
   hosted stop control before taking any further action. Never retry or send a
   duplicate message. On a mismatch, duplicate or timeout, stop the active run
   from the attended remote control and confirm terminal cancellation in history.

7. Reconcile the run with
   `python3 scripts/qa_cursor_subscription.py audit < "$private/audit.json"`.
   The report distinguishes `preflight`, `uncertain-acceptance`,
   `hosted-completion` and `confirmed-remote-stop` (returning `blocked` on
   violations or incomplete receipts). An uncertain send requires
   reconciliation before any further action, and local exit status, stop
   acknowledgements or requested model pins never prove remote termination or
   the served model. Legacy automation receipts cannot verify a direct run.

## Legacy native automation path, only with separate authorization

Keep this path only when evaluating or reconciling a legacy native automation
plan (omitting `transport` or setting `"transport": "automation"` without `cli`
or `checkout`).

1. Freeze a reviewed commit in an isolated disposable repository with an existing
   GitHub connection. Record the full SHA. Keep prompts, assignments, logs,
   identifiers, screenshots and archives off GitHub, including PRs and comments.
2. Use the existing personal sign-in. Match the account and normal subscription
   in billing and the private automation. On teams select **Run as Me**.
   Confirm an enforced stop at included usage for this model and cloud runs,
   covering on-demand charges, paid credits and top-ups.
3. While inactive, keep one native GitHub **Push to branch** trigger scoped to
   the disposable branch outside a PR. Disable overlapping automations, schedules,
   retries and publishing tools. Locate the active run's stop control and confirm
   access to execution history, final itemized usage and private evidence export.
4. Run `python3 scripts/qa_cursor_subscription.py select < "$private/plan.json"`.
   Pick the exact Grok variant at the returned one-based rank in the automation's
   model picker. Save and recheck the pin, identity and spend block.
5. In the private instructions require the checkout SHA to match before running
   the [hosted control](#hosted-control). Activate, push the frozen revision once
   and disable the trigger immediately on delivery. On a mismatch, duplicate or
   timeout, cancel each active run and confirm terminal cancellation in history.
6. Reconcile one completed run with
   `python3 scripts/qa_cursor_subscription.py audit < "$private/audit.json"`.
   Leave the automation disabled.

See the [automation guide](https://docs.grok.com/build/agents-window/cloud-agent/automations)
for triggers, identity and model selection. Verify controls on the actual account.

## One disposable browser control with monitoring

With explicit monitor-only authorization for this control, use the same
[redacted plan](#redacted-inputs) and subscription checks. Replace the
attended-stop requirement with `"remote_stop_attended": false, "monitor_only": true`
in `cli`. Require durable provider blocks on charges, credit use and top-ups
for the entire run. Verify the personal login and included Grok 4.7 Cloud Agent
eligibility on that profile. Check previous submissions and history first.
Keep monitoring until the hosted record is terminal. A local timeout cannot
cancel a remote job.

For a separately authorized one-time test, when the provider cannot confirm
the served model and final billing category in advance, set
`cli.verify_after_run` to `true`, `cli.substitution_blocked` to `null` and the
single option's `included` to `null`. Keep only `grok-4.7` in the ranking and
options, with `kind` set to `pin` and `available` true. Use this only for
unknowns. Never replace an explicit exclusion or known substitution with null.
All three spending protections must still hold before sending. The
[provider guide](https://docs.grok.com/build/agents-window/cloud-agent#billing)
describes plan usage. Only a final itemized entry establishes this run's bill.

Keep the original plan for the audit. Require execution evidence of the exact
pin and a final included bill with zero paid credit debit and zero new charges
for the same run, alongside the browser archive. Missing or conflicting proof
leaves the test blocked. Never resend to obtain a missing receipt.

Use a clean disposable Factory clone on a published branch with no tracking
config (`git switch --no-track -c "$branch" "origin/$branch"`). Use the
reviewed [launcher](../scripts/qa_cursor_once.py) in that clone. Set
`binary` to the verified 2.0.25 executable and `profile` and `grok_home` to
the isolated HOME and GROK_HOME from that login. Use the private output
of the first command for both account fields in plan.json. The tag detects
directory swaps. The operator still verifies the signed-in identity.
Use only `grok-4.7` in ranking and options.

```sh
python3 -IB scripts/qa_cursor_once.py profile-tag "$profile" "$grok_home"
python3 -IB scripts/qa_cursor_subscription.py select < "$private/plan.json" &&
  python3 -IB scripts/qa_cursor_once.py send-once "$binary" "$profile" "$grok_home" < "$private/plan.json"
```

To diagnose Git access independently, run
`python3 -IB scripts/qa_cursor_once.py check-checkout "$profile" "$grok_home"`
in the clean disposable clone. It compares branch visibility with the
operator and isolated Git environments. It never invokes Grok, reads a
reservation or submits anything. A mismatch today cannot establish the
outcome of a past attempt. Keep any prior reservation intact.

The launcher replaces the manual send. Use the same PC user for both accounts.
The launcher reserves `~/.factory-cursor-browser-once` before calling the CLI
and stores the plan and reply there privately. Read the child exit code from
`exit.json` when available. If the child timed out or its exit is missing,
keep acceptance uncertain and record the wrapper exit as the local observation.
Leave the reservation in place
even on failure. Reconcile the reply against same-login get, list and billing
history. Never repeat a send or switch accounts after possible submission.
Only the fixed browser instructions and frozen commit enter the message.
Retain the private archive and use the existing audit. This control cannot
submit a private lane brief, authorize production or verify a PR.

## Hosted control

Set `$private` to a fresh private directory outside each checkout. On the hosted machine,
check that `git rev-parse HEAD` equals the frozen SHA before proceeding.
The browser and dependencies must already be available.

```sh
umask 077
python3 scripts/qa_matched_browser.py --out "$private/out" > "$private/summary.json" &&
  tar -C "$private" -cf "$private/control.tar" out summary.json &&
  sha256sum "$private/control.tar"
```

Retain the archive privately. Recompute its SHA-256 on the retained copy and
verify that the evaluator records and every slot's submissions, action records
and before/after PNGs are readable. Use the summary from that copy. A local
rehearsal cannot stand in for a hosted receipt. The [matrix](architecture/qa-matched-browser.md)
tests the environment. Scripted seeded failures never score Grok's judgment.

## Prove the production prerequisites

A pilot PASS does not authorize cutover. The checker always reports
`automatic_cutover: blocked`, and an opt-in holding only its report refuses with
`pilot-pass-only`. The launcher's [`ProductionOptIn`](../lib/qa_runners/grok_cli.py)
needs a separate typed record for each proof below. Fill it in from what you
observed, never from the plan or a request. If you could not observe something,
leave its record out and keep the route off.

Three gates come before the seven proofs and need no run:

1. `trusted-opt-in`: set `enabled` in the launcher's own source. The worker also
   needs `ORCH_QA_GROK_CLI=on`.
2. `explicit-grok-pin`: approve the exact included Grok model. A project may set
   no model, so give the opt-in an `operator_pin` for those lanes. Auto is refused.
3. `cli-contract`: capture the installed release's four help screens and its
   evidence for private stdin, paging, readable replies and a remote stop.
   **Stop here on 2.0.25.** It has no `cloud stop` or `list --cursor` and
   documents no private stdin, so no control run can qualify it.

Use the [direct CLI run](#direct-cli-run-primary-only-with-separate-authorization)
as the attended control, with the same account, commit and environment name as the
opt-in. Watch it in the hosted history from start to finish. Each control run needs
its own authorization. The worker checks the proofs in this order:

| Proof | Attended control | Record |
| --- | --- | --- |
| `revision-and-environment` | Publish the frozen commit on a disposable branch with a clean checkout. In the hosted run, compare `git rev-parse HEAD` and the environment with the plan. | `checkout`, plus `base_checkout` for base-check lanes. The worker measures the checkout again before each send. |
| `included-only-protection` | Reopen the account's effective settings. Confirm a personal, cloud-eligible account, no model substitution, the pin listed as included, and blocks on overages, paid credits and top-ups. | The candidate's `proof` and its sign-in evidence |
| `settled-zero-paid-billing` | After the run ends, wait for its final itemized entry. It must be `included`, with zero paid credit and zero new charges. | `BillingProof` |
| `served-grok-profile` | Read the complete list of served models from the execution history. Only the pin may appear. A pinned effort or speed needs an independent receipt. | `ServedProfileProof` |
| `private-collection` | Export the archive to the private host. Recompute its SHA-256 there and check the summary from that copy. | `PrivateCollectionProof` |
| `one-send-recovery` | Send once and set the local reply aside as if it were lost. Find the run through a complete, unfiltered listing and `cloud get`. Confirm exactly one run and never resend. | `OneSendRecoveryProof` |
| `unattended-cancellation` | On a second control run, let the host issue the approved stop command while you only watch. Confirm the terminal state in the hosted history. | `UnattendedCancellationProof` |

The bill, served model and archive must come from the same completed run, so a
stopped run cannot supply them. If you had to use the hosted stop control yourself,
record `attended_only=True`. The route then refuses with `cancellation-unverified`.
A stop acknowledgement or a local exit status is not a terminal state.

Proofs expire after `max_age_seconds`, one hour by default. Never redate a record or
raise the limit to keep one. If billing settles too late, the set stays unproven.
Proofs cover only their own commit. A later commit needs new ones or an approved
[`RevisionControl`](../lib/qa_runners/grok_cli_qualification.py).

### Turn the route on

1. Get separate authorization for this account and worker. Passing proofs do not
   replace it. For more than one account or project, complete the
   [opt-in list](#opt-in-each-project-and-login) for each pair.
2. Run the [route check](#check-the-route-without-private-data) with the worker's
   environment and continue only on `state='ready'`.
3. Stop the plain worker and start the launcher below with `ORCH_QA_GROK_CLI=on`.
4. Watch the first lane. Its [run line](#check-the-route-without-private-data) in the
   QA comment should show a verified CLI run. If it does not,
   [roll back](#roll-back-with-a-pending-receipt).

## Trusted host worker startup

`orch qa-worker` never launches through a personal Cursor sign-in. A trusted host
that has qualified one starts the same worker from its own launcher and passes a
typed `PersonalCliSource` to `run_trusted_qa_worker`:

```text
sys.exit(run_trusted_qa_worker(sys.argv[1:], personal_cli=build_source()))
```

Keep the launcher and `build_source` on the host, outside this repository and
every project checkout. No flag, environment variable, `orch.yml` or `factory.md`
key, job payload or module path can name a source. The entry point takes the
arguments of `orch qa-worker` and keeps its database lock and account checks. It
exits 1 if the source has another type or saves no run state. Stop the plain worker
first, because one database takes one worker.

These prerequisites stay external. Nothing here creates or relaxes them:

- the installed, signed-in personal CLI and its approved stop command
- the operator's opt-in with a fresh proof bundle for the exact account, revision
  and environment, including settled billing at zero paid cost
- the account declared in `machines.yml`, signed in on the orch host, not paused
  and under its limits
- `ORCH_QA_GROK_CLI=on` in the worker's environment. Any other value refuses new
  launches.

A missing, stale or mismatched proof refuses the launch with a `grok-transport-*`
code. The worker never falls back to the metered API. The help-only 2.0.25
contract cannot qualify.

This example starts one worker tick against a scratch database. Its source has no
opt-in and names a CLI that does not exist, so it cannot send. Save it outside the
checkout and run it with `PYTHONPATH=<factory-checkout> python3 <example>.py`. Expect
`worker exit status: 0`. Any worker also logs `qa linear: OperationalError` on a
database this new.

```python
import tempfile
import time
from pathlib import Path

from lib.commands.qa import run_trusted_qa_worker
from lib.qa_runners.grok_cli import PersonalCliSource
from lib.qa_runners.grok_cli_lifecycle import GrokCliLifecycle, GrokCliLifecycleConfig
from lib.qa_runners.grok_cli_send import GrokCliSendConfig, GrokCliSender
from lib.queue import SQLiteJobQueue


def build_source(scratch: Path) -> PersonalCliSource:
    cli, runs = str(scratch / "no-cli"), scratch / "runs"
    return PersonalCliSource(
        opt_in=None,
        sender=GrokCliSender(GrokCliSendConfig(cli, work_root=runs)),
        read_status=lambda _profile: (1, b""),
        lifecycle=GrokCliLifecycle(GrokCliLifecycleConfig(cli, home=scratch, work_root=runs)),
    )


with tempfile.TemporaryDirectory() as folder:
    scratch = Path(folder).resolve()
    database, config = scratch / "orch.db", scratch / "orch.yml"
    SQLiteJobQueue(database, clock=time.time)
    config.write_text("poll_seconds: 60\ntrusted_logins:\n  owner: [bot]\nprojects:\n  - repo: owner/repo\n")
    argv = ["--db", str(database), "--orch", str(config), "--once"]
    print("worker exit status:", run_trusted_qa_worker(argv, personal_cli=build_source(scratch)))
```

### Roll back with a pending receipt

Keep the original source and work roots available until every run is settled.
The [Cursor runner](../lib/qa_runners/cursor_cloud.py) records personal ownership
under `personal/lanes` and `personal/runs` in the common Cursor work root. The
names are hashes, and the markers carry no account, prompt or run ID. Preserve
them across service restarts along with the separate CLI receipts. A marker
can prevent fallback but cannot establish acceptance or shutdown. A worker
missing the original source cannot control the run. Do not move or clear the
common root during rollback. Older runs may predate these markers.

1. Stop the trusted worker. Unset `ORCH_QA_GROK_CLI` and restart the same
   launcher with its source attached. Fresh sends are disabled. Existing
   legacy REST runs continue through REST.
2. Inspect the personal sender's `lanes/` receipts without changing them.
   The `binding` names the lane. A `.pending` file takes precedence over
   the corresponding `.json` file.
   - For `launched`, the worker adopts the saved agent.
   - For `submitting`, the worker can reconcile a lost reply even if cancellation
     arrives after restart. This needs the original binding, an eligible account
     and one matching remote run confirmed by list and get. The receipt's `owner`
     must also match the account's current login and profile directories. An
     account that has since run out of quota still counts if its CLI login passes
     a fresh check. A paused, signed-out or unbound account does not. It never
     resends.
   - A receipt without an `owner` predates this check. The worker cannot reconcile
     it or control its run, even with a saved launch attempt. The same is true
     when the receipt is missing or unreadable. Use the attended control below.
3. Let remaining runs finish or cancel them. Check the remote terminal state.
   An acknowledgement alone leaves the stop unconfirmed. For a closed lane,
   a missing source, or an unresolved match, use the attended hosted control
   to check for outstanding runs and stop them before any retry.
4. Return to plain `orch qa-worker` only after confirming that all remote runs ended
   and that [no lane is still open](#withdraw-one-account). The plain worker cannot
   close the lane of a personal run, even one that has ended.

Rollback never turns metered REST submissions back on. The
[route check](#check-the-route-without-private-data) shows `rolled-back` after step 1
and `metered-disabled` for the plain worker in step 4. Both states refuse new lanes, with
the [same outcome for the lane](#when-no-account-qualifies) as any other refusal.

The [worker tests](../tests/test_qa_grok_cli_worker.py) cover both cancellation
orders and an early return to the plain worker. They also verify that a missing
CLI receipt holds the lane on `cursor-cloud` without fallback
(`test_missing_personal_receipt_holds_the_lane_in_the_worker`) and that a fresh
trusted refusal before first send falls back cleanly
(`test_trusted_refusal_falls_back_before_first_send`).

## Check the route without private data

Run this on the trusted host next to `build_source`, with the worker's environment.
It sends and writes nothing, calls no CLI or API and prints only fixed codes and a
release number. Do not open receipts, prompts or account settings to answer these
questions.

```python
from lib.qa_runners.cursor_cloud import create_for_worker

print(create_for_worker(personal_cli=build_source()).transport_status())
```

| `transport` | `state` | Meaning |
| --- | --- | --- |
| `grok-cli` | `refused` | `first_missing_proof` names the step to prove next and `refusal_code` says why. Later steps are not reported. |
| `grok-cli` | `rolled-back` | The opt-in or `ORCH_QA_GROK_CLI` is off. New sends are refused. |
| `grok-cli` | `ready` | The opt-in passes every check that needs no lane. Each lane still has to pass its own pin, checkout and account checks. |
| `cursor-api-v1` | `metered-disabled` | A plain worker, which `create_for_worker()` without a source also reports. New Cursor launches are refused. |

The check starts fresh, so it does not know what a running worker last refused. The
worker log shows that as `RunnerOutage` with `grok-transport-<code>`. Several proofs
share codes such as `missing-proof`, so use the check to find the step.

In the QA comment, each launched lane ends with a run line:

| Run line | Meaning |
| --- | --- |
| `(machine <name>, agent cursor-api-v1)` | Legacy REST run. It stays on REST until it ends. |
| `(machine <name>, agent grok-cli-<release>)` | Verified CLI run. The provider's record matched the saved run and account. |
| `(machine unknown, agent grok-cli-<release>)` | Unverified CLI run. This line alone cannot verify the run. Either no record has matched yet, or the latest match had a missing, withheld or conflicting machine name. The release may be only the configured one. |
| `(machine unknown, agent cursor-api-v1)` | Undecided. The REST lookup failed, or its machine name was missing or withheld. A personal run older than the ownership markers can look the same. |
| `(machine unknown: RunnerOutage)` | Personal run without its source. Unreadable run state looks the same. Restart the original launcher before acting on it. |

`<release>` is a release number, or `unknown` for a version the worker will not publish.
A verified run line identifies the transport only. It proves neither the served model
nor the bill.

## Run several personal subscriptions

One worker can offer more than one personal sign-in. It uses the best-ranked account
that qualifies for the lane, and that account keeps the run until it ends or its stop
is confirmed. Adding an account never widens what another one may do.

### Opt in each project and login

Fill in one copy of this list for each pair of project and login, and get separate
authorization for each. A login that qualifies for one project is not used for another.
Leave a pair out until every line holds.

| Check | What must be true |
| --- | --- |
| Profile | The login has its own `HOME` and `GROK_HOME`, shared with no other account. |
| Sign-in | A fresh `grok whoami --format json` in that profile exits 0 and reports both `"status": "authenticated"` and `"isAuthenticated": true`. Exit 0 alone is not enough, because 2.0.25 also returns it when signed out. |
| Binding | The sign-in evidence ties this login to one account and to this project's scope. |
| Spend | The candidate's `proof` shows that overages, paid credits and top-ups are each blocked. |
| Checkout | `checkouts` maps this repo to its own frozen checkout. |
| Proofs | `proof_bundles` holds a fresh bundle for this account and this checkout. Two accounts cannot share one. |
| Pin | The opt-in has an `operator_pin` if the project sets no model. |
| Host | `machines.yml` declares the account, signed in on the orch host and not paused. |
| Stop control | `lifecycles` has an entry for the account that uses the same profile and offers the approved stop command. Its work root is separate from the REST root and from every other account's. |

### Read a refusal

The worker log shows `grok-transport-<code>`. The [route check](#check-the-route-without-private-data)
uses the same codes but reads no account state or sign-in, so it can say `ready` while
every account is paused or signed out. Reasons are fixed codes. They never name an
account, login, email, repo or path, so match a code to a login on the trusted host.
`test_pool_inputs_and_results_are_redacted` and the `test_auth_matrix_*` tests in the
[pool tests](../tests/test_qa_grok_cli_pool_worker.py) check this.

| Code | Meaning |
| --- | --- |
| `no-candidates` | The opt-in offers no account. |
| `no-eligible-candidate` | Every account was excluded, for different reasons. If they share one reason, its own code shows instead. |
| `paused` | The account is paused in `machines.yml` or not declared there. |
| `signed-out` | The host or the CLI reports no sign-in. |
| `exhausted` | The account is at its usage limit. |
| `missing-state` | The host has no state for the account, or the sign-in reply is missing, malformed or contradictory. |
| `unbound` | No complete sign-in evidence exists for the profile. |
| `changed-sign-in` | The login's account evidence is missing or incomplete. |
| `swapped-profile` | The profile or login belongs to another account, or the profile changed. |
| `proof-mismatch` | The login is not bound to this project's scope. |
| `scope-mismatch` | No bundle covers this account, commit and environment. |
| `stale-proof` | A proof is too old. |
| `billing-not-settled-zero` | The control run's bill is not final, included and zero. |
| `spend-unprotected` | A spend block is missing or ends too soon. |
| `stop-unconfigured` | The account has no entry in `lifecycles`. |
| `consumer-gate-refused` | The installed CLI does not offer the approved stop command in that profile. |
| `plan-drift` | The account, login or plan changed just before the send. |

If several accounts pass selection but fail a later proof, the code comes from the one
that got furthest.

### When no account qualifies

Nothing is sent and nothing falls back to the metered API. What happens to the lane
depends on whether its QA run has started:

- The run's first lane, before any runner has accepted a lane, moves to its next allowed
  runner. If none can take it, the QA job stays queued.
- Any later lane, including a base check, closes as a gap with
  `launch-failed:RunnerOutage`. It is not rerouted or requeued, so that run ends
  without the lane's result.

The same holds on 2.0.25, whose help lacks a remote stop (`contract-unverified`), and for
any installed CLI without the stop command (`consumer-gate-refused`). The worker does not
try the next account after that last refusal. These
[offline tests](../tests/test_qa_grok_cli_pool_worker.py) use two disposable accounts:

- `test_zero_eligible_subscriptions_send_nothing_and_never_meter`
- `test_2_0_25_help_sends_nothing_on_either_subscription`
- `test_2_0_25_installed_without_a_stop_command_sends_nothing_on_either_subscription`
- `test_a_refused_later_lane_closes_as_a_gap_without_a_backup`

### Withdraw one account

This stops new work on one account and keeps its existing runs under control. To stop
every account, [roll back](#roll-back-with-a-pending-receipt) instead.

1. Inspect the sender's `lanes/` receipts without changing them. If a receipt for this
   account is `submitting`, let the worker reconcile it before you go on. It cannot do
   that for a paused account.
2. Set `paused: true` on the account in `machines.yml`. The worker applies it after the
   poller next reads the file. New lanes then go to another qualified account, or are
   refused with `paused` if this was the only one. In that case, a QA run that has already
   started [loses the lanes it has not sent](#when-no-account-qualifies), so let it finish
   first if you need them.
3. Leave its candidate, sign-in evidence, `lifecycles` entry, profile and work roots in
   place. The worker still polls, collects and stops its launched runs through its own
   login, including after a restart. Removing the entry leaves those runs unresolved, and
   no other account takes them over.
4. If a `submitting` receipt remains, use the attended hosted control to find and stop
   the run. The worker never resends it, and clearing the pause later does not reopen a
   lane that already closed as `launch-unresolved`.
5. Remove the account and its `lifecycles` entry from the source only when both of these
   hold for every one of its runs:
   - The hosted history shows that the run has ended.
   - The worker has closed its lane. A run can end before that, and the worker needs this
     account to confirm the end. Without it the lane stays `running`. List the open lanes
     in the orch database, and match each `lane_id` to the `binding` in the account's
     receipts:

     ```sql
     SELECT lane_id, state, reason FROM qa_lanes
     WHERE runner = 'cursor-cloud' AND state IN ('launching', 'running');
     ```

   If you removed it too early, put the same account, profile and work roots back and
   restart the worker. It then closes the lane.

To undo the withdrawal before step 5, clear `paused`. New lanes can then use the account
again. The tests `test_withdrawn_subscription_keeps_its_run_and_gets_no_new_work` and
`test_withdrawn_subscription_with_a_lost_reply_stays_unresolved` cover steps 2 to 4 offline.
`test_an_ended_run_still_needs_its_subscription_until_its_lane_closes` covers step 5.

## Redacted inputs

Keep the originals and the mapping outside Git. Use distinct, stable 16-character
lowercase hex pseudonyms for account, run and environment. Use lowercase hex
for the 40-character head and 64-character archive digest. Record Unix seconds
as integers. The checker uses the [trial freshness window](../lib/qa_trial_readiness.py)
of one hour, rejects future times and requires snapshot ≤ start ≤ receipts.
Keep the original timestamps even if settlement is late.

For direct CLI `plan.json`, set `"transport": "direct-cli"` and freeze the
intended `account`, `head`, a strongest-first `ranking` of 1–16 distinct exact
IDs approved for that subscription, the picker `snapshot`, `cli` controls and
`checkout` boundary facts. Use the full lowercase `grok-` variant ID, including
any distinguishing suffix. If settings cannot be identified uniquely, exclude
the choice. The picker snapshot must cover the ranking. Mark absent variants
unavailable. Omit all automation fields.

```json
{
  "transport": "direct-cli",
  "account": "aaaaaaaaaaaaaaaa", "head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "ranking": ["grok-2-example", "grok-10-example"],
  "snapshot": {
    "account": "aaaaaaaaaaaaaaaa", "observed_at": 1800000000,
    "personal": true, "overage_blocked": true,
    "paid_credits_blocked": true, "topups_blocked": true,
    "options": [
      {"model": "grok-2-example", "kind": "pin", "available": true, "included": false},
      {"model": "grok-10-example", "kind": "pin", "available": true, "included": true}
    ]
  },
  "cli": {
    "remote_stop_attended": true, "api_key_override": false,
    "substitution_blocked": true, "cloud_eligible": true
  },
  "checkout": {
    "head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "branch": "qa/disposable-1",
    "detached": false, "published": true,
    "remote_head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "dirty": false, "untracked": false
  }
}
```

For each direct CLI account, record three independent facts in the same fresh
snapshot. Keep `overage_blocked` true only when the provider prevents billable
overages. Set `paid_credits_blocked` only when existing paid credit cannot be
consumed and `topups_blocked` only when automatic purchases cannot occur.
An exhausted limit can reset. An earlier included run proves only its own bill.
See the provider's [usage controls](https://docs.grok.com/build/agents-window/help/account-and-billing/overages).

If any fact is unknown, stop. The checker reports `spend-unprotected`,
`paid-credits-unprotected` or `topups-unprotected` for the first missing
protection. Older direct CLI packets without these facts cannot qualify.
Preserve their original receipts. Legacy automation packets retain the original
snapshot format without the two new fields.

These names and times are synthetic. Only a confirmed exact option gets
`kind: pin`. Mark aliases and unknowns accordingly. Record explicit inclusion
for this cloud use. The example selects `rank-2` at the snapshot time with
`transport: direct-cli` and `phase: preflight`. Omitting `transport` (or
setting `"transport": "automation"`) requires the legacy snapshot and omitting
both `cli` and `checkout`.

| Object | Required fields and refusal categories |
| --- | --- |
| `cli` | Exact boolean keys: `api_key_override` (`false`, else `api-key-override`), `substitution_blocked` (`true`, else `substitution-risk`), `cloud_eligible` (`true`, else `cloud-ineligible`), `remote_stop_attended` (`true`, else `stop-unattended`). The monitor-only control instead requires both `monitor_only: true` and `remote_stop_attended: false`. Only the [one-time control](#one-disposable-browser-control-with-monitoring) can use `verify_after_run: true` with explicit nulls. Unknown keys or missing `cli` return `invalid-input`. |
| `checkout` | Exact keys: `head` and `remote_head` (both equal to the frozen 40-char `head`), named `branch` (never empty, `HEAD` or `unknown`), `detached` (`false`), `published` (`true`), `dirty` (`false`) and `untracked` (`false`). Any dirty, unpushed, detached, wrong-revision, missing or unknown state returns `checkout-unsafe`; extra keys return `invalid-input`. |

For direct-CLI `audit.json` (`"transport": "direct-cli"`), extend the unchanged
direct-CLI plan with `send` and either transport-bound completion receipts
(`run`, `serving`, `billing`, `browser`, `retained`) or an attended remote
`stop` receipt alongside `run` (`completed: false`). Every direct-CLI receipt
(`run`, `serving`, `billing`, `browser`, `retained`, `stop`) must carry
`"transport": "direct-cli"`. Legacy automation `audit.json` (omitting
`transport` or setting `"transport": "automation"` without `cli`, `checkout`,
`send` or `stop`) remains readable and verifiable as `"transport": "automation"`
without upgrading it to direct-CLI proof; legacy receipts omit per-receipt
`transport` and crossed receipts fail in both directions. Copy each binding
from the corresponding observation. Never infer a missing binding from the
plan. See the [executable fixture](../tests/test_qa_cursor_subscription.py) for
complete examples.

| Lifecycle `phase` | Requirements and behavior |
| --- | --- |
| `preflight` | Valid direct-CLI preflight with no `send`, `stop`, `run`, `serving`, `billing`, `browser` or `retained`. `reconciliation` is `not-required`; `pilot` stays `blocked`. |
| `uncertain-acceptance` | `send.outcome` is `uncertain` with `reconciled: false`. `reconciliation` is `required`, `pilot` stays `blocked`, and any `run` or `stop` action taken before reconciliation fails (`hosted: failed`, `remote_stop: failed`). |
| `hosted-completion` | Reconciled `send` (`outcome: accepted` or `outcome: uncertain` with `reconciled: true`), `duplicate_send: false`, `auto_retry: false`, no `stop`, and verified transport-bound `run` (`completed: true`), `serving`, `billing`, `browser` and `retained`. Exit 0 (`pilot: verified`), with `defect_detection: unscored` and `automatic_cutover: blocked`. |
| `confirmed-remote-stop` | Reconciled `send`, `duplicate_send: false`, `auto_retry: false`, direct-CLI `run` (`completed: false`), and matching `stop` with `attended: true` and `remote_terminal_confirmed: true`. Sets `remote_stop: verified` while keeping `pilot: blocked`, `automatic_cutover: blocked` and `production.confirmed_cancellation: unverified`. |

| Object | Fields and source |
| --- | --- |
| `send` | Direct CLI only. Exact keys: `outcome` (`accepted` or `uncertain`), `requested_model` (must match the selected pin for completion; never proves served model), integer `local_exit` (never proves remote acceptance, termination or served model), and booleans `reconciled`, `duplicate_send` (`false`) and `auto_retry` (`false`). `duplicate_send: true` or `auto_retry: true` fails `hosted`, records `production.duplicate_delivery: failed` and blocks `pilot`. |
| `stop` | Direct CLI only. Exact keys: `run_id`, `account`, `head`, `transport` (`direct-cli`), fresh `recorded_at >= run.started_at`, `attended` (`true`), boolean `ack`, `remote_terminal_confirmed` (`true`) and integer `local_exit`. Neither `ack: true` nor `local_exit: 0` proves remote termination without `remote_terminal_confirmed: true`. |
| `run` | Hosted history supplies `run_id`, `account`, checked-out `head`, `environment`, `started_at`, `platform` (`cursor-cloud`), `personal` (true), `completed` (`true` for completion; `false` for `confirmed-remote-stop`), saved `selected` ID and total delivery `count` (1), plus `transport: direct-cli` for direct-CLI audits. |
| `serving` | Include `run_id`, `account`, `head`, `recorded_at`, `environment`, `source` (`execution`), `complete` (true) and `models`, the complete list of actually served IDs, plus `transport: direct-cli` for direct-CLI audits. A request, agent assertion, requested pin or partial history cannot supply this receipt. |
| `billing` | Include `run_id`, `account`, `head`, `recorded_at`, `final` (true), `category` (`included`) and gross `paid_credit_debit` and `new_charges` in integer minimum units, plus `transport: direct-cli` for direct-CLI audits. Both must be zero without rounding or netting refunds. |
| `browser` | Hosted export supplies `run_id`, `account`, `head`, `recorded_at`, `environment`, `platform` (`cursor-cloud`) and `archive_sha256`, plus `transport: direct-cli` for direct-CLI audits. |
| `retained` | Retained copy supplies `run_id`, independently computed `archive_sha256` and the full `summary` JSON object, plus `transport: direct-cli` for direct-CLI audits. |

Exit 0 indicates a selection or a verified pilot for the requested command.
Exit 2 means blocked. The report exposes only rank and fixed categories.
Automatic cutover stays blocked. Optional `production` observations can mark
`duplicate_delivery`, `private_head_assignment`, `result_collection` or
`confirmed_cancellation` as `failed`. Other claims remain `unverified`.
A separate integration would have to prove deduplication, private delivery to
the exact head, reliable collection and confirmed shutdown.
