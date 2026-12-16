# Offline three-arm QA evaluation

[`scripts/qa_three_arm_eval.py`](../../scripts/qa_three_arm_eval.py) reconciles and scores
a frozen Cursor, Claude and Gemini QA cohort without opening the live database.
Arms are profile labels, not `QA_RUNNERS`, so the two-runner
[`AnalysisCriteria`](../../lib/qa_provider_eval.py) pair API stays unchanged.

## Shares are a traffic policy

The frozen `target_shares` (40% Cursor, 30% Claude, 30% Gemini) describe how
live traffic is routed. They are not a matched challenge set. Only `live`
tickets are compared with the target shares, and `max_share_drift` is the
largest gap allowed between a target share and the assigned share. The bound
is inclusive and is checked before `share_drift` is rounded for display. Matched
`control` tickets are reconciled separately and carry no target share.

## Accounting rules

- **Assignment is the denominator.** Each ticket counts once, in its assigned
  arm, whatever profile served it. A ticket with any attempt served by
  another profile, including an earlier attempt that timed out, adds one to
  the assigned arm's `fallbacks`, and a timeout keeps its ticket in the
  denominator.
- **Requested, assigned and served are tracked apart.** `transitions` counts
  each requested → assigned → served path. Served is the profile behind the
  last attempt that ran, and `null` when none ran. `served_attempts` counts
  every attempt each profile served, so a provider that served only an
  earlier attempt is still counted.
- **Retries are attempts, not tickets.** Every attempt after a ticket's first
  is a repeat attempt. Its cost counts toward the arm's `cost_usd` and
  `repeat_attempt_cost_usd`, and it never adds an independent ticket. A
  repeated ticket id is rejected.
- **Unknown spend stays unknown.** One attempt with `cost_usd: null` makes the
  arm's total `null`. It is never imputed.
- **Each outcome has its own bucket.** A ticket's outcome is its last attempt's
  disposition, or `no-run` when it has no attempts. The buckets are
  `no-run`, `returned`, `cancelled`, `active`, `launch-failed`, `setup-fault`,
  `timeout` and `missing-observation`, and they sum to the assigned tickets.

## Input shape

```json
{
  "criteria": {
    "frozen_at": "2026-12-01T00:00:00Z",
    "target_shares": {"cursor": 0.4, "claude": 0.3, "gemini": 0.3},
    "max_share_drift": 0.05
  },
  "tickets": [
    {
      "ticket": "cursor-01",
      "stream": "live",
      "requested": "gemini",
      "assigned": "cursor",
      "defect_present": true,
      "attempts": [{
        "served": "claude", "disposition": "returned", "cost_usd": 0.8,
        "created_at": "2026-12-02T00:00:00Z", "returned_at": "2026-12-02T00:01:00Z",
        "result": "FAIL", "evidence_ok": true
      }],
      "grade": {
        "graded_by": "auditor", "blinded": true, "correct": true,
        "evidence_ok": true, "detected": true, "false_findings": false,
        "resolved_at": "2026-12-02T00:03:00Z"
      }
    }
  ]
}
```

`stream` is `live` or `control`. `served` is an arm or `null`, and a
`returned` attempt must name one. The report includes the SHA-256 digest of
the criteria.

## Scoring each assigned arm

Read `live.arms.<arm>.score` and `control.arms.<arm>.score` separately.
Order attempts from first to last. The optional ticket grade judges the first
attempt only. It counts when the grader was blinded and `graded_by` differs
from **every** serving profile, including fallbacks and retries. Use the same
profile labels throughout. The exporter must establish blinding and identities.

Only a returned `PASS` or `FAIL` can earn credit. The independent grade's
`evidence_ok` records whether proof supports the assessment. An independent
evidence audit can also set `evidence_ok` on the attempt before a grade exists.
Either negative check rules out credit. Omit the grade or use `null` while
waiting for adjudication. Older cohorts with only dispositions still count
returns and spend.

Each rate includes its counts and the provider evaluator's 95% interval,
with one cluster per ticket. Empty denominators give a `null` rate.

| Metric | Numerator and denominator |
| --- | --- |
| `first_return` | First attempts marked `returned` / all assignments, including no-runs and timeouts |
| `pass_rate` | First PASS verdicts / first PASS or FAIL verdicts |
| `evidence_valid` | First verdicts with audited proof / first returns |
| `correctness` | Correct first verdicts with valid proof and no conflict with known truth / independently graded first verdicts |
| `detection` | Verified correct FAILs with `detected` true / assignments with `defect_present` true |
| `clean_false_findings` | First verdicts independently flagged for one or more false findings / assignments with `defect_present` false |
| `verified_yield` | Verified correct first verdicts / all assignments for `confirmed`. For `possible`, also count ungraded first verdicts with audited proof and no known error. |

An unknown defect status contributes to neither defect nor clean counts.
`time_to_verified_resolution` reports the count and interpolated p50 and p90
seconds from first `created_at` to the grader's `resolved_at` among verified
correct results with both UTC times. Missing times leave yield unchanged.

`total_metered_cost` sums USD across **every** attempt on assigned tickets.
Use `null` for absent or estimated charges. One such attempt sets `spend` to
`unknown` and both cost measures to `null`. Otherwise divide the total by
`verified_correct` for `cost_per_correct_eligible`. Zero verified results
leave that ratio `null`.

## Commands

```sh
python3 scripts/qa_three_arm_eval.py report --synthetic --format json
python3 scripts/qa_three_arm_eval.py report --cohort cohort.json --format json
```

`--synthetic` uses `synthetic_cohort()`: 100 live tickets assigned 40/30/30
plus one matched control per arm. It includes a fallback, a timeout, a
retried ticket and one ticket in each fault bucket. Each live arm also has
one audited verdict awaiting a grade.
