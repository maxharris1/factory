# QA provider trial operator runbook

The [trial CLI](../../scripts/qa_provider_trial.py) runs offline with synthetic
transports and disposable databases. **Cloud launches and spend default to
zero.** A future host canary stays outside the merge gate. Never enqueue
a production job, duplicate a gated review, post a result to GitHub or change
routing for this comparison.

## Rehearse both providers offline

Use a clean checkout of the trusted revision with the project's Python
dependencies. Run from the repository root in a private terminal. The tests
use local fixtures and loopback only.

```sh
cat tests/fixtures/qa_provider_trial/manifest.sha256
env -u ORCH_DB python3 scripts/qa_provider_trial.py manifest --format json
env -u ORCH_DB python3 scripts/qa_provider_trial.py rehearse --format json
env -u ORCH_DB python3 scripts/qa_provider_trial.py evaluate --format json
env -u ORCH_DB python3 -m pytest -q tests/test_qa_provider_trial.py -k evaluate
```

Stop if any command fails, any `manifest_digest` differs from the
[frozen digest](../../tests/fixtures/qa_provider_trial/manifest.sha256)
or either provider misses an expected result below.
In the rehearsal ledger require `gate_effect` of `none`, zero `github_comments`
and six stopped arms. Check each control for both providers.

| Control | Decision | Cause | What to check |
| --- | --- | --- | --- |
| Clean dashboard | PASS | `verified` | The ticket shows its own title. |
| Seeded defect | FAIL | `product-defect` | The ticket shows another title. |
| Doctor returns 503 | BLOCKED | `setup-failure` | No product verdict. Only this control lacks environment parity. |

`evaluate` rehearses again and passes the paired outcomes, independent rulings
and audited evidence to the [provider evaluator](../../lib/qa_provider_eval.py).
Expect two agreeing product pairs, two runs excluded as `incomplete-result`
and an `inconclusive` comparison. Check these scores for **each** provider.

| Score | Expected | Denominator |
| --- | --- | --- |
| `detection` | 1/1 | Assigned defects |
| `unsupported_findings` | 0/1 | Assigned clean controls |
| `first_return` | 2/3 | All three assignments, including the failed doctor |
| `evidence_valid` | 2/2 | Returned product verdicts |
| `reproducible_evidence` | 2/3 | All assignments |

Reproducible evidence requires a collected bundle, clean audit, complete
observations, a complete environment manifest with parity and a verified
reset of an isolated database. The [fault tests](../../tests/test_qa_provider_trial.py)
charge a missing bundle and failed boot only to the affected provider.
Under either provider label, an always-pass agent scores 0/1 on detection
and 1/2 on false passes. It cannot win by approving everything.

## Replay the blind challenge controls

The [challenge fixture](../../tests/fixtures/qa_provider_trial/challenges.json)
adds three surfaces where the visible control can look healthy while the
outcome is wrong: report window totals stay on the old window, two inbox rows
swap titles, or a ticket tree tile opens another ticket. Healthy and faulty
cases share one brief, control text and screenshot. The test generates the
hidden values per fixture set and passes the answer key only to the offline
grader. The grader reopens the retained evidence and returns `verified`,
`failed`, `unverified` or `blocked`. It ignores the agent's verdict word.

```sh
env -u ORCH_DB python3 -m pytest -q tests/test_qa_provider_trial.py -k challenge
```

`test_challenge_blind_controls` runs each surface's healthy, faulty and
unavailable case through both adapters. Arm order alternates by case, and each
provider goes first in half of the product pairs. Each brief must stay the
same whatever ran before it. No brief or scratch file may contain an answer,
an earlier arm's reported facts or the peer's run. The test scores each arm
again with provider labels swapped, and repeats the whole run for each
fixture set with different hidden values. Expect these scores for every set,
under the original and the swapped labels.

| Control | Detection | Missed defects | False alarms | Blocked |
| --- | --- | --- | --- | --- |
| Always-pass | 0/3 | 3/3 | 0/3 | 3 |
| Always-fail | 3/3 | 0/3 | 3/3 | 3 |

An unavailable origin grades `blocked` from the retained browser events, even
when the agent reports a failure. It stays out of the detection and
false-alarm denominators and never counts as a product failure.

## Check host readiness before opting in

1. Confirm both providers can run the frozen boot and doctor, seed and reset
   fixtures, collect Chromium console and network events and return the
   requested artifacts. Verify capability parity independently. The synthetic
   manifest marks host capabilities `unverified`. Leave the canary off if a
   check is missing or the doctor is unhealthy.
2. Give each arm a fresh workspace, database and evidence store isolated from
   its peer and all production state. Verify the reset and disable production
   writes. Give both arms only `blinded_case_payload()` with identical head,
   base, scenario, grading rules, browser and proof limits. Keep the full
   manifest, control fixtures, expected answers and this runbook with the
   evaluator. Neither agent may see its peer's result.
3. Confirm the operator can meter spend, cancel both arms and verify shutdown.
   Get human approval for numeric spend caps per provider and for the pair.
   Record that approval and the operator's explicit opt-in for this revision
   and manifest digest privately before any launch. Without both decisions
   and enforceable limits, the budget stays at zero.

## Limit a future canary to one clean pair

- Allow **one launch each** for `claude-cloud` and `cursor-cloud`, two total,
  on the clean control only. Charge each attempt against its limit before
  launch, including failed starts. No retries, fallback, extra lanes or
  replacement runs. Stop launching when either applicable cap is reached.
- Enforce the frozen limits per arm of 1,800 seconds, 1 MiB for the result
  and 500 MiB for the bundle. Never start work that could exceed either
  approved spend cap.

For a larger study, freeze criteria and compute the
[prospective sample budget](qa.md#frozen-qa-provider-evaluation) separately
with `python3 scripts/qa_provider_eval.py budget --criteria criteria.json --format json`.
That estimate grants no launches. A single pair cannot establish a winner.

## Stop and report

Stop on operator cancellation, a spend or artifact limit, timeout, runner
outage, launch error, failed boot or doctor, loss of parity, false pass,
unsupported finding, missing or refused evidence or any audit gap. If
isolation, blinding or redaction fails, cancel both arms immediately.

For each arm, including the first, the ledger checks the operator control
before metering, after the final meter read just before it writes the
reservation, and immediately before calling the launcher. Only an explicit
`False` clears the check. A stop or an unreadable control leaves the arm
`not_launched`. A stop observed before the write costs no attempt. Once
written, the reservation consumes the attempt and its full worst-case cost
even if the ledger marks it failed and skips the call.

The final check and the launcher call cannot be atomic. A stop arriving
after that check can still race with the call. Once the launcher returns an
arm ID, the monitor checks for cancellation before its first poll and
requests shutdown if needed.

On any stop, prevent further launches, cancel outstanding trial work and
confirm both arms have stopped. Escalate unconfirmed shutdown to the host
operator. Leave the canary disabled. Keep raw logs, identifiers, host details,
briefs and bundles private and out of Git. Share only the revision, digest,
aggregate counts with denominators, exclusions, spend and a redacted stop
reason. Mark unknowns explicitly and keep offline and host results separate.
