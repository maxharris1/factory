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

Keep the source attached until every run it sent is reconciled. The plain worker
cannot read these receipts. It can move an open lane to another runner while the
personal run is still active, which duplicates the work. For a run whose agent ID
is already saved, it calls the metered API instead of the personal CLI.

1. Stop the trusted worker. Do not start the plain one.
2. Read the receipts in `lanes/` under the sender's `work_root`, without changing
   them. The `binding` names the lane. A `.pending` file overrides the `.json` file
   with the same name.
   - `"state": "launched"` has a saved agent ID. Go to step 4.
   - `"state": "submitting"` has none, because the reply was lost. Do step 3 first.
3. For each `submitting` receipt, find its lane in `qa_lanes`.
   - If the lane is `launching`, cancel its QA run before any restart. A restart
     first closes the lane as `launch-unresolved`, and a later cancellation skips
     it and leaves the remote run active. A reviewer's BLOCKED verdict cancels an
     open run when `qa.gate` is `block`. So does sending a held PR back for changes.
     `orch job cancel` refuses a running job.
   - If the lane is already closed or you cannot cancel its run, stop the remote run
     from the attended hosted control and confirm the end in its history.
4. Unset `ORCH_QA_GROK_CLI` and restart the same launcher with the same source and
   work roots. New launches stop. The worker adopts each open lane with a `launched`
   receipt. For a cancelled run with a `submitting` receipt, it looks up the remote
   run and stops it without sending again. That lookup needs the original opt-in, a
   fresh login record and an account that is signed in, not paused and under its
   limits. It retries until the job times out, then closes the lane as
   `launch-unresolved`. Use the attended control for that run.
5. Let the remaining runs finish or cancel them, and confirm each remote end. Never
   delete a receipt or resend its lane.
6. Return to plain `orch qa-worker` only when no receipt has an unconfirmed run.

The [worker tests](../tests/test_qa_grok_cli_worker.py) cover both cancellation
orders and an early return to the plain worker.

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
| `cli` | Exact boolean keys: `api_key_override` (`false`, else `api-key-override`), `substitution_blocked` (`true`, else `substitution-risk`), `cloud_eligible` (`true`, else `cloud-ineligible`), `remote_stop_attended` (`true`, else `stop-unattended`). Unknown keys or missing `cli` return `invalid-input`. |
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
