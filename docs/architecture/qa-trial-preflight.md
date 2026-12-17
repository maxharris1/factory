# Offline canary preflight for a QA provider trial

Can the proposed hosted canary stop safely? Run the
[preflight command](../../scripts/qa_trial_preflight.py) before you commit to
the [manual trial](qa-provider-trial.md). It combines the
[readiness check](qa-trial-readiness.md) and the
[budget and stop limits](qa-trial-limits.md) with the frozen clean control and
prints one redacted JSON assessment. It never contacts a provider, opens
`ORCH_DB` or writes a file, ledger, tracker or routing state.

## Run it

```sh
python3 scripts/qa_trial_preflight.py --evidence FILE
```

Run it in the queue's environment and keep `ORCH_DB` set when the queue uses
a custom path, so that path is still checked.

Without `--evidence` the command reports `no-go` and lists every input as
unknown. `--evidence` is its only option. It has no flag that opts in,
approves spend or confirms a meter, so the command cannot produce an operator
decision on its own. An unknown option exits `2` with a fixed usage line that
does not echo the arguments.

The command reads the environment only to find production state. An arm root
under `ORCH_STATE_DIR`, or beside `ORCH_DB` when it is set, is refused. The
command never opens the queue database.

## Evidence file

The file is one JSON object. Every key is optional, and a missing key becomes
an input unknown.

| Key | Content | Written by |
| --- | --- | --- |
| `receipts` | One live `ArmReadinessReceipt` per provider, keyed `claude-cloud` and `cursor-cloud` | The host readiness run |
| `target` | `revision` and `manifest_digest` of the proposed canary | Operator |
| `opt_in` | The target and `enabled` | Operator |
| `approval` | The target, `approved`, `provider_caps` and `total_cap` | Operator |
| `meter` | `available` and `trustworthy` | Operator |
| `stop_capability` | `confirmed_providers` | Operator |

Each decision comes from the operator. The command only reads them. An
unreadable file, invalid JSON, including `NaN` or `Infinity`, or a value that
is not an object, including `null`, counts as `evidence-invalid:evidence`.
The assessment never prints the path or the content.

## Decision

The assessment is `go` only when all of these hold:

- both receipts are live and the pair is `live_qualified`;
- each receipt uses the `clean-dashboard` control and the target revision;
- the target's manifest digest matches the frozen manifest;
- the [limits preflight](qa-trial-limits.md#before-launch) passes;
- the ledger can reserve both full provider caps within the approved total;
- no input is unknown.

Anything else is `no-go`. The command exits `0` for `go` and `1` for `no-go`.
If the rendered assessment would leak a credential, private path or ungrouped
hex value, it prints `unsafe canary assessment` to stderr and exits `2`.

### Reasons

| Reason | Meaning |
| --- | --- |
| `readiness-not-qualified` | The pair is not capable or not live-qualified. The `readiness` field holds the refusals. |
| `manifest-digest-not-frozen` | The target digest differs from the frozen manifest, or the manifest is missing. |
| `control-not-frozen-clean` | A receipt uses a control other than `clean-dashboard`. |
| `receipt-revision-mismatch` | A receipt's revision differs from the target. |
| `total-cap-exceeded` | The two provider caps add up to more than the approved total. |
| `amount-invalid` | The ledger cannot calculate the combined reservation exactly. |
| `evidence-invalid:<field>` | The named field, `evidence` or `env` is malformed. Its value is not shown. |

The limits preflight reasons, such as `opt-in-missing` or `meter-untrustworthy`,
appear both in `reasons` and in `preflight_reasons`.

### Unknowns

`input_unknowns` lists missing inputs: `evidence`, `receipt:claude-cloud`,
`receipt:cursor-cloud`, `target`, `opt-in`, `approval`, `meter` and
`stop-capability`.

`residual_unknowns` lists facts that no offline check can settle, even after a
`go`: `measured-spend`, `hosted-stop-confirmation`, `hosted-capability`,
`meter-reading-live` and `case-bundle-provenance`.

## Launch (fakes only)

The [pair tests](../../tests/test_qa_trial_preflight.py) rehearse clean case
`01` with fake providers, a fake meter and a temporary ledger. The CLI never
launches. Only library callers can supply a launcher.

1. Choose a private `ledger_dir` for the trial. Pass it to `prepare` with the
   evidence, time, environment and any values the grader must keep private.
   Preparation requires a `go` and builds blinded work from each receipt.
   Different canonical JSON bytes raise `payload-mismatch`.
2. Pass the prepared pair and the same inputs to `launch_pair` with the
   current time. A change to either receipt, the target, any operator decision,
   the forbidden values, the prepared work or the ledger path returns `binding-replaced`
   before the ledger opens. The function checks readiness again. It returns
   `ledger-not-isolated` if the ledger overlaps production state or either
   arm's workspace, datastore or evidence directory.
3. Each fake gets its own copy of the same blinded work. The arms run in
   sequence. The [ledger](qa-trial-limits.md) reserves the provider's full
   cap before each attempt, first for `claude-cloud`. It reserves for
   `cursor-cloud` only after the first arm returns.

A refusal before the ledger opens, such as `binding-replaced` or
`total-cap-exceeded`, reports both arms `not_launched` with the refusal
reasons. The result's `ledger` is then empty and no ledger directory is
created.

## Faults and stops

The caller supplies one fake provider that launches, observes, stops and
confirms each arm, an operator control, a clock and a sleep. The function
polls each started arm every 30 seconds until the arm reaches a terminal
state. Each poll reads the operator control and observes the arm. The
injected clock measures elapsed time. Supply both byte counts for
`running` and `returned`. An explicit zero is a measurement.

If either size is absent, the controller stops the pair without checking
byte limits. After 1800 seconds, `timeout` takes precedence. At or before
1800 seconds, the controller keeps a refusal or bad evidence and reports
`missing_data` for a running or returned arm.

The result lists one disposition per arm in `dispositions`.

| Outcome | Cause | Ledger stop reason |
| --- | --- | --- |
| `returned` | The arm finished within its limits. | none |
| `refused` | The provider refused the work within the timeout, even if sizes are absent. | `operator_cancelled` |
| `bad_evidence` | The provider returned ungradable evidence within the timeout, even if sizes are absent. | `operator_cancelled` |
| `timeout` | The arm ran longer than the timeout. | `timeout_exceeded` |
| `stopped` | The operator stopped the arm, its result or bundle passed a cap, or the ledger stopped during launch. | `operator_cancelled` or the limit's reason |
| `collection_fault` | The observation raised, named an unknown state (`observation-failed`) or held a malformed size (`observation-invalid:<field>`). | `operator_cancelled` |
| `missing_data` | A `running` or `returned` observation within the timeout omitted a size or supplied `None`. Each missing size gets an `observation-missing:<field>` reason. | `operator_cancelled` |
| `failed_start` | The launch raised or returned no arm ID. | `operator_cancelled` |
| `not_launched` | The arm was never attempted. `pair-stopped` means an earlier arm ended the pair. | none |

For a refusal, bad evidence, a collection fault or missing data, the
ledger records `operator_cancelled`, which means that the
preflight controller cancelled. The outcome carries the true cause. An
operator control that raises or answers anything other than `False` counts
as a stop. The function reads the control again before it accepts a
`returned` arm and before it launches the second arm. A stop read with a
return makes that arm `stopped`. A stop read between arms leaves the second
arm `not_launched` with `operator_cancelled`.

Unless both arms return, the pair ends with a durable ledger stop. The
ledger sends the stop to every started arm, including an arm that already
returned, because the ledger records no completion. A refusal of the second
reservation also stops the pair. The function then asks the provider once to
confirm that each started arm has stopped. `stop_confirmed` is `true` when
the ledger durably recorded that confirmation in this pass, `false` when it
did not and empty when the arm never started or no stop was needed. A
`timeout` or limit stop keeps its reason even when the ledger could not
write the stop.

`ledger` holds the ledger's redacted summary. Its
`stop_confirmation_reasons` lists the confirmation pass's error codes, such
as `ledger-write-failed`. Its `escalation_required` is `true` when any stop
stays unconfirmed, a stop or confirmation could not be written or the
ledger's integrity is uncertain. An operator must then confirm the hosted
arms by hand.

## Report and replay

`faults` counts arm outcomes for this call only. Each arm contributes at
most once, to `failed_start`, `refused`, `bad_evidence`, `timeout`,
`collection_fault` or `missing_data`. All six counts appear even when zero.
An operator stop or a refusal before launch adds no provider fault.

`timing` gives elapsed seconds from the start of monitoring to each arm's
last observation on the injected clock. An immediate observation can take
zero seconds. An arm with no observation has `unknown` timing.

Keep the ledger intact across calls. A clean pair consumes both attempts
without requesting a stop. Replaying it hits `provider-limit-reached`.
After a stop the ledger refuses reservations with `trial-stopped`.
Changing the absolute path or redirecting it to another directory gives
`binding-replaced` before the ledger opens. In each case both arms are
`not_launched`, all fault counts are zero and both timings are `unknown`.
The result always has `launch_authority` set to `none`. Neither a synthetic
return nor a single clean pair can establish a routing preference.

## Authority

`launch_permission` is always `none`. A `go` grants no permission to launch,
spend or change a gate. The embedded readiness report keeps the pair disabled.
Hosted activation is a separate operator decision, made after the
instrumentation has been verified.
