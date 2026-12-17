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
    "control": "claude",
    "treatments": ["cursor", "gemini"],
    "target_shares": {"cursor": 0.4, "claude": 0.3, "gemini": 0.3},
    "max_share_drift": 0.05,
    "family_alpha": 0.05,
    "power": 0.8,
    "min_useful_effect": 0.1,
    "baseline_correct_rate": 0.8,
    "icc": 0.0,
    "mean_cluster_size": 1.0,
    "primary_outcome": "verified_correct",
    "secondary_outcomes": [
      "clean_false_findings",
      "correctness",
      "cost_per_correct_eligible",
      "detection",
      "first_return",
      "time_to_verified_resolution"
    ],
    "ticket_budget_per_arm": 356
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
from **every** serving profile, including fallbacks and retries.

Record each attempt's UTC `created_at` in strictly increasing order. A retry
can start at or after the preceding `returned_at`. The evaluator rejects tied
starts and timestamps that run backwards, even across untimed attempts.
It never sorts attempts or moves a grade. If a timeout precedes a graded
return, the ticket still contributes one assignment, zero first returns and
the cost of both attempts. For a newest-first export, recover the order from
the source and omit any grade you cannot link to the first attempt.

When times are missing, leave them absent or `null`. Descriptive counts use
the supplied order. Never infer a start from a later return, resolution or
another ticket. Ticket rows themselves can appear in any order.

For self-grade checks, `Ticket.independent_grade` recognizes exact,
case-insensitive, trimmed matches between each arm's short name and its
canonical cloud runner alias from [`canonical_provider`](../../lib/qa_mixed_policy.py):

- `claude` ↔ `claude-cloud`
- `cursor` ↔ `cursor-cloud`
- `gemini` ↔ `gemini-cloud`

Arms represent runner platforms, so `cursor` (`cursor-cloud`) and `gemini`
(`gemini-cloud`) stay distinct: a Gemini model served inside Cursor belongs to
`cursor`, separate from the independent `gemini` runner. Rejecting an unblinded
or self-graded entry treats the ticket as ungraded without changing traffic
assignment, first return, raw verdict, exposure counts or metered attempt costs,
so missing-grade `confirmed`/`possible` bounds remain honest.

The exporter remains responsible for establishing blinding (`blinded: true`),
mapping any other grader spellings (such as bot or account handles, human
reviewer IDs, raw model IDs, or composite platform/model strings like
`cursor/gemini-4-neon`) to the canonical provider label when the grader belongs
to a serving provider, and enforcing any model-family separation policy beyond
runner-platform identity.

Only a returned `PASS` or `FAIL` served by the ticket's assigned arm can earn
verified credit for that arm. Fallbacks stay in the assigned arm's `first_return`
and `total_metered_cost` so assignment-based reliability and fallback spend remain
visible, but a fallback is never credited as a verified observation of its intended
model. The independent grade's `evidence_ok` records whether proof supports the
assessment. An independent evidence audit can also set `evidence_ok` on the attempt
before a grade exists. Either negative check rules out credit. Omit the grade or
use `null` while waiting for adjudication. Older cohorts with only dispositions
still count returns and spend.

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

## Frozen comparisons and unequal-traffic assumptions

Before collection starts, freeze the criteria JSON and save its SHA-256 digest
and prospective budget from the `budget` subcommand. The frozen criteria fix:

- **Two comparisons against Claude:** `control` (`claude`) compared separately
  against each treatment in `treatments` (`cursor`, `gemini`). Matched `control`
  stream tickets are reconciled and scored separately and never enter the live
  comparisons or share-drift checks.
- **Outcomes and error control:** `primary_outcome` (`verified_correct`, scored
  via `verified_yield`), `secondary_outcomes`, `min_useful_effect`, `power`,
  `baseline_correct_rate`, and `family_alpha` split Bonferroni across the two
  comparisons (`alpha = family_alpha / 2`).
- **Limiting-arm budget under unequal traffic:** `sample_budget()` reuses
  [`prospective_sample_budget`](../../lib/qa_provider_eval.py) at
  `alpha = family_alpha / 2` through a two-runner `AnalysisCriteria` carrier so
  one formula stays the source of truth while the pair API remains unchanged.
  Because live traffic is routed 40/30/30, the smallest arm share sets total
  live volume: `total_tickets = ceil(tickets_per_arm / min(target_shares))`.
  A frozen `ticket_budget_per_arm` cannot sit below the prospective per-arm
  requirement.
- **Ticket clustering:** Each independent ticket is one cluster in `score_arm()`,
  and `icc` with `mean_cluster_size` enters the prospective design effect
  `1 + (mean_cluster_size - 1) * icc`. Repeat attempts add attempts and cost on
  the same ticket and never add independent tickets.
- **Intent-to-treat (ITT) denominators and fallbacks:** Every live rate keeps
  the assigned arm as its denominator through timeouts and fallbacks. Fallbacks
  preserve assignment-based `first_return` and metered cost and never earn verified
  credit for their intended model.
- **Policy yield versus provider quality:** `live.arms.<arm>` reports what assigning
  traffic to an arm produced: every assignment, outcome, fallback, repeat, first
  return and metered cost, including missed assignments. Those `score` rates and
  `verified_yield` describe policy yield. A verdict about the provider itself needs
  the provider to have run, so each comparison also carries
  `comparisons.<treatment>.exposure.<arm>`:

  | Field | Counts |
  | --- | --- |
  | `assigned` | Live tickets assigned to the arm |
  | `intended_service` | Tickets whose first attempt the assigned arm accepted, ending `returned` or `timeout` |
  | `usable_evidence` | Intended first returns with a verdict and audited valid proof (attempt audit or independent grade) |
  | `unknown_evidence` | Intended first returns with no verdict or no audit of their proof |
  | `invalid_evidence` | Intended first returns whose proof an audit or independent grade rejected |

  A bare assignment, no-run, launch failure, cancellation, setup fault or fallback
  on the first attempt is not intended service. An accepted timeout is service and
  stays a reliability failure in both yield bounds, as does audited-invalid proof
  and a verdict that contradicts known truth.
- **Inconclusive gates:** `decide()` evaluates each comparison with Bonferroni-adjusted
  cluster-robust intervals at `family_alpha / 2` and marks a comparison `inconclusive`
  (setting the report conclusion to `insufficient-evidence`) whenever any of these hold:
  - `criteria-mismatch`: `--frozen-digest` does not match the cohort's criteria digest.
  - `criteria-after-collection`: `frozen_at` is at or after the earliest live timestamp.
  - `incomplete-timing` blocks both comparisons if any live assignment has
    no attempts or any live attempt lacks `created_at`. Every first assignment
    must start strictly after the freeze, and each retry needs a start to
    establish order. Return and resolution times are optional. Matched
    controls supply no timing evidence for live traffic.
  - `under-budget`: either arm has fewer `intended_service` tickets than
    `tickets_per_arm`.
  - `drifted`: any live arm exceeds `max_share_drift`.
  - `incomplete`: either compared arm has `active` or `missing-observation` tickets.
  - `unverified`: confirmed and possible yield bounds disagree on the verdict
    (counting pending unaudited intended-arm returns, including returns without a
    verdict, as possible wins in `decide()`), or returns were never independently
    audited or graded.
  - `unexposed`: counting every assignment without intended service as a possible
    win can flip the verdict. `provider-swap` joins it when either arm has fallbacks.
  - `imprecise`: the Bonferroni difference interval still straddles `±min_useful_effect`.

  A comparison is decisive only when the confirmed bounds and every completion of
  the unknowns (unaudited returns and unserved assignments as wins, against the
  confirmed losses) give the same verdict, so resolving the uncertainty either way
  cannot flip it.
- **Relabeling invariance:** Arms, transitions, limiting arms and comparisons are
  keyed and ordered canonically by arm label, so permuting arm labels only permutes
  the report.

## Joint assignment coverage is a forecast

`tickets_per_arm` and `total_tickets` stay the frozen budget. The nominal
`total_tickets` is sized so the limiting arm *expects* its minimum, which does
not guarantee that every arm reaches it. The chance can be low (about 19% for
40/30/30 below) or moderate (about 65% for 45/45/10 with one ticket per arm and
ten tickets), and it is never certain. The `budget` subcommand therefore adds
`assignment_coverage`. It holds the chance that all three live arms reach
`tickets_per_arm` assignments, and you can ask for the volume that reaches a
stated chance with `--coverage-target`.

- **Conditional on stated assumptions.** `assumptions` lists them: each live
  ticket is assigned once and independently at the frozen `target_shares`,
  every assignment counts toward its arm, and the live volume is fixed in
  advance. `target_shares` lists all three input shares. Routing that is not
  independent, drift, unserved or ungraded tickets all change the real chance.
- **Exact under those assumptions.** `method` is `exact-multinomial`: a sum
  over the multinomial distribution, with no sampling or normal approximation.
  `total_tickets_for_coverage_target` is the smallest volume whose coverage
  reaches the target, using a binary search, because coverage never falls as
  volume grows. The search computes coverage in floating point and settles
  any comparison within `CLOSE_CALL_MARGIN` (1e-7) of the target in exact
  rational arithmetic, reading each share and the target as their decimal
  values. If a close call falls above `MAX_EXACT_VERIFIED_TICKETS` (5,000)
  live tickets, the minimum is `null` and `unavailable` is
  `close-call-beyond-exact-verification-limit`. Above `MAX_ENUMERATED_TICKETS`
  (50,000) live tickets, the estimate is `null` and `unavailable` is
  `beyond-exact-enumeration-limit`. Neither is replaced by an approximation or
  an unsupported minimum.
- **Not power, service, grading or authorization.** `distinct_from` names
  them. Coverage is only the chance that the *assignments* arrive. Power is a
  separate question that assumes the sample was reached. Service and grading
  determine whether an assignment becomes usable evidence. A forecast does not
  authorize spending or more traffic.

With 40/30/30, `tickets_per_arm = 356` and the nominal 1,187 tickets, the
coverage is about 19.33%. The first volume with at least 95% coverage is
1,292. Coverage is computed per share, so it is the same whichever arm holds
which share.

Realized assignments take precedence over the forecast. Once tickets are
assigned, the `report` subcommand counts what actually happened. Each live
ticket counts once in its assigned arm, however many retries it had. Matched
`control` tickets never count toward live shares or minimums. The
`under-budget`, `drifted`, `incomplete`, `unverified` and `unexposed` gates
keep a comparison `inconclusive` when the actual evidence falls short.
Neither the forecast nor extra tickets change those gates. The coverage target
is not part of the criteria, so it leaves the criteria digest and the frozen
budget unchanged. `report` never reads it. Extra tickets in other arms
cannot make up for an arm below `tickets_per_arm`. Extending a frozen trial
after looking at outcomes is a new set of criteria with a new digest, not a
change that a forecast can authorize.

## Commands

```sh
python3 scripts/qa_three_arm_eval.py budget --synthetic --format json
python3 scripts/qa_three_arm_eval.py budget --criteria criteria.json --format json
python3 scripts/qa_three_arm_eval.py budget --synthetic --coverage-target 0.95 --format json
python3 scripts/qa_three_arm_eval.py report --synthetic --format json
python3 scripts/qa_three_arm_eval.py report --cohort cohort.json --frozen-digest <digest> --format json
```

`--synthetic` uses `synthetic_cohort()`: 100 live tickets assigned 40/30/30
plus one matched control per arm. It includes a fallback, a timeout, a
retried ticket and one ticket in each fault bucket. Each live arm also has
one audited verdict awaiting a grade, so `report --synthetic` concludes
`insufficient-evidence`. Neither subcommand opens the live database.
