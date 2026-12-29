# Dashboard Ticket Run

Follow a running agent from the Floor, read its work and steer it. Use the same ticket band to pick an earlier run and see how it ended.

## Sub-features

- `ticket-run-band` shows the ticket, its runs oldest first, state, journey, CI, next steps, QA and cost. The selected cell and the address identify the same job.
- `ticket-run-thread` shows the conversation and one live status line. It follows new messages until you scroll up. Signed-out and missing streams show notices.
- `ticket-run-thoughts` folds each Claude, Codex or Cursor thought behind `show` and `hide`. A thought without text says so when opened.
- `ticket-run-rail` keeps the current step and timing above the thread and shows activity, plan, tests and totals beside it.
- `ticket-run-steer` queues nudges, pause, resume and stop. The fixture can deliver or reject each request.
- `ticket-run-end` switches the badge to `REPLAY`. A finished job has an outcome card and a footer with the next action.
- `ticket-run-parity` shows a cloud run exactly as a local one, apart from the location label.
- `ticket-run-phone` puts ticket details and the rail in separate sheets at 390 by 844.

## How to get to it (user POV)

1. Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/session-drawer/`. Note the job marked `live`, then click `Open the Floor`.
2. Click that job's tile on the Floor. Click `Sign in with GitHub` in the read-only notice on the Ticket page.
3. Pick a run in the strip above the thread. Copy its address to reopen that run.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running on the default boot that `factory.md`'s `qa.lane.boot` starts (no `QA_LANE_PACK`). Besides the default sites it serves a sign-in lane on the same port: opening `/session-drawer/` sets a cookie that sends this browser's later requests to a second scratch database with GitHub actions on against a fake GitHub on loopback that approves every device code, so sign-in needs no human and no real account. That lane also has a steer spool and an audit log in its run directory, so `GET /api/session` answers `steer: true` for the signed-in `qa-approver` and `POST /api/jobs/<job>/steer` queues a request for a running job (only `Deliver steer` and `Reject steer` consume the spool and append outcomes). Browsers without the cookie still see the default lane. Before `ready:` the boot prints `session drawer: <url>` and one line naming six running jobs and one finished job, `live: <job> missing: <job> none: <job> thoughts: <job> twin_local: <job> twin_cloud: <job> replay: <job>`; `/session-drawer/` shows the same line as `#drawer-jobs`. `live` has a 13-record stream, in order: an `assistant` narration `Reading the drawer code.`, a `plan` with one of three steps done, a `tool_start` for `pytest`, a `browser` record (frame `000001`, action `navigate`, `key_moment: true`), the `pytest` `tool_end` (`ok`, 2.5 s later, preview `3 passed in 0.41s`), a `subagent` record with one running and one finished agent, a `tool_start` and `tool_end` for `deploy` (`error`, preview `exit 1: deploy refused`), a `steer` record from `qa-approver` (op `nudge`, status `applied`, pinned to the PR, text `Run the drawer tests again.`), an `error` record `Rate limited, retrying`, and three more `browser` records: frame `000002` (`click`, `key_moment: true`), frame `000003` (`scroll`, `key_moment: false`) and frame `000004` (`error`, `key_moment: true`). The lane writes JPEGs `000001.jpg` to `000004.jpg` in `<live>`'s replay directory so each `GET /api/jobs/<live>/browser/frames/<id>.jpg` answers 200. Only the `browser` URLs hold `qa-lane-ignored`. `missing` has a replay directory with no stream file (its stream answers 404), and `none` has no replay directory (`has_stream: false`) and is paused (`attention.paused: true`, no other attention flag), so it is the only running job with a `paused` chip. `thoughts` is ticket `factory#10`'s running `build` job, with a 4-record stream of `thinking` records: a Claude, a Codex and a Cursor thought that each start with the provider's name, then one with `text: null`, as runs recorded before summaries were requested have. Each stream record the lane writes, seeded or emitted, sets its job's `last_event_at`, so `<live>`'s run view header reads `last event <n> ago`. `twin_local` (ticket `factory#11`, on `pc`) and `twin_cloud` (ticket `factory#12`, on `claude-cloud`) are running `build` jobs with the same start time, telemetry, 13 records and JPEGs, as in `<live>`'s fixture. Neither has a steering record, so its composer reads `Waiting for the runner`. The lane heartbeats every running job in the sign-in lane every 15 s, so none of them turns `stale` and drops its chips however long the journey takes. `replay` is ticket `factory#4`'s `done` `build` job, with a finished 6-record stream: `assistant` frames `frame 1` to `frame 3`, a `steer` record from `qa-approver` (op `pause`, status `queued`, not pinned, no text), and two `key_moment: true` `browser` records (`000001` `navigate` and `000002` `click`, whose JPEGs are written to `<replay>`'s replay directory); it is the only finished job on that ticket with a recorded stream, because the ticket's `review` job (done) has no stream and its `fix` job is still running; no visit row renders a `Replay` button.
- The `/session-drawer/` page has five buttons that change only the `<live>` job's fixture: `Emit frame` adds the next `assistant` frame with the text `frame <n>` and shows `emitted seq <n>` in `#drawer-result`, `Emit browser frame` writes the next JPEG (`000005.jpg`, etc.) and adds a `browser` record (`navigate`, `key_moment: false`) showing `emitted seq <n> (frame <frame_id>)`, `Emit burst` adds 40 `assistant` frames at once, enough to overflow the thread, and shows `emitted seq <first>-<last>`, `Advance plan` adds a `plan` record with every step done and shows `emitted seq <n>`, and `End stream` ends the job's stream and shows `ended`.
- `Emit to both twins` changes only the twins. It adds the next `assistant` frame, `frame <n>`, to both streams with one shared timestamp and shows `emitted seq <n> to both`.
- The page also names a running QA run on `factory#4` in `#drawer-qa-live-run`. Its `Report QA run` button reports that run with one `verified` and one `needs-human` scenario and shows `reported <run>` in `#drawer-result`, or `no running qa run` once it has. Only the QA Run journey presses this button.
- `Doctor` in `../SKILL.md` passes.
- Before the first navigation, add a Playwright init script that subclasses `window.EventSource` and keeps each constructed source in `window.__sources` as `{url, source}`, so the journey can read each source's `readyState` (`1` open, `2` closed): `window.__sources = []; window.EventSource = class extends window.EventSource { constructor(url, options) { super(url, options); window.__sources.push({url, source: this}); } };`. A plain wrapper function drops `EventSource.CLOSED`, and the run view then never shows the 404 fallback.

Start with a fresh stream and an empty steer queue. Set up **Proof** before navigating. Wait for `#link-text` to read `LIVE` and fonts to load on each dashboard page.

### Open the live job

- **Signed out.** In a new browser context open `/session-drawer/`. Read `<live>`, `<missing>`, `<none>`, `<thoughts>` and `<replay>` from `#drawer-jobs`. Click `Open the Floor`, then `a.tile[href$="&job=<live>"]`. Save the resulting `/ticket.html#t=maxharris1%2Ffactory%23<n>&job=<live>` address. In `#run-thread` expect `Sign in to read this run.` and one `Sign in with GitHub` button in the page's mono face. After two polls (3 s), expect no stream request and no composer input.
- **Sign in.** Click that button. Expect `QALN-0001`, then sign-in as `qa-approver` within 15 s. Check that `.tb-band` contains `ol.tb-strip` above `#run-thread`. In the strip, only the cell containing `a.tb-pick[href$="&job=<live>"]` has `aria-current="true"`. Above the thread, `#run-head .sd-badge` reads `LIVE`. Below it, `#run-composer` has an enabled `textarea.rv-input` and `Send`. Save `after-screenshot.png`. Keep `/session-drawer/` open in a second tab of this context for the fixture buttons.
- **Ticket band.** Check the ticket label, state, `QA` and `cost so far` above the run. Click `journey` for `Journey` and `even steps`, then `CI` for `Checks` and `no CI`, then `what can happen next` for `What can happen next`. Only the last button clicked has `aria-expanded="true"`. Click it again to close the section. The selected job stays the same.
- **Header and rail.** Check the harness chip `.bot`, action, `Render tool cards`, `.rr-elapsed` reading `<elapsed> of 10m 00s` and `last event <time> ago`. In `#run-rail`, expect `Activity` first, then `Plan · 1 of 3 done`. The bar and the squares for `Read the drawer`, `Render tool cards` and `Write the tests` are green, cyan and grey in order. Below, check `Tests · 2 runs`, `48 passed · 1 failed` and `This run` with `$0.42` cost. Click `run facts` for `9.4k tokens out · 7 commands`.
- **Thread rows.** Expect exactly two rows in `#run-thread`. The first says `Reading the drawer code.` and the second shows a `delivered` nudge from `qa-approver` with `pinned to PR` and `Run the drawer tests again.`. A single status line below them shows `Working` and `following live`. Check that the thread contains none of `2 actions`, `pytest`, `deploy`, `exit 1: deploy refused`, `sub-agent` or `Rate limited, retrying`, and no plan chapters.
- **Activity.** Check that the first card is open. Expect `2 actions`, then `pytest` and `deploy` with one call each. The `sub-agents` row reads `1 running · 1 finished`. Below it, check for `1 error` in red and the latest failed call's preview, `exit 1: deploy refused`, limited to three lines. Click `show activity log` at the foot of the card. A list replaces every rail card and starts with `back`: one open burst headed `2 actions`, `pytest 1 · deploy 1` and a red `1 error`, with a `pytest` row (`ok`) and a `deploy` row (`error`) above `exit 1: deploy refused`, then `sub-agent` rows for the running and finished agents and a red `Rate limited, retrying`. Click `back` and expect `Activity`, `Plan`, `Tests` and `This run` again.
- **Phone.** Resize to 390 by 844. Check the ticket button and one-line strip above the header, with the input below the scrollable thread. Tap the ticket button `.tb-open` for a `Ticket` sheet with `journey`, `CI` and `what can happen next`. Tap `Close`, then the `Step 2 of 3` summary marked `more`. Expect a `This run` sheet with `Activity` showing `2 actions` above the plan, tests and totals. Tap `show activity log`: the log with `back` fills the same sheet. Tap `back` for the cards again. Save `run-phone.png`, tap `Close` and restore desktop width.

### Follow and steer

- **Follow.** Click `Emit burst` in the fixture tab. Expect `emitted seq 14-53` and the thread following `frame 53` at the bottom, with exactly one element whose text contains `following live` (showing `Working` or the running tool's words). Scroll up inside the thread with the mouse wheel. The header stays put. Click `Emit frame` and expect `emitted seq 54`. The thread stays scrolled up and shows `1 new · jump to live`. Click it to see `frame 54` and hide the pill. Click `Emit frame` twice more (`emitted seq 55`, then `emitted seq 56`) and expect the thread to end on `frame 56`, scrolled to its end, with exactly one element whose text contains `following live`, showing `Working` or the running tool's words.
- **Plan.** Check that `Render tool cards` in the rail is plain text. Click `Advance plan` in the fixture tab. Expect `Plan · 3 of 3 done` and three green segments. The last message stays `frame 56`.
- **Nudge.** Type `Check the cap.` in `.rv-input` and click `Send`. The input clears and one `li.rv-steer` shows that text, `qa-approver` and `queued`. Click `Deliver steer` in the fixture tab and watch the same block change to `delivered`. Send `Second.` and click `Reject steer` once it queues. Expect one block for that message marked `rejected`.
- **Pause and resume.** Click `Pause` in `#run-head`. Wait for `pause queued`, then click `Deliver steer`. Expect a one-line `div.rv-marker` reading `qa-approver paused the run` in the thread and, on the next poll, `Resume` with `aria-pressed="true"`. Click it, wait for `resume queued` and click `Deliver steer` again. Expect a one-line `div.rv-marker` reading `qa-approver resumed the run` in the thread and `Pause` with `aria-pressed="false"`.
- **Stop.** Click `Stop` in the header. Expect focus on `Cancel`. Press Escape to return focus to `Stop` without sending a request. Click `Stop`, then `Confirm stop`. Expect `stop queued`. Click `Reject steer` and check for a one-line `stop` marker (`div.rv-marker.rv-marker-stop`) reading `qa-approver asked to stop · rejected`. The stream stays live.
- **Stream end.** Click `End stream` and expect `ended`. Within 10 s the run badge changes from `LIVE` to `REPLAY`. Check for `ran <duration>` without `last event` and no nudge input. After two polls the badge still reads `REPLAY`.

### Local and cloud twins

Use the signed-in context from **Sign in**. Pressing the button does not touch `<live>`, so these steps can run before or after its stream ends.

- **Open both.** Return to `/` and click `a.tile[href$="&job=<twin_local>"]`. In a second tab open `/` and click `#fl-cloud a.tile[href$="%2312"]`, whose link names the ticket without a job id. On both, `#run-head .sd-badge` reads `LIVE` and `#run-thread` has the two rows from **Thread rows** above one `Working` · `following live` line. Neither thread shows `Running in cloud`. `#run-head` names `pc` on the local run and `☁ cloud (claude-cloud)` on the cloud run.
- **Same event.** Click `Emit to both twins` in the fixture tab. Expect `emitted seq 14 to both`. Within 10 s both threads end on `frame 14`, scrolled to the end, with `following live`.
- **Same rail.** Compare the text of `#run-rail` and `#run-head` on the two runs. After replacing the job id and the location label they match: `Activity` with `2 actions`, `pytest`, `deploy`, `1 running · 1 finished` and `1 error`, `Plan · 1 of 3 done`, `Tests · 2 runs` with `48 passed · 1 failed`, `$0.42` cost, `184k` tokens in and `9.4k tokens out · 7 commands` under `run facts`. `.rr-elapsed` and `last event <n> ago` tick, so they may differ by the seconds between the two readings.
- **Screenshots.** Bring each tab forward and wait for `#link-text` to read `LIVE`. Save `twin-local.png` and `twin-cloud.png` at desktop width. Resize both tabs to 390 by 844 and save `twin-local-phone.png` and `twin-cloud-phone.png`. Restore desktop width.

### Select other runs

- **Strip and address.** Open `/ticket.html#t=maxharris1%2Ffactory%234`. Click the `build` cell's `a.tb-pick[href$="&job=<replay>"]`. Expect that cell alone to be current and the address to end in `&job=<replay>`. Open `/ticket.html#t=maxharris1%2Ffactory%234&job=<replay>` directly. Both routes show `frame 1` through `frame 3`, a one-line `qa-approver asked to pause · queued` marker (`div.rv-marker`) and the `REPLAY` badge.
- **Finished build.** Expect `ran 1m 00s` in the header, `Activity` with `No actions yet` and `This run · final` in the rail. At the end of the thread check `How this run ended` and `Handed off to review`. The `#run-composer` footer starts with `Next:` and offers `Open fix 1 · live` and `Comment on the PR…` without a nudge input.
- **Thoughts.** Return to `/` and click `a.tile[href$="&job=<thoughts>"]`. Expect four `li.rv-thinking` rows, each with a `show` button at `aria-expanded="false"` and no `p.rv-thought`. Click each `show` in turn. The button reads `hide` with `aria-expanded="true"`, and the row's `p.rv-thought` reads `Claude weighs the smallest fix first.`, `Codex plans the regression test.`, `Cursor checks who calls the parser.` and `No thought text was recorded.` in order. Save `thoughts-expanded.png`. Click each `hide` and expect that row's `p.rv-thought` to go and `aria-expanded="false"`. Reload the page and repeat both passes.
- **No recording.** Return to `/` and click `a.tile[href$="&job=<none>"]` with the `paused` chip. Expect `No transcript was recorded for this run.`, `No plan published` and a disabled `Resume`. No stream request should start.
- **Missing stream.** Save the event log as described in **Proof**. Return to `/` and click `a.tile[href$="&job=<missing>"]`. Expect the same transcript notice after `GET /api/jobs/<missing>/stream -> 404`.

- **Proof.** Record context events using the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. Save `browser-events.json` and record the observed rows in `pass-test-output.txt` alongside the log and screenshots, then run `browser_errors.py --origin` as shown there without `--read-only` before the missing-stream check so its `--summary` line appends to `pass-test-output.txt`. Check that last navigation separately, allowing only its stream 404 and matching console echo, and record both results on separate lines in `pass-test-output.txt`.

## Gotchas

- The sign-in cookie persists across pages. For journeys that use the default lane, open a fresh browser context or visit `/session-drawer/leave` first.
- Read fresh job ids on each boot. The `live` key identifies the tile even when several jobs are running. The page's `#link-text` reports dashboard freshness. Use the badge inside `#run-head` for the stream.
- Run the follow steps before steering. Each delivery or rejection consumes one queued request and adds a stream record. Only `End stream` ends the fixture stream. A fresh boot resets it.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/dashboard_direct.py`
- `lib/dashboard_telemetry.py`
- `lib/dashboard_pages/story.py`
- `lib/dashboard_static/js/floor.js`
- `lib/dashboard_static/js/ticket_band.js`
- `lib/dashboard_static/css/ticket_band.css`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/live_thread.js`
- `lib/dashboard_static/js/run_view.js`
- `lib/dashboard_static/css/run_view.css`
- `lib/dashboard_static/js/run_activity.js`
- `lib/dashboard_static/css/run_activity.css`
- `lib/dashboard_static/js/run_rail.js`
- `lib/dashboard_static/css/run_rail.css`
- `lib/dashboard_static/js/run_steer.js`
- `lib/dashboard_static/css/run_steer.css`
- `lib/dashboard_static/js/run_end.js`
- `lib/dashboard_static/css/run_end.css`
