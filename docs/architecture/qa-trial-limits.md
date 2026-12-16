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
elapsed time and artifact sizes. Each field is checked on its own. A known
pending (`reserved`) reservation whose `launch_started` outcome was never
recorded—whether due to a crash, zero-byte write failure or torn tail—still
counts as a valid stop trigger on a known overrun: `observe_arm_limits` stops
the trial with that `reservation_id` as trigger, requests shutdown with
`arm_id=None` without inferring an arm identity or termination, and returns
`StopDispatchResult` rather than raising. Within the limits, a pending
reservation still raises `ArmObservationError` with `fields=("reservation_id",)`
and `dispatch=None`, writing nothing and requesting no shutdown.

An unknown or failed reservation, or a malformed measurement, raises
`ArmObservationError`, a `ValueError` whose `fields` name the rejected fields
and never their values. If another field in the same call is over its cap,
the stop is dispatched for the known outstanding arms (never targeting a failed
or foreign reservation) before the error is raised, and `dispatch` holds that
result. The stop is recorded with no trigger unless the reference names a
started arm or a pending reservation with an overrun. With no overrun, invalid
input writes no ledger entry and requests no shutdown; on an intact started arm
after an earlier unpersisted stop, `observe_arm_limits` returns `stopped=True`,
`persisted=False` and `reasons` naming the failure (`ledger-write-failed` or
the ledger's `integrity_reasons`). The caller supplies the measurements. The
ledger runs no timer or artifact collector.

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
every outstanding arm. Pending launches count as outstanding with `arm_id=None`;
failed launches are skipped. A failure to sync the ledger directory, persist
the stop or cancel one arm does not prevent attempts to stop peers.

**Fallback stop markers and truthful status.** When a stop cannot be durably
appended to `trial-ledger.jsonl` (write, file-sync or directory-sync failure,
mid-loop append failure, or an already corrupt ledger), the ledger never appends
to a corrupt file. Instead it records every unpersisted stop reason in memory
and writes mode `0600` fallback `stop-failed-<reason>` marker files in the
ledger directory (without following symlinks) before syncing the directory.
Even when an unsynced `stop_requested` line is readable in `trial-ledger.jsonl`,
the marker preserves `failed_stop_reasons`, `persisted=False` with explicit
`reasons` (`ledger-write-failed` or `integrity_reasons`, plus
`stop-marker-write-failed` if marker creation or sync also fails), and
`safe_summary` deduplicates `stop_reasons` while keeping `stopped`,
`unconfirmed_stop_count` and `escalation_required=True` truthful even when zero
arms are outstanding. If the ledger directory cannot be listed to inspect
markers, `integrity_uncertain` is set with `stop-marker-unreadable` so starts
and confirmations are refused.

**Confirm termination independently and recovery boundary.** A stop request
leaves shutdown unconfirmed. Only `confirm_stop` with a positive terminal
observation can record confirmation, and it refuses to clear unresolved stops
when no durable `stop_requested` record exists in `trial-ledger.jsonl`, when any
unpersisted `failed_stop_reasons` remain, or when `integrity_uncertain` is true.
If an arm appears after confirmation of a pending reservation—or a pending
reservation later triggers an overrun—the earlier `arm_id=None` confirmation is
invalidated so shutdown and fresh confirmation are required; when recording
`late_arm_discovered` fails, a mode `0600` `late-arm-failed-<seq>` marker keeps
that prior pending confirmation unresolved across reopening without inferring an
arm identity. Across a process restart:

- *Intact ledger with durable stop:* the stopped state, `unconfirmed_stops`,
  and refusal of further launches persist in `trial-ledger.jsonl` until
  independent `confirm_stop` confirmation.
- *Write or sync failure with fallback marker:* `stop-failed-<reason>`
  markers preserve `stopped=True`, `stop_reasons`, `persisted=False`, launch
  refusal and `escalation_required=True`, while `confirm_stop` refuses
  confirmation until the operator reconciles or retires the ledger.
- *Corrupt ledger, torn tail or unreadable marker directory:* replay keeps prior
  reservations and blocks all further launches and confirmations
  (`ledger-integrity-uncertain`); markers preserve all observed unpersisted stop
  reasons, and the operator must verify provider-side shutdown and retire the
  corrupt ledger directory.
- *Double write failure (both ledger append and fallback marker fail, e.g. an
  unwritable directory):* the live `TrialLedger` instance remains stopped and
  blocks further starts in-process, and returns `stop-marker-write-failed` for
  immediate operator escalation, but a fresh process reopening the directory
  has no durable stop record on disk unless a prior stop or corruption already
  existed.

Escalate unconfirmed shutdown, failed stop persistence or uncertain ledger
integrity to the host operator. Keep the trial disabled.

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
