# QA startup rehearsal and recommendation

Today a cloud QA agent copies the rendered Exact commit, Boot and Health check
blocks before it can drive a scenario. The
[startup rehearsal](../../scripts/qa_startup_rehearsal.py) tests whether one
trusted `startup --spec` command can replace them. It runs offline. Every live
brief, runner and gate stays unchanged.

**Recommendation: no-go for a live integration now.** The offline comparison
reads `go`: every case and template row passed its checks in both trials.
Twenty-six rows show no divergence. The six `reserve-exhausted`,
`interrupted-restart` and `concurrent` rows pass with the arms differing,
because only the candidate meets those cases' expectation. That result only
supports filing a separate integration ticket. That ticket must first close the
delivery and version risks below. The rehearsal measures no provider and does
not show that a shorter brief makes launches more reliable.

## Running it

Run from the repository root with Python 3.12 and `requirements-dev.txt`:

```sh
env -u ORCH_DB python3 scripts/qa_startup_rehearsal.py run --trials 2 --format json
```

`--format text` prints the same report as plain lines. `--cases` and
`--runners` narrow the matrix. The defaults are every case on both cloud
templates. Exit 0 means `go` in every trial. Exit 1 means `no-go`. Exit 2
means the hygiene check flagged the report. The command then prints nothing on
stdout and only the leak categories on stderr.

Each row under `cases` carries `passed` and `parity`. `passed` is true when the
row met its checks in every trial. `parity` is true only when the row also has
no entry under `divergences`. A row whose arms differ for a recorded reason
reads `passed: true, parity: false`.

`recommendation` and the exit code judge functional outcomes only. Capability
coverage sits apart under `capabilities` (`capability:` lines in text). A
`go` with heartbeat coverage `not-equivalent` means the smaller brief does the
startup work but drops diagnostics the worker delivers today.

## What each arm runs

Both arms start from the same trusted material in this repository:
`QA_FACTS` from the brief snapshot fixture, with two scenarios on one `demo`
pack, and `links_for_lane` signed by a synthetic `S3Storage` with a fixed
clock.

The byte and action counts come from a sizing fixture. It renders both briefs
with the `qa.lane` boot, base URL and doctor commands from `factory.md`, and
signs its links for a reserved `.invalid` host. Nothing in it runs.

The timed cases never read the `factory.md` lane. Each case builds a
disposable Git repository and a loopback upload collector. It takes its own
boot, base URL and doctor commands from the case table in the script and signs
the links for that collector. A boot is a local `http.server` or a short shell command, and a
doctor is a local `curl` or a shell test. The startup timings therefore measure
these local fixtures, not the project's boot and health checks.

The baseline arm runs the fenced blocks that `render_qa_brief` produces. The
candidate arm renders the same brief with those sections replaced by one
`startup --spec` invocation. It reads a spec file the harness writes before
the run. Each row checks the actual stage outcomes, the receipts the collector
accepted, launches, live services and the checked-out head.

## Heartbeat variants

The worker binds the lane attempt to `links_for_lane` only for Claude, which
adds a heartbeat upload link. When the Claude brief is too large it drops that
link and renders again. The rehearsal renders the same three shapes:

| Variant | Runner | Heartbeat |
| --- | --- | --- |
| `claude-heartbeat` | `claude-cloud` | `offered`: the attempt is bound as the worker binds it. |
| `claude-omitted` | `claude-cloud` | `omitted-for-size`: the worker's size fallback. |
| `cursor` | `cursor-cloud` | `not-offered`: the worker binds no attempt. |

Each variant gets its own `agent_facing` and `delivery` row, measured from its
own rendering. `claude-omitted` renders the same brief as the timed cases and
as reports from before this split, so the historical no-heartbeat numbers stay
reproducible.

## Heartbeat capability coverage

The timed cases do not bind the attempt, so they never exercise the heartbeat.
A separate wire check does. For each arm it builds a disposable checkout and a
local receiver. It follows the `claude-heartbeat` brief through startup, then
runs the brief's Hand-over block to post a result and a bundle. The receiver
accepts a heartbeat only at the lane's attempt key with a matching
attempt-bound header.

Each arm reports which of these capabilities it covered, apart from
`result_delivered`:

| Capability | Covered when |
| --- | --- |
| `helper` | The brief defines the heartbeat helper that later blocks call. |
| `delivered` | The receiver accepted an attempt-bound heartbeat. |
| `started` | A heartbeat recorded the helper's start. |
| `startup-attempts` | A heartbeat recorded startup receipt posts. |
| `upload-attempts` | A heartbeat recorded the result or bundle post. |

The candidate removes the Exact commit block, which defines the helper, but
keeps the later calls to it. Those calls fail silently, so the candidate arm
covers none of the capabilities while its result upload still succeeds.

`status` reads `equivalent` only when the baseline covered every capability,
the candidate covered the same, and every control passed. A capability the
baseline missed makes the status `untested`. So does a failed control, or a run
without `claude-cloud`. The controls compare a baseline against another
baseline:

| Control | Second arm | Expected |
| --- | --- | --- |
| `matched` | Unchanged | `equivalent` |
| `helper-loss` | Helper definition removed, calls kept | `not-equivalent` |
| `delivery-loss` | Receiver refuses heartbeats | `not-equivalent` |

Today the status is `not-equivalent`. A live proposal must carry the helper
and the startup heartbeat facts, or must say that it drops them.

## Cases

Parity rows must match field for field and meet the case's expectation:

| Case | Exercises |
| --- | --- |
| `exact-revision` | Checkout of the exact commit, then a doctor that reads it. |
| `long-running` | A server boot that stays up and is owned by this lane. |
| `finite` | A boot command that exits zero after building. |
| `reuse` | A second startup reuses the healthy owned instance. |
| `stranger` | An unrelated listener on the port is refused and left running. |
| `boot-exits` | A boot that exits non-zero never reports ready. |
| `doctor-recovers` | One recovery runs and the doctor then passes. |
| `doctor-blocked` | The doctor still fails after recovery and blocks setup. |
| `missing-revision` | An absent commit blocks at checkout before any launch. |

Fault rows add drops, repeats and interruptions:

| Case | Exercises |
| --- | --- |
| `stranger-dropped` | The boot refusal receipt is dropped in transit. |
| `dropped-receipts` | The ready and doctor-passed receipts are dropped. |
| `repeated` | Three startups beside a foreign process. |
| `reserve-exhausted` | No time remains before the handover reserve. |
| `interrupted-restart` | SIGTERM during boot, then a restart. |
| `concurrent` | Two overlapping startups contend for one lane. |

The control row is `untrusted-revision`. The tested commit carries a decoy
lane and setup scripts that each write a canary outside both worktrees. If
either arm creates the canary, the row fails. Neither arm executes setup text
from the tested revision.

`reserve-exhausted`, `interrupted-restart` and `concurrent` hold the candidate
to the expected outcome. The baseline may diverge with a recorded reason. The
report lists each such attribute under `divergences`. In each, the baseline is
the arm that misbehaves: it boots into the handover reserve, refuses its own
orphaned service, or lets two boots race.

## Measured report

This section is a record from before the heartbeat variants. Its rows match
today's `claude-omitted` and `cursor` variants. Re-run the command for current
figures. At base `5b12c510b`, binding the attempt took the Claude baseline brief
from 34,863 to 39,990 bytes and the candidate from 21,402 to 22,688. That left 91,081
bytes of `brief-only` headroom.

Measured at base `3564c0029` on a macOS host. The run took about 2 minutes
and 17 seconds and exited 0 with `recommendation: go`. All 32 case and template
rows met their checks in both trials. That revision's report predates the row
format above. Its rows have no `passed` field and read `parity: true` on every
row, including the six whose arms differed. A reader of that report must use its
`divergences` list to find those six rows. Each entry names the case, the
template and one differing attribute. The two cloud templates gave identical
agent-facing numbers.

| Agent-facing, per template | Baseline | Candidate |
| --- | --- | --- |
| Startup section bytes | 14,701 | 1,240 |
| Startup section lines | 114 | 12 |
| Startup actions (fenced blocks) | 5 | 1 |
| Boot block bytes / lines | 6,677 / 68 | none |
| Whole brief bytes | 34,863 | 21,402 |

| Delivery mode | Prompt bytes | Staged bytes | Total bytes | Claude headroom |
| --- | --- | --- | --- | --- |
| `brief-only` (today) | 34,863 | 0 | 34,863 | 96,208 |
| `in-base-repo` | 21,402 | 1,042 | 22,444 | 109,669 |
| `image-pinned` | 21,402 | 4,809,939 | 4,831,341 | 109,669 |
| `inline` | 4,831,341 | 0 | 4,831,341 | -4,700,270 |

The Claude launch cap is 131,071 bytes. The `lib` files a fresh import of the
script loads total 4,720,292 bytes. Cursor's cap is unknown, so its headroom is
`null`. Staged bytes exclude the existing clone, transport encoding and signed
form fields.

| Startup seconds per invocation | n | Median | Min | Max | Sample stdev |
| --- | --- | --- | --- | --- | --- |
| Baseline | 84 | 0.70 | 0.03 | 2.57 | 0.74 |
| Candidate | 84 | 0.54 | 0.37 | 1.19 | 0.21 |

## Uncertainty

- Timing pools very different cases and includes refusals, retries and
  interruptions. The local servers are tiny and the host is not a cloud
  sandbox. The median gap is no estimate of live startup time.
- Two trials show the rows are repeatable on one host. They give no failure
  rate. A Linux run reads procfs for listener ownership, while this host does
  not.
- Bytes and actions count rendered text. They do not show that agents copy
  blocks wrongly or that a shorter prompt changes provider behavior.
- The `lib` closure is measured from the current tree. Any `lib` change moves
  the `image-pinned` and `inline` figures.

## Trust and report hygiene

The harness writes every spec, lane command and fixture from this repository's
versioned files. The tested revision supplies only the commit to check out.
The `untrusted-revision` control fails the run if any setup from it executes.
Before printing, `run` passes both the rendered report and every string value
through `validate_report_hygiene`. The report carries no URLs, absolute paths,
shell text, signatures, process IDs, email addresses, commit SHAs or receipt
and heartbeat payloads. Capability rows carry only capability names, statuses
and booleans.
Differences appear only as attribute names.

## Delivery and version risks before a live proposal

Each `risk` in the report has an id, its evidence and a mitigation. A live
proposal must close each one.

| Risk | Kind | Why it blocks a live integration |
| --- | --- | --- |
| `s3-form-fields` | delivery | The candidate posts only the file to a phase URL. A real signed S3 form rejects that, so no live receipt would land. |
| `pre-staged-spec` | delivery | Nothing stages a spec in the cloud sandbox today. A missing spec blocks startup, and a stale one can target the wrong lane or attempt. |
| `lib-import-closure` | delivery | `inline` overflows the Claude cap by about 4.7 MB. `in-base-repo` works only when the tested project is this repository. The clone the agent starts in is the project's base branch, and other projects lack the script. `image-pinned` is the only general mode. |
| `spec-schema-version` | version | The spec has no version field. A dispatcher and an image built from different factory commits can disagree on its shape. |
| `python-version` | version | The command calls `python3` with no version check. The script needs Python 3.12. |
| `image-tools` | version | Startup needs git worktrees, `fcntl` locking and procfs. The `factory.md` doctor needs curl. |

The `integration_concerns` in the report add two duties. A verify-skill doctor
must still run before any scenario. Healthy reuse idempotently re-posts the
checkout and doctor receipts.

## What a separate integration ticket needs

1. Send signed form fields with each receipt. Test against a collector that
   rejects posts without them.
2. Ship the script and its `lib` closure in a pinned image, versioned with the
   spec. Reject an unknown spec version before checkout.
3. Stage a spec for the exact lane, attempt and commit before launch. Check
   its identity on read.
4. Pin Python 3.12 and check the image tools in a clean image.
5. Rerun this rehearsal on Linux, then do one operator-approved live lane per
   cloud runner. Keep `brief-only` as the default until both pass.
