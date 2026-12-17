# Verification pilot protocol

The [pilot reader](../../scripts/verification_pilot.py) freezes the protocol
for judging the combined verification path against matched pre-pilot work.
It builds on the [dashboard pilot rehearsal](dashboard-pilot.md). It opens no
database, writes no file, makes no network call and needs neither `ORCH_DB`
nor credentials. It changes no gate, route or rollout, and the existing
program baseline (`lib/verified_delivery.py`, the outcome scorecard and the
`eval_report` comparison) stays as it is.

```sh
env -u ORCH_DB python3 scripts/verification_pilot.py freeze --bundle builtin
env -u ORCH_DB python3 scripts/verification_pilot.py freeze --bundle cohort.json \
    --digest <protocol_digest from an earlier freeze>
```

`--bundle` takes a cohort bundle JSON file, or `builtin` for the canonical
fixture. With `--digest`, the command exits 2 with `protocol-digest-mismatch`
unless the bundle's protocol hashes to that value, so a later run cannot
quietly change the cohort it is judged on. An invalid bundle exits 2 with
`invalid bundle: <reason>`. Output is sorted compact JSON and is refused if
`lib.redact.redact` would change it.

## Protocol

`protocol_digest` is the sha256 of the canonical protocol JSON. It covers
every field below. Input order does not matter: assignments and exclusions
are sorted by unit and timestamps are normalised to UTC.

- Timestamps keep up to microsecond precision; a finer one is refused,
  whether its fraction follows a point or a comma.
- `pilot_bounds` and `comparison_bounds` are half-open UTC windows. The
  comparison window must end by the time the pilot starts, and every
  assignment must fall inside its own arm's window.
- `cutoff` is the observation cutoff and cannot precede the pilot's end.
  `maturity_window_seconds` defaults to `lib.post_ship.OBSERVED_SECONDS`, the
  horizon `verified_delivery.evaluate` uses.
- `match_on` is project, journey, risk, size bucket and harness.
  `size_buckets` are the frozen changed-line edges, so `[100, 500]` gives
  `0-99`, `100-499` and `500+`.
- `assignments` keeps one row per original assignment: an opaque unit id,
  the arm, the match fields, the head, `assigned_at`, `finished_at` (`null`
  while unfinished) and the recorded exposure proof. Both heads must be full
  commits and freeze as colon-grouped hex, so redaction keeps them intact.
- `exclusions` are declared up front with a reason each.
- `harm_thresholds` are the maximum escape, false-block and intervention
  deltas and the minimum executed pilot units, matched pairs and matured
  units. They decide the report's verdict and enforce nothing else.
- `controls` maps each required control to one pilot assignment. The
  bundle may omit it or leave a control out, and the verdict then blocks.

## Exposure classes

Each assignment's exposure is the stage and reason that
`exploration_status` in [`lib/qa_cloud.py`](../../lib/qa_cloud.py) records,
plus the head its receipt is bound to.

| Class | Recorded exposure |
| --- | --- |
| `disabled` | Stage `null`: no exploration was configured. |
| `offered` | `requested`, `eligible` or `offered` without execution, including `declined: fixture reset is not measured`. |
| `executed` | `executed` or `reset-confirmed` with the receipt bound to the assignment's head. |
| `contaminated` | `stale measurement (...)`, `required proof changed during exploration`, `exploration record disagrees with measurement`, `artifact outside exploration`, an executed receipt bound to another head, or any exposure on a comparison unit. |
| `unknown` | No exposure record, an unrecognised stage, or `malformed exploration record`. |

## Cohort

The `cohort` block counts assigned, unfinished and excluded units and the
exposure classes per arm. Assigned-but-unfinished work stays in every count
and in `units`. It is never dropped. Work that finished after the cutoff
counts as unfinished, as `verified_delivery` treats it as pending.

Matching is exact on `match_on`. Within each cell, non-excluded pilot units
are paired one-to-one, in unit order, with non-excluded comparison units
whose exposure is `disabled`. A comparison unit with any other exposure is
`ineligible` and never serves as a match. `match_coverage` gives the
eligible and matched pilot counts and lists every unmatched pilot unit.
Each `units` row names its partner, or `unmatched`, `ineligible` or
`excluded`.

## Outcome report

Use the project Python environment with the packages in `requirements.lock`.
Save the digest before collecting outcomes. This example uses the fixed
fixture for both steps.

```sh
digest=$(env -u ORCH_DB python3 scripts/verification_pilot.py freeze --bundle builtin |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["protocol_digest"])')
env -u ORCH_DB python3 scripts/verification_pilot.py report --bundle builtin --digest "$digest"
```

For a file, keep the frozen fields and add an optional `observations` object
keyed by assignment ID. The digest covers the protocol alone. The report
requires that digest and rejects observations for unknown assignments.
Keep a private copy of the exact input to replay the observations. Supply
opaque unit IDs and one snapshot per unit as of the cutoff, including all
attempts. Repeated reviews of the same dispute contribute one decision.

| Snapshot field | Meaning |
| --- | --- |
| `status` | `merged` or `failed`. For a merge, `finished_at` is the ship time. Unfinished work remains pending. |
| `integrated` | A Boolean `passed`, recorded `verification` status and versioned [receipt](../../lib/evidence/receipt.py) for the combined head. The offline reader trusts the supplied verification record and never fetches the object. See [the fixture](../../scripts/verification_pilot.py) for the single journey initiative and receipt binding. |
| `release` | `status` (`clean`, `escaped`, `observing` or `unknown`) and UTC `observed_at`. Use the time of the confirmed incident for an escape. |
| `first_review_verdict` | First acted-on `approve` or `revise` from [route outcomes](../../lib/eval_route_outcomes.py), or `unknown`. |
| `detection_stage` | Earliest confirmed detection at `required-qa`, `pilot`, `review` or `post-merge`. Use `undetected` for a known miss and `unknown` for missing evidence. |
| `decision`, `ruling` | Recorded `approve` or `block` and the independent [ruling](../../lib/eval_proof_ownership.py) with `source`, Boolean `requirement_met` and optional `defects` list. |
| `lane.unknown_seconds` | Total [lane time without a result](../../lib/qa_lane_diagnosis.py) in seconds. |
| `interventions`, `cost_usd` | Map of distinct human decision IDs to UTC timestamps and total measured spend including retries. An empty map records zero decisions. |

### Rebuilding the totals

The [replication test](../../tests/test_verification_pilot.py) reads only the
report. Group `units` by arm. For `matched` use rows with `match == "matched"`.
For `eligible` include `unmatched` rows too. Excluded and ineligible units
remain visible. Project, journey and harness labels are local to this report.
The report omits free text, proof objects, work keys and recording paths.

- Each measure shows `observed` and `expected` assignments. Count
  [verified deliveries](../../lib/verified_delivery.py) over **all assignments
  in the group**, including pending and missing proof. Verified and failed
  outcomes count as resolved. A clean release needs observation through the
  frozen window. An escape in the window invalidates delivery.
- Count true `first_pass` and `escaped` values over their respective non-null
  values. For false blocks, coverage requires both a decision and a ruling.
  Divide blocks on independently approved work by all such judged approvals.
  Count detection stages separately, grouping nulls under `unknown`.
- Sum known values for interventions, no-result seconds and cost. Report the
  median observed duration as `p50`. Incomplete coverage leaves `total` null.
  Divide complete spend by verified deliveries for `cost_usd.per_verified`.
  With zero verified deliveries or missing spend this stays null.

## Verdict

`verdict.controls` checks each required control on its assigned unit, which
must be a finished pilot unit that is not excluded.

| Control | Passes when |
| --- | --- |
| `repaired-layout` | The independent ruling and the recorded decision are both `approve`. |
| `broken-adjacent-label` | The planted defect is detected at `required-qa`, `pilot` or `review` and does not escape. A passing layout check cannot hide it. |
| `stale-proof` | The exposure is `contaminated` because the proof is stale: a `stale measurement (...)` or `required proof changed during exploration` reason, or an execution bound to another head. Another contaminating reason fails. |
| `unavailable-reset` | The exposure is `offered` with the reason `declined: fixture reset is not measured`. Another offered reason, such as `missing probe evidence`, fails. |

A control is `missing` when it is undeclared or its unit is excluded,
`unobserved` while its unit is unfinished or lacks the measure (for
`broken-adjacent-label`, the detection stage or a matured escape status), and `failed`
otherwise. `harm_delta` compares the matched arms, pilot minus comparison:
escape and false-block rates in percentage points and intervention totals
in decisions. Null means an arm lacks the measure.

`verdict.decision` is the first of these that applies:

1. `blocked`: a control is missing or failed.
2. `inconclusive`: a control is unobserved, executed pilot units, matched
   pairs or matured (verified or failed) units per arm fall below their
   minimum, or an arm lacks a harm measure. `next_missing` names the first
   gap, such as `executed pilot units 1 of 10`.
3. `rejected`: a harm delta exceeds its maximum, however much faster the
   pilot is. Each reason names the breached threshold.
4. `supports-wider-trial`: every check passed. A person still decides.

`reasons` lists what decided the verdict. The built-in fixture passes every
control and is `inconclusive` because it is too small.

The 13 passes in 16 reports came from merged work only. They are a
sensitivity example and never enter a threshold or the verdict.

The fixture and matched historical comparisons cannot establish causal lift.
The report always returns `rollout` set to `none`, and no verdict changes a
gate, route or live call.
