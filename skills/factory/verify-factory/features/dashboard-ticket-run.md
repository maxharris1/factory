# Dashboard Ticket Run

Follow a running agent from the Floor, read its work and steer it. Use the same ticket band to pick an earlier run and see how it ended.

## Sub-features

- `ticket-run-band` shows the ticket, its runs oldest first, state, journey, CI, next steps, QA and cost. The selected cell and the address identify the same job.
- `ticket-run-thread` groups tool calls into bursts, keeps failures visible and follows the stream until you scroll up. Signed-out and missing streams show notices.
- `ticket-run-rail` keeps the current step and timing above the thread and the plan, tests and totals beside it.
- `ticket-run-steer` queues nudges, pause, resume and stop. The fixture can deliver or reject each request.
- `ticket-run-end` switches the badge to `REPLAY`. A finished job has an outcome card and a footer with the next action.
- `ticket-run-phone` puts ticket details and the rail in separate sheets at 390 by 844.

## How to get to it (user POV)

1. Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/`. Note the job marked `live`, then click `Open the Floor`.
2. Click that job's tile on the Floor. Click `Sign in with GitHub` in the read-only notice on the Ticket page.
3. Pick a run in the strip above the thread. Copy its address to reopen that run.

## Driving it with verify-factory

Use the default boot and pass `Doctor` in `../SKILL.md`. See [Session Drawer](./dashboard-session-drawer.md) for the fixture preconditions. Start with a fresh stream and an empty steer queue. Set up **Proof** before navigating. Wait for `#link-text` to read `LIVE` and fonts to load on each dashboard page.

### Open the live job

- **Signed out.** In a new browser context open `/session-drawer/`. Read `<live>`, `<missing>`, `<none>` and `<replay>` from `#drawer-jobs`. Click `Open the Floor`, then `a.tile[href$="&job=<live>"]`. Save the resulting `/ticket.html#t=maxharris1%2Ffactory%23<n>&job=<live>` address. In `#run-thread` expect `Read-only view. Sign in with GitHub to watch the live transcript.` and one `Sign in with GitHub` button. After two polls (3 s), expect no stream request and no composer input.
- **Sign in.** Click that button. Expect `QALN-0001`, then sign-in as `qa-approver` within 15 s. Check that `.tb-band` contains `ol.tb-strip` above `#run-thread`. In the strip, only the cell containing `a.tb-pick[href$="&job=<live>"]` has `aria-current="true"`. Above the thread, `#run-head .sd-badge` reads `LIVE`. Below it, `#run-composer` has an enabled `textarea.rv-input` and `Send`. Save `after-screenshot.png`. Keep `/session-drawer/` open in a second tab of this context for the fixture buttons.
- **Ticket band.** Check the ticket label, state, `QA` and `cost so far` above the run. Click `journey` for `Journey` and `even steps`, then `CI` for `Checks` and `no CI`, then `what can happen next` for `What can happen next`. Only the last button clicked has `aria-expanded="true"`. Click it again to close the section. The selected job stays the same.
- **Header and rail.** Check the harness chip `.bot`, action, `Render tool cards`, `.rr-elapsed` reading `<elapsed> of 10m 00s` and `last event <time> ago`. In `#run-rail`, expect `Plan · 1 of 3 done`. The bar and the squares for `Read the drawer`, `Render tool cards` and `Write the tests` are green, cyan and grey in order. Below, check `Tests · 2 runs`, `48 passed · 1 failed` and `This run` with `$0.42` cost. Click `run facts` for `9.4k tokens out · 7 commands`.
- **Thread rows.** Find `Reading the drawer code.`, the `Render tool cards` chapter and a folded `li.rv-burst` showing `2 actions`, `pytest 1 · deploy 1` and `1 error`. The failure `exit 1: deploy refused` is visible even when folded. Next come two `sub-agent` rows (`running` and `finished`), a `delivered` steer with `pinned to PR` and `Run the drawer tests again.`, then `Rate limited, retrying`.
- **Tool details.** Click the burst button marked `show`. Expect `hide` and two `.rv-tool` lines, `pytest` with `ok` and `2.5s`, then `deploy` with `error` and `1.0s`. Click the same button marked `hide`, then `show all actions` to reopen both lines. Click `fold all actions` to collapse them.
- **Phone.** Resize to 390 by 844. Check the ticket button and one-line strip above the header, with the input below the scrollable thread. Tap the ticket button `.tb-open` for a `Ticket` sheet with `journey`, `CI` and `what can happen next`. Tap `Close`, then the `Step 2 of 3` summary marked `more`. Expect a `This run` sheet with the plan, tests and totals. Save `run-phone.png`, tap `Close` and restore desktop width.

### Follow and steer

- **Follow.** Click `Emit burst` in the fixture tab. Expect `emitted seq 14-53` and the thread following `frame 53` at the bottom. Scroll up inside the thread with the mouse wheel. The header stays put. Click `Emit frame` and expect `emitted seq 54`. The thread stays scrolled up and shows `1 new · jump to live`. Click it to see `frame 54` and hide the pill. Click `Emit frame` again and expect the thread to follow `frame 55`.
- **Plan.** Click `Render tool cards` in the rail to bring the matching `li.rv-chapter` into view. Click `Advance plan` in the fixture tab. Expect `Plan · 3 of 3 done` and three green segments. Scroll to the end of the thread.
- **Nudge.** Type `Check the cap.` in `.rv-input` and click `Send`. The input clears and one `li.rv-steer` shows that text, `qa-approver` and `queued`. Click `Deliver steer` in the fixture tab and watch the same block change to `delivered`. Send `Second.` and click `Reject steer` once it queues. Expect one block for that message marked `rejected`.
- **Pause and resume.** Click `Pause` in `#run-head`. Wait for `pause queued`, then click `Deliver steer`. On the next poll expect `Resume` with `aria-pressed="true"`. Click it, wait for `resume queued` and click `Deliver steer` again. Expect `Pause` with `aria-pressed="false"`.
- **Stop.** Click `Stop` in the header. Expect focus on `Cancel`. Press Escape to return focus to `Stop` without sending a request. Click `Stop`, then `Confirm stop`. Expect `stop queued`. Click `Reject steer` and check for a `stop` row marked `rejected`. The stream stays live.
- **Stream end.** Click `End stream` and expect `ended`. Within 10 s the run badge changes from `LIVE` to `REPLAY`. Check for `ran <duration>` without `last event` and no nudge input. After two polls the badge still reads `REPLAY`.

### Select other runs

- **Strip and address.** Open `/ticket.html#t=maxharris1%2Ffactory%234`. Click the `build` cell's `a.tb-pick[href$="&job=<replay>"]`. Expect that cell alone to be current and the address to end in `&job=<replay>`. Open `/ticket.html#t=maxharris1%2Ffactory%234&job=<replay>` directly. Both routes show `frame 1` through `frame 3`, a `queued` pause and the `REPLAY` badge.
- **Finished build.** Expect `ran 1m 00s` in the header and `This run · final` in the rail. At the end of the thread check `How this run ended` and `Handed off to review`. The `#run-composer` footer starts with `Next:` and offers `Open fix 1 · live` and `Comment on the PR…` without a nudge input.
- **No recording.** Return to `/` and click `a.tile[href$="&job=<none>"]` with the `paused` chip. Expect `No live transcript recorded for this run`, `No plan published` and a disabled `Resume`. No stream request should start.
- **Missing stream.** Save the event log as described in **Proof**. Return to `/` and click `a.tile[href$="&job=<missing>"]`. Expect the same transcript notice after `GET /api/jobs/<missing>/stream -> 404`.

- **Proof.** Record context events using the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. Save `browser-events.json` and run `browser_errors.py --origin` as shown there without `--read-only` before the missing-stream check. Check that last navigation separately, allowing only its stream 404 and matching console echo. Record both results and the observed rows in `pass-test-output.txt` alongside the log and screenshots.

## Gotchas

- Read fresh job ids on each boot. The `live` key identifies the tile even when several jobs are running. The page's `#link-text` reports dashboard freshness. Use the badge inside `#run-head` for the stream.
- Run the follow steps before steering. Each delivery or rejection consumes one queued request and adds a stream record. Only `End stream` ends the fixture stream. A fresh boot resets it.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/dashboard_pages/story.py`
- `lib/dashboard_static/js/floor.js`
- `lib/dashboard_static/js/ticket_band.js`
- `lib/dashboard_static/css/ticket_band.css`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/live_thread.js`
- `lib/dashboard_static/js/run_view.js`
- `lib/dashboard_static/css/run_view.css`
- `lib/dashboard_static/js/run_rail.js`
- `lib/dashboard_static/css/run_rail.css`
- `lib/dashboard_static/js/run_steer.js`
- `lib/dashboard_static/css/run_steer.css`
- `lib/dashboard_static/js/run_end.js`
- `lib/dashboard_static/css/run_end.css`
