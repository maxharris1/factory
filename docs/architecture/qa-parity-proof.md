# Independent QA replay for saving a note

The [notes app](../../tests/fixtures/local_parity/app.py) returns the submitted
body and a new ID. A successful response alone misses a truncated write.
The [replay](../../tests/test_qa_outcome_replay.py) reads that ID through a
separate read-only SQLite connection and checks that the Add button fits
the phone viewport.

## Deterministic fixture

Run from a clean checkout with the repository's Python dependencies. Use a
fresh directory because pytest clears its base directory on startup.

```sh
proof=$(mktemp -d)
env -u ORCH_DB python3 -m pytest -q -s -p no:cacheprovider \
  --basetemp="$proof" tests/test_qa_outcome_replay.py
cat "$proof/replay0/index.md"
```

Open the generated `index.md` in a Markdown viewer. Each case links to its
own artifacts under `qa/notes/<case>/`. Keep the directory together while
inspecting it, then discard it. Without `--basetemp`, the suite can remove
the files at exit. The tests use loopback and disposable databases. They
never launch a cloud agent, Docker container or paid service.

| Case | Expected diagnosis | Observed in the fixture | Evidence under lane-1 |
| --- | --- | --- | --- |
| pass | verified | POST returned 201 and echoed `parity-interaction`. Row 2 retained the full text. Add ended at x=390. | `save/pass-test-output.txt`, `comparison.json` |
| truncated | product-defect | Same 201, ID and echo. An insert trigger shortened the persisted value to `parity`. The control retained all 18 characters. | `save/pass-test-output.txt` and the matching lane-2 output |
| overflow | product-defect | The row matched. Add moved from x=346 to x=348 at width 44. Its right edge crossed the 390 px viewport by 2 px. | `comparison.json`, `Notes.png`, `save/after-screenshot.png` |
| outage | setup-failure | The service exited with code 1 and `fixture service offline` before readiness. The lane operator owns recovery. Product behavior remains inconclusive. | `boot.txt` |

Lane 1 names the full checkout SHA. Lane 2 runs the unmodified control on a
fresh copy of the same seed. Its synthetic base ID is the Git blob ID of
the fixture app. The fixed scenario, method and requirement stay the same.
The replay checks the stored lane manifests and compares QA's diagnosis
with the independently specified expectation for each product case.

The images are deterministic renderings of the button rectangle. The
[visual comparator](../../lib/qa_visual_evidence.py) checks the pinned still,
screenshot receipt and supplied geometry. The shift equals the allowed
position tolerance, so overflow alone must still fail. A live browser
measurement needs the separate rehearsal below.

For `absent-pass` and `absent-failure`, the evidence reader sees an empty
store, then only an optional probe. In both runs the fixed output is
absent. The cause stays `unknown` and the verdict inconclusive. The
`moved` case keeps the artifacts but changes the current head. Start a
fresh run for that revision. Optional exploration cannot replace fixed
evidence or change the tested revision.

## Opt-in real runner rehearsals

[Factory configuration](../../factory.md) names two cloud runners. Each
requires a separate operator-approved session and consumes existing quota.
Neither has been exercised by the offline replay. Use an already configured
QA host and a disposable checkout of the same full SHA for each. Record
the SHA before starting. Smoke checks only test readiness. A skip, a
fallback to the other runner or a successful ping gives no journey proof.

### claude-cloud

Run `orch qa smoke --repo maxharris1/factory --runner claude-cloud` in the
worker environment. After all checks pass, open a fresh Claude Code cloud
session in the existing `factory-qa` environment mapped for this repository.
Give it the [live procedure](#live-procedure) and the pinned SHA. Save the
session ID and evidence under `claude-cloud/<sha>/<run-id>/`. Stop the
session and confirm it has ended, including on timeout.

### cursor-cloud

Run `orch qa smoke --repo maxharris1/factory --runner cursor-cloud` in the
worker environment. After all checks pass, start a separate Cursor cloud
agent for the same repository and ref with the repository's configured
environment. Disable automatic PR creation. Give it the [live procedure](#live-procedure)
and SHA. Save the agent ID, final observations and artifacts under
`cursor-cloud/<sha>/<run-id>/`. Stop the agent and confirm it has ended even
if its conversation was interrupted.

### Live procedure

1. Check `git rev-parse HEAD` against the requested SHA. Stop on mismatch.
   Use only scratch data. Run the existing Chrome journey in the session.

   ```sh
   env -u ORCH_DB python3 -m pytest -q -rs \
     tests/test_local_qa_capabilities.py::test_clean_boot_journey_in_headless_chrome
   ```

2. In that environment use [the lane helper](../../tests/test_local_qa_capabilities.py)
   to boot a fresh seeded app for each case. In a real browser at 390 × 844
   CSS pixels set `#note-submit` to fixed position, top 20 px, left 346 px,
   width and height 44 px with border-box sizing. Submit `parity-interaction`.
   Capture the 201 response, query row 2 independently, measure
   `getBoundingClientRect()` and save the screenshot and measurements.
3. Repeat with the replay's truncation trigger installed before submit.
   In a separate clean lane move only the button to left 348 px. For
   the outage, start the replay's failing boot script instead of the app
   and retain stderr. Withhold the fixed output from an evidence read and
   check that neither an optional observation nor the 201 fills the gap.
4. Record the runner, environment, run and lane IDs, SHA, diagnosis,
   observations, artifact links and hashes before comparing with the table.
   Keep probe notes separate. Mark missing evidence or unavailable browser
   coverage inconclusive and report setup problems separately. Stop the app
   and remove the scratch database on every exit. Retain only sanitized
   evidence. These rehearsals leave [gate policy](qa.md) and sign-off unchanged.
