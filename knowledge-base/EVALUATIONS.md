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
| Did it pass first review? | Approvals on the first acted-on decision / reviewed implementation PRs | All eligible PRs, unreviewed and changed heads, risk and initiative mix. Keep the first verdict even after a successful fix. |
| How much effort did it take? | Total attempts, time, billed usage and human interventions per verified outcome | Failures and retries, queued vs active time, unfinished work and missing usage. Rendered bytes cannot establish token cost. |
| Did QA return? | Returned product assessments / eligible launched attempts with a known disposition | Pre-acceptance failures, timeouts, cancellations, active and never-started work in separate counts. A product failure can be a successful assessment. |
| Did QA judge correctly? | Wrong judgments / independently adjudicated assignments | False passes and false failures separately, unassigned scope, missing fixtures, base result and observation gaps |
| Did knowledge help? | Correct facts found / expected facts on frozen queries, then repeated work per comparable ticket | Stale and foreign hits, empty cases, omitted facts, latency and actual exposure |

For [hosted comparisons](../tests/test_qa_trial_preflight.py), count an arm
stopped before the launcher call as never started. A committed reservation
still counts against the budget even when there was no launch call.

## How much of a split parent's promise has independent proof?

The [initiative report](../lib/initiative_outcome_report.py) counts each approved
outcome and proof method pair once. Report `row.verified_obligations` out of
`len(row.obligations)`. Only obligations with no gap reasons count as verified.
An unmerged owner keeps its obligations pending even if their checks pass.
Without a composed head, every obligation stays in the denominator as missing.
The [report tests](../tests/test_initiative_outcome_report.py) show how a
passing slice with missing integrated proof also gets the `unobserved` reason.
A declared external dependency needs a live run at the composed head. Otherwise
its outcome gets `mocked-dependency` or `unobserved-dependency` and the row
cannot be `verified`. Receipt prose never stands in for a dependency run.

## How do we check a frozen parent export?

Run `env -u ORCH_DB python3 scripts/parent_verification_report.py --export export.json --project notes`
with the expected project ID (optional `--as-of` UTC cutoff, defaulting to `exported_at`,
and `--digest` to pin `provenance.input_digest` for the full export before cutoff).
The [offline reader](../scripts/parent_verification_report.py) opens no database or network,
refuses mismatched projects, cutoffs after the export, forbidden prompt/identity fields,
private paths, secrets, and unsafe output (exit 2 on stderr without disclosing paths),
and counts dropped or undone post-cutoff events in `provenance.as_of_excluded`.
See the [parent verification architecture doc](../docs/architecture/parent-verification.md)
for the schema, refusal table, and contrast guarantees, and the
[export and CLI tests](../tests/test_parent_verification_report.py) for subprocess and digest replay proof.

An issue can carry a nonblank `slice_id` and a `pr` object with a positive
integer `number` and an optional UTC `merged_at`. Omit `merged_at` for an
unmerged PR. A comment can include a `base` of 40 lowercase hexadecimal
characters. Set the comment's `pr_number` to a positive integer for PR threads.
Split, plan, ready, verdict and qa steps then cite the PR, as in `pr#66#comment-10`.
Without `pr_number`, the source stays `issue#1#comment-10` even if the issue has a PR.

Within each issue, the trace interleaves ready and verdict comments by time,
then by comment ID. Undated comments come last. The offline check counts a
verdict with `role=reviewer`, a sender and a round. It cannot authenticate
the sender from a redacted export. The final counted review shows open
findings carried across rounds and any blocking criteria. An approval
clears earlier findings, but reports `stale-verdict` if its head no longer
matches the latest ready head. A leaf without a verdict shows `no-verdict`.
The [replay tests](../tests/test_parent_verification_report.py) show how a
later ready can invalidate an approval at the selected cutoff.

For each deferred finding, include a `followups[]` record with `verdict_comment_id`,
`finding_id`, `outcome_id`, `owner_id`, `proof_id` and a redacted `counterexample`.
The report defaults `repo` and `project_id` from provenance, `kind` to `material`,
and `initiative_id` and `intent_revision` from the initiative. Supply both if
the initiative is absent. The report infers `pr` from the verdict comment, then the
issue's PR, then the issue number. Supply `pr` if the verdict is absent.

After a counted verdict with follow-up items, the `followup` step cites the
issue or comment carrying its marker. At the cutoff, `followup-unfiled` means
the marker is missing. `followup-unbound:f-2` means the report could not
[bind that finding](../lib/initiative_findings.py) to the current initiative.
An item without a finding ID gets `followup-unbound`. The
[replay tests](../tests/test_parent_verification_report.py) cover both gaps.

After each issue's ready, verdict and follow-up steps, the report replays its
`kind=qa` comments as `qa` steps in timestamp and ID order. Earlier QA comments
are superseded (`n/a`); the latest reports `qa-<result>` for non-passing runs,
`qa-cause:<cause>` when a cause is present, and `stale-qa` if its head no
longer matches the latest ready head. A non-split leaf with QA criteria and no
QA comment reports `no-qa`. The
[replay tests](../tests/test_parent_verification_report.py) cover results,
staleness, ordering and absence.

The trace ends with one `combined-acceptance` step on the parent. It grades the
export's `combined_acceptance` receipts at the integrated head with the
[outcome report](../lib/initiative_outcome_report.py), including failing
transitions, declared dependencies and unmerged slices.

To link a consuming change to a deferred finding, add a record to
`combined_acceptance.exposures` with `event_id`, `verdict_comment_id`,
`finding_id`, `change` and the full commit `head`. Use the same fields with a
new event ID, a boolean `passed` and a combined acceptance `receipt` in
`combined_acceptance.rechecks`. Both lists use the follow-up defaults and
accept `observed_at` for cutoff replay. An independent recheck that reproduces
a material finding can fail the parent even when all children passed.
The [contrast tests](../tests/test_parent_verification_report.py) show how
the trace distinguishes `reproduced` from conflicting rechecks (`conflict`).

`trace.first_gap` is the index of the first step with a gap. The trace also
gives `trace.first_missing_handoff`, which is `null` when no step has a gap.
Otherwise it gives that step's `index`, `issue`, `stage`, `source`, `evidence`
and `gaps`. The
[lifecycle replay test](../tests/test_parent_verification_report.py) replays a
`redacted-tracker-export` from intake to combined acceptance. It breaks each
stage in turn and checks which handoff is reported first.

## How do we score the seven-day parent cohort?

The [cohort scorer](../lib/eval_parent_cohort.py) counts each enrolled parent
once, even when several children or PRs carry the same report. The denominator
includes parents with no observations and those still `immature` at the cutoff.
Each deadline falls 168 hours after the parent's creation.

At maturity, use observations through the deadline. A contradicting audit
outranks a verifying audit. Without an audit, explicit abandonment takes
precedence, a merge leaves the outcome `unknown`, and unmerged work remains
`unfinished`. Later observations through the cutoff appear only as corrections.
The [boundary tests](../tests/test_eval_parent_cohort.py) cover both clocks.

Use [reconcile_cohort](../lib/journey_parent_export.py) offline with the frozen
register digest and one promise per enrolled or challenge parent. It scores
deliberately selected challenges separately. A journey audit after the deadline
but by `as_of` can change the current assessment while the seven-day score
stays fixed. A merged parent can be `unknown` in the cohort with `no-run` for
the journey and `missing_proof` for the promise. The [reconciliation tests](../tests/test_journey_parent_export.py)
cover these distinctions, retry and report deduplication, and revision drift.

The [cohort report](../lib/eval_parent_cohort.py) divides verified parents by
all enrolled parents. For audit coverage, count mature parents with a claimed
pass by their deadline. The numerator counts those with either audit result
by that deadline. A material contradiction counts once per claimed parent at
the highest material severity. Each critical case adds a reason naming the
parent and journey and sets the report's expansion status to `paused`.

Count each spend receipt once. If any enrolled parent, including an immature
one, lacks a receipt by the earlier of the cutoff and its deadline, spend
stays `unknown`. The [report tests](../tests/test_eval_parent_cohort.py)
show when a known subtotal can support a total and cost per verified parent.

## How do we read the parent decision export?

[export_decision](../lib/journey_parent_export.py) reads one
reconciliation and returns JSON. It writes nothing, its `gate_effect` is
always `none`, and its `paused` recommendation is advisory. Consecutive
enrolled parents and deliberately selected challenges get separate sections,
so a challenge never changes a cohort fraction. A critical challenge miss
still pauses the recommendation with a `challenge:` reason.

Each count is a numerator, denominator and rate. Cohort `eligible` divides
enrolled parents by the cohort size of 20 and shows the shortfall, exclusions
and unresolved rows before the boundary. `reached` counts parents with
counted production journey evidence at the composed head by `as_of`, so a
parent whose promise belongs to another initiative is never reached. `proved`,
`contradicted` and `unknown` divide the seven-day states by every enrolled
parent, and `states` keeps the immature, unfinished and abandoned counts.
`audit_coverage` is the cohort report's claimed-pass coverage.

A single journey event falls into at most one of the event classes:
material contradiction, inherited failure or evaluator error. A parent can
still appear in several lists, such as `missing_proof` with an evaluator
error, or one class per run when it has several runs. A material false pass
is a claimed parent with a material contradiction. An inherited failure is a pre-existing
contradiction, which is never material. Missing proof is the promise's
`missing_proof` state. An evaluator error is an incomplete or adapterless run,
including a rehearsal, and it never proves or contradicts.

Runtime and journey spend come from optional `runtime_seconds` and `cost_usd`
on each counted evidence match. A negative or non-finite value is refused as
`invalid-cost`. When any counted run lacks a value, the measure stays
`unknown` with its known subtotal and missing count. Cohort spend passes
through the report's receipt rule unchanged. The [decision tests](../tests/test_journey_parent_export.py)
compare a golden export field by field.

## How do retries count in an offline project exchange?

[load_exchange_ledger](../scripts/journey_exchange.py) reads one project's
`exchange.jsonl` into a frozen snapshot. Each event and assignment pair has
its own attempt sequence and latest finished result. A start left open at
the next attempt or at the end of the file counts as incomplete. Assignments
for the same event must share a base revision. Only one can complete the
event, and that completion gives no production credit. The [roundtrip
tests](../tests/test_journey_exchange.py) cover retries and parallel assignments.

The [import command](../scripts/journey_exchange.py) locks the output directory
and checks the returned submission against the sealed assignment on every call.
It retries an interrupted start. Once a pair has a finished row, even for an
incomplete replay, [repeat imports](../tests/test_journey_exchange.py) return
`already-imported` and the saved result without replaying or awarding credit again.

## How do we compare the verification pilot with earlier work?

Freeze the [pilot cohort](../docs/architecture/verification-pilot.md) before
collecting outcomes. Pass its digest to `verification_pilot.py report`. Compare
the two `matched` arms and check `eligible` for the effect of including unpaired
assignments. Pending work and missing proof stay in the delivery denominator.
Missing spend prevents a cost per verified result. The [replication test](../tests/test_verification_pilot.py)
rebuilds the measures from the anonymized unit rows.

## Did an independent reviewer check the QA evidence?

[Evidence coverage](../docs/architecture/qa-evidence-coverage.md) counts each
active primary PASS or PARTIAL report once. A check can count from the moment
the dispatcher records the report. The [replay tests](../tests/test_qa_evidence_coverage.py)
show how earlier jobs affect unknowns and when a duplicate can prove approval.

## Which provider served a QA job?

The [frozen export](../lib/qa_provider_eval.py) counts every physical attempt.
`launch_observed` records a launch call by the cutoff. Service requires the
[worker's acceptance evidence](../lib/qa_cloud.py), a nonempty agent ID and a
start time by the cutoff. A timeout after acceptance counts as exposure.
Use `head_served` and `base_served` to distinguish where each provider ran.
Keep `unknown` separate from `unserved` when comparing results. A report alone
cannot establish which provider served it.

A rerun preserves the earlier report. The replacement's creation time determines
when it superseded that report. A null `superseded` means the snapshot cannot
establish the timing. See the [cutoff and worker tests](../tests/test_qa_provider_eval.py).

A `launch-failed:BriefTooLarge` gap is a local refusal before launch, not
provider instability. Claude receives the brief as one 131071-byte argument,
so the worker never invokes the provider, records no launch call and charges
no outage. To fit that bound, Claude lanes drop their optional startup receipts
and log `startup receipts omitted by design (argument-cap)`. Their stall lines
end with `startup=omitted:argument-cap`, so a missing startup milestone there
is expected. A restarted worker cannot know what an earlier process sent, so a
recovered launch logs `startup=unknown`. The runner adopts a saved session
before it checks the size, so a recovered lane keeps its session even when a
fresh render no longer fits. Cursor lanes keep their receipts. See the
[brief-cap tests](../tests/test_qa_cloud.py).

## Did the offline rehearsal observe a boot refusal?

The [startup rehearsal](../scripts/qa_startup_rehearsal.py) compares execution
with accepted receipts for each arm. A refusal leaves the launch count at zero.
A dropped refusal reads `refused` / `none`, while an interruption before the
boot decision reads `none` / `none`. On restart, an earlier start can appear in
`accepted_phases` alongside a later refusal in the boot check.

`executed` counts distinct stages with an actual outcome, including refusal.
`missing` counts stages with an unobserved outcome. The `accepted`, `rejected`
and `dropped` counts cover individual uploads, including checkout-start and
repeated posts. See the [loopback comparisons](../tests/test_qa_startup_rehearsal.py).

## Did startup run setup from the tested revision?

The offline `untrusted-revision` control puts a decoy lane and setup scripts
in the target commit. Each writes a canary outside both worktrees. If either
arm creates it, the comparison returns `no-go` even when all receipts match.
The [control tests](../tests/test_qa_startup_rehearsal.py) run the decoys
directly after checking both cloud templates.

For report text, [validate_report_hygiene](../scripts/qa_startup_rehearsal.py)
returns the sorted categories of suspected leaks. An empty tuple means no
pattern matched. The check leaves the text unchanged.

## What does one startup command save?

The [offline comparison](../scripts/qa_startup_rehearsal.py) counts each fenced
startup block as one action, including conditional steps. Delivery bytes include
the full prompt and any staged files. The repository mode assumes the clone
already contains the script and its imports. Image and inline modes count the
script and the local `lib` files loaded by a fresh import. Only prompt bytes
consume Claude's argument limit. Cursor headroom is unknown.

Each arm pools elapsed seconds per invocation across the selected cases and
templates, including interruptions and retries. One sample has no sample
standard deviation. The [rehearsal tests](../tests/test_qa_startup_rehearsal.py)
check that timing leaves parity unchanged. A passing comparison alone cannot
establish delivery feasibility or provider reliability.

Run `scripts/qa_startup_rehearsal.py run --trials 2 --cases finite untrusted-revision`
for a redacted JSON report across both templates. Add `--format text` for the
same results in plain text. The report pools timing across trials and measures
delivery sizes once. Every trial must pass for `go` (exit 0). A mismatch yields
`no-go` (exit 1) and lists only the differing attributes. If the hygiene check
flags a value or the rendered report, the command withholds stdout and reports
only the categories on stderr (exit 2). See the
[CLI tests](../tests/test_qa_startup_rehearsal.py).

## Could a failed Claude launch already be running?

[Private lane diagnosis](../lib/qa_lane_diagnosis.py) counts each resolved
`launch-failed:` gap once under its runner, excluding oversized briefs.
The [attempt record](../lib/qa_lane_progress.py) distinguishes configuration,
checkout and workspace trust refusals before submission from CLI rejections
and unreadable replies after a possible submission. A trust prompt confirms
non-submission only on the first account tried. After a usage limit, or when a
pooled reply omits the account history, the [runner](../lib/qa_runners/claude_cloud.py)
counts the prompt as `unknown`. Missing or conflicting evidence also counts
as `unknown`. An accepted lane that later times out stays in
the timeout counts. These classes describe the current call only. A missing
reply cannot establish that a retry is safe. The [helper replay test](../tests/test_qa_claude_cloud.py)
shows how a lost reply can hide a recorded session.

## When did the worker see a Claude heartbeat?

A Claude lane's heartbeat lines carry producer times, and the attempt's start in
[the lane diagnosis](../lib/qa_lane_diagnosis.py) filters those times by the
cutoff. That event-time view stays useful in retrospect, but a line written at
+30 seconds and first read at +140 still counts as a start at a +60 cutoff.
Add `--observed-view` with `--progress` to
[qa_lane_health.py](../scripts/qa_lane_health.py) to also show, per attempt,
what the worker had read before the exclusive cutoff. It reads the separate
heartbeat record, which keeps the offer, the first valid read, the first miss
and bounded read counts, but no history of each read.

- **Channel.** `valid` once the first valid read precedes the cutoff. Before
  that, the first miss gives `absent`, `read-failed` or `rejected` only when the
  counts show one non-valid outcome. Otherwise the channel is `unavailable`. A
  cutoff after the last read takes that read's outcome.
- **Execution.** `observed` shows the event-time start only when one valid read,
  or every read, came before the cutoff. A valid read alone proves the channel,
  not a start, so a header-only read stays `start-unconfirmed`. Before any valid
  read the view is `not-observed` and shows no start, upload or non-start.
- **Uncertainty.** Rereads or a replacement after the first valid read could
  have changed the stored facts, so the view reports `uncertain`. It never
  backdates a later fact or infers a non-start.
- **Join.** Only a record matching the attempt's lane, run, attempt and runner
  counts. A missing, malformed, conflicting or foreign record, a Cursor lane and
  legacy input are `unavailable`, never a clean negative.

Output carries only enum values and times. Without the flag the report is
unchanged. The [observed-view tests](../tests/test_qa_lane_diagnosis.py) cover
late arrival, replacement, the channel matrix and default compatibility.

## How close together were QA launches?

Pass a positive `launch_spacing_seconds` to [build_diagnosis](../lib/qa_lane_diagnosis.py).
Each cloud provider counts accepted attempts starting in `[since, until)` once.
Compare observed launch calls with all timed launches on that provider, including
unaccepted calls. Equal times count as ties. A preceding call within the inclusive
spacing makes a launch later in a group. With no such call and a complete lookback,
a nearby following call makes it first. Isolation requires coverage on both sides.

An accepted attempt with no unique launch time counts once as `missing-launch-time`.
The provider's `unobserved_launch_time_peers` count includes all in-window attempts
with absent or conflicting times, including unaccepted calls. If any conflicting
time observed before cutoff falls within the spacing window, an otherwise isolated
launch on that provider counts as `uncertain-isolation`. Conflicting times alone
cannot establish a tie or an order. In the [clock tests](../tests/test_qa_lane_diagnosis.py),
the launch at +100 seconds counts as uncertain when a peer has times of +110 and
+111 seconds and the window is 30 seconds. If every candidate is more than 30
seconds away, the launch remains isolated.

From a frozen snapshot, add `--launch-spacing-seconds N` to
[qa_lane_health.py](../scripts/qa_lane_health.py). Text and JSON output gain
counts only, with no lane, PR, head, agent or reason text. The run writes nothing,
and the rest of the report stays the same.

Launch spacing accepts only `head`, `base-check` and `regression`. If an in-window
attempt or a cloud peer with launch evidence before the cutoff has another kind,
the CLI exits with status 2 without printing the kind or a partial report.
The [snapshot tests](../tests/test_qa_lane_diagnosis.py) cover both formats
with and without `--pool-breakdown`.

- **Denominator.** Count cloud attempts accepted with a start in `[since, until)`,
  separately for each provider. Each attempt has one status. Within a stratum and
  status, the outcome counts add up to `attempts`. In-window attempts that were
  never accepted, and peers with no launch time, are reported, not dropped.
- **First attempts.** `head-first-attempt` keeps the earliest head attempt of
  each logical lane on each provider. A stored or recorded attempt above one
  excludes it, and no later attempt of that lane takes its place. Snapshots
  without `qa_lanes.attempt` rely on progress records.
- **Cause.** The counts are observational, and launch spacing was never
  randomized. Bursts share confounders: one push starting several lanes,
  provider incidents, load by time of day and larger PRs. Untimed peers can hide
  an association, and each cell is small. Treat a difference as a hypothesis.
  Test it prospectively over a fixed window before changing concurrency.

### Which pool members accepted those attempts?

Add `--pool-breakdown` alongside `--launch-spacing-seconds N` and supply the
frozen `--progress` records. For each provider in the selected project, compare
reports over settled launches with reports over settled accepted attempts.
Only reports, timeouts and failures count as settled. A launch refusal counts
only in the launch table. Cancellations, active attempts and unknown outcomes
stay separate. An empty denominator gives `n/a` in text and `null` in JSON.
Provider-confirmed starts remain unknown.

The [breakdown](../lib/qa_lane_diagnosis.py) keeps a failed first assignment
even when an environment retry succeeds. Later head attempts without a known
retry number and base checks each have their own group. Within these groups,
`pool-1/member-2` identifies an observed member within one pool configuration.
Claude Cloud progress records must agree on a valid member label and show
acceptance before the cutoff with an available observer. Missing, legacy or
conflicting evidence goes to `unknown`.

The [replay tests](../tests/test_qa_lane_diagnosis.py) check that adding a
project or reversing input leaves the selected project's results unchanged.
Aliases apply to one report. Member numbering restarts in each configuration.
Never link identities across configurations, projects or windows. These
observations cannot establish a cause or rank providers.

## How reliable and accurate was the assigned provider?

Use [provider_report](../lib/qa_provider_eval.py) with a frozen fixture or SQLite
snapshot, audited [ClassifiedRun](../lib/eval_qa_attribution.py) records from the
same cutoff, independent `ScenarioTruth` records and a minimum useful difference
in rates. The [provider tests](../tests/test_qa_provider_eval.py) show both inputs.

- Count a PASS or FAIL on assignment attempt one among known, launched head
  assignments with a closed disposition. Exclude cancellations. Count clean,
  complete evidence among those returns. Track lost lane minutes and retries
  separately.
- Report two clocks for each return with valid evidence. `timed_verdicts`,
  `p50_seconds` and `p90_seconds` run from job creation to dispatcher
  settlement, the run's finish. `accepted_lane_verdicts`,
  `accepted_lane_p50_seconds` and `accepted_lane_p90_seconds` run from head
  lane acceptance to lane close. This includes the worker's collection but not
  the dispatcher's settlement delay. A return reaches the lane clock only with
  one primary head lane on its first attempt, served by the assigned provider
  and closed by the cutoff. `accepted_lane_excluded` counts the remaining
  returns as `shootout`, `lane-retry`, `multiple-head-lanes`, `fallback` or
  `lane-open`. A base check never adds a sample. Without consistent acceptance,
  the head lane's provider is unknown and the return is in neither clock. An
  empty sample reports `null`. The [clock tests](../tests/test_qa_provider_eval.py)
  hold a 720-second lane while swapping only settlement swaps the turnaround.
- Match truth by project, run, head, base and immutable scenario. An omitted
  variant is a coverage gap. Missing or conflicting truth stays unscored.
  With known truth, missing proof counts against evidence-backed accuracy.
- Divide measured spend, including retries, by fully correct first assignments
  with measured cost. Keep unknown and estimated costs out of both counts.
  Each journey slice includes its containing jobs, so use provider totals for
  spend. Journey and environment numbers are local to the report.
- Group observations by project and PR. Each 95% rate interval spans both the
  Taylor interval and the Wilson interval using the Kish effective PR count.
  Compare the difference of opposing bounds with the chosen minimum. These
  pooled differences describe the sample. Check overlap and assignment before
  drawing conclusions about a provider.

## Which trial runs can we attribute to a model?

[Trial profiles](../lib/qa_trial_profiles.py) count returned attempts toward
reliability even when attribution fails. Platform credit requires consistent,
fresh receipts for the attempt, runner and environment fingerprint. A Gemini
run on Cursor belongs to Cursor. Model credit also requires a single receipt
that confirms the pinned model and matching effort setting. For
[exact profile credit](../docs/architecture/qa-trial-profiles.md), an
independent receipt must confirm both explicit pins. If either arm omits
effort, the strongest comparison is `model`. The
[profile tests](../tests/test_qa_trial_profiles.py) cover both labels and
show why a provider record alone can establish only the environment.

## How do we score the three-arm QA trial?

The [offline report](../docs/architecture/qa-three-arm-eval.md#scoring-each-assigned-arm)
keeps every assignment in its original arm and scores live traffic and
controls separately. Freeze the two comparisons against Claude (`cursor` and
`gemini`), outcomes, Bonferroni `family_alpha / 2`, minimum useful effect and
independent ticket budget with `scripts/qa_three_arm_eval.py budget` before
collection; the budget reuses `prospective_sample_budget` at `family_alpha / 2`
and scales total live volume by `1 / min(target_shares)`. Only a blinded grader
independent of every serving profile can confirm a correct first verdict served
by the intended arm: fallbacks keep assignment-based return and spend visible
without earning verified credit for their intended model. An ungraded verdict
with audited proof and no known error raises only the possible yield. All
attempts contribute to cost per confirmed result, and one missing charge leaves
cost unknown. `decide()` reports `insufficient-evidence` when criteria are
mismatched or frozen after collection, or when live arms are under-budget,
drifted, unverified, incomplete or confounded by fallbacks. Matched controls
never enter live comparisons, and reports are invariant under arm relabeling
(see the [three-arm evaluation tests](../tests/test_qa_three_arm_eval.py)).

Both comparisons require a UTC start strictly after the freeze for every
live assignment and ordered starts for its retries. A no-run or a missing
start leaves the counts descriptive (`incomplete-timing`). The
[evaluator](../scripts/qa_three_arm_eval.py) rejects tied starts and reversed
chronology so a later return cannot inherit first-attempt credit.

## How do we compare matched QA challenges?

The [private grader](../docs/architecture/qa-matched-grade.md) locks independent
judgments before joining the answer key. Count verified first answers over
every planned slot. A supported defect claim must identify the seeded finding.
Compare each challenger with Claude on complete blocks and read the assignment
bounds alongside that difference. Count related variants and viewports as one
journey family for inference. The [dropout test](../tests/test_qa_matched_grade.py)
shows how the only complete pair can favor the arm with lower verified yield.
These calibration results stay separate from live scores and routing.

## What work do the two dashboard trial arms share?

Run [qa_provider_trial.py](../scripts/qa_provider_trial.py) with `manifest --format json`
to print the offline comparison. The digest covers the shared assignment, both
synthetic provider records and the independent rulings. Give each arm only
`blinded_case_payload()`. Keep the setup and grading records with the evaluator.
The [control tests](../tests/test_qa_provider_trial.py) check the seeded title for
ticket #4, a different ticket's title and an unavailable doctor. The last case
has no product verdict. Unverified capabilities remain open until measured.

Run `python3 scripts/qa_provider_trial.py evaluate --format json` to rehearse
both arms offline and print aggregate scores and the future canary runbook.
Detection counts confirmed defects over assigned defects. Unsupported findings
count false alarms over assigned clean controls. False passes and false failures
use only audited, independently ruled passes and failures respectively.
Matched accuracy requires both product verdicts. A failed doctor still counts
toward first returns as a missing return and appears in the cause comparison.

The provider evaluator checks evidence among returned verdicts. The trial also
counts reproducible evidence across **all** assignments and uses that stricter
check for paired evidence comparisons. It requires an audited bundle, complete
observations, a complete environment manifest with parity, and a verified reset
of an isolated database. The [scoring tests](../tests/test_qa_provider_trial.py)
cover missing evidence and an arm that always passes.

On a disposable checkout, run `python3 scripts/qa_benchmark.py run --format json`
to check the [frozen digest](../tests/fixtures/qa_provider_trial/manifest.sha256)
before either adapter runs. The [offline benchmark](../scripts/qa_benchmark.py)
reports the revision, UTC interval, elapsed seconds and aggregate counts.
A passing trial has six stopped arms, two agreeing pairs and two setup exclusions.
The [benchmark](../docs/architecture/qa-benchmark.md) also requires five blind
checks and four independent replay checks. The [benchmark tests](../tests/test_qa_benchmark.py)
verify that a missing, skipped or broken case fails the run even when the trial
passes. Routing remains inconclusive. For recurring host runs, the opt-in
[benchmark timer](../deploy/factory-qa-benchmark.timer) and
[service](../deploy/factory-qa-benchmark.service) run
[`deploy/qa-benchmark.sh run`](../deploy/qa-benchmark.sh) four times daily in UTC
against an isolated detached checkout of local `main` with a non-overlapping lock
and allowlisted environment. Each run writes a private (`0600`) redacted record
atomically under `${ORCH_STATE_DIR:-~/.local/state/factory}/qa-benchmark/runs/`
(`0700`), updates `latest.json`, prunes completed history to the newest 120
samples and clears `pending.json` only after the record lands.
The wrapper records a failure and exits nonzero if the child claims a pass
with incomplete or contradictory [evidence](../scripts/qa_benchmark.py).

`deploy/qa-benchmark.sh status` computes health without mutating state.
To find the last success, it rechecks the controls, counts and digest validity
and compares the reported revision with the wrapper's saved `checkout_revision`.
Older records without that field cannot establish success (see the
[schedule tests](../tests/test_qa_benchmark_schedule.py)).
It exits `0` only when the latest completed run passed within seven hours
and no orphaned `pending.json` remains, otherwise reporting `never-run`,
`latest-failed`, `stale` or `interrupted`.

## How much QA traffic should we plan for?

Before the first eligible job, record the UTC freeze time, both runners, rate
floors, noninferiority margin, minimum useful difference and planning assumptions
with [`criteria_from_mapping`](../lib/qa_provider_eval.py). Save the criteria,
their digest and the result of `prospective_sample_budget` together. The digest
identifies the inputs. Keep the dated record to establish when they were fixed.
The [evaluation CLI](../scripts/qa_provider_eval.py) exposes `budget` before
collection and `report` for replay. Pass the saved digest to `--frozen-digest`
to detect criteria changes. The [replay tests](../tests/test_qa_provider_eval.py)
compare SQLite and fixture output and check that the source files stay unchanged.

Plan equal arms for two rates, first-assignment return and evidence-backed
accuracy. For each baseline, use the minimum useful difference in the direction
with higher variance. The two-sided normal calculation uses pooled variance
under equality and separate variances under the alternative. Multiply the
unrounded count by `1 + (mean_cluster_size - 1) * icc` to allow for correlation
within a PR. Round assignments up, divide by mean assignments per PR and round
up again. The [larger target](../tests/test_qa_provider_eval.py) sets the budget
for each provider. Check that each metric has enough scored PRs in both arms.

Run [`evaluate_exploration_retention`](../lib/qa_provider_eval.py) with the
[saved digest](../docs/architecture/qa.md#frozen-qa-provider-evaluation).
It recommends retaining exploration only when the digest, minimum useful
effect and timing check out, both arms meet the budget and both exploration
lower bounds meet their floors. For each rate, the lower bound on exploration minus baseline
must also be at least the negative noninferiority margin. With valid, sufficient
data, an upper bound below a requirement calls for holding exploration.
Otherwise unresolved comparisons remain inconclusive. Routing stays a human
decision.

Missing independent grades are the exception. Each arm's `verified_yield`
counts original eligible assignments once. Its `confirmed` interval treats
every `ungraded_possible` assignment as wrong, and its `possible` interval
treats it as right. Only a first return with valid evidence and no known
error counts as `ungraded_possible`. A timeout or an ungraded return without
valid proof adds nothing to either bound. When either arm has
`ungraded_possible` assignments, the decision is rerun for both completions.
The accuracy margin uses the exploration `confirmed` yield against the
baseline `possible` yield, and the reverse. The accuracy floor uses the
exploration yield bounds only when exploration has `ungraded_possible`
assignments. When only the baseline is missing grades, the floor keeps the
exploration graded accuracy.

Missing scenario rulings get the same check. Each arm's
`accuracy_confirmed` counts every ungraded scenario as wrong, and its
`accuracy_possible` counts it as right when the return supports that
scenario's verdict, even if another scenario's evidence is missing.
The decision is also rerun with exploration `accuracy_confirmed` against
baseline `accuracy_possible`, and the reverse, for both the floor and the
margin. If the graded decision and any completion disagree, the result is
`inconclusive` (`missing-grades`), even when the graded upper bound alone
calls for a hold. A first-return failure holds under every completion, so it
still holds. The [replay tests](../tests/test_qa_provider_eval.py) cover the
hold, the retain, the quality floor, missing scenario rulings and the
reliability hold
(`test_missing_grades_render_inconclusive_decision_on_replay_and_preserve_controls`,
`test_missing_grades_that_can_breach_the_quality_floor_leave_the_decision_inconclusive`,
`test_missing_scenario_grades_that_can_breach_the_accuracy_floor_leave_the_decision_inconclusive`).

## Does the stage watch beat the fixed 420-second rule?

The [offline replay](../scripts/qa_stage_replay.py) scores the stage watch
and the fixed rule in `_slow_attempt_status` on the same snapshot times. Then
it reconciles both against outcomes held apart from the snapshots. It is
read-only and opens no database, network or provider.

```sh
python3 scripts/qa_stage_replay.py --project maxharris1/factory \
  --policy stage-budgets.json --snapshots snapshots/ --outcomes held-outcomes.json \
  --window-start 2026-12-01T00:00:00Z --window-stop 2026-12-15T00:00:00Z \
  --poll-seconds 300 --stale-after-seconds 60 --source held-out --frozen-digest <digest>
```

Freeze the spec before collecting any outcomes. Run once without
`--frozen-digest` and record `replay.spec.digest`. That digest covers the
policy, the window, the cadence, the staleness limit and `--fixed-seconds`.
A later run with a different spec exits 2.

Each snapshot file is `{"at": <epoch>, "attempts": [{"attempt": {"lane_id",
"run_id", "attempt", "runner"}, "role", "facts": [{"seen_at", "produced_at"?,
"fact"}]}]}`. A fact is a milestone name, `{"read": {...}}`, `{"stop", "at"}`,
`{"provider", "at"}`, `{"launch_failure"}`, `poll-missed`, `heartbeat` or
`observer-unavailable`. Snapshot times become the poll ticks, so the
argument order does not matter. A fact must first appear in the first
snapshot taken at or after its `seen_at`. Facts repeated in later snapshots
are read once. A fact that is newer than its snapshot, or that an earlier
snapshot should have held, would leak future data, so the command rejects it.
The outcome ledger is a list of `{"attempt", "pr", "kind", "launched_at",
"ended_at"}`. A product FAIL is returned work, like a PASS. A bundle is a
separate milestone that can arrive long after a healthy doctor check.

The report names no lane, run, PR or project. `inputs` holds digests of the
decoded snapshots and ledger. Read `promotion` as follows:

- `prs` counts independent PRs. Repeated attempts on one PR count once.
- `detected` and `false_warning` give PR counts with 95% Wilson intervals.
- `useful_lead` leaves out warnings followed by verified progress. Those are
  counted in `preceded_progress`.
- A poll without observation time scores `unknown`, never a detection.
- `ambiguous-early-warnings` withholds the stage claim when identical early
  warnings had opposite outcomes and the rest of the evidence fails the bar.
  The attempt-level figures stay in `reconciliation`.

`promote` requires held-out work with at least 20 timeout PRs and 20 useful
PRs. The stage watch must detect at least as many timeout PRs as the fixed
rule. Its median useful lead must be no shorter than the fixed rule's. It must
warn on fewer useful PRs, with the upper Wilson bound below the fixed rule's
false-warning rate. Fixtures (the default `--source`), smaller samples
and an always-abstain policy return `insufficient` or `hold`. See the
[replay and command tests](../tests/test_qa_stage_replay.py).

## Which revision passed?

[First-pass approval](../lib/eval_report.py) counts each reviewed PR once. If the
first valid builder ready names X and the first acted-on review approves Y, that
is one first approval. It provides no verdict for X. If the first decision was
REVISE, a later APPROVE never replaces it, even on the same revision.

For a comparison against **the original ready revision**, pin the first valid
[ready](../lib/dispatch/ready.py) per PR. Take the first eligible decision after
that event within the declared follow-up. Divide approvals on matching heads by
all first decisions on matching heads. Keep changed heads, missing identities,
no timely decision and incomplete follow-up separate. Never search forward for
a matching approval. If only tracker comments are available, label the result a
proxy because a posted comment may never have been accepted.

The [outcome scorecard](../scripts/factory_outcome_scorecard.py) instead anchors
its six-hour comparison to the **first review job**. Its exact-head rate measures
whether the first verdict matched that submission. It includes requests for
changes. Verify the anchor and verdict before comparing either rate to approval.

## Which review followed a fix?

[link_review_returns](../lib/eval_fix_outcomes.py) counts each eligible code
review REVISE strictly before the UTC cutoff. On the same project and PR, it
takes the next eligible builder ready and the next review matching that head.
Review rounds must advance when both verdicts name one. QA evidence checks
do not count. A matching REVISE also starts its own observation.

The [join matrix](../tests/test_eval_fix_outcomes.py) keeps four exclusions
visible alongside linked returns. Missing or mismatched handoffs are unmatched.
A replacement ready before review or a replacement verdict in the original
round supersedes the attempt. Tied times, colliding head prefixes and competing
reviews can make the link ambiguous. Work still awaiting a ready or review at
the cutoff is right-censored.

For each linked return, [classify_fix_evidence](../lib/eval_fix_outcomes.py)
looks up frozen verifier inputs by normalized project, PR and ready comment ID.
It records a posted pass, a reference to a declared receipt and a verified
result separately. One finding can have a verified result while the round
still lacks proof for another.

The [proof matrix](../tests/test_eval_fix_outcomes.py) distinguishes an absent
delta from an unusable one, such as a malformed section or one with no fixes.
For a usable delta, `verified_current_revision` requires a passing fix for
every blocking code finding (`f-<n>`) and verified receipts on the linked
review head. Criterion lines (`ac-<n>`) require no fix entry. A criterion
alone or a brief-only review earns no code credit. Partial coverage or stale
proof counts as `present_without_verified_pass`. An otherwise complete claim
with missing verifier inputs stays `unknown`.

Run `python3 -m lib.eval_fix_outcomes` for the [synthetic baseline](../docs/architecture/fix-outcomes.md).
The [frozen example tests](../tests/test_eval_fix_outcomes.py) reconcile linked
rounds and exclusions to all returns. Compare explicit repeats over linked
rounds within each evidence category. Each PR can contribute several rounds
and appear in more than one category. Keep brief-only work separate.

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

## Does an edited skill stop a failure builders keep repeating?

The [agent replay](../scripts/agent_replay.py) gives a small synthetic ticket to
Claude Code and grades the result with checks the agent never sees. Each
[case file](../tests/fixtures/agent_replay/running-since.yml) holds one ticket, its checkout, the
hidden checks, a known bad answer and a reference answer. The cases rewrite
failure patterns that reviewers kept blocking. They contain no transcript text.

`scripts/agent_replay.py verify` calls no model. It proves that the known bad
answer passes the `basic` checks and fails every `history` check, and that the
reference passes both. That validates the graders. It gives no score for an agent.

To try a change, edit the skills or the [brief template](../tests/fixtures/agent_replay/brief.md)
in a second checkout. Then compare both checkouts on a machine where `claude` is
signed in to a subscription:

```sh
python3 scripts/agent_replay.py run --model <exact id> --split development \
  --baseline <current checkout> --candidate <edited checkout> --repeats 3
```

Count one run per case, arm and repeat. A timeout or a run without a result
stays in `assigned` and never counts as a pass. Report `development` and
`holdout` separately. Edit against `development` only, and run `holdout` once on
the final version. First confirm that the baseline fails the `history` checks. If
it passes them, the case does not show the problem and cannot show a gain. The
[replay tests](../tests/test_eval_agent_replay.py) cover both arms, failed runs,
a signed-out CLI and an agent that edits a sealed test.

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
