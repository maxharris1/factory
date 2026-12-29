# Dashboard QA Lane

Replay what a QA lane saw at each scenario or follow a cloud lane as it reports checkpoints. The lane view keeps the recording or screenshot next to the work it documents.

## Sub-features

- `qa-lane-replay` pairs a browser frame and scrubber with key moments, a clickable plan and the lane's narration.
- `qa-lane-expired` replaces a missing frame in the stage and its thumbnail while other frames remain usable.
- `qa-lane-checkpoints` shows progress, results, notes and screenshots, including the wait for the first result.
- `qa-lane-cloud-parity` gives a cloud lane with a full stream the same live thread, frames, replay and totals as a local lane, plus its cloud session link.
- `qa-lane-phone` keeps the replay controls in reach and opens checkpoint screenshots inside the selected row.

## How to get to it (user POV)

1. Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/` and note the `live` job. Click `Open the Floor`, then its tile and `Sign in with GitHub`.
2. Open `/ticket.html#t=maxharris1%2Ffactory%237` and click the `qa 1 · failed` cell.
3. Under `Lanes` click `replay` for `1 · this change · reported`. Pick a scenario in `Plan` to jump to its frame.

## Driving it with verify-factory

Use the default boot and pass `Doctor` in `../SKILL.md`. See [Ticket Run](./dashboard-ticket-run.md) for the fixture preconditions. Set up **Proof** before navigating. Wait for `#link-text` to read `LIVE` and fonts to load on each dashboard page.

### Replay lane 1

- **Sign in.** Open `/session-drawer/`. Read `<live>` from `#drawer-jobs`, `<run>` from `#drawer-qa-run` and `<checkpoints>` from `#drawer-qa-live`. Click `Open the Floor`, then `a.tile[href$="&job=<live>"]`. Click `Sign in with GitHub` in the read-only notice. Wait up to 15 s for `qa-approver` and the `LIVE` run badge.
- **Open replay.** Open `/ticket.html#t=maxharris1%2Ffactory%237` and click the `qa` cell in `.tb-strip`. From the [FAIL verdict](./dashboard-qa-run.md), click lane 1's `replay` link in `.qa-lanes`. Expect the address to end in `&qa=<run>&lane=1` and the selected tab to read `lane 1 · this change · reported`.
- **Last frame.** Wait for `.ql-stage img` to load `000004.jpg`. The `Browser timeline` scrubber has ticks in `.ql-ticks`, range 0 to 3 and value 3. The fourth thumbnail is current. Under `Plan`, expect four buttons in order, `qa-1`, `qa-2`, `qa-3` and `qa-4`. Check `In its own words` for `Running the held ticket's QA scenarios.` Save `after-screenshot.png`.
- **Seek.** Click `◀ key` for `000003.jpg`, value 2 and `Scrubbing`. Click `qa-2` in `Plan` for `000002.jpg` and value 1. Focus the scrubber and press Home for `000001.jpg`. Click `key ▶` to return to the second frame. Click `Scrubbing` to return to `LIVE` at frame four.
- **Phone replay.** Resize to 390 by 844. Expect `factory#7 · qa 1 · lane 1 of 2` in `.ql-crumbs` in place of the lane tabs. The key-moment thumbnails sit in one row fully above `In its own words`, with nothing drawn over them. Scroll inside `.ql-replay` to `Plan`. The stage and scrubber stay visible. Tap `qa-1` for `000001.jpg`. Save `replay-phone.png`. Restore desktop width and click `qa 1 verdicts`. The address ends in `&qa=<run>` and the `FAIL` chip and `Lanes` card return.

### Follow checkpoints

- **Playback off.** On a signed-in page, intercept `/api/session` before opening the Floor and change only `replay` to `false`. Click ticket 7's running cloud tile. Check for `RUNNING`, `claude-cloud`, the four waiting scenarios and the playback notice. Save the view and count stream and frame requests. Both counts must be zero. Click `Back to qa 1` and check the address ends in `&qa=<checkpoints>`. Remove the route and reload to refresh the session.
- **Unavailable stream.** Open ticket 7's checkpoint lane with only lane 1's `has_stream` set to `false` in run detail. Capture `No lane stream yet.` and the four waiting rows. Restore detail, return 404 for that lane's stream and reload. Expect `Playback problem` with the same lane facts and rows. Neither view should claim the app is starting or a scenario is running. Include `--expect GET /api/jobs/7777eeee7777ffff7777eeee7777ffff/stream 404` in the browser check. Remove the route and reload at 390 by 844. Save the two checkpoints and confirm page width equals viewport width. Restore desktop width.
- **Before the first checkpoint.** The drawer's fake GitHub lacks ticket 4's review comment. For this step only, route `/api/ask?repo=maxharris1%2Ffactory&id=9000000004` to a 200 with `{"id":"9000000004","text":"Fixture review."}`. Open `/ticket.html#t=maxharris1%2Ffactory%234&qa=44444444444444464444444444444446&lane=3`. Expect `RUNNING`, `Open cloud session ↗`, `No scenario result observed yet.` and `No lane stream yet.` in `#tk-view`. All four rows from `qa-1` to `qa-4` say `waiting`. There is no scrubber or screenshot.
- **Two checkpoints.** At 1400 by 905, open `/ticket.html#t=maxharris1%2Ffactory%237&qa=<checkpoints>&lane=1`. Wait for `RUNNING`, `2 of 4 scenarios checked` and `1 failed`. In `.qc-table`, expect `verified`, `failed`, `waiting` and `waiting` in order. Both waiting rows have empty Checkpoint cells and no start time. The selected `qa-2` row says `The sign-off bar stayed disabled after the run loaded.` Beside it, check `qa-2 · after it ran` and the loaded `.qc-shot img` ending in `000002.jpg`. Save `checkpoints-desktop.png`.
- **Phone before.** With the fixture still at two results, sign in at 390 by 844 in a fresh browser context and open the same checkpoint lane. Repeat the lane and row checks. Expect `Open cloud session ↗` below the progress bar and a single `.qc-inline .qc-shot img` ending in `000002.jpg` inside `qa-2`. Save `checkpoints-phone-before.png`.
- **Next checkpoint.** In a second tab of the phone context open `/session-drawer/`. Click `Emit checkpoint` once. Expect `checkpoint qa-3` in `#drawer-result`. Without reloading the lane, check `RUNNING`, `3 of 4 scenarios checked` and the newly selected `qa-3` marked `verified` with `Criterion 3 reads as the brief says.` and inline `000003.jpg`. Check that `qa-4` still says `waiting` with an empty Checkpoint cell and no start time. Save `checkpoints-phone-after.png`.
- **Phone selection.** Tap `qa-2` to move the single inline screenshot into that row with `000002.jpg`. Check that there is no `Browser timeline` slider. Save `checkpoints-phone.png` and restore desktop width. Click `qa-1` to see `qa-1 · after it ran` and `000001.jpg`.

### Full-stream cloud parity

`#13` runs QA on `local-docker` and `#14` on `claude-cloud`, with the same telemetry and the same stream. On `/session-drawer/` read `<local>` from `#drawer-qa-twin-local` and `<cloud>` from `#drawer-qa-twin-cloud`.

- **Running.** Open `/ticket.html#t=maxharris1%2Ffactory%2313` and click the `qa 1 · live` cell in `.tb-strip`. Do the same for `%2314`. On both, expect `RUNNING`, `000002.jpg` in `.ql-stage`, a `navigate` and a `checkpoint` thumbnail in `.ql-shots`, `Checking criterion 1 in the run view.` in `In its own words`, and a `Plan` where `qa-1` is a button marked `verified` and `qa-2` is `waiting`. Only `#14` shows `Open cloud session ↗`, and only the runner name differs otherwise. Save `twin-local-running.png` and `twin-cloud-running.png`.
- **Live.** Keep `#14`'s lane open. In a second tab of the same context open `/session-drawer/` and click `Emit to QA twins` once. Expect `twins qa-2` in `#drawer-result`. Without reloading, the lane shows four thumbnails, `000004.jpg` in the stage and `qa-2` marked `verified`. Open `#13`'s lane and expect the same.
- **Phone.** At 390 by 844 open `/ticket.html#t=maxharris1%2Ffactory%2313&qa=<local>&lane=1` and `/ticket.html#t=maxharris1%2Ffactory%2314&qa=<cloud>&lane=1`. The page is no wider than the viewport and the stage and scrubber match. `#14` shows one full-width `Open cloud session ↗`. Save `twin-local-phone.png` and `twin-cloud-phone.png`, then restore desktop width.
- **Finished.** On `/session-drawer/` click `Finish QA twins` and expect `finished qa twins`. Open `/ticket.html#t=maxharris1%2Ffactory%2313&qa=<local>` and `/ticket.html#t=maxharris1%2Ffactory%2314&qa=<cloud>`. Both read `PASS`, `2 of 2 verified` and `cost so far $0.57`. Under `Lanes` both offer `replay`, and `#14` also offers `cloud session ↗`.
- **Replay.** Click `replay` on each. Both read `REPORTED` with the same four thumbnails and plan. On `#14` click the first `navigate` thumbnail for `000001.jpg`, then `qa-1` in `Plan` for its checkpoint screenshot `000002.jpg`. Save `twin-local-finished.png` and `twin-cloud-finished.png`.
- **Final totals.** Click `full transcript` on each. `This run · final` reads `$0.57`, `210k` tokens in, `19` tool calls and `3` files touched on both. Save `twin-local-final.png` and `twin-cloud-final.png`.

### Missing image

- **Expired key frame.** In a new tab of the signed-in context, before navigation, route only the last seeded frame with `await page.route('**/api/jobs/7777aaaa7777bbbb7777aaaa7777bbbb/browser/frames/000004.jpg', route => route.fulfill({status: 404}))`. Open `/ticket.html#t=maxharris1%2Ffactory%237&qa=<run>&lane=1`. Wait for the fourth thumbnail to be current. Both `.ql-stage` and `.ql-shot[aria-current="true"] .ql-preview` must read `frame expired` and contain no `img`. Save `qa-lane-expired.png`. Click the third thumbnail for `000003.jpg` while the fourth preview still says `frame expired`. Close this tab.

- **Proof.** Collect events with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. Save `browser-events.json` before the expired-frame step and record frame names, scrubber values, plan and checkpoint rows in `pass-test-output.txt` alongside the screenshots, then run `browser_errors.py --origin` as shown there without `--read-only` and with `--expect GET /api/jobs/7777eeee7777ffff7777eeee7777ffff/stream 404` (from **Unavailable stream**) so its `--summary` line appends to `pass-test-output.txt`. Save the remaining events separately, allow only the routed frame's GET 404 and matching console echoes with zero page errors, and record both results on separate lines in `pass-test-output.txt`.

## Gotchas

- Use `#drawer-qa-run` for replay and `#drawer-qa-live` for `Emit checkpoint` on #7. The empty lane on #4 has its own fixed address. Leave the external cloud session links unopened.
- `Emit to QA twins` works once and `Finish QA twins` once per boot, so check the running twins first.
- The checkpoint fixture starts with two results and adds one per click. Use a fresh boot to repeat the transition. The replay's `LIVE` button follows the last frame even on a reported lane.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/qa_run_detail.py`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/qa_lane.js`
- `lib/dashboard_static/css/qa_lane.css`
- `lib/dashboard_static/js/qa_lane_checkpoints.js`
- `lib/dashboard_static/css/qa_lane_checkpoints.css`
