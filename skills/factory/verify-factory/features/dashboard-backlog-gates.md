# Dashboard Backlog Gates

An operator opens `/backlog.html` with the backlog fixture pack loaded to see how many tickets are ready, fed, gated, or able to start now. The page caps the initial gates list at 10 rows with a button to reveal the rest, filters gates by project, and shows the start-now queue and fed-today list.

## Sub-features

- `backlog-counters` displays ready, fed, gated, and can-start counts in `#bl-counters`.
- `backlog-gates-limit` caps initial `#bl-gates-body` rows at 10 (`GATE_LIMIT = 10`) and expands all gates via `Show all gates`.
- `backlog-project-filter` filters gate rows by repository through `#bl-filters` buttons (`all`, `cleffy`, `aut0`).
- `backlog-start-and-fed` renders waiting-capacity rows in `#bl-start` (`Can start now`) and recently fed tickets in `#bl-fed` (`Fed today`).

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/backlog.html` directly.
- From `/inbox.html`, click the `On another ticket` owner cell, or from `/tickets.html`, click the `backlog` state link.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is started with `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json`.
- `Doctor` in `../SKILL.md` passes.

- **Counters check.** Open `/backlog.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Confirm `#bl-counters` displays `[data-counter="ready"]` = `17`, `[data-counter="fed"]` = `2`, `[data-counter="gated"]` = `14`, and `[data-counter="can_start"]` = `1`.
- **Gate limit and expansion.** Confirm `#bl-gates-body` initially renders `10` `<li class="gate">` rows and shows button `Show all gates` (`[data-action="show-all"]`). Click `Show all gates` (`getByRole('button', { name: 'Show all gates' })`). Confirm `#bl-gates-body` renders more than `10` `<li class="gate">` rows and the `Show all gates` button hides.
- **Project filters.** Click `[data-project="maxharris1/cleffy"]` in `#bl-filters` and confirm `aria-pressed="true"` and only `cleffy` gate rows appear. Click `[data-project="aut0-code/aut0"]` and confirm `aria-pressed="true"` and only `AUT-*` gate rows appear. Click `[data-project=""]` (`all`) and confirm `aria-pressed="true"` and the unfiltered list returns.
- **Start now and fed today.** Confirm `#bl-start` (`Can start now`) renders fixture ticket `cleffy#120` and `#bl-fed` (`Fed today`) renders fixture tickets `cleffy#130` and `cleffy#50`.
- **Proof.** Verify zero console errors, zero pageerrors, and zero HTTP `>=400` responses other than `GET /api/session -> 404`. Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- The default `deploy/qa-dashboard-lane.py` seed sets `feeder: null`, so running without `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` leaves `/backlog.html` with no gates.
- Allow `GET /api/session -> 404` on read-only lane runs.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.
