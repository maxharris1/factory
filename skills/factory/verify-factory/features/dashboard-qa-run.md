# Dashboard QA Run

Open a QA verdict on the Ticket page, compare the scenarios with their proof and decide whether to request changes. The ruling row records a separate judgment about QA's call.

## Sub-features

- `qa-run-verdict` shows the verdict, verified count and run details above the scenario table. Criteria skipped in live QA have separate rows.
- `qa-run-lanes` links the run to lane recordings and cloud sessions.
- `qa-run-proof` shows what the lane expected and saw, its findings, screenshot, test output and file status for the selected scenario.
- `qa-run-sign-off` ties an answer to the tested head and collects notes for a change request.
- `qa-run-ruling` asks whether QA judged the run correctly.
- `qa-run-phone` opens proof directly under the selected row.
- `qa-run-waiting` embeds the running lane in the run view, switches lanes in place and settles to the verdicts when the run reports.
- `qa-run-waive` offers `Waive QA` on a QA-parked ticket's cancelled `job-failed` or `job-cancelled` run and on its BLOCKED run, posts the run's full head and stays disabled once the head has moved.

## How to get to it (user POV)

1. Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/`, note the `live` job and click `Open the Floor`. Click its tile and choose `Sign in with GitHub` in the run view.
2. In the same browser open `/ticket.html#t=maxharris1%2Ffactory%237`. Click `qa 1 · failed` in the strip of runs.
3. Select a scenario to read its proof. Use `Lanes` under the table to open a recording.
4. For a QA-parked ticket open `/ticket.html#t=maxharris1%2Ffactory%238` or `%239` and click its last `qa` cell in the strip of runs. Click `Waive QA` in the sign-off bar.

## Driving it with verify-factory

### Check the failed proof on ticket 7

Builders and QA each run this check for fresh evidence. QA uses the map and command from the trusted base checkout against its assigned lane. Record the lane commit separately from the verifier checkout. Never reuse builder output as QA proof. Review exercises changes to the verifier itself.

From the repository root, unset the live variables in [Launch](../SKILL.md#launch). Use Python 3.11+ with `requirements.lock` installed and Chrome or Chromium (`CHROME_BIN` can name the executable). Choose **one** command. Both run [Doctor](../SKILL.md#doctor) and check the seeded sign-in drawer before opening the browser.

**Local, before launching a lane.** Set `EVIDENCE=$(mktemp -d "${TMPDIR:-/tmp}/dashboard-qa-run.XXXXXX")`. The command starts its own scratch lane on a free loopback port and cleans it up on exit.

```bash
python3 scripts/verify_dashboard.py --timeout 120 --out-dir "$EVIDENCE" > "$EVIDENCE/pass-test-output.txt"
```

**Prebooted lane.** Use the assigned `QA_LANE_DIR`, `QA_LANE_PORT` and `pkgs` from Launch. Set `EVIDENCE` to your fresh [Evidence](../SKILL.md#evidence) directory (`/tmp/swarm-<pr>/worker-<lane>/<flow-id>/` in cloud QA) and run `mkdir -p "$EVIDENCE"`. Adopt only that lane. Never restart, reseed or stop it.

```bash
python3 scripts/verify_dashboard.py --timeout 120 --adopt-url "http://127.0.0.1:${QA_LANE_PORT:-8787}" --lane-dir "${QA_LANE_DIR:-/tmp/factory-qa-lane}" --out-dir "$EVIDENCE" > "$EVIDENCE/pass-test-output.txt"
```

Record the expanded command and exit code, then read `cat "$EVIDENCE/pass-test-output.txt"`. Expect exit 0 and `ok: true`. Report `time_to_first_proof_seconds`, `selected_scenario_id` and `proof_scenario_id` (both `qa-2`), `proof_criterion_id` (`ac-2`), checkout `revision` and the fixture's `tested_revision`. Include the paths to that transcript, `screenshot` (`after-screenshot.png`), the phone screenshot (`qa-phone.png` in `layout.observations`) and `browser_events` (`browser-events.json`).

The command checks the initial proof and the layout on desktop and phone. For row changes or other criteria, drive the steps below. Keep separate evidence for each run. On failure save the JSON and repeat Doctor (add `--doctor-only` with the same lane options and no output redirection). If Doctor fails, stop. Builders report `unverified` with the command and output. QA follows the lane brief for a blocked health check. If the tool or browser is unavailable, record the command and error as `unverified`. Use the manual fallback for any checks you can still perform after Doctor passes.

### Manual fallback

Use the default boot and pass `Doctor` in `../SKILL.md`. See [Ticket Run](./dashboard-ticket-run.md) for the fixture preconditions. Set up **Proof** before navigating. Wait for `#link-text` to read `LIVE` and fonts to load on each dashboard page.

### Read the held run on maxharris1/factory#7

- **Sign in.** Open `/session-drawer/`. Read `<live>` from `#drawer-jobs`, `<run>` from `#drawer-qa-run` and `<running>` from `#drawer-qa-live-run`. Click `Open the Floor`, then `a.tile[href$="&job=<live>"]`. Click `Sign in with GitHub` in `#run-thread`. Wait up to 15 s for `qa-approver` and the `LIVE` run badge.
- **Verdict.** Open `/ticket.html#t=maxharris1%2Ffactory%237`. Click the `qa` cell's `a.tb-pick`. Expect `aria-current="true"` on its `.tb-cell`. In `.qa-head`, check the `FAIL` chip, `2 of 4 verified`, `local-docker · full · 2 lanes` and `1 scenario failed, and it passes without this change. 1 needs your eyes.` The sign-off buttons are `Merge OK`, `Request changes…` and `Re-run QA`.
- **Scenario table.** Count four `tr.qa-row:not(.qa-off)` rows under `Id`, `Scenario` and `Verdict`. Expect `qa-1` verified, `qa-2` failed, `qa-3` verified and `qa-4` marked `needs you`. Each shows its matching criterion from `ac-1` to `ac-4`. The separate `tr.qa-off` reads `ac-5`, `Needs a real GitHub merge, which the lane cannot do.` and `not run live`. It has no `aria-selected`. Save `after-screenshot.png`.
- **Lanes.** In `.qa-lanes` check `1 · this change · reported` with a `replay` link ending in `&qa=<run>&lane=1`, then `2 · before it · reported` with `cloud session ↗`. Stay on the run for the proof checks. Follow [Dashboard QA Lane](./dashboard-qa-lane.md) to drive the replay.
- **Initial proof.** The failed row has `aria-selected="true"`. Beside the table, `#qa-proof` starts with `qa-2 · ac-2`, `failed twice` and `passes without this change`. Check `The sign-off bar stayed disabled after the run loaded.`, the `[blocking]` finding and the `.qp-pre` output `Criterion 2 reads as the brief says.` The file links read `Pass-test output`, `Video of the scenario` and `Browser trace`.
- **Switch proof.** From `qa-2`, click `qa-4`, then click `qa-2` again. At each transition check the row with `aria-selected="true"` against the heading in `#qa-proof`. Record `qa-4 · ac-4` and `qa-2 · ac-2` with screenshots `qa-4.png` and `qa-2-return.png`. For this check alone, stop here without submitting either decision. Run the browser-error check without `--read-only` or `--expect` as shown in `../SKILL.md` so its `--summary` line appends to `pass-test-output.txt` with both observations.
- **File states.** Click `qa-3`. Expect `qa-3 · ac-3` with no chips. Click `qa-4` for `qa-4 · ac-4`. Above the file list, expect `after-screenshot.png` as the image inside `a.qp-frame`. There are exactly two `.qp-file` rows. The `Pass-test output` link warns `does not match the lane's report: sha256`. The `recycled.png` row is a `div` marked `recycled` with no link. Save `qa-files.png`.
- **Phone.** Resize to 390 by 844. Expect one 32px line reading `factory#7 · qa 1` in `.ql-crumbs` in place of the ticket band, and `Merge OK` beside `Request changes…` with `Re-run QA` full width under them when the run awaits sign-off. Check for one `tr.qa-open` immediately after the selected row with `#qa-proof` inside. Tap `qa-2` to move that panel directly below `qa-2`. Expect the same output with just one request for that scenario's `pass-test-output.txt` since opening the run. Scroll down to `Lanes` below the rows. Save `qa-phone.png` and restore desktop width.

### Check the two decisions

- **Sign-off.** In `.qa-sign` check `Waiting on you. Your answer is tied to head 7a7a7a7a7a7a.` Click `Request changes…`. Expect an empty `What to change` box with `Send` disabled. In the `qa-2` proof type `Check the button.` in `Note for request changes` and click `Add to request changes`. Expect `qa-2: Check the button.` in the box and `Send` enabled. Click `Remove` to clear the note and disable `Send`. Click `Request changes…` again to close the box.
- **Ruling.** In `.qa-rule` expect `Did QA call this run correctly?`, `Right` and `Wrong…`. Click `Wrong…` to focus `Why QA called this run wrong`. Type `The button worked.` to enable this row's `Send`. Check the sign-off row still offers all three actions. Click `Wrong…` again to close the reason box without submitting either decision.

### Watch a running report

- **Waiting.** Open `/ticket.html#t=maxharris1%2Ffactory%234&qa=<running>`. Expect the tab `lane 2 · this change · running` with `aria-current="page"`, then `RUNNING` and `Plan` listing `qa-1` and `qa-2` in the same `#tk-view`, with no `Back to qa 1` link. The address keeps no `&lane=`.
- **Report.** In a second tab open `/session-drawer/` and click `Report QA run`. Expect `reported <running>` in `#drawer-result`. Within two 5 s refreshes on the original tab, expect `PASS`, `1 of 2 verified`, `qa-1` verified and `qa-2` marked `needs you` in the same panel at the same address, with `#qa-proof` beside the rows.

### Waive QA on parked runs

The sign-in lane parks QA on `#8` and `#9` at head `8a8a8a8a8a8a` after two environment failures each. On `#8` the newer run was cancelled `job-failed` after a BLOCKED run. On `#9` the newer run is BLOCKED after a run cancelled `job-cancelled`. Read `<run8>` from `#drawer-qa-parked-8` and `<run9>` from `#drawer-qa-parked-9` on `/session-drawer/`. The boot also prints them as `parked #8: <run8> parked #9: <run9>`. That lane's fake GitHub returns each PR's head and records each posted comment in `session-drawer/comments.jsonl` under the lane's run directory.

- **Cancelled run.** Stay signed in from **Sign in**. Open `/ticket.html#t=maxharris1%2Ffactory%238`. Click the last `qa` cell's `a.tb-pick` in the strip, and expect the hash to end in `&job=<id>`. Check the `CANCELLED` chip in `.qa-head`, `The QA job failed before it reported.` and no `verified` count or `Did QA call this run correctly?` row. In `.qa-sign` check `Waiting on you. Your answer is tied to head 8a8a8a8a8a8a.` and exactly one enabled button, `Waive QA`. Open `/ticket.html#t=maxharris1%2Ffactory%238&qa=<run8>` and expect the same panel. Save `parked-cancelled.png`.
- **Waive the full head.** Click `Waive QA`. Expect `Posted. The factory acts on its next poll` followed by a link that ends in `/maxharris1/factory/issues/8#issuecomment-<id>`, and a disabled `Waive QA`. The last line of `comments.jsonl` has `"number": 8`, and its `body` starts with `/qa waive 8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a8a`, the full 40-character run head.
- **BLOCKED run.** Open `/ticket.html#t=maxharris1%2Ffactory%239`. Click the last `qa` cell, then `/ticket.html#t=maxharris1%2Ffactory%239&qa=<run9>`. On both routes expect the `BLOCKED` chip, `No lane could boot the dashboard.`, the `Did QA call this run correctly?` row and one enabled `Waive QA`. Save `parked-blocked.png`.
- **Moved head.** In a second tab open `/session-drawer/` and click `Move the head of #9`. Expect `moved #9 to 8b8b8b8b8b8b` in `#drawer-result`. Back on the `#9` run, click `Waive QA`. Expect `The head moved. Reload to see the new run.` and a disabled `Waive QA`. Wait for the next `/status.json` refresh (up to 15 s). The message is unchanged, `Waive QA` stays disabled and `comments.jsonl` still has one line. Save `parked-moved.png`.

- **Proof.** Collect context events with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. Save the whole log unedited as `browser-events.json`, and record the verdict, rows, buttons and file states in `pass-test-output.txt` alongside the screenshots. The **Moved head** click causes one `POST /api/act -> 409`, and Chromium may echo it as a console error at that URL. Judge the log by running `browser_errors.py --origin` as shown there without `--read-only` and with `--expect POST /api/act 409` so its `--summary` line appends to `pass-test-output.txt` (omit `--summary` only if inspecting JSON on stdout; never save that JSON to `pass-test-output.txt`). It must exit `0` with `browser check succeeded`, `allowed` `1` or `2` (the one 409 and at most one echo), `unexpected 0`, and `missing 0`.

## Gotchas

- The strip selects a QA job by `&job=`. To reopen the same verdict by run id, use `/ticket.html#t=maxharris1%2Ffactory%237&qa=<run>`. Keep the sign-in cookie or the page shows `Summary only.`
- `Move the head of #9` moves only `#9`, and nothing moves it back until the next boot. A second waive on `#8` posts another comment.
- Leave external links unopened. The `Report QA run` button changes only the running report on #4 and works once per boot. The failed verdict on #7 remains available.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/qa_run_detail.py`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/qa_run.js`
- `lib/dashboard_static/css/qa_run.css`
- `lib/dashboard_static/js/qa_proof.js`
- `lib/dashboard_static/css/qa_proof.css`
- `lib/dashboard_static/js/qa_run_actions.js`
- `lib/dashboard_static/css/qa_run_actions.css`
