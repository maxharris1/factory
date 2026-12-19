# Check one personal Cursor Cloud run

The [checker](../scripts/qa_cursor_subscription.py) reads redacted JSON on stdin.
It cannot launch work, verify the origin of receipts or authorize a route change.

## Direct CLI run (primary), only with separate authorization

This path evaluates one direct cloud run using an existing personal sign-in.
No native automation, webhook, separate API key or additional spend is required.
The unified 2.0.25 CLI advertises `grok cloud send` with `-m`/`--model` and
`--format json`, plus `cloud list` and `cloud get`, and lacks a `cloud stop`
command. CLI availability alone establishes neither account coverage nor
cancellation.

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
   `grok cloud send -m <pin> --format json` using the exact approved Grok pin at
   the returned one-based rank, instructing the hosted run to verify
   `git rev-parse HEAD` equals the frozen SHA before running the
   [hosted control](#hosted-control). Do not transfer or continue an existing
   session, do not use any push or temporary-branch upload option (see the
   [cloud-send guide](https://docs.grok.com/build/features/cloud-send)), and
   never include private material, credentials, logs, identifiers, screenshots
   or archives in the message or on GitHub.
6. Because `grok cloud send` can return uncertain acceptance and the CLI has no
   `cloud stop` command, inspect `cloud list`/`cloud get` and the attended
   hosted stop control before taking any further action. Never retry or send a
   duplicate message. On a mismatch, duplicate or timeout, stop the active run
   from the attended remote control and confirm terminal cancellation in history.

Offline `audit` verification for `"transport": "direct-cli"` stays blocked until
receipts are bound to the direct-CLI transport (tracked in #7028); legacy
automation receipts cannot verify a direct run.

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

These names and times are synthetic. Only a confirmed exact option gets
`kind: pin`. Mark aliases and unknowns accordingly. Record explicit inclusion
for this cloud use. The example selects `rank-2` at the snapshot time with
`transport: direct-cli` and `phase: preflight`. Omitting `transport` (or
setting `"transport": "automation"` without `cli` or `checkout`) runs the
legacy automation preflight check.

| Object | Required fields and refusal categories |
| --- | --- |
| `cli` | Exact boolean keys: `api_key_override` (`false`, else `api-key-override`), `substitution_blocked` (`true`, else `substitution-risk`), `cloud_eligible` (`true`, else `cloud-ineligible`), `remote_stop_attended` (`true`, else `stop-unattended`). Unknown keys or missing `cli` return `invalid-input`. |
| `checkout` | Exact keys: `head` and `remote_head` (both equal to the frozen 40-char `head`), named `branch` (never empty, `HEAD` or `unknown`), `detached` (`false`), `published` (`true`), `dirty` (`false`) and `untracked` (`false`). Any dirty, unpushed, detached, wrong-revision, missing or unknown state returns `checkout-unsafe`; extra keys return `invalid-input`. |

For legacy automation `audit.json` (omitting `transport` or setting
`"transport": "automation"` without `cli` or `checkout`), extend the unchanged
automation plan with these objects. Direct CLI (`"transport": "direct-cli"`)
audits remain blocked until receipts are bound to the transport in #7028, so
legacy receipts cannot verify a direct run. Copy each binding from the
corresponding observation. Never infer a missing binding from the plan. See the
[executable fixture](../tests/test_qa_cursor_subscription.py) for a complete
example.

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
