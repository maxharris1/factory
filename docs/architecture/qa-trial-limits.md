# Limits for a manual QA provider trial

The [operator runbook](qa-provider-trial.md) allows at most one clean pair.
Launches and spend default to zero. The [trial ledger](../../lib/qa_trial_limits.py)
keeps this comparison separate from the production queue. Its tests use local
fakes. A passing rehearsal grants no budget or permission to launch.

## Before launch

Use one private ledger directory for the pair, outside Git and separate from
`ORCH_DB`. Reopen the same directory after a restart. The directory is mode
`0700` and the lock and append-only JSON Lines file are mode `0600`.

1. **Check meter availability.** Preflight requires a trustworthy, available
   meter and confirmed stop capability for both providers. Operator opt-in
   and human approval of positive provider and pair caps must match the same
   revision and manifest digest. A supplied meter probe replaces the earlier
   reading. A failed probe blocks launch.
2. **Reserve spend.** Under an exclusive lock, `TrialLedger.launch` replays
   existing reservations and checks the proposed worst-case cost against both
   remaining budgets. It syncs the directory entries and appends and syncs
   the reservation before calling the launcher. A failed write or sync blocks
   launch. An incomplete or invalid record blocks further starts.

Each reservation consumes one attempt and its full worst-case cost, even if
the launcher fails or the process dies before recording an outcome. Each of
`claude-cloud` and `cursor-cloud` gets one attempt, two total. There are no
refunds, retries or replacements. Meter availability and reserved cost alone
cannot establish actual spend.

## Observe each arm separately

Pass a started arm's `reservation_id` to `observe_arm_limits` with the observed
elapsed time and artifact sizes. Each field is checked on its own. An
unknown, pending or failed reservation, or a malformed measurement, raises
`ArmObservationError`, a `ValueError` whose `fields` name the rejected fields
and never their values. If another field in the same call is over its cap,
the stop is persisted and shutdown is requested for the known outstanding arms
before the error is raised, and `dispatch` holds that result. The stop is
recorded with no trigger unless the reference names a started arm. With no
overrun, invalid input writes no ledger entry and requests no shutdown. The
caller supplies the measurements. The ledger runs no timer or artifact
collector.

| Per-arm observation | Last allowed value | First whole unit over |
| --- | ---: | ---: |
| Elapsed seconds | 1,800 | 1,801 |
| Result bytes (1 MiB) | 1,048,576 | 1,048,577 |
| Bundle bytes (500 MiB) | 524,288,000 | 524,288,001 |

Both arms may simultaneously reach all three caps. Any excess, including a
fraction of a second, triggers a stop for the whole trial.

## Stop and confirm

**Request shutdown.** The ledger records each exceeded limit with the
triggering reservation, blocks new starts and asks the stopper to cancel
every outstanding arm. Pending launches count as outstanding. A failure to
persist the stop or cancel one arm does not prevent attempts to stop peers.

**Confirm termination independently.** A stop request leaves shutdown
unconfirmed. Only `confirm_stop` with a positive terminal observation can
record confirmation. If an arm appears after confirmation of a pending
reservation, it needs shutdown and confirmation again. Escalate unconfirmed
shutdown or uncertain ledger integrity to the host operator. Keep the trial
disabled.

## Share totals

Use `safe_summary(ledger.snapshot())` to produce JSON-compatible totals.
The summary includes the revision and manifest digest, attempts with
denominators, failed starts, worst-case reservations by provider and in total,
measured spend (`unknown`), per-arm caps, stop state, stop reason codes,
unconfirmed count, integrity flag and escalation flag. Before a reservation
the target fields are null. Only 40-digit hexadecimal revisions and SHA-256
digests (plain, prefixed with `sha256:` or grouped as in the trial manifest)
pass through. Other target values become null.

Keep the snapshot, ledger, reservation and arm IDs, error details, account
and host information, paths and evidence private. The [boundary and summary
tests](../../tests/test_qa_trial_limits.py) check the shared fields and verify
that reporting leaves ledger bytes and provider calls unchanged.
