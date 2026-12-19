# Hosted Cursor versus Claude pair

The [hosted pair command](../../scripts/qa_hosted_pair.py) runs the first
authorized clean control on real Cursor and Claude cloud arms. It wraps the
[offline preflight](qa-trial-preflight.md) and adds the bound
[trial profiles](qa-trial-profiles.md), a live usage meter and the durable
[trial limits](qa-trial-limits.md). By default it refuses offline. It
launches only after every check below passes, and it launches at most one
pair for each ledger directory.

## Run it

```sh
python3 scripts/qa_hosted_pair.py --evidence FILE --pair FILE --ledger-dir DIR --launch
```

Run it in the queue's environment, with `ORCH_DB` and `ORCH_STATE_DIR` left
as the queue sets them, so the isolation checks can see production state.

The command has no approval, meter, cap or confirmation flag. Operator
decisions come only from the evidence file that the
[preflight](qa-trial-preflight.md#evidence-file) defines. Without `--launch`
the command reports `no-go` with `launch-not-requested`. An unknown option
exits `2` with a fixed usage line that does not echo the arguments.

The shipped command has no provider transports, so `--launch` with valid
inputs still refuses with `transports-unavailable`. Tests drive the same
entry point over local fakes only.

## Pair file

The pair file is one JSON object with exactly two keys:

- `repo` names the repository both arms check out.
- `arms` holds one object for `claude-cloud` and one for `cursor-cloud`.

Each arm has exactly these keys:

| Key | Content |
| --- | --- |
| `model` | The pinned model, or `null` for the provider default |
| `effort` | The requested effort, or `null` |
| `environment` | The provider environment or machine name |
| `work_root` | An absolute, empty directory that only this arm uses |
| `lane_id` | The lane ID the arm reports under |
| `capabilities` | The provider's frozen models reply |

## Refusals

Every refusal prints one redacted assessment with `decision` `no-go` and
`launch_permission` `none`, then exits `1`. A refusal never prints a path or
an input value.

`input_unknowns` adds these to the preflight unknowns: `pair`,
`arm:<provider>` (`arm:claude-cloud`, `arm:cursor-cloud`),
`capabilities:<provider>` (`capabilities:claude-cloud`,
`capabilities:cursor-cloud`) and `ledger-dir`.

| Reason | Meaning |
| --- | --- |
| `launch-not-requested` | `--launch` was not given. |
| `pair-invalid:pair` | The pair file is unreadable, not an object or has other keys. |
| `pair-invalid:repo` | `repo` is not a non-empty string. |
| `pair-invalid:arms` | `arms` is not an object, names another provider, or the two arms share a runner or work root. |
| `pair-invalid:<provider>` | The arm has missing or extra keys, or a relative `work_root`. |
| `capabilities-refused:<provider>` | The frozen capabilities reply does not parse. |
| `ledger-invalid` | The ledger path is not a directory, or its parent is missing. |
| `ledger-not-isolated` | The ledger overlaps production state or a receipt root. |
| `transports-unavailable` | No provider transports could be built. |
| `ledger-used` | The ledger directory already holds a ledger. |
| `profile-unbound:<provider>` | The requested profile does not bind to the advertised capabilities. |
| `work-root-not-fresh:<provider>` | The work root is not empty, is a symlink, differs from the runner's, or overlaps the ledger, production state or a receipt root. |
| `meter-not-live` | Either provider's usage reading is missing, stale, untrusted or exhausted. |
| `stop-capability-unreachable:<provider>` | The runner cannot reach the provider to stop an arm. |

The preflight reasons, such as `readiness-not-qualified`, also appear.

## At the launch boundary

Each arm checks its binding again just before it calls the provider. A
mismatch fails that arm's start and stops the pair:

- `binding-mismatch:profile`: the profile no longer binds the same way.
- `binding-mismatch:environment`: the environment fingerprint changed.
- `binding-mismatch:arm`: the arm's runner or work root changed.
- `binding-mismatch:payload`: the work is not blinded, or differs from the first arm's.
- `binding-mismatch:target`: the readiness, its pair or providers, the revision or the fixture digest changed,
  or the Gemini workspace names another revision.
- `binding-mismatch:work-root`: the work root is no longer fresh.
- `binding-mismatch:arm-id`: an observation named another arm.
- `arm-already-attempted`: the arm was already launched once.

The ledger also reads the live meter before each reservation. It refuses with
`preflight-not-allowed` when the meter is no longer live,
`provider-limit-reached` when the arm's attempt is used and `trial-stopped`
after any stop.

## Record

After a launch the command writes `pair-record.json` with mode `0600` inside
the ledger directory, then prints the same JSON. The record is redacted. It
holds no agent ID, path, environment name or payload.

| Field | Content |
| --- | --- |
| `assignment` | The arm order, each `lane_id` and the grouped payload digest |
| `served_profile` | The model and attribution each arm proved, or `null` if it never returned |
| `stages` | Each arm's stages, such as `reserved`, `launched` and its outcome |
| `browser_evidence` | `verified`, `unverified` or `not_observed` per arm, from the arm's own instrumentation check |
| `spend` | The reserved worst case per provider and in total; `measured` stays `unknown` |
| `shutdown` | See below |
| `reasons` | Each arm's reason codes |
| `pair` | `claude-gemini-neon-clean-v1` on a Gemini versus Claude record. A Claude versus Cursor record has no `pair` key. Every other field lists the record's own pair's providers |
| `routing_authority` | Always `none` |
| `launch_authority` | Always `none` |

`shutdown` has four fields:

- `stop_confirmed`: per arm, `true` or `false` when the ledger stopped it,
  `null` when no stop was needed.
- `terminal_confirmed`: per started arm, whether a final status read after
  the pair said the arm `ended`. An arm that never started is `null`.
- `escalation_required`: `true` when the ledger needs escalation or any
  `terminal_confirmed` value is `false`.
- `unconfirmed_stop_count`: stops the ledger could not confirm.

## Exit codes

- `0`: both arms returned and no escalation is required.
- `1`: any refusal, any other outcome or `escalation_required`.
- `2`: an unknown option, `unsafe hosted pair record` when the record could
  not be written safely, or `unsafe hosted pair assessment` when a refusal
  would leak a private value.

## Escalation and interruption

When `escalation_required` is `true`, confirm every started arm by hand in
the provider's console. End any arm that is still running, then note the
result beside the record.

`SIGINT` or `SIGTERM` during the pair counts as an operator stop. Before
either arm starts, including the first, the ledger checks for a stop around
the final meter read and again before calling the launcher. A signal during
that read leaves the arm `not_launched` with no reservation. See the
[stop and accounting rules](qa-provider-trial.md#stop-and-report) for a
signal that races with the launch. The ledger stops each started arm and
asks the provider to confirm. If the process dies before it writes the
record, treat the pair as escalated and check both consoles by hand.

## One pair per ledger

A ledger directory serves one pair. Running the command again on the same
directory refuses with `ledger-used`, whether the pair succeeded or not. A
new ledger directory is a new trial and needs a new approval in the evidence
file.

A successful pair grants no routing or launch authority. It is one
observation for the [provider trial](qa-provider-trial.md), not a routing
change.

## Gemini versus Claude assessment

`assess_neon_pair` in the [hosted pair library](../../lib/qa_hosted_pair.py)
checks Gemini versus Claude evidence offline for the separate pair
`claude-gemini-neon-clean-v1`. It is library code only. It has no command,
launches nothing, and returns the preflight's assessment with
`launch_authority` `none`. The original preflight `assess` still accepts only
Claude versus Cursor evidence and refuses Neon evidence.

The Neon evidence is one object with exactly these keys:

- `receipts`: one live receipt for `claude-cloud` and one for `gemini-trial`.
- `target`: the frozen revision and manifest digest.
- `opt_in` and `approval`: pair records whose `pair` is
  `claude-gemini-neon-clean-v1`, with the target's `revision` and
  `manifest_digest`.
- `stop_capability`: a pair record with only `pair`
  (`claude-gemini-neon-clean-v1`) and `confirmed_providers`. It carries no
  target, and an extra key refuses as `evidence-invalid:stop_capability`.
- `meter`: the static meter observation.
- `teardown`: the Gemini [stop check](qa-gemini-stop-check.md) proof, with
  `recorded_at` and `result`.

Each missing key is an input unknown: `receipt:gemini-trial`, `teardown` and
the preflight's other unknowns. A record without a `pair` key, such as the
original opt-in, refuses as `evidence-invalid:<name>`. A pair record that
names `claude-cursor-clean-v1` refuses as `opt-in-pair-mismatch`,
`approval-pair-mismatch` or `stop-capability-pair-mismatch`.

Offline, the teardown proof must parse, pass every case and stay fresh. It
refuses as `teardown-proof-missing`, `teardown-proof-refused` or
`teardown-proof-stale`. The runtime and profile match needs the real Gemini
runner and lane. Preparation checks it, and launch checks it again, as
`teardown-proof-mismatch`.

## Gemini versus Claude preparation

`prepare_neon_pair` in the [hosted pair library](../../lib/qa_hosted_pair.py)
checks everything a Neon launch needs before any provider call. It takes the
Neon evidence, the two arms, the repository, the meter readers, the ledger
directory and the environment. It returns `PreparedNeonPair`: the arms, the
authorization, the blinded payload, the live meter and the ledger directory.
It raises `NeonRefusal`, whose `reasons` are the sorted refusal codes.

The caller passes no target, readiness report or teardown proof. Preparation
copies the evidence once and builds all three from that copy, so later edits
to the caller's evidence change nothing.

It checks in this order and stops at the first stage that refuses:

1. Inputs. The Neon assessment must be `go`. Each assessment unknown, a
   missing arm, a missing ledger directory and a missing meter reader refuse as
   `input-unknown:<name>`, for example `input-unknown:teardown`,
   `arm:<provider>`, `ledger-dir` or `meter-reader:<provider>`. The
   assessment's own reasons pass through, so Claude versus Cursor evidence
   refuses as `evidence-invalid:opt_in`.
2. Arms. A Cursor arm, a Cursor runner in the Gemini slot, an unpinned Gemini
   or overlapping work roots refuse as `pair-invalid:arms`. A Claude profile
   that does not bind refuses as `profile-unbound:<provider>`.
3. Ledger. A non-empty ledger from either pair refuses as `ledger-used`. A
   ledger path that is not a directory, or whose parent is missing, refuses as
   `ledger-invalid`. One inside production state or a receipt root refuses as
   `ledger-not-isolated`.
4. Work roots. Each root must be the runner's configured root, not a symlink,
   absent or empty, and apart from the ledger, production state and the
   receipt roots. Otherwise it refuses as `work-root-not-fresh:<provider>`.
5. Payload. Both receipts must blind to the same payload, or it refuses as
   `payload-mismatch`. A payload that leaks a model, environment or lane id
   refuses as `payload-unsafe`.
6. Launch binding. Each arm must pass the same checks launch runs on it,
   or it refuses with the `binding-mismatch:*` code launch would raise. So a
   Claude environment that differs from its bound fingerprint refuses as
   `binding-mismatch:environment`, and a Gemini workspace at another revision
   refuses as `binding-mismatch:target`.
7. Teardown. The proof must match the Gemini runtime and the lane that would
   launch, or it refuses with a `teardown-proof-*` code. It must also stay
   fresh until Gemini's latest start, `MAX_ARM_TIMEOUT_SECONDS` plus
   `POLL_SECONDS` after preparation starts, or it refuses as
   `teardown-proof-stale`. `assess_neon_pair` keeps the full
   `DEFAULT_MAX_AGE_SECONDS` limit offline.
8. Meter. Claude and Gemini readings must both be live, or it refuses as
   `meter-not-live`.
9. Stop. Each runner's `ping` must answer, or it refuses as
   `stop-capability-unreachable:<provider>`.
10. Runway. Stage 7's window is checked again on a fresh clock read, so meter
    reads and pings that use up the window refuse as `teardown-proof-stale`.

Stages 1 to 7 read no meter and ping no runner. Stage 8 pings no runner.
Preparation never opens a ledger, writes a file or launches a runner. Only
launch does.

## Gemini versus Claude launch

`launch_neon_pair` in the [hosted pair library](../../lib/qa_hosted_pair.py)
takes the same inputs as `prepare_neon_pair`, plus an operator whose
`stop_requested` ends the pair. It runs `prepare_neon_pair` first, so every
preparation refusal raises `NeonRefusal` before any ledger write or launch.
There is no command for it.

It then runs Claude and then Gemini on a ledger tagged
`claude-gemini-neon-clean-v1`:

- Before it opens the ledger, it checks stage 10's window again on a fresh
  clock read. A delay after preparation that used up the window raises
  `NeonRefusal` with `teardown-proof-stale`, and neither arm starts.
- Each reservation uses that arm's cap from the Neon approval. The ledger
  re-checks the Neon authorization and reads both meters again before each
  reservation. It allows one attempt per provider and two in total, so a third
  attempt refuses as `provider-limit-reached` and `total-limit-reached`.
- A Claude versus Cursor ledger cannot serve it, and Claude versus Cursor
  approvals cannot reserve on it. A second run on the same directory refuses
  as `ledger-used`.
- Before either launch, including Claude's, a stop or unreadable operator
  control leaves that arm `not_launched` with `operator_cancelled`. Both arms
  follow the [same checks](#escalation-and-interruption) around metering
  and launch. A meter that is no longer live leaves the arm
  `not_launched` with `preflight-not-allowed`.
- Gemini's launch re-checks the teardown proof. If a slow Claude launch let
  the proof go stale, Gemini's reservation stays charged, its runner is never
  called, and it is recorded `failed_start` with `launch-failed`.

It writes `pair-record.json` with the `pair` key set to
`claude-gemini-neon-clean-v1` and returns the launch and the record. When the
record cannot be written it raises, and the ledger keeps the charge.

## Reconcile the two pairs

`reconcile_pairs` in the [hosted pair library](../../lib/qa_hosted_pair.py)
takes the text of one Claude versus Cursor `pair-record.json` and one Gemini
versus Claude `pair-record.json`. Either one can be `None` when that pair has
no result. It reads nothing else, writes nothing and starts no subprocess.
There is no command for it.

It returns a `PairReconciliation`. Its `kind` is always `functional-smoke`.
The result only checks that each pair ran. It is not an evaluation.
`routing_authority` and `launch_authority` are always `none`. `pairs` has one
entry for `claude-cursor-clean-v1` and one for `claude-gemini-neon-clean-v1`,
and each entry has a `status`:

- `recorded`: the record matched its slot. The entry lists the pair's
  `providers`, the record's `escalation_required` and one `arms` entry per
  provider. Each arm's `stages`, `reasons`, `browser_evidence` and
  `stop_confirmed` are copied unchanged. Its `outcome` is its last stage, so
  `failed_start`, `not_launched` and `stopped` arms stay visible.
- `missing`: no record was given for the slot. Nothing is inferred for it.
- `invalid`: the record failed its slot's checks. The entry's `reasons` list
  one or more of these codes:
  - `record-unparseable`: the text is not a JSON object, holds `NaN` or
    `Infinity`, or has malformed stages or reasons.
  - `record-pair-mismatch`: the `pair` key does not fit the slot. A Claude
    versus Cursor record has no `pair` key, and a Gemini versus Claude record
    has `claude-gemini-neon-clean-v1`.
  - `record-providers-mismatch`: the arm order or any per-arm field lists
    providers other than the slot's own pair's providers.
  - `record-authority-invalid`: `routing_authority` or `launch_authority` is
    not `none`.

A bad or missing record never changes the other pair's entry. The two Claude
arms stay under their own pair. The result builds no three-arm matched triple,
picks no winner and compares nothing across pairs. It leaves the original
recurring controls, manifests and routing unchanged. Its `render` refuses
output that is unredacted, holds a private path or holds an ungrouped hex
value.

## What it never writes

The command writes only the ledger directory, the two arm work roots and
the runners' own config and cache directories. It never opens the queue
database at `ORCH_DB` and never runs `gh`. Apart from the provider runners'
own calls it starts no subprocess. It changes no GitHub state, scheduler,
gate or routing setting. The
[hosted pair tests](../../tests/test_qa_hosted_pair.py) prove this with an
audit hook over a local pair.
