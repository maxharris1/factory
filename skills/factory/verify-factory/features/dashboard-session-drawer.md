# Dashboard Session Drawer

An operator opens the Session Drawer from a running Floor tile on a lane with GitHub sign-in enabled. Signed out, the drawer offers sign-in and opens no stream. Signed in, it follows a job's stream with a `LIVE` badge, renders the stream as a transcript of narration, collapsed tool cards and error rows under a plan checklist and a sub-agents summary, keeps the transcript at its newest frame until the operator scrolls up and offers `Jump to live` to follow it again, closes the stream when the drawer closes, shows `No live transcript recorded for this run` for a job without a stream or with a stream that answers 404, flips to `REPLAY` when the stream sends `end`, and shows a `PAUSED` badge in its header for a paused run, whose Floor and Lanes tiles carry a `paused` chip. A finished job with a recorded stream gets a `Replay` button on `ticket.html` and `story.html` that opens the same drawer on that job's recorded stream.

## Sub-features

- `session-drawer-signin` shows the read-only notice and the `Sign in with GitHub` button in the drawer while signed out, and opens no `/api/jobs/*/stream` request.
- `session-drawer-live` connects the signed-in drawer to `/api/jobs/<job>/stream`, shows the `LIVE` badge, and renders each new frame once.
- `session-drawer-transcript` renders `assistant` records as narration rows, pairs `tool_start` with `tool_end` into one collapsed tool card with its title, status, duration and output preview, marks a failed tool and an `error` record as errors, renders a `steer` record as a `.sd-steer-event` row with its actor, op, delivery status, a `pinned to PR` chip when pinned and its message, and renders nothing for `browser` records.
- `session-drawer-plan` shows the latest `plan` record as a checklist and the latest `subagent` record as a sub-agents summary above the transcript, each in an open `details` that the next record replaces in place.
- `session-drawer-autoscroll` keeps the transcript `.sd-body` scrolled to its newest frame while the operator is at the bottom, stops following when the operator scrolls up so new frames do not move the view, shows a `Jump to live` button `.sd-jump` while paused, and on its click scrolls to the newest frame, hides the button and follows new frames again.
- `session-drawer-close` closes the stream on Escape, the backdrop, and the `Close` button. The page behind an open drawer is inert, so a user cannot switch jobs with the drawer open; the switch is covered by the Node harness in `tests/test_dashboard_floor.py`, not here.
- `session-drawer-empty` shows `No live transcript recorded for this run` for a job with `has_stream: false` (no stream request) and for a job whose stream answers 404 before its first frame.
- `session-drawer-replay` turns `LIVE` into `REPLAY` and closes the stream when the stream sends `end`, and keeps `REPLAY` across polls.
- `session-drawer-paused` shows a `paused` chip on a paused running job's tile on the Floor and on the Lanes panel, server-rendered and after each poll, and a `PAUSED` badge, with no `paused` chip, in the drawer header for that job.
- `session-drawer-ticket-replay` shows `Replay` only on a finished job with a recorded stream in the ticket run log and the Story visit row, and opens the drawer on that job's stream, which ends on `REPLAY`.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/` on the default boot. The page switches this browser to the sign-in lane; click `Open the Floor`.
- Click the `Live` button beside a running job's tile in the `pc` slot row.
- For a finished job, open `/ticket.html#t=maxharris1%2Ffactory%234` and expand `Run log`, or open `/story.html?ticket=maxharris1%2Ffactory%234`, and click `Replay`.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running on the default boot that `factory.md`'s `qa.lane.boot` starts (no `QA_LANE_PACK`). Besides the default sites it serves a sign-in lane on the same port: opening `/session-drawer/` sets a cookie that sends this browser's later requests to a second scratch database with GitHub actions on against a fake GitHub on loopback that approves every device code, so sign-in needs no human and no real account. Browsers without the cookie still see the default lane. Before `ready:` the boot prints `session drawer: <url>` and one line naming three running jobs and one finished job, `live: <job> missing: <job> none: <job> replay: <job>`; `/session-drawer/` shows the same line as `#drawer-jobs`. `live` has a 10-record stream, in order: an `assistant` narration `Reading the drawer code.`, a `plan` with one of three steps done, a `tool_start` for `pytest`, a `browser` record, the `pytest` `tool_end` (`ok`, 2.5 s later, preview `3 passed in 0.41s`), a `subagent` record with one running and one finished agent, a `tool_start` and `tool_end` for `deploy` (`error`, preview `exit 1: deploy refused`), a `steer` record from `qa-approver` (op `nudge`, status `applied`, pinned to the PR, text `Run the drawer tests again.`), and an `error` record `Rate limited, retrying`. Only the `browser` URL holds `qa-lane-ignored`. `missing` has a replay directory with no stream file (its stream answers 404), and `none` has no replay directory (`has_stream: false`) and is paused (`attention.paused: true`, no other attention flag), so it is the only running job with a `paused` chip. The lane heartbeats every running job in the sign-in lane every 15 s, so none of them turns `stale` and drops its chips however long the journey takes. `replay` is ticket `factory#4`'s `done` `build` job, with a finished 4-record stream: `assistant` frames `frame 1` to `frame 3`, then a `steer` record from `qa-approver` (op `pause`, status `queued`, not pinned, no text); it is the only job on that ticket with a `Replay` button, because the ticket's `review` job (done) has no stream and its `fix` job is still running.
- The `/session-drawer/` page has four buttons that change only the `<live>` job's fixture: `Emit frame` adds the next `assistant` frame with the text `frame <n>` and shows `emitted seq <n>` in `#drawer-result`, `Emit burst` adds 40 such frames at once, enough to overflow the drawer, and shows `emitted seq <first>-<last>`, `Advance plan` adds a `plan` record with every step done and shows `emitted seq <n>`, and `End stream` ends the job's stream and shows `ended`.
- `Doctor` in `../SKILL.md` passes.
- Before the first navigation, add a Playwright init script that subclasses `window.EventSource` and keeps each constructed source in `window.__sources` as `{url, source}`, so the journey can read each source's `readyState` (`1` open, `2` closed): `window.__sources = []; window.EventSource = class extends window.EventSource { constructor(url, options) { super(url, options); window.__sources.push({url, source: this}); } };`. A plain wrapper function drops `EventSource.CLOSED`, and the drawer then never shows the 404 fallback.

- **Enter the sign-in lane.** In a new browser context, open `/session-drawer/` and read the job ids from `#drawer-jobs`. Click `Open the Floor`, then wait as Mission Control does for `#link-text` to read `LIVE`.
- **Signed out.** Click the `Live` button `button[data-drawer-job="<live>"]`. Confirm the drawer `#session-drawer` shows `Read-only view. Sign in with GitHub to watch the live transcript.` and a `Sign in with GitHub` button, `window.__sources` is empty, and no `/api/jobs/*/stream` request was made.
- **Sign in and watch live.** Click `Sign in with GitHub` inside the drawer. Confirm the code `QALN-0001` appears, then within 15 s the badge `.sd-badge` reads `LIVE`.
- **Transcript.** Confirm the list `.sd-frames` holds exactly 5 `.sd-frame` items, in this order:
  - `data-seq="1"` is a `.sd-say` row reading `Reading the drawer code.`.
  - `data-seq="3"` is a `.sd-tool` card titled `pytest` whose `.sd-status` reads `ok` and `.sd-dur` reads `2.5s`. Its `details` is closed, so `3 passed in 0.41s` is not visible. Click its `summary` and confirm the `.sd-preview` shows `3 passed in 0.41s`.
  - `data-seq="7"` is a `.sd-tool` card with the class `sd-tool-error`, titled `deploy`, whose `.sd-status` reads `error` and `.sd-dur` reads `1.0s`. Open it and confirm the `.sd-preview` shows `exit 1: deploy refused`.
  - `data-seq="9"` is a `.sd-steer-event` row showing `qa-approver`, `nudge`, a `delivered` status chip, a `pinned to PR` chip and the message `Run the drawer tests again.`.
  - `data-seq="10"` is a `.sd-error` row reading `Rate limited, retrying`.
  - No item has `data-seq` 2, 4, 5, 6 or 8, and the drawer text does not contain `qa-lane-ignored`: the `browser` record renders nothing, and the `tool_end` records fill their cards.
- **Plan and sub-agents.** Above the list, confirm the open `.sd-plan` summary reads `Plan · 1 of 3 done` with the rows `[x]` `Read the drawer`, `[>]` `Render tool cards` and `[ ]` `Write the tests`, and the open `.sd-agents` summary reads `Sub-agents · 2 spawned · 1 running` with the rows `explore` `Map the stream writers` `running` and `review` `Read the diff` `finished`. Click the `.sd-plan` summary to close it.
- **Live updates.** In a second tab of the same context, open `/session-drawer/` and click `Emit frame`; it shows `emitted seq 11`. Back on the Floor tab, confirm a 6th `.sd-frame` (`data-seq="11"`), a `.sd-say` row reading `frame 11`, appears once at the end. On the second tab click `Advance plan`; it shows `emitted seq 12`. Back on the Floor tab, confirm one `.sd-plan` remains, its summary reads `Plan · 3 of 3 done` with three `[x]` rows, it is still closed, and the list still holds 6 `.sd-frame` items.
- **Auto-scroll.** On the second tab click `Emit burst`; it shows `emitted seq 13-52`. Back on the Floor tab, confirm the list holds 46 `.sd-frame` items, the last reads `frame 52`, `.sd-body` is scrolled to the bottom (`scrollHeight - scrollTop - clientHeight < 8`, with `scrollHeight` greater than `clientHeight`), and the `Jump to live` button `.sd-jump` is hidden. Hover `.sd-body` and scroll it to the top with the mouse wheel (`page.mouse.wheel(0, -100000)`). Confirm `scrollTop` is `0` and `Jump to live` is visible. On the second tab click `Emit frame`; it shows `emitted seq 53`. Back on the Floor tab, confirm a 47th `.sd-frame` reading `frame 53` arrives, `scrollTop` is still `0`, and `Jump to live` is still visible. Click `Jump to live`. Confirm `.sd-body` is at the bottom, `frame 53` is in view, and the button is hidden. On the second tab click `Emit frame` again; it shows `emitted seq 54`. Back on the Floor tab, confirm a 48th `.sd-frame` reading `frame 54` arrives and `.sd-body` is still at the bottom.
- **Close.** Press Escape. Confirm the drawer is hidden and the source for `<live>` has `readyState` `2`.
- **Paused tile.** On the Floor, confirm the `<none>` job's tile holds a `paused` chip `.chip.warn` and no other running tile does. Reload the page, wait for `#link-text` to read `LIVE`, and confirm the chip is still there.
- **No stream.** Click `button[data-drawer-job="<none>"]`. Confirm `No live transcript recorded for this run` and that `window.__sources` gained no entry. Confirm the drawer header `.sd-head` shows a `PAUSED` badge `.sd-badge-paused` and no `paused` chip. Close with a click on the backdrop `.sd-backdrop`.
- **Paused on Lanes.** Open `/` and confirm the Lanes panel's `<none>` tile holds the same `paused` chip, and no other tile does. Go back to `/floor.html`.
- **Stream 404.** Click `button[data-drawer-job="<missing>"]`. Confirm one request to `/api/jobs/<missing>/stream` answers 404, its source reaches `readyState` `2`, and the drawer shows `No live transcript recorded for this run`. Close with the `Close` button.
- **End turns LIVE into REPLAY.** Open `<live>` again and wait for `LIVE` and 48 frames. On the second tab click `End stream`; it shows `ended`. Back on the Floor tab, within 10 s confirm the badge reads `REPLAY`, the 48 frames remain, and the newest source has `readyState` `2`. Wait 3 s (two polls) and confirm the badge still reads `REPLAY`.
- **Replay on the ticket page, signed in.** Open `/ticket.html#t=maxharris1%2Ffactory%234` and wait for `#link-text` to read `LIVE`. Click the `Run log` summary (`[data-sec="runlog"] > summary`). Confirm the run log holds exactly one `button.replay`, and it is `button.replay[data-drawer-job="<replay>"]`. Click it. Confirm the drawer header reads `job <first 8 of replay>`, a source opens on `/api/jobs/<replay>/stream`, 4 `.sd-frame` items render, and the badge `.sd-badge` reads `REPLAY` within 10 s. `data-seq="4"` is a `.sd-steer-event` row showing `qa-approver`, `pause` and a `queued` status chip, with no `pinned to PR` chip and no message. Press Escape; confirm the drawer is hidden and focus is back on that `Replay` button. Save `ticket-replay.png` with the drawer open.
- **Replay on the Story page, signed in.** Open `/story.html?ticket=maxharris1%2Ffactory%234` and wait for `#link-text` to read `LIVE`. Confirm the page holds exactly one `button.replay`, `button.replay[data-drawer-job="<replay>"]`, inside the `build` visit row's `.st-replay`. Click it and confirm the same header, 4 frames with the same `steer` row at `data-seq="4"`, and the `REPLAY` badge. Press Escape and confirm focus returns to it. Save `story-replay.png` with the drawer open.
- **Replay signed out.** In a new browser context, open `/session-drawer/` and do not sign in. Open `/ticket.html#t=maxharris1%2Ffactory%234`, expand `Run log` and click `Replay`. Confirm the drawer shows the read-only notice and `Sign in with GitHub`, and no `/api/jobs/<replay>/stream` request was made. Save `signed-out-replay.png`.
- **Proof.** Collect browser events on the context from before the first navigation with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`, so Chromium's automatic `GET /favicon.ico -> 404` does not occur. Verify zero pageerrors, zero HTTP `>=400` responses other than `GET /api/jobs/<missing>/stream -> 404`, and zero console errors other than its echo `Failed to load resource: the server responded with a status of 404 (Not Found)` at `/api/jobs/<missing>/stream`. `GET /api/session -> 404` does not occur in the sign-in lane, because `/api/session` answers 200 there, and `browser_errors.py` judges only the read-only lane, so judge this log by eye and copy it into `pass-test-output.txt`. Save `after-screenshot.png`, `browser-events.json`, and `pass-test-output.txt` in the evidence directory.

## Gotchas

- The sign-in lane follows the cookie, not the URL: run the other dashboard journeys in a context that never opened `/session-drawer/`, or open `/session-drawer/leave` first.
- Each boot creates new job ids. Read them from `#drawer-jobs` or the `live: … missing: … none: …` line in the lane's stdout; never hard-code them.
- The signed-in drawer connects on the next 1.5 s poll after sign-in, not at the click.
- `End stream` cannot be undone; boot the lane again to repeat the journey.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms and an open stream never goes idle.

## Source paths

- `deploy/factory-dashboard-http.py`
- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_direct.py`
- `lib/dashboard_telemetry.py`
- `lib/dashboard_page.py`
- `lib/dashboard_pages/floor.py`
- `lib/dashboard_pages/session_drawer.py`
- `lib/dashboard_static/js/floor.js`
- `lib/dashboard_static/js/session_drawer.js`
- `lib/dashboard_static/js/common_github.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/session_drawer.css`
