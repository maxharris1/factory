# Check one personal Cursor Cloud run

The [checker](../scripts/qa_cursor_subscription.py) reads redacted JSON on stdin.
It cannot launch work, verify the origin of receipts or authorize a route change.

## One run, only with separate authorization

1. Freeze a reviewed commit in an isolated disposable repository with an existing
   GitHub connection. Record the full SHA. Keep prompts, assignments, logs,
   identifiers, screenshots and archives off GitHub, including PRs and comments.
2. Use the existing personal sign-in. Match the account and normal subscription
   in billing and the private automation. On teams select **Run as Me**.
   Confirm an enforced stop at included usage for this model and cloud runs,
   covering on-demand charges, paid credits and top-ups. Reopen the effective
   settings and retain proof. A balance, alert or soft limit is insufficient.
3. While inactive, keep one native GitHub **Push to branch** trigger scoped to
   the disposable branch outside a PR. Disable overlapping automations, schedules,
   retries and publishing tools. Locate the active run's stop control. Confirm
   access to execution history, final itemized usage and private evidence export.
4. Run `python3 scripts/qa_cursor_subscription.py select < "$private/plan.json"`.
   Pick the exact Grok variant at the returned one-based rank in the automation's
   model picker. Save and recheck the pin, identity and spend block.
   **If any control or evidence source is unavailable, stop before activation
   and record the missing control privately.** Never substitute Auto or a new key.
5. In the private instructions require the checkout SHA to match before running
   the [browser command](#hosted-control). Activate, push the frozen revision once
   and disable the trigger immediately on delivery. Watch for repeats. On a
   mismatch, duplicate or timeout, open each active agent run, choose stop or
   cancel, and confirm terminal cancellation in history. Escalate an unconfirmed
   stop to the operator. Disabling future triggers leaves active work to check.
6. Reconcile one completed run with its final usage using
   `python3 scripts/qa_cursor_subscription.py audit < "$private/audit.json"`.
   Leave the automation disabled. Missing proof blocks the pilot. Never retry
   to fill a gap.

See the [automation guide](https://docs.grok.com/build/agents-window/cloud-agent/automations)
for triggers, identity and model selection. Verify controls on the actual account.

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

## Redacted inputs

Keep the originals and the mapping outside Git. Use distinct, stable 16-character
lowercase hex pseudonyms for account, run and environment. Use lowercase hex
for the 40-character head and 64-character archive digest. Record Unix seconds
as integers. The checker uses the [trial freshness window](../lib/qa_trial_readiness.py)
of one hour, rejects future times and requires snapshot ≤ start ≤ receipts.
Keep the original timestamps even if settlement is late.

For `plan.json`, freeze the intended `account`, `head` and a strongest-first
`ranking` of 1–16 distinct exact IDs approved for that subscription. Use the
full lowercase `grok-` variant ID, including any distinguishing suffix. If
settings cannot be identified uniquely, exclude the choice. The picker
snapshot must cover the ranking. Mark absent variants unavailable.

```json
{
  "account": "aaaaaaaaaaaaaaaa", "head": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "ranking": ["grok-2-example", "grok-10-example"],
  "snapshot": {
    "account": "aaaaaaaaaaaaaaaa", "observed_at": 1800000000,
    "personal": true, "overage_blocked": true,
    "options": [
      {"model": "grok-2-example", "kind": "pin", "available": true, "included": false},
      {"model": "grok-10-example", "kind": "pin", "available": true, "included": true}
    ]
  }
}
```

These names and times are synthetic. Only a confirmed exact option gets
`kind: pin`. Mark aliases and unknowns accordingly. Record explicit inclusion
for this cloud use. The example selects `rank-2` at the snapshot time.

For `audit.json`, extend the unchanged plan with these objects. Copy each
binding from the corresponding observation. Never infer a missing binding
from the plan. See the [executable fixture](../tests/test_qa_cursor_subscription.py)
for a complete example.

| Object | Fields and source |
| --- | --- |
| `run` | Hosted history supplies `run_id`, `account`, checked-out `head`, `environment`, `started_at`, `platform` (`cursor-cloud`), `personal` and `completed` (true), saved `selected` ID and total delivery `count` (1). |
| `serving` | Include `run_id`, `account`, `head`, `recorded_at`, `environment`, `source` (`execution`), `complete` (true) and `models`, the complete list of actually served IDs. A request, agent assertion or partial history cannot supply this receipt. |
| `billing` | Include `run_id`, `account`, `head`, `recorded_at`, `final` (true), `category` (`included`) and gross `paid_credit_debit` and `new_charges` in integer minimum units. Both must be zero without rounding or netting refunds. |
| `browser` | Hosted export supplies `run_id`, `account`, `head`, `recorded_at`, `environment`, `platform` (`cursor-cloud`) and `archive_sha256`. |
| `retained` | Retained copy supplies `run_id`, independently computed `archive_sha256` and the full `summary` JSON object. |

Exit 0 indicates a selection or a verified pilot for the requested command.
Exit 2 means blocked. The report exposes only rank and fixed categories.
Automatic cutover stays blocked. Optional `production` observations can mark
`duplicate_delivery`, `private_head_assignment`, `result_collection` or
`confirmed_cancellation` as `failed`. Other claims remain `unverified`.
A separate integration would have to prove deduplication, private delivery to
the exact head, reliable collection and confirmed shutdown.
