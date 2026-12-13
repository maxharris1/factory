# Dispatch

Route workflow changes through `write_workflow_state` so the ticket and its
transition log agree. Keep `model/chart.mmd` and `model/transitions.json` in
sync. Allow only modeled transitions or explicit exceptions in
`transitions.py`. A skipped state can bypass review.

Poll retries must be idempotent. Reconcile existing jobs and ship attempts
before retrying so a lost response cannot enqueue a second build or ship
twice. Group related SQLite bookkeeping writes in one `BEGIN IMMEDIATE`
transaction. Record exhausted lock retries in the poller's `lock_ledger`.
Defer optional writes when the budget runs out and surface failed required
writes to the caller.

Fail closed if the diff, hold status or approver identity cannot be verified.
Preserve `ALWAYS_HELD` checks and recheck approval coverage when the head
moves. Apply `rule_engine` to moved heads when enabled. Never auto-merge a
held or unapproved head, even with green CI.
