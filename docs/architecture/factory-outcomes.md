# Factory outcomes across two projects

The shorter prompt saved 20 bytes per project and dropped the only request for QA proof of progress after reload in both projects. Keep the full proof request. The replay provides no evidence of lower billed cost or fewer human decisions.

## Reproduce the measurements

From the repository root, run the [offline fixture](../../tests/test_factory_outcomes.py) with the usual test dependencies installed.

```sh
env -u ORCH_DB python3 -m pytest -q tests/test_factory_outcomes.py
env -u ORCH_DB python3 scripts/check_invariants.py --check-prose
```

The fixture blocks network connections and uses temporary SQLite files. Each project starts with issue 1 on November 1, 2026 UTC. In `acme/notes-ui` the user saves a note. In `acme/book-vote` the user casts a vote. Both users should see one progress segment per saved item after reload. Child 2 owns storage and child 3 owns the header and depends on child 2. Both inherit the design reference. Reusing the same numbers and search terms tests whether evidence and knowledge stay with the right project.

The historical baseline at [1f05a0da](../initiatives/factory-intelligence/evaluation.md#baseline) comes from one Mission Control rollout. Of 42 immediate children, zero kept the design header. Reviewers approved 14 of 41 child PRs on the first round. That correlated sample and the synthetic work below have different inputs. Compare the two prompt variants on the same frozen tasks, keeping the historical counts separate.

## Results for the full proof request

These are synthetic observations through December 1, 2026 UTC. Each implementation PR owns one approved outcome. Lead time counts the two parent initiatives once each. The fixture records delivery at integrated acceptance and tracks later defects separately.

| Approved outcome | Result | Measurement |
| --- | --- | --- |
| Product completion | 4/4 original outcomes passed independent checks at the combined head, with zero deferrals. Both projects rejected a broken header and a borrowed slice receipt even when the slices passed. | [Intake](../../lib/feeder/template.py), [child issues](../../lib/followups.py), [ownership](../../lib/split_coverage.py), [integrated checks](../../lib/initiative_acceptance.py) |
| First review approval | 3/4 implementation PRs earned approval on the first decision. Notes needed a second header review. Both parents split and no children went unreviewed. | [Review scorecard](../../lib/eval_report.py) |
| Review and QA cost | 5 reviews and 5 QA attempts used 1,000 synthetic tokens and 600 seconds, including one failed QA attempt costing $0.10. That totals $1.00. Each accepted outcome averaged $0.25, 250 tokens and 150 seconds. | [Job telemetry and spend](../../lib/eval_report.py) |
| Lead time | Median 3 h, interpolated p90 3.8 h. Notes waited 1 h and Book Vote waited 3 h. Each then spent 1 h in active work. Both finished. | [Intake to completion](../../lib/eval_report.py) |
| Finding quality | The false-positive rate was 1/2 among adjudicated findings. One finding was genuine and a third remains unlabelled. One regression escaped across four shipped PRs with seven days of follow-up. Separate QA controls caught one false pass and one false failure, leaving one run unlabelled. | [Finding and escape rates](../../lib/eval_quality.py), [independent QA rulings](../../lib/eval_qa_attribution.py) |
| Intervention | One human decision for four accepted outcomes (1/4). The missing-proof retry recovered in 300 seconds. One bot reply, two wakes and one protected sign-off count separately. | [Retry owner](../../lib/retry_diagnosis.py), [recovery](../../lib/eval_recovery.py), [wakes](../../lib/eval_quality.py) |
| Knowledge | 2/2 returned facts were relevant and both expected facts appeared. Neither query returned stale or other-project facts. Repeat discovery was unmeasured. | [Approved seeds](../../lib/project_seed.py), [scoped retrieval](../../lib/knowledge_retrieval.py) |
| Onboarding | 2/2 rehearsals detected a corrupted write. Both projects lacked pilot proof until a simulated dispatched run passed. Neither met the promotion threshold. Time to a live pilot, human minutes and interventions across five tickets remain unknown. | [Manifest validation](../../lib/project_manifest.py), [negative controls](../../lib/project_verification_check.py), [readiness](../../lib/project_readiness.py) |

## What the controls rule out

The Notes retry carries [frozen intent](../../lib/intent_snapshot.py) through [role contexts](../../lib/role_context.py) for Claude planning, Codex building, Gemini fixing and Claude review. The [handoff check](../../lib/handoff_check.py) rejects the old receipt when the head moves. Replaying the recovery events twice still counts one recovery.

The [structural replay](../../lib/experiment_replay.py) pairs each project with itself. Removing the reload line lowers proof coverage from 2/2 to 1/2 in each pair, even though the quoted ticket still contains the requirement. Provider token use remains unknown.

A separate [matched score control](../../lib/experiment_score.py) gives ten work items a first-approval gain from 0/10 to 10/10. The 95% paired interval excludes zero. Ten *different* items pass both safety checks for escaped defects and missing proof. None of the ten gains has matching safety evidence, so the verdict is **inconclusive**. Experiments stay off by default. No live change follows from this rehearsal.
