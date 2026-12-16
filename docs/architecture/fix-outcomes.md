# Review outcomes after a fix

How often does the next review explicitly request the same fix? Compare that
count with all linked rounds in each evidence category. Check how many returns
could be linked before interpreting the comparison.

## Run the frozen example

From the repository root with the dependencies in `requirements.lock` installed, run

```sh
python3 -m lib.eval_fix_outcomes
```

The command prints the JSON returned by
[`run_synthetic_example()`](../../lib/eval_fix_outcomes.py). It uses synthetic
handoffs, a fixed clock and an in-memory receipt. It reads no tracker or database.

At the example cutoff of `1970-01-01T00:00:10Z`, the report counts 11 returns
on 9 PRs. Seven rounds on 5 PRs have a matching review. The other four returns
include one of each exclusion below. `reconciled` checks both sums.

- The rounds across all code categories and `brief_only` add up to `eligible_returns`.
- `eligible_returns` plus `excluded_returns` equals the original count of
  `REVISE` verdicts, `total_returns`.

For example, the `absent` group has one explicit repeat in two rounds on a
single PR. In the verified group the reviewer reused a finding number for
a different problem. That round contributes to `other_return` and `reused_id`
and leaves `explicit_repeat` at zero.

## What enters the comparison

[`evaluate_fix_outcomes`](../../lib/eval_fix_outcomes.py) takes frozen
`HandoffRecord` values strictly before a UTC cutoff. Each eligible code review
`REVISE` starts a return. QA evidence checks are outside this population. Within
one project and PR, link the next builder ready to the next review matching
its head. Use the revision in those handoff headers, preferring the full SHA
when a prefix matches. A matching `REVISE` also starts the next observation.

| Exclusion | Example |
| --- | --- |
| `unmatched` | The review names a different revision. |
| `superseded` | Another ready replaces the first before review. |
| `ambiguous` | Two reviews compete for the same round and revision. |
| `right_censored` | The cutoff arrives while the PR awaits a ready or review. |

The [delta validator](../../lib/handoff_check.py) checks the ready against
the reviewed revision. Supply frozen verifier inputs keyed by project, PR
and ready comment ID. A posted pass and a reference to a declared receipt
can both exist without a verified result.

| Code category | Evidence on the ready |
| --- | --- |
| `absent` | No handoff delta. |
| `unusable` | A malformed delta or one with no fixes. |
| `present_without_verified_pass` | A usable delta with incomplete coverage, a failed check or stale proof. |
| `unknown` | An otherwise complete claim lacks inputs needed to verify it. |
| `verified_current_revision` | All blocking code findings have passing fixes with verified receipts for the reviewed revision. |

Brief-only returns have their own row. Mixed reviews stay in the code groups.
Each row gives counts over its own linked rounds. An approval, an explicit
repeat on a non-approval and any other return partition those rounds. A reused
blocking ID without an explicit repeat is a subset of other returns. A zero
denominator means there is no rate to compare.

Use `report.as_dict()` for aggregate JSON. The in-memory `report.links` retains
the original handoffs for local analysis. Keep those records and verifier
inputs private. The [frozen example tests](../../tests/test_eval_fix_outcomes.py)
check reconciliation, command output and omission of identifying details.

## Selection limits

Only PRs sent back for changes can enter this analysis. Requiring a subsequent
review by the cutoff can favor fast fixes and omit abandoned or slow work.
Compare exclusion counts and use the same follow-up window across groups.
Repeated rounds on one PR are correlated. A PR can cross categories, so adding
their PR counts can double-count it.

Task difficulty, reviewer use of explicit repeat markers and availability of
verifier inputs can all differ across groups. A lower observed repeat fraction
cannot establish that evidence caused better fixes. The synthetic counts
exercise the measurement and say nothing about production performance.
