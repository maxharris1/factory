# Dashboard Mission Control

An operator opens Mission Control on the default seeded lane and checks Floor, Inbox, Tickets, Report, and Machine. Each screen renders the seeded tickets (`factory#4` fixing with 3 jobs, `factory#5` merged with a finished `qa` job whose `cursor-cloud` run reported `PASS`, `factory#6` stuck with `"the build never went green"`), 3 queued jobs, and 5 weekly evals, and responds to interactive controls without console or network errors.

## Sub-features

- `mission-control-floor` renders `#fl-line` stage cells and top navigation links on `/`, and opens the live session drawer from a running job's `Live` button.
- `mission-control-inbox` lists waiting items under `Yours` and `The driver's` and displays the selected ticket decision card in `#in-card`.
- `mission-control-tickets` filters tickets through `#mc-tk-search` and switches between `board` and `table` views.
- `mission-control-report` loads weekly evals, switches time windows (`week`, `last 4 weeks`, `all time`), and keeps the chosen window in the URL hash.
- `mission-control-ticket` opens a shipped ticket's Ticket screen (`ticket.html`), which lists its visits oldest first under `Tickets` in the top navigation. A strip cell selects its job with `&job=` in the address, and a job id from another ticket falls back to the default selection. A job's view is the run view: its PixelStrip, an empty head, the thread area with its read-only notice, an empty composer, and a 320px right rail with a `Plan` card. The card reads `No plan published` for the seeded running job. Polls keep the same `#tk-view` node.
- `mission-control-session-drawer` opens and closes the Session Drawer from Floor's `Live` button and from the `Open live transcript` button in the ticket page's run view. In read-only mode it shows the read-only notice and opens no stream.
- `mission-control-machine` renders the Machine heading in read-only mode when no `/api/session` auth is configured.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/` directly.
- Use the top navigation links `Floor`, `Inbox`, `Tickets`, `Report`, and `Machine` to move across Mission Control.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with the default seed (no `QA_LANE_PACK` set).
- `Doctor` in `../SKILL.md` passes.

- **Floor screen.** Open `/`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Confirm `#fl-line` shows `[data-stage="build"]` and `[data-stage="shipped"]`, and the top navigation displays `Floor`, `Inbox`, `Tickets`, `Report`, and `Machine`. Confirm one `Live` button (`button.tile-live`) whose accessible name starts with `Open the live session of job`. Click it. `#session-drawer` is a visible dialog whose heading starts with `job`. Click `Close` and confirm the drawer is hidden.
- **Inbox screen.** Click the navigation link `Inbox` (`getByRole('link', { name: /Inbox/ })`). Confirm the `Yours` button (`[data-owner="yours"]`) has `aria-pressed="true"`, displays count `1`, and lists `factory#6` under `Stopped, needs a call`. Click `[data-key="maxharris1/factory#6"]` and confirm `#in-card` (`The decision`) shows `the build never went green`. Click `The driver's` (`[data-owner="driver"]`), then click `Yours` (`[data-owner="yours"]`) to return.
- **Tickets screen.** Click the navigation link `Tickets` (`getByRole('link', { name: 'Tickets' })`). Fill `factory#4` into `Find any ticket` (`#mc-tk-search`), verify only matching rows remain, then clear `#mc-tk-search`. Click `table` (`[data-tk-view="table"]`) and confirm `#mc-tk-body[data-view="table"]` renders table rows for `factory#4` and `factory#6`. Click `board` (`[data-tk-view="board"]`) to switch back. The view buttons are labeled `board` and `table`.
- **Report screen.** Click the navigation link `Report` (`getByRole('link', { name: 'Report' })`). Confirm `No weekly report yet.` is absent. In the `QA by runner` card, confirm the `cursor-cloud` row reads `6 / 1 / 0 / 1 · 12 lanes, 4.3 h, 0.8 h wait` and the `local` row reads `2 / 0 / 0 / 0`. Click `last 4 weeks` (`[data-window="four_weeks"]`) and confirm that button has `aria-pressed="true"`, `#mc-rp-week` updates, and the URL hash is `#window=four_weeks`. Reload `/report.html#window=four_weeks` and wait until `[data-window="four_weeks"]` has `aria-pressed="true"` (the server HTML shows `week` until `evals.json` redraws). Save `report-window-four-weeks.png` in the evidence directory on that screen. Click `all time` (`[data-window="all"]`) and confirm `aria-pressed="true"`, `#mc-rp-week` updates, and the URL hash is `#window=all`. Click `week` (`[data-window="week"]`) and confirm `aria-pressed="true"`, `#mc-rp-week` updates, and the URL has no `window` hash.
- **Ticket screen.** Open `/ticket.html#t=maxharris1%2Ffactory%235` and wait as on the Floor screen. Confirm `#storyview article.st-page` has `data-ticket="maxharris1/factory#5"`, `#mc-nav` marks `Tickets` with `aria-current="page"`, the `.st-say` hero reads `It shipped`, and the Story panel (`[data-sec="story"]`) holds 6 `li.st-row` visits from `intake` to `merged`. Save `ticket-story.png`. Fetch `/qa/runs/0123456789abcdef0123456789abcdef`: it returns 200.
- **Ticket band.** Open `/ticket.html#t=maxharris1%2Ffactory%234` and wait as on the Floor screen. The first child of `#storyview article.st-page` is `section.tb-band`. Its `.tb-id` reads `factory#4` and its `.tb-title` reads `Show the live run on the ticket page`. Its strip (`ol.tb-strip`) lists `build r1 claude`, `review r1 codex` and `fix r1 claude live`, oldest first; only the `fix` cell has class `live` and `aria-current="true"`. After `then`, greyed `li.tb-then` cells read `review`, `qa` and `ship`. Its state line (`.tb-state`) opens with the sentence `.tb-say` reading `Fixing, round 1 of 2`, then `.tb-fact` items reading `journey <duration>`, `CI no CI`, `what can happen next 1 step to ship`, `QA not run yet` and `cost so far no reading`; neither the sentence nor any `.tb-val` has class `tb-wait` or `tb-bad`. Save `band-4.png`. The `journey`, `CI` and `what can happen next` facts are `button.tb-toggle` items with `aria-expanded="false"`, and no section under the band is visible; outside `section.tb-band` the page holds no `[data-sec=journey]`, `[data-sec=checks]` or `[data-sec=next]`. Click `journey`: the band's `[data-sec=journey]` section (the journey chart) shows under the state line and its toggle reads `aria-expanded="true"`. Click `CI`: the journey section hides and `[data-sec=checks]` (`Checks on PR #4`, `no CI`) shows. Note the band's height, wait 4 seconds, and confirm the checks section is still the only one open and the band's height is unchanged. Save `band-sections.png`. Open `/ticket.html#t=maxharris1%2Ffactory%235` and confirm the strip holds a `qa r1 passed` cell and the state line reads `QA passed` with no `tb-bad` class. Save `band-5.png`. Open `/ticket.html#t=maxharris1%2Ffactory%236` and confirm `.tb-say` reads `Waiting on you: stuck` with class `tb-wait`. Open `/ticket-qa/ticket.html#t=maxharris1%2Ffactory%23107` (the lane's ticket-qa site, whose `factory#107` has no jobs and no QA runs) and wait for `section.tb-band`. Its `.tb-id` reads `factory#107`, its strip holds one `li.tb-empty` reading `no runs yet`, and no `li.tb-cell` other than `li.tb-then`. Save `band-empty.png`. The `Proof` browser-error check covers this page, so a script error here fails the journey.
- **Ticket update hops.** Open `/ticket-qa/ticket.html#t=maxharris1%2Ffactory%23108` (the ticket-qa site's `factory#108`, which went `ship → waiting-external → updating → waiting-external`) and wait for `#storyview article.st-page`. The Story panel holds 8 `li.st-row` visits. The `.st-note` of `data-visit="6"` (`updating`) reads `PR waiting on an approver conflicts with base, update-from-main queued`, and the `.st-note` of `data-visit="7"` (`waiting-external · now`) reads `trivial update, approval carried, back to waiting on an approver or update fails once, back to the queue state`; neither reads `no direct transition on the chart`. The `.st-say` line `How it got here.` ends with that second label in parentheses and `7 hops in all`, and the hops tile reads `7 hops` and `0 off-chart`. Save `ticket-update-hops.png`.
- **Ticket run view.** At a 1440x900 viewport, open `/ticket.html#t=maxharris1%2Ffactory%234` and wait as on the Floor screen. `section#tk-view` holds one child, `div.rv`, and no `[data-sec="liverun"]` panel; the page has no `Live run` heading and no `.lr` element. The left panel `div.rv-main` holds, in order, `.rv-strip`, `#run-head` with a harness chip `.bot`, no `.sd-badge` and an elapsed time `.rr-elapsed`, `.rv-bar` with `Open live transcript` (`button.lr-open[data-drawer-job]`), the thread area `#run-thread` (`aria-label="Run thread"`) showing only `Read-only view. The live transcript needs a signed-in session.` and an empty `#run-composer`. The running `fix` job's PixelStrip is the one `canvas.px` in `.rv-strip`: its `data-px` is `patch` (the `fix` state) and its `data-px-key` is `job-` followed by the first 8 hex of `data-drawer-job`. The right column `div.rv-side` is 320px wide, sits right of `div.rv-main` with its right edge on `#tk-view`'s right edge, and contains `#run-rail`. Confirm its open `Plan` card (`details.rr-plan`) shows `No plan published`. Save `ticket-run-view.png`. Keep a handle on `#tk-view` and on `div.rv` (`page.evaluateHandle`), wait for five more `/status.json` responses, and after each confirm `document.getElementById('tk-view')` is the kept node, `isConnected` is true, its only child is still the kept `div.rv`, the strip's `data-px` is still `patch`, and the card still shows `No plan published`. The `Proof` browser-error check covers this page, so a script error here fails the journey.
- **Ticket selection.** Open `/ticket.html#t=maxharris1%2Ffactory%234` and wait as on the Floor screen. Each strip cell holds a link (`ol.tb-strip a.tb-pick`). Click the oldest cell, `build r1 claude`: the address becomes `#t=maxharris1%2Ffactory%234&job=` followed by 32 hex, and that cell alone has `aria-current="true"` (the cyan underline). Press the browser's Back button: the address is `#t=maxharris1%2Ffactory%234` again and only the `fix r1 claude live` cell has `aria-current="true"`. Then open `/ticket.html#t=maxharris1%2Ffactory%235`, wait as on the Floor screen, and read the 32 hex after `&job=` in the `href` of the `qa r1 passed` cell's link; that job is `factory#5`'s, not `factory#4`'s. Open `/ticket.html#t=maxharris1%2Ffactory%234&job=<that id>` and wait as on the Floor screen. The page falls back to the default selection: only the `fix r1 claude live` cell has `aria-current="true"`, the run view (`#tk-view .rv`) shows `Open live transcript` for the running job, and the address still ends `&job=<that id>`. Save `ticket-foreign-job.png`. Count document loads from before the first navigation: the click and Back load no new document. The `Proof` browser-error check covers these pages, so a script error here fails the journey.
- **Ticket drawer.** Open `/ticket.html#t=maxharris1%2Ffactory%234` and wait as on the Floor screen. Confirm `#session-drawer` is absent. In the run view (`#tk-view .rv`), click `Open live transcript` (`button.lr-open[data-drawer-job]`). Confirm the drawer shows the same read-only notice and its head reads `job <first 8 hex of data-drawer-job>`. Save `ticket-drawer.png`. Wait for two `/status.json` responses, then confirm the drawer is still visible. Click `Close` and confirm `#session-drawer` is hidden.
- **Floor drawer.** Open `/` and wait as on the Floor screen. In the `pc` row (`.fl-dev[data-device="pc"]`), click `Live` (`button.tile-live[data-drawer-job]`). Confirm `#session-drawer` is visible and shows `Read-only view. The live transcript needs a signed-in session.`, and that no `/api/jobs/*/stream` request was made. Save `floor-drawer.png`. Press Escape. Confirm `#session-drawer` is hidden and focus is back on the `Live` button.
- **Machine screen.** Click the top-bar `Machine` link (`#mc-nav` `getByRole('link', { name: 'Machine', exact: true })`). Confirm the `Machine` heading (`h1.mc-m-title`) is visible and no write action controls are enabled without `/api/session`.
- **Proof.** Collect browser events from before the first navigation, with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`, and judge them after the journey with `python3 -B skills/factory/verify-factory/browser_errors.py --origin "http://127.0.0.1:${QA_LANE_PORT:-8787}" --read-only "$EVIDENCE/browser-events.json"`. It must exit `0`. Save `after-screenshot.png`, `browser-events.json`, and `pass-test-output.txt` in the evidence directory.

## Gotchas

- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.
- `deploy/qa-dashboard-lane.py` serves in read-only mode (`actions=None`), so each page load gets `GET /api/session -> 404` and its console echo. The browser-error check allows only that pair. Route `/favicon.ico` as the recipe does, because the dashboard serves no favicon.
- Ticket links navigate to `ticket.html#t=<encoded>`. `/story.html` is a 301 to `ticket.html` that keeps the query.
- `#link-text` changes from `LIVE` to `STALE` 180 s after the lane's initial snapshot because the lane does not rewrite `status.json`.
- On every Mission Control page except Floor, the pulse bar also has a link whose accessible name contains `machine` (`machine unknown`, `machine ok`, or `machine N down`). `getByRole('link', { name: 'Machine' })` without `exact: true` matches that pulse link and the top-bar `Machine` link, and Playwright strict mode throws. Scope the click to `#mc-nav` and pass `exact: true`.

## Source paths

- `deploy/factory-dashboard-http.py`
- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_evals.py`
- `lib/dashboard_page.py`
- `lib/dashboard_pages/floor.py`
- `lib/dashboard_pages/session_drawer.py`
- `lib/dashboard_pages/inbox.py`
- `lib/dashboard_pages/tickets.py`
- `lib/dashboard_pages/report.py`
- `lib/dashboard_pages/story.py`
- `lib/dashboard_pages/machine.py`
- `lib/dashboard_pages/mc_shell.py`
- `lib/dashboard_static/js/floor.js`
- `lib/dashboard_static/js/session_drawer.js`
- `lib/dashboard_static/js/inbox.js`
- `lib/dashboard_static/js/tickets.js`
- `lib/dashboard_static/js/report.js`
- `lib/dashboard_static/js/story_core.js`
- `lib/dashboard_static/js/story.js`
- `lib/dashboard_static/js/ticket_band.js`
- `lib/dashboard_static/js/ticket_view.js`
- `lib/dashboard_static/js/run_view.js`
- `lib/dashboard_static/js/run_rail.js`
- `lib/dashboard_static/js/machine.js`
- `lib/dashboard_static/js/mc_shell.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/floor.css`
- `lib/dashboard_static/css/session_drawer.css`
- `lib/dashboard_static/css/inbox.css`
- `lib/dashboard_static/css/tickets.css`
- `lib/dashboard_static/css/report.css`
- `lib/dashboard_static/css/story.css`
- `lib/dashboard_static/css/ticket_band.css`
- `lib/dashboard_static/css/run_view.css`
- `lib/dashboard_static/css/run_rail.css`
- `lib/dashboard_static/css/machine.css`
- `lib/dashboard_static/css/mc_shell.css`
