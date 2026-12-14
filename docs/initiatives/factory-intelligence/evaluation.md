# Evaluation and acceptance

## Baseline

At revision 1f05a0da, the post-redesign sample of 247 issues in the number range 4364 through 4859 contained 17 design-reference tickets from a single Mission Control rollout. Fifteen plans produced 42 immediate child issues. Zero of those children kept a design-reference header. Of 41 immediate child PRs reaching review, 14 received a first-review approval. There were 85 review verdicts. This is a correlated sample, unsuitable as an estimate of general Factory performance or the causal effect of a skill.

Use [the original replay feature](https://github.com/maxharris1/factory/issues/4454), [split scope](https://github.com/maxharris1/factory/pull/4578#issuecomment-7645527595), [resulting ticket](https://github.com/maxharris1/factory/issues/4590) and [review](https://github.com/maxharris1/factory/pull/4646#issuecomment-7647957784) as a fixed loss case. The assigned progress indicator disappeared from the binding criteria. A separate [phone review](https://github.com/maxharris1/factory/pull/4672#issuecomment-7653377718) illustrates a proof ownership dispute.

## Verification protocol

1. Freeze the as-of task, approved decisions, assets, reference revision, original skill, target harness, expected obligations and verification owners. Separate training examples from the held-out set. Include backend, bug, visual, ambiguous, performance and multi-ticket tasks.
2. Replay the parser and render every affected role. Check for missing and duplicated obligations, stale evidence, wrong project, unknown owners, clipping and invalid handoffs. A valid parse alone does not establish user success.
3. For candidate authoring, compare the same inputs with independent blinded adjudication. Preserve original user outcomes as the scoring reference even if the resulting ticket is smaller. Evaluate both false acceptance of a broken example and false rejection of a good one.
4. Measure live outcomes on comparable cohorts by project, risk, work type, harness and initiative. Assign siblings and retries together, account for censoring and report sample size, maturity windows and uncertainty. Avoid treating before/after timing as causal proof.
5. Review discrepancies before expanding a trial. Revert to the pinned predecessor on lost obligations, cross-project leakage or invalid approvals. Keep captured evidence and distinguish unavailable telemetry from zero.

## Scorecard

| Measure | Denominator or check |
| --- | --- |
| Product completion | Independently evidenced required outcomes divided by all approved outcomes. Keep explicit deferrals separate. |
| First review approval | First decision APPROVE divided by reviewed implementation PRs. Report split rate and unreviewed work alongside. |
| Review and QA cost | Rounds, attempts, setup failures, token usage and runtime per accepted outcome, including failed work. Separate prompt bytes from billed usage. |
| Lead time | Intake to verified delivery. Show wait, active work, median and tail plus unfinished work. |
| Finding quality | Adjudicated false positives divided by adjudicated findings. Show unlabelled coverage, genuine escapes and regressions after the maturity window. |
| Intervention | Human decisions per outcome, distinct from bot responses, routine wakes and protected approvals. |
| Knowledge | Retrieval precision on labelled queries, stale and cross-project records, repeated discovery and relevant fact coverage. |
| Onboarding | Time to the first proven pilot, human minutes, readiness failures and interventions on the first five tickets. |

Required invariants include complete obligation ownership, valid dependencies, no unauthorized disclosure and no stale proof accepted as current. Throughput improvements, fewer escalations and the 10x ambition are hypotheses to evaluate. An offline rehearsal cannot establish those outcomes.
