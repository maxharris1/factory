# Dashboard Backlog Gates

An operator opens `/backlog.html` with the backlog fixture pack loaded to see how many tickets are ready, fed, gated, or able to start now. The page caps the initial gates list at 10 rows with a button to reveal the rest. A project filter scopes those counts, the gates, the start-now queue, and the fed-today list.

## Sub-features

- `backlog-counters` displays ready, fed, gated, and can-start counts in `#bl-counters`.
- `backlog-gates-limit` caps initial `#bl-gates-body` rows at 10 (`GATE_LIMIT = 10`) and expands all gates via `Show all gates`.
- `backlog-project-filter` scopes the ready, fed, gated, and can-start counts, the gate rows, Can start now, and Fed today to one repository through `#bl-filters` buttons (`all`, `cleffy`, `aut0`). The idle count stays the lane total. Choosing a filter, including `all`, clears an expanded gate list.
- `backlog-start-and-fed` renders waiting-capacity rows in `#bl-start` (`Can start now`) and tickets fed within the current local day (`0 <= fed_age_seconds <= since_midnight`) in `#bl-fed` (`Fed today`).

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/backlog.html` directly.
- From `/inbox.html`, click the `On another ticket` owner cell, or from `/tickets.html`, click the `backlog` state link.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is started with `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json`.
- `Doctor` in `../SKILL.md` passes.

- **Counters check.** Open `/backlog.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Confirm `#bl-counters` displays `[data-counter="ready"]` = `18`, `[data-counter="fed"]` = `2`, `[data-counter="gated"]` = `14`, and `[data-counter="can_start"]` = `2`.
- **Gate limit and expansion.** Confirm `#bl-gates-body` initially renders `10` `<li class="gate">` rows and shows button `Show all gates` (`[data-action="show-all"]`). Record the text of those `10` rows as the capped baseline. Click `Show all gates` (`getByRole('button', { name: 'Show all gates' })`). Confirm `#bl-gates-body` renders more than `10` `<li class="gate">` rows and the `Show all gates` button hides.
- **Signed-out actions.** In the expanded list, find the `cleffy#70` gate that blocks `cleffy#105`. Its `Label it ready` button is disabled. Under `Can start now`, find `cleffy#120`. Its `Run this next…` button is disabled. Each row says "Sign in as the approver to use this." The panel says "It reorders tickets that can start and does not lift a gate."
- **Linear rows.** Check the `AUT-9` gate and the `AUT-23` row under `Can start now`. Both rows appear without a label action.
- **Desktop and phone.** At 1440 px and 390 px wide, scroll each disabled button into view. Check that the button and sign-in note fit inside their row. Save screenshots of both rows at each width.
- **Project filters.** Each filter click collapses the list back to the first `10` gates. Click `[data-project="maxharris1/cleffy"]` in `#bl-filters` and confirm `aria-pressed="true"`, the URL hash is `#project=maxharris1/cleffy`, only `cleffy` gate rows appear, the counts are ready `14`, fed `2`, gated `11`, and can-start `1`, `[data-counter="idle"]` is unchanged, `#bl-start` shows `cleffy#120` and not `AUT-23`, and `#bl-fed` still follows the local-day rule above. Reload the page and wait for `LIVE` again. Confirm `[data-project="maxharris1/cleffy"]` still has `aria-pressed="true"` and only `cleffy` gate rows appear. Click `[data-project="aut0-code/aut0"]` and confirm `aria-pressed="true"`, only `AUT-*` gate rows appear, the counts are ready `4`, fed `0`, gated `3`, and can-start `1`, idle is still unchanged, `#bl-start` shows `AUT-23` and not `cleffy#120`, and `#bl-fed` shows `Nothing fed today.` Click `[data-project=""]` (`all`) and confirm `aria-pressed="true"`, the URL has no `project` hash, the counts return to ready `18`, fed `2`, gated `14`, and can-start `2`, `Show all gates` shows again, and `#bl-gates-body` renders exactly the capped baseline rows. Click `Show all gates` again and confirm the list holds both `cleffy` and `AUT-*` gates.
- **Start now and fed today.** Always confirm `#bl-start` (`Can start now`) renders fixture ticket `cleffy#120`. For `#bl-fed` (`Fed today`), compute `since_midnight` as seconds elapsed since local midnight for `/status.json`'s `generated_at_epoch` and expect every fed fixture ticket with `fed_age_seconds <= since_midnight`: `cleffy#130` and `cleffy#50` when `since_midnight >= 7200`, `cleffy#130` only when `3600 <= since_midnight < 7200`, and the empty state `Nothing fed today.` when `since_midnight < 3600`.
- **Proof.** Collect browser events from before the first navigation through the reload, with the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`. After the journey, run `python3 -B skills/factory/verify-factory/browser_errors.py --origin "http://127.0.0.1:${QA_LANE_PORT:-8787}" --read-only "$EVIDENCE/browser-events.json"`. It must exit `0`. Its `allowed` list holds only `GET /api/session -> 404` responses and their echoes. Any other HTTP `>=400` response, console error, pageerror, or CSP violation is in `unexpected` and fails the journey. Save `after-screenshot.png`, `browser-events.json`, and `pass-test-output.txt` (the DOM checks and the check's output) in the evidence directory.

## Gotchas

- The default `deploy/qa-dashboard-lane.py` seed sets `feeder: null`, so running without `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` leaves `/backlog.html` with no gates.
- Choosing any `#bl-filters` button, including `all`, clears the expanded gate list. After `all`, the unfiltered gates are capped at 10 and `Show all gates` is back.
- `#bl-fed` filters fed fixture rows (`cleffy#130` at `fed_age_seconds: 3600` and `cleffy#50` at `fed_age_seconds: 7200`) by `since_midnight` computed from `/status.json`'s live `generated_at_epoch` in the local timezone, whereas `[data-counter="fed"]` always stays `2` because counters count all `fed`/`done` items regardless of local midnight.
- The read-only lane answers each page load's `GET /api/session` with `404`, and Chromium echoes it as a console error at that URL. The browser-error check allows only that pair, so judge with it, never by eye. The dashboard serves no favicon, so route `/favicon.ico` as the recipe does, or new-headless Chromium logs an echo with no response that fails the check.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.

## Source paths

- `deploy/factory-dashboard-http.py`
- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_page.py`
- `lib/dashboard_pages/backlog.py`
- `lib/dashboard_pages/mc_shell.py`
- `lib/dashboard_pages/shell.py`
- `lib/dashboard_static/js/backlog.js`
- `lib/dashboard_static/js/mc_shell.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/backlog.css`
- `lib/dashboard_static/css/mc_shell.css`
- `skills/factory/verify-factory/browser_errors.py`
- `tests/fixtures/dashboard_backlog/status.json`
