# Monitor a personal Grok Cloud QA run

This optional worker adapter targets the unified Grok 2.0.25 terminal.
Keep it disabled until the terminal behavior and a separately authorized
hosted control have been verified. The provider can keep running after a
local timeout. The worker cannot remotely cancel a session.

## Check the terminal without a send

Use the dedicated personal profile, a reviewed clean checkout on a published
branch and the pinned binary. Require a dedicated trusted directory that
cannot be replaced or written by other jobs. Inspect project settings and
hooks before trusting a directory. Never grant blanket trust to incoming PRs.
Use a separate reviewed copy of the adapter for the check.

```sh
python3 -IB "$adapter/scripts/qa_cursor_composer_check.py" "$binary" "$profile" "$grok_home"
```

The check uses a fresh private terminal under /usr/bin/tmux. It types only
an ampersand at an empty prompt, expects the cloud composer and closes the
terminal without pasting a task or pressing Return. The welcome screen must
show Grok 4.7 (high), auto-review and Local. A welcome timeout means those
markers were missing. A cloud timeout means the ampersand was typed but the
cloud label never appeared. A trust or login prompt
stops the check. The owner handles trust in the exact directory if appropriate.
A successful check only proves that the composer label appeared.

## Connect the host worker

Use the [trusted host startup](qa-cursor-subscription.md#trusted-host-worker-startup)
with host-owned policy and private state outside the checkout. Keep metered
launches disabled. The service identity must be able to use the selected
isolated profile, the pinned binary and the worker's storage. Never copy a
login into a project. A normal worker started without this source stays off.

```python
from lib.commands.qa import run_trusted_qa_worker
from lib.qa_runners.grok_monitor import build_source

source = build_source(opt, policy, binary=binary, work_root=work_root)
raise SystemExit(run_trusted_qa_worker(worker_args, personal_cli=source))
```

The host supplies the following inputs.

- Use ProductionOptIn with current account evidence, headroom, binding and
  a fixed Grok 4.7 request. Require included usage, blocked overages, paid
  credits and top-ups, and no model substitution. Temporary spending caps
  cannot protect a job with no enforced runtime limit.
- MonitorPolicy.controls needs a fresh grok-cloud-composer-v1 authorization
  for the same login, subscription, project, base, environment, CLI and model.
  Verify private evidence, served identity and final included billing with
  zero extra charges and zero paid credit against the same completed control.
  Never treat a missing reply or empty history as that proof.
- MonitorPolicy.cleared must consult real host state on every call. Refuse
  while any earlier control is unresolved or the terminal contract is unknown.
  Maintain a single persistent work root across restarts. Keep checkout_for
  limited to approved, exclusive checkouts and exact published commits.
- Only enable the host opt-in and ORCH_QA_GROK_CLI=on after those checks.
  Pass worker arguments without the command name. Recheck transport_status
  with the actual lane. No ticket text can choose a source or supply approvals.

## Observe a submission

The composer receives one escaped line via a private terminal buffer. The
brief never goes in process arguments. Trust the host account and the CLI
with that content. Do not capture or publish terminal transcripts. The
worker requires visible cloud mode, records a reservation before Return and
expects a clean exit with a single hosted link. It reads the run back with
cloud get on the same profile. An ambiguous outcome holds the slot.

On cancellation or rollback keep the original source and storage attached
and disable new sends. Check hosted state when the worker reports a long
run. The worker keeps polling until it observes a matching FINISHED record.
An error, missing receipt, changed identity or unknown terminal state requires
operator reconciliation. Never delete a reservation or resend. A host may
supply an independently matched attempt binding in MonitorPolicy.reconcile
to drain a lost reply. This cannot restore a QA verdict. Only normal evidence
collection and verification can do that.

## Import a finished browser control

Use [import_control](../lib/qa_runners/grok_control.py) from the trusted host
only. Preserve the original monitor-only plan, the unmodified private
control.tar, the full same-profile cloud get JSON and the independently
matched cloud ID. Keep all of them outside project directories. Obtain the
environment from verified hosted state. Neither the requested environment
nor the model label on the welcome screen proves execution.

The packet uses the [direct audit format](qa-cursor-subscription.md). Include
the initial preflight fields plus send, run, serving, billing and browser.
Omit retained, stop and production. The importer computes retained evidence
itself. Set reconciled only after checking that the provider shows a single
matching run. Use the original profile tag for the packet account, the first
16 hex characters of SHA-256 over the exact UTF-8 cloud ID for run_id, and
the cursor-cloud environment fingerprint for environment. The worker plan
uses the grok-cli fingerprint of that same environment name. The importer
checks each namespace against the name before binding receipts to the worker.
Keep the original packet intact. The worker uses its configured account
alias separately. An explicitly deferred model check
from the control kit can be evaluated on a completed audit only. It cannot
enable preflight selection for a production lane.

Construct control_plan from the original control checkout, isolated profile,
fixed browser assignment and measured host account. Preserve the actual
control revision, trusted base, environment, branch and original observation
times. Never substitute the live PR or advance any timestamp. The host must
verify the account, source authenticity and private storage independently.

```python
from lib.qa_runners.grok_control import import_control
from lib.qa_runners.grok_cli_qualification import RevisionControl

record = import_control(
    control_plan, qualification_id=approved_id, packet=packet,
    expected_bc_id=matched_id, get_json=private_get, archive=private_archive, now=now,
)
revision = RevisionControl(record, authority, "grok-cloud-composer-v1")
```

Supply the revision in MonitorPolicy.controls. The separate authority
still checks scope, expiration and revocation. A hosted launch or a verified
archive alone cannot activate dispatch. The importer rechecks the local
archive digest against the hosted export and regrades the recorded browser
interactions and screenshot hashes against the fixed Factory fixture.
The result only qualifies the scripted control. It cannot certify another
repository, a PR verdict, remote cancellation or provider judgment.
