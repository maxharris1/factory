# Readiness for a manual QA provider trial

Can both providers independently run the same control? The
[readiness module](../../lib/qa_trial_readiness.py) compares evidence from
`claude-cloud` and `cursor-cloud` before the operator considers the
[manual trial](qa-provider-trial.md#check-host-readiness-before-opting-in).
Missing or unverified capability on either arm leaves the pair disabled.

## Bind the evidence to the work

Collect one `ArmReadinessReceipt` per assigned provider. Pass the receipts and
the current time (`now`) to `check_pair_readiness`. A mapping key must match
the receipt's provider. The [environment manifest](../../lib/qa_env_manifest.py)
must name that provider as its runner. A duplicate provider fails the check
even if both receipts agree. A receipt from the future or older than
`max_age_seconds` (one hour by default) also fails.

Both arms must agree on the revision (40 lowercase hex digits), fixture digest
(64 lowercase hex digits), control ID and case bundle hash, grading rules hash,
browser profile and signals, limits, boot, doctor and reset steps, and comparable
manifest fields. Each arm must show a healthy service and doctor, verified
reset and collected evidence with a verified manifest.

Require a complete manifest with parity and measured [capabilities](../../lib/qa_capabilities.py)
for app services, fixtures, datastore, browser and artifacts. The browser must
measure `console`, `requestfailed`, `response` and `weberror` and collect console
and network events. An untestable claim or a required probe listed in
`missing_optional` blocks the pair, even when both arms have the same gap.

## Check both origins

| Target | Receipt origin | Manifest origin | Successful report |
| --- | --- | --- | --- |
| `fixture` | `fixture` | `fixture` or `rehearsal` | `capable=true`, `live_qualified=false` |
| `live` (default) | `live` | `dispatched` | `capable=true`, `live_qualified=true` |

`demonstrate_arm_readiness` exercises a loopback service, the supplied browser
page, a disposable datastore and an evidence bundle. It returns a fixture
receipt with a rehearsal manifest. Use `target="fixture"` to evaluate this
demonstration. The default live check refuses both `origin` and
`env_manifest.origin` for each demonstrated arm. A local pass cannot establish
host readiness.

## Isolate the arms and blind the assignment

Give each arm its own workspace, datastore and evidence roots. No root may
equal or enclose a peer's root, including through a symlink. Within an arm the
workspace can contain the datastore and evidence directories. Keep those two
directories separate. Readiness checks the supplied environment and optional
queue database path for overlap with production state. The demonstration
claims a new evidence directory before writing fixtures. Pair validation checks
the recorded freshness flag because the directory now holds evidence.

Keep receipts, environment details, paths, peer results and expected answers
with the evaluator. Build each assignment with `blinded_arm_payload` and
deliver only the output of `assert_blinded_payload`. Supply private values
such as run IDs and answer keys in `forbidden_values` to both calls. The two
arms should receive identical task data, including grouped hashes, control,
browser requirements, limits and commands. A blinding violation raises
`ValueError` before delivery.

## Interpret the report

`render_readiness` emits aggregate JSON with provider labels. On success it
groups the revision and fixture digest with colons. On refusal both are
`null` and the report lists reasons rebuilt from known codes, fields and
providers. Share only the rendered output. The renderer rejects inconsistent
or unsafe reports.

Even a live-qualified `PairReadinessReport` grants no authority. The fields
`pair_enabled` and `launch_allowed` stay false, `gate_effect` stays `none` and
`default_launches` stays zero. Operator opt-in, approval and
[spend limits](qa-trial-limits.md) remain separate. In the
[readiness tests](../../tests/test_qa_trial_readiness.py),
`test_readiness_module_import_boundary` keeps dispatch, runner and policy
imports out of readiness. `test_no_production_code_grants_readiness_authority`
checks report construction and access to these fields.

## Closed refusal codes

| Code | Meaning |
| --- | --- |
| `missing_field` | A required value or receipt is absent. |
| `invalid_field` | A value has the wrong type, format or range, or a provider appears twice. |
| `stale_receipt` | The receipt exceeds the allowed age. |
| `field_mismatch` | The arms disagree on a shared value. |
| `unhealthy_check` | A required health or evidence check failed. |
| `capability_unverified` | A required capability or signal lacks a measurement. |
| `invalid_provider` | The provider is outside the pair or disagrees with its assignment. |
| `simulated_or_unknown_receipt` | A simulated or unknown origin cannot qualify for the target. |
| `shared_workspace` | A root overlaps a peer's workspace, datastore or evidence. |
| `production_destination` | A root points at production state. |
| `reused_evidence_root` | An evidence root lacks freshness or overlaps the peer's evidence root. |
| `unverified_reset` | A reset step or its verification failed. |
| `blinding_violation` | The arm payload fails the blinding checks. |

## Verify offline

Run from the repository root with the test dependencies installed. The
integrated test delivers both blinded assignments and renders the same pair
first for the fixture target and then for the live target. It uses a simulated
browser page and requires no hosted provider.

```sh
env -u ORCH_DB python -m pytest -q tests/test_qa_trial_readiness.py -k "render_readiness or authority or import_boundary or demonstrated_pair or doc_lists"
env -u ORCH_DB python scripts/check_invariants.py --check-prose
```
