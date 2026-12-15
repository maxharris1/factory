# Factory outcomes across two projects

## Fixture results

Keep the full proof request. In both projects the shorter prompt saved 20 bytes and dropped the only request for QA proof of progress after reload.

From the repository root, run the [offline fixture](../../tests/test_factory_outcomes.py) with the usual test dependencies installed.

```sh
env -u ORCH_DB python3 -m pytest -q tests/test_factory_outcomes.py
env -u ORCH_DB python3 scripts/check_invariants.py --check-prose
```

The fixture blocks network connections and uses temporary SQLite files. Each project starts with issue 1 on November 1, 2026 UTC. In `acme/notes-ui` the user saves a note. In `acme/book-vote` the user casts a vote. Both users should see one progress segment per saved item after reload. Child 2 owns storage and child 3 owns the header and depends on child 2. Both inherit the design reference. Reusing the same numbers and search terms tests whether evidence and knowledge stay with the right project.

### Results for the full proof request

These are synthetic observations through December 1, 2026 UTC. Each implementation PR owns one approved outcome. Lead time counts the two parent initiatives once each. The fixture records delivery at integrated acceptance and tracks later defects separately.

| Approved outcome | Result | Measurement |
| --- | --- | --- |
| Product completion | 4/4 original outcomes passed independent checks at the combined head, with zero deferrals. Both projects rejected a broken header and a borrowed slice receipt even when the slices passed. | [Intake](../../lib/feeder/template.py), [child issues](../../lib/followups.py), [ownership](../../lib/split_coverage.py), [integrated checks](../../lib/initiative_acceptance.py) |
| First review approval | 3/4 implementation PRs earned approval on the first decision. Notes needed a second header review. Both parents split and no children went unreviewed. | [Review scorecard](../../lib/eval_report.py) |
| Review and QA cost | 5 reviews and 5 QA attempts used 1,000 synthetic tokens and 600 seconds, including one failed QA attempt costing $0.10. That totals $1.00. Each accepted outcome averaged $0.25, 250 tokens and 150 seconds. | [Job telemetry and spend](../../lib/eval_report.py) |
| Lead time | Median 3 h, interpolated p90 3.8 h. Notes waited 1 h and Book Vote waited 3 h. Each then spent 1 h in active work. Both finished. | [Intake to completion](../../lib/eval_report.py) |
| Finding quality | The false-positive rate was 1/2 among adjudicated findings. One finding was genuine and a third remains unlabelled. One regression escaped across four shipped PRs with seven days of follow-up. Separate QA controls caught one false pass and one false failure, leaving one run unlabelled. | [Finding and escape rates](../../lib/eval_quality.py), [independent QA rulings](../../lib/eval_qa_attribution.py) |
| Intervention | One human decision for four accepted outcomes (1/4). The missing-proof retry recovered in 300 seconds. One bot reply, two wakes and one protected sign-off count separately. | [Retry owner](../../lib/retry_diagnosis.py), [recovery](../../lib/eval_recovery.py), [wakes](../../lib/eval_quality.py) |
| Knowledge | 2/2 returned facts were relevant and both expected facts appeared. Neither query returned stale or other-project facts. | [Approved seeds](../../lib/project_seed.py), [scoped retrieval](../../lib/knowledge_retrieval.py) |
| Onboarding | 2/2 rehearsals detected a corrupted write. Both projects lacked pilot proof until a simulated dispatched run passed. Neither met the promotion threshold. | [Manifest validation](../../lib/project_manifest.py), [negative controls](../../lib/project_verification_check.py), [readiness](../../lib/project_readiness.py) |

### What the controls rule out

The Notes retry carries [frozen intent](../../lib/intent_snapshot.py) through [role contexts](../../lib/role_context.py) for Claude planning, Codex building, Gemini fixing and Claude review. The [handoff check](../../lib/handoff_check.py) rejects the old receipt when the head moves. Replaying the recovery events twice still counts one recovery.

The [structural replay](../../lib/experiment_replay.py) pairs each project with itself. Removing the reload line lowers proof coverage from 2/2 to 1/2 in each pair, even though the quoted ticket still contains the requirement.

### Guardrail regressions and rollback targets

The [experiment spec](../../lib/experiment_spec.py) defaults to `off`. Even when replay assigns the shorter candidate, the full request stays active. The rollback target is `proof@baseline`, pinned by SHA-256 `9ea9f366251340f610a31199455df42e93456ddb31878a46dfb2c1e8dc954c84`. To roll back, set the mode to `off` and restore that artifact.

Separate synthetic controls exercise [orch experiments report](../../lib/commands/experiments.py). Five pairs per project match on project, work ID and work type. Both arms have 168 hours of observation. First approvals rise from 0/10 to 10/10 and the 95% paired interval excludes zero. With complete evidence and all three guardrails passing, the report recommends `retain`. Each row below changes just one observation. Every recommendation leaves `promoted` and `routing_altered` false.

| Required guardrail | Regression | Verdict | Rollback target |
| --- | --- | --- | --- |
| `missing_mandatory_proof_count` | One missing mandatory proof in ten treatments exceeds the zero limit and blocks `retain`. | `rollback` | `proof@baseline` |
| `escaped_defect_rate` | One extra escape in ten pairs raises the rate by 10 percentage points. | `rollback` | `proof@baseline` |
| `qa_false_pass_rate` | An independent ruling overturns one of two treatment QA passes. | `rollback` | `proof@baseline` |

An unrecorded proof count leaves safety unknown. In a 12-pair control, 11 measured counts of zero pass the guardrail. The remaining treatment lacks a count, so the report returns `inconclusive`.

**Disjoint work** is the negative control. Ten pairs show the same first-approval gain. Ten different pairs pass both proof and escape checks. The [scorer](../../lib/experiment_score.py) and report return `inconclusive` because `joint_pairs = 0`. The report lists `missing-evidence:matched_outcomes:joint-safety:escaped_defect_rate` and `missing-evidence:matched_outcomes:joint-safety:missing_mandatory_proof_count`.

## Measured production cohorts

The historical baseline at [1f05a0da](../initiatives/factory-intelligence/evaluation.md#baseline) covers one Mission Control rollout. Of 42 immediate children, zero kept the design header. Reviewers approved 14 of 41 child PRs on the first round. These related observations cannot establish a prompt effect. No new production cohort was measured here.

For a new measurement, point `SNAPSHOT` at a plain SQLite backup and set `SINCE` and `UNTIL` to UTC timestamps. These commands read the snapshot offline. The second also needs a pinned spec and separately collected evidence for the same window. A snapshot alone supplies context and cannot establish matched outcomes.

```sh
env -u ORCH_DB python3 bin/orch eval-report --db "$SNAPSHOT" --since "$SINCE" --until "$UNTIL" --json
env -u ORCH_DB python3 bin/orch experiments report --spec spec.yml --db "$SNAPSHOT" \
  --since "$SINCE" --until "$UNTIL" --pairs pairs.jsonl --attribution attribution.json --recovery recovery.json --json
```

Match within project, risk, work type, harness and initiative. Keep siblings and retries together. Report sample sizes, maturity windows, unfinished work, missing evidence and uncertainty alongside each estimate.

## Remaining unknowns

The fixture leaves repeat discovery, time to a live pilot, human minutes and interventions across the first five tickets unmeasured.

The replay cannot tell us whether the shorter prompt reduces provider tokens, billed cost or human decisions per independently accepted outcome. Its effect on production escapes and QA mistakes also remains unknown. Measuring those effects requires matched work, independent rulings and enough follow-up to observe defects.
