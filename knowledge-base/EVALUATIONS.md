# Evaluations

[Guide](README.md) · Evaluation owner · Update on a change of metric, input, eligibility or decision rule.

Start with [the evaluation protocol](../docs/initiatives/factory-intelligence/evaluation.md).
Choose an original user outcome and the comparison before inspecting results.
Use a dated report for each observation. Label fixture, replay, tracker and host
evidence separately.

## Measurement contracts

| Question | Unit and denominator | Keep visible |
| --- | --- | --- |
| Did it work? | Independently confirmed original outcomes / approved outcomes | Deferred, unresolved and abandoned work, composed revision, evidence owner |
| Did it pass first review? | First APPROVE / first decisions on reviewed implementation PRs | All eligible PRs, unreviewed and changed heads, risk and initiative mix. A same-head subset is a separate measure. |
| How much effort did it take? | Total attempts, time, billed usage and human interventions per verified outcome | Failures and retries, queued vs active time, unfinished work and missing usage. Rendered bytes cannot establish token cost. |
| Did QA return? | Returned product assessments / eligible launched attempts with a known disposition | Pre-acceptance failures, timeouts, cancellations, active and never-started work in separate counts. A product failure can be a successful assessment. |
| Did QA judge correctly? | Wrong judgments / independently adjudicated assignments | False passes and false failures separately, unassigned scope, missing fixtures, base result and observation gaps |
| Did knowledge help? | Correct facts found / expected facts on frozen queries, then repeated work per comparable ticket | Stale and foreign hits, empty cases, omitted facts, latency and actual exposure |

## Repeatable checks

From the repository root with the project's test dependencies installed, run
the smallest matching check.

```sh
env -u ORCH_DB python -m pytest -q tests/test_knowledge_retrieval.py tests/test_knowledge_context.py
env -u ORCH_DB python -m pytest -q tests/test_initialization_matrix.py tests/test_context_replay.py
env -u ORCH_DB python -m pytest -q tests/test_qa_outcome_replay.py tests/test_qa_gate_table.py
env -u ORCH_DB python -m pytest -q tests/test_eval_report.py
```

The [rollout report](../scripts/v2_rollout.py) uses read-only tracker data to
check delivery, integration and audit freshness. A [factory evaluation](../lib/eval_report.py)
needs a frozen, authorized snapshot and a UTC window. A tracker receipt cannot
establish an unobserved launch. Keep host data in its approved environment and
share only aggregates or a redacted exception.

## Before recommending a rollout

- Pin project, eligibility, trusted revision, allocation unit, observed exposure,
  UTC interval, follow-up horizon, comparator and guardrails. Keep related tickets,
  retries and siblings together. Compare like risk, work type, harness and environment.
- Show numerator, denominator, uncertainty and reasons for missing evidence. A
  difference between time windows can come from the work mix. A change of worker
  can split a cohort. Do not pool providers without showing the separate counts.
- Run a negative control. Try an older revision's receipt, an omitted requirement,
  an unavailable observer or safety evidence from a different cohort. A positive
  recommendation must fail when mandatory evidence is missing.
- Separate **changed code**, **deployed behavior** and **demonstrated impact**.
  Retain the previous policy and the rollback trigger. Escalate new authority,
  privacy or product tradeoffs to the appropriate owner.

## Dated report template

```text
Question and decision owner
As-of UTC, trusted revision, worker build, source and command
Eligible unit, inclusion rule, comparator, horizon and exclusions
Result per group, numerator / denominator, uncertainty and missing data
Control, guardrail, counterexample and independent evidence
Decision, remaining uncertainty, next check and rollback target
```
