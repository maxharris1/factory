# Reading a queue wait in `orch trace`

`orch trace <repo>#<ticket> --json` gives each job attempt a `queue` object. It shows what the dispatcher recorded while the job waited for pickup. It also shows when a failover moved a review to another harness, and when ticket processing moved a queued job to another harness in place. `orch trace` is read-only: it opens the database with `mode=ro` and never asks a provider or the device pool for the current state.

## Example

[`test_queue_wait_examples_match_the_doc`](../../tests/test_trace.py) runs `orch trace --json` on four synthetic tickets and checks that their `queue` objects match this block. Each ticket has one Codex review of a Claude build, with Codex lane-limited. All times are fake-clock seconds.

- **legacy:** Gemini had headroom, so the first reconcile rerouted the review. The `queue-decision` rows are deleted afterwards, since tickets from before the dispatcher recorded decisions have none. Both rows read `reroute_basis` as `unknown`.
- **queued:** Gemini has zero headroom (held; an account is held at 0 or strictly below the configured `headroom_floor`, default 0). Two reconciles, at 100 and 110, record the same wait, and the review is still queued.
- **rerouted:** the queued ticket continues. At 120 Gemini has headroom again, the review fails over to Gemini, and the device pool picks up the successor at 125. Gemini's fresh reading at 120 makes `reroute_basis` read `fresh-headroom`.
- **eligible:** a reconcile at 100 finds Codex placeable, before its lane limit. At 110 Codex is lane-limited and Gemini has zero headroom (held; at 0 or strictly below `headroom_floor`), so the review waits and is still queued. Its `source_check` reads `eligible-observed` at 100, where the queued ticket reads `none-observed`.

```json
{
  "legacy": [
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "none-observed",
      "first_wait_at": null,
      "last_wait_at": null,
      "first_wait": null,
      "last_wait": null,
      "source_check": "none-observed",
      "eligible_at": null,
      "reroute_basis": "unknown",
      "disposition": "rerouted",
      "successor_row": 1,
      "picked_up_at": null,
      "wait_seconds": null,
      "moves": []
    },
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "none-observed",
      "first_wait_at": null,
      "last_wait_at": null,
      "first_wait": null,
      "last_wait": null,
      "source_check": "none-observed",
      "eligible_at": null,
      "reroute_basis": "unknown",
      "disposition": "running",
      "successor_row": null,
      "picked_up_at": 115.0,
      "wait_seconds": 15.0,
      "moves": []
    }
  ],
  "queued": [
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "recorded",
      "first_wait_at": 100.0,
      "last_wait_at": 110.0,
      "first_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "last_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "source_check": "none-observed",
      "eligible_at": null,
      "reroute_basis": null,
      "disposition": "queued",
      "successor_row": null,
      "picked_up_at": null,
      "wait_seconds": null,
      "moves": []
    }
  ],
  "rerouted": [
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "recorded",
      "first_wait_at": 100.0,
      "last_wait_at": 110.0,
      "first_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "last_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "source_check": "none-observed",
      "eligible_at": null,
      "reroute_basis": "fresh-headroom",
      "disposition": "rerouted",
      "successor_row": 1,
      "picked_up_at": null,
      "wait_seconds": null,
      "moves": []
    },
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "recorded",
      "first_wait_at": 100.0,
      "last_wait_at": 110.0,
      "first_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "last_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "source_check": "none-observed",
      "eligible_at": null,
      "reroute_basis": "fresh-headroom",
      "disposition": "running",
      "successor_row": null,
      "picked_up_at": 125.0,
      "wait_seconds": 25.0,
      "moves": []
    }
  ],
  "eligible": [
    {
      "origin_row": 0,
      "enqueued_at": 100.0,
      "wait_record": "recorded",
      "first_wait_at": 110.0,
      "last_wait_at": 110.0,
      "first_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "last_wait": "wait source=quota-or-account-limit claude=writer-independence gemini=quota-or-account-limit",
      "source_check": "eligible-observed",
      "eligible_at": 100.0,
      "reroute_basis": null,
      "disposition": "queued",
      "successor_row": null,
      "picked_up_at": null,
      "wait_seconds": null,
      "moves": []
    }
  ]
}
```

## Reading it

- **Rows, not ids.** `origin_row` and `successor_row` are indices into the same `--json` array. `origin_row` is the job the failover chain started from; a job that never failed over points at itself. `successor_row` is the job that replaced this one. When four reviews reroute on the same tick, each original still points at exactly its own successor.
- **`recorded` vs `none-observed`.** `recorded` means at least one `wait` decision was stored for this job or the job it failed over from. `first_wait` is the first wait recorded, and `last_wait` is the newest. A successor shows its original's waits. `none-observed` means no wait was stored. It does not mean the job never waited.
- **A wait detail.** `wait source=<category> <harness>=<category> ...` names the requested harness's category first, then each alternative in pool order. Harness names are `claude`, `codex`, `cursor` and `gemini`. A category is one of `quota-or-account-limit`, `placement-capacity`, `routing-exclusion`, `writer-independence`, `available`, `chosen` or `unknown`. Any stored detail outside that grammar reads `"unknown"`, and its time is kept.
- **`source_check` and `eligible_at`.** `eligible-observed` means a failover check found this job's requested harness placeable at `eligible_at`, and a later check recorded a wait or reroute for the same job or the job it failed over from. Only the newest such check before each decision is kept, as one `eligible source=available` row under `QUEUE_DECISION_CHANGES`. `none-observed` with `eligible_at: null` means no such row was stored. It does not mean the harness was never placeable. A stored `eligible` detail outside that exact text reads `"unknown"`, and its time is kept. Eligibility never shows a pickup, an idle worker or a skipped poll: it says only that the dispatcher's own placement check passed then.
- **`reroute_basis`** says whether fresh quota numbers stood behind the harness a failover chose for this job or the job it failed over from. The dispatcher records it on the reroute row as `basis=<token>`, from the same account loads that let it place the chosen harness:
  - `fresh-headroom`: every account placement would offer on that harness had a fresh headroom number, above 0 and at or above the configured `headroom_floor` (default 0).
  - `no-fresh-reading`: none of them had one, for example because every reading had expired or none was ever taken.
  - `mixed`: some had one and some did not.
  - `unknown`: the reroute row stored no basis, or a basis outside that grammar, or the dispatcher could not tell which accounts it would offer.

  `null` means nothing in the chain failed over.

  Changes to `headroom_floor` in `machines.yml` reach placement and dispatch through the shared live settings row (`account_live` in `lib/live_settings.py`) without restarting waiters or the poller. Raising the floor takes effect on the next placement check as the highest floor across all recorded sources; lowering it takes effect once the poller adopts the updated `machines.yml`.
- **`null` is never `0`.** `picked_up_at` and `wait_seconds` are `null` when trace cannot see a pickup. `wait_seconds` runs from the origin's `enqueued_at` to this job's pickup.
- **`disposition`** is the job state, or `rerouted` when a failover cancelled the job.
- **`moves`** lists each in-place move of this job or a job in its failover chain, oldest first: `{"at", "moved_from", "moved_to", "reason"}`. Ticket processing moves a queued job without cancelling it, so the job keeps its id, attempt and `enqueued_at`, and `wait_seconds` still runs from the first enqueue. A failover instead cancels the job and queues a successor, which shows as `disposition: "rerouted"` and a `successor_row`, not as a move. `reason` is the category the dispatcher decided on when the job moved:
  - `routing-exclusion`: live routing settings removed the old harness from the role's shares or pool, or the dispatcher refused it.
  - `quota-or-account-limit`: the old harness was signed out, every account was held, or its lane was usage-limited.
  - `unknown`: the move was recorded before the dispatcher stored a reason.

  A stored move outside that grammar reads `moved_from` and `moved_to` as `null` and `reason` as `"unknown"`, and its time is kept.

The `queue` object holds only harness names, category tokens, store timestamps, durations, row indices and job states. It holds no job, comment, account or device ids, no machine or OS user names, and no provider message, request body or credential. [`test_queue_wait_output_holds_no_identifiers_or_raw_text`](../../tests/test_trace.py) puts sentinels in each of those places and checks that none of them appears.

## Facts trace cannot recover

Trace cannot show these facts for an earlier wait. Most were never stored. Facts 6 and 9 are the exception: the store keeps the raw data for a while, and trace leaves it out on purpose because it names an account or a device, or holds provider text.

1. **A wait from before decisions were recorded, or one no reconcile observed.** Both read `none-observed`. In the example, a legacy reroute looks the same as an immediate one.
2. **Observation times between the first change and the newest one.** An unchanged wait updates the single `queue-decision-last` row in place, so the reconciles in between leave no times.
3. **Distinct waits after the first eight changes** (`QUEUE_DECISION_CHANGES`). Only the newest survives, in `queue-decision-last`.
4. **A decision whose write failed.** Only `queue-decision unavailable: <ExceptionType>` remains.
5. **Per-account, per-device and headroom values behind a category.** These were never stored, and a capacity check run now cannot explain an earlier wait.
6. **A pickup after the live device slot is released, or a claim outside the device pool.** Trace reads only the live slot, so `picked_up_at` and `wait_seconds` are `null`. `account_placements` keeps the account, device and `placed_at` until a later pool claim prunes it after the balance window (`BALANCE_WINDOW_SECONDS`, six hours). Trace does not read that row because it names the account and the device.
7. **Time to pickup after a requeue or a release before pickup.** A requeue or poller release writes a `requeued-*` or `released-*` event. Trace then keeps `enqueued_at` but shows `wait_seconds` as `null`. `SQLiteJobQueue.release` writes no event and keeps the job's queue-wait clock. Trace shows the latest pickup, and `wait_seconds` runs from `enqueued_at` through the released claim. The earlier pickup leaves no record.
8. **The origin of a broken, garbled or looping `failover_of` chain.** `origin_row` and `enqueued_at` are `null`.
9. **The original text of a detail outside the grammar.** It stays in `job_events.detail`, but trace shows `unknown`, so a raw provider message or credential never reaches its output.
10. **Which guard fact and which readings were behind a move's `quota-or-account-limit`.** The dispatcher stores only the category. It does not store whether the harness was signed out, held on an account or lane-limited, or what headroom it read, and a balance read now cannot explain an earlier move. A move from before the dispatcher stored a reason reads `unknown`, because the same move can follow a routing change or a hold.
11. **An eligible check that no decision followed, or whose record did not fit.** The dispatcher keeps the newest eligible check in memory and writes it only with the next recorded wait or reroute. A restart loses it, and a job that is claimed, cancelled or finished while eligible leaves no eligible row, nor does one moved in place to another harness before the decision. Once a wait pair no longer fits under `QUEUE_DECISION_CHANGES`, the check is dropped. Earlier eligible checks before the same decision leave no times.
12. **The quota numbers behind a reroute, and what the device pool did next.** `reroute_basis` is the dispatcher's snapshot when it chose the harness. It stores no headroom number, so with `headroom_floor: 0.05` a reading of exactly 5% and one of 4.9999%, which both show as 5%, differ only in whether the reroute happened. The device pool reads the loads again when it claims the successor and may pick another account, and a later usage reading or dashboard overwrites the numbers. A reroute from before the dispatcher recorded a basis reads `unknown`, and so does a move off a harness that live routing turned off when no candidate was placeable, because no quota check chose it. An in-place move has no basis.
