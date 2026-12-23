# Monitor-only Cursor QA on the personal CLI

This Linux worker path is an explicit alternative to the normal stop-capable
transport. The [original contract](qa-cursor-subscription.md) still refuses
2.0.25. Turning on the worker environment switch alone cannot enable either
transport. A monitor-only worker can stop using a result and follow the cloud
session to completion. It cannot kill the session or guarantee a runtime limit.

## Before opting in

Use one worker and one persistent, private sender root across projects and
accounts. Reconcile any old or ambiguous sends first. Keep metered REST off.
Check these items separately for each personal subscription.

1. Verify the installed Linux CLI against its pinned digest. Check a fresh
   authenticated status and current included headroom in the isolated profile.
   Require included cloud eligibility for exactly `grok-4.7`, substitution
   blocked, overages blocked, paid credits blocked and top-ups blocked. A
   temporary block needs the provider's full billable time bound. A local
   timeout is insufficient. Do not use a profile with an unknown or expired
   protection.
2. Check the private receipt of an authorized control. Require a unique
   top-level `bcId` from `cloud send --format json`. Check the same account's
   `cloud get` returns this ID, `workflowId`, `agentSessionId`, `modelName`,
   `status`, `isArchived` and `isKilled`. A list entry alone cannot prove
   submission. Do not send a second control to investigate a lost reply.
3. For private delivery, use an approved, isolated receiver per account and
   environment. The host holds only a pinned public PEM certificate. The
   [receiver](../deploy/qa-receive.py) runs outside the checkout with a
   separate mount and process namespace and no checkout or network access.
   Only this receiver can access the private key. See the installation
   boundary below.
   Never use account keys, pass plaintext in argv, or commit a key. If this
   separation is unavailable, keep the transport off. Verify the actual
   hosted agent can read an encrypted canary of representative length,
   including a final nonce. The message passes a CMS envelope as text.
   Truncation or a bad recipient must stop the agent. Only ciphertext
   travels in the command line. A private assignment over 90,000 bytes
   after encryption is refused before send.
4. Have the trusted authority attest the control under policy
   `grok-monitor-only-v1` only after verifying the above, a settled included
   bill with zero paid credits and new charges, exact served model, and
   privately retained browser evidence for the same control. Bind it to
   the actual login, subscription scope, repo, base, model, CLI version,
   help and environment. Keep records fresh. The maximum age is one hour.
   A control provides no QA verdict on another revision.

## Trusted worker

Use the existing [trusted host entry point](qa-cursor-subscription.md#trusted-host-worker-startup).
Keep host code, profiles, evidence and authority outside all checkouts. Supply
a `PersonalCliSource` with no stop-capable lifecycles, the verified sender,
the isolated status reader and a live `ProductionOptIn`. Supply the operator
pin `PinRequest("grok-4.7")` if the project has no model. An explicit effort
or speed is unsupported. Keep the host authority able to revoke a control.
Use a dedicated published review branch at the requested SHA, with a clean,
exclusive checkout and no background sync. A trusted checkout lookup may
return the verified `CheckoutSpec` for each repo and ordered commit tuple.

The following goes in the host launcher after constructing these inputs.
The certificate map uses `(account, repo, environment_fingerprint)` keys and
`(absolute_public_certificate_path, pinned_file_sha256)` values.

```python
import sys
from dataclasses import replace
from lib.commands.qa import run_trusted_qa_worker
from lib.qa_runners.grok_monitor import MonitorPolicy

policy = MonitorPolicy(tuple(revision_controls), certificates, checkout_for=lookup_checkout)
source = replace(source, monitor=policy, lifecycle=None, lifecycles=None)
sys.exit(run_trusted_qa_worker(sys.argv[1:], personal_cli=source))
```

Verify the candidate revision first, from a disposable checkout with no
provider credentials. These tests use local git, an ephemeral OpenSSL
recipient and simulated provider records.

```sh
env -u ORCH_DB python3 -m pytest -q -p no:cacheprovider tests/test_qa_grok_monitor.py
```

Only after review, qualification and a clean handoff from the old worker,
use the same service arguments and database lock with the trusted launcher
and `ORCH_QA_GROK_CLI=on`. Do not start a parallel worker. Watch one fresh
natural QA lane. Confirm exactly one send, the actual provider, checkout
SHA, doctor, browser checkpoint, retained bundle and verdict. Confirm final
billing separately. A remote FINISHED status alone earns no QA credit.

## Stop, recovery and rollback

The [transport](../lib/qa_runners/grok_monitor.py) commits a reservation
in `monitor-v1/runs.sqlite` before sending. Leave this directory in place
across restarts. One unconfirmed run occupies the only Cursor slot. Other
unstarted work may take normal fallback. Never use listing absence, an
elapsed timer, an archived entry or a local process exit to free this slot.

To roll back, turn off the environment switch while keeping the same source,
root, accounts and monitor attached. Continue polling. A stop request drains
the slot until a matching FINISHED record. The worker logs a bounded alert
on an unresolved submission or prolonged drain. If needed use the hosted UI
to intervene and verify the outcome. A killed, conflicting or unknown record
needs operator investigation and keeps the slot closed.

For a lost send reply, match the original hosted run independently. Supply
a trusted `MonitorPolicy.reconcile` entry keyed by the local monitor agent
name (`monitor-` plus the lane ID's SHA-256), with an `AttemptBinding`
containing that lane ID, the three remote IDs and original profile. The
monitor checks an exact get and drains only. It never adopts this result
or sends again. If the match is uncertain keep the reservation and escalate.


## Isolated private delivery

Use two separate execution environments. A shell in the checkout, even
under another user, is insufficient. If the provider cannot enforce this
boundary, leave monitoring attached for existing runs and new sends off.

- Provision the receiver as a disposable, unprivileged, checkout-free
  sandbox with no repository mount, host socket, network or access to
  other processes. Use a reviewed Python 3.11+ and OpenSSL 3 image.
  Install the reviewed `deploy/qa-receive.py` as `/opt/factory/bin/qa-receive`
  in both images, owned by the administrator and executable. Only the
  receiver gets the dedicated read-only key at
  `/run/credentials/factory-qa/recipient.pem` (mode 0400 owned by its user).
  Keep the key out of the client, checkout, agent environment and CLI.
- Share only a new empty directory `/run/factory-qa-channel` with the
  trusted pre-checkout bootstrap. Both endpoints use the same dedicated
  non-root numeric UID and mode 0700 on that directory. They verify peer
  UID. Give only the trusted bootstrap a private 0700 tmpfs directory at
  `/run/factory-qa-private`. Never expose either directory to the app.
- Before the assignment, start `/opt/factory/bin/qa-receive --serve`
  inside that isolated receiver. The bootstrap uses the client without
  arguments. It accepts one line of ciphertext on stdin, prints only the
  private file name and fails closed on an incomplete delivery. The
  socket unlinks on the first connection. Destroy the receiver, remove
  the private file and unmount both directories before any repository
  programs run. Destroy the whole sandbox on errors or timeout.
- Verify the provider enforces this separation with a disposable canary.
  Record only the result. Neither the helper nor local tests can verify
  hosted mount isolation. The helper never provisions a key or initiates
  a provider request.
