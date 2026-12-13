# Dashboard QA Run

Open a QA verdict on the Ticket page, compare the scenarios with their proof and decide whether to request changes. The ruling row records a separate judgment about QA's call.

## Sub-features

- `qa-run-verdict` shows the verdict, verified count and run details above the scenario table. Criteria skipped in live QA have separate rows.
- `qa-run-lanes` links the run to lane recordings and cloud sessions.
- `qa-run-proof` shows what the lane expected and saw, its findings, screenshot, test output and file status for the selected scenario.
- `qa-run-sign-off` ties an answer to the tested head and collects notes for a change request.
- `qa-run-ruling` asks whether QA judged the run correctly.
- `qa-run-phone` opens proof directly under the selected row.
- `qa-run-waiting` replaces waiting rows with verdicts when a running lane reports.

## How to get to it (user POV)

1. Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/`, note the `live` job and click `Open the Floor`. Click its tile and choose `Sign in with GitHub` in the run view.
2. In the same browser open `/ticket.html#t=maxharris1%2Ffactory%237`. Click `qa r1 failed` in the strip of runs.
3. Select a scenario to read its proof. Use `Lanes` under the table to open a recording.

## Driving it with verify-factory

Use the default boot and pass `Doctor` in `../SKILL.md`. See [Session Drawer](./dashboard-session-drawer.md) for the fixture preconditions. Set up **Proof** before navigating. Wait for `#link-text` to read `LIVE` and fonts to load on each dashboard page.

### Read the held run on maxharris1/factory#7

- **Sign in.** Open `/session-drawer/`. Read `<live>` from `#drawer-jobs`, `<run>` from `#drawer-qa-run` and `<running>` from `#drawer-qa-live-run`. Click `Open the Floor`, then `a.tile[href$="&job=<live>"]`. Click `Sign in with GitHub` in `#run-thread`. Wait up to 15 s for `qa-approver` and the `LIVE` run badge.
- **Verdict.** Open `/ticket.html#t=maxharris1%2Ffactory%237`. Click the `qa` cell's `a.tb-pick`. Expect `aria-current="true"` on its `.tb-cell`. In `.qa-head`, check the `FAIL` chip, `2 of 4 verified`, `local-docker · full · 2 lanes` and `1 scenario failed, and it passes without this change. 1 needs your eyes.` The sign-off buttons are `Merge OK`, `Request changes…` and `Re-run QA`.
- **Scenario table.** Count four `tr.qa-row:not(.qa-off)` rows under `Id`, `Scenario` and `Verdict`. Expect `qa-1` verified, `qa-2` failed, `qa-3` verified and `qa-4` marked `needs you`. Each shows its matching criterion from `ac-1` to `ac-4`. The separate `tr.qa-off` reads `ac-5`, `Needs a real GitHub merge, which the lane cannot do.` and `not run live`. It has no `aria-selected`. Save `after-screenshot.png`.
- **Lanes.** In `.qa-lanes` check `1 · this change · reported` with a `replay` link ending in `&qa=<run>&lane=1`, then `2 · before it · reported` with `cloud session ↗`. Stay on the run for the proof checks. Follow [Dashboard QA Lane](./dashboard-qa-lane.md) to drive the replay.
- **Initial proof.** The failed row has `aria-selected="true"`. Beside the table, `#qa-proof` starts with `qa-2 · ac-2`, `failed twice` and `passes without this change`. Check `The sign-off bar stayed disabled after the run loaded.`, the `[blocking]` finding and the `.qp-pre` output `Criterion 2 reads as the brief says.` The file links read `Pass-test output`, `Video of the scenario` and `Browser trace`.
- **File states.** Click `qa-3`. Expect `qa-3 · ac-3` with no chips. Click `qa-4` for `qa-4 · ac-4`. Above the file list, expect `after-screenshot.png` as the image inside `a.qp-frame`. There are exactly two `.qp-file` rows. The `Pass-test output` link warns `does not match the lane's report: sha256`. The `recycled.png` row is a `div` marked `recycled` with no link. Save `qa-files.png`.
- **Phone.** Resize to 390 by 844. Check for one `tr.qa-open` immediately after the selected row with `#qa-proof` inside. Tap `qa-2` to move that panel directly below `qa-2`. Expect the same output with just one request for that scenario's `pass-test-output.txt` since opening the run. Scroll down to `Lanes` below the rows. Save `qa-phone.png` and restore desktop width.

### Check the two decisions

- **Sign-off.** In `.qa-sign` check `Waiting on you. Your answer is tied to head 7a7a7a7a7a7a.` Click `Request changes…`. Expect an empty `What to change` box with `Send` disabled. In the `qa-2` proof type `Check the button.` in `Note for request changes` and click `Add to request changes`. Expect `qa-2: Check the button.` in the box and `Send` enabled. Click `Remove` to clear the note and disable `Send`. Click `Request changes…` again to close the box.
- **Ruling.** In `.qa-rule` expect `Did QA call this run correctly?`, `Right` and `Wrong…`. Click `Wrong…` to focus `Why QA called this run wrong`. Type `The button worked.` to enable this row's `Send`. Check the sign-off row still offers all three actions. Click `Wrong…` again to close the reason box without submitting either decision.

### Watch a running report

- **Waiting.** Open `/ticket.html#t=maxharris1%2Ffactory%234&qa=<running>`. Check `No verdicts yet. 1 of 1 lanes are still running.` Both `qa-1` and `qa-2` read `waiting`.
- **Report.** In a second tab open `/session-drawer/` and click `Report QA run`. Expect `reported <running>` in `#drawer-result`. Within two 5 s refreshes on the original tab, expect `PASS`, `1 of 2 verified`, `qa-1` verified and `qa-2` marked `needs you`.

- **Proof.** Collect context events with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. Save `browser-events.json`, run `browser_errors.py --origin` as shown there without `--read-only` and require zero unexpected events. Save its output, the verdict, rows, buttons and file states in `pass-test-output.txt` alongside the screenshots.

## Gotchas

- The strip selects a QA job by `&job=`. To reopen the same verdict by run id, use `/ticket.html#t=maxharris1%2Ffactory%237&qa=<run>`. Keep the sign-in cookie or the page shows `Summary only.`
- Leave external links unopened. The `Report QA run` button changes only the running report on #4 and works once per boot. The failed verdict on #7 remains available.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/qa_run_detail.py`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/qa_run.js`
- `lib/dashboard_static/css/qa_run.css`
- `lib/dashboard_static/js/qa_proof.js`
- `lib/dashboard_static/css/qa_proof.css`
- `lib/dashboard_static/js/qa_run_actions.js`
- `lib/dashboard_static/css/qa_run_actions.css`
