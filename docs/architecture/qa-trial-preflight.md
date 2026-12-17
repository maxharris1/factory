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

1. Call `prepare` with the evidence, time, environment and any values the
   grader must keep private. It requires a `go` and builds blinded work from
   each receipt. Different canonical JSON bytes raise `payload-mismatch`.
2. Pass the prepared pair and the same inputs to `launch_pair` with the
   current time. A change to either receipt, the target, any operator decision,
   the forbidden values or the prepared work returns `binding-replaced`
   before the ledger opens. The function checks readiness again. It returns
   `ledger-not-isolated` if the ledger overlaps production state or either
   arm's workspace, datastore or evidence directory.
3. Each fake gets its own copy of the same blinded work. The
   [ledger](qa-trial-limits.md) reserves the provider's full cap before each
   attempt, first for `claude-cloud`, then for `cursor-cloud`. A refusal or
   failed start ends the pair. The remaining arm reports `not-launched`.
   Reuse the same private ledger directory across calls to enforce one
   attempt per arm, with no retry, fallback or extra lane.

## Authority

`launch_permission` is always `none`. A `go` grants no permission to launch,
spend or change a gate. The embedded readiness report keeps the pair disabled.
Hosted activation is a separate operator decision, made after the
instrumentation has been verified.
