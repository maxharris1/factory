# Dashboard Inbox Repo Chips

An approver opens `/inbox-repos/inbox.html` or `/inbox-repos-empty/inbox.html` on the lane's dashboard origin. Single-select repo chips filter the `Yours` list by repository while keeping the `Yours` counter at the full approver total. Ambiguous repo names disambiguate with `owner/repo` case-insensitively, driver-only repos never appear as chips, hiding a picked row clears the detail card, the `Unblocks others` chip keeps only rows that hold up a queued feeder item and combines with a repo chip, and an active chip stays visible if its rows clear on a poll.

## Sub-features

- `inbox-repos-initial` renders `[role="group"][aria-label="Filter the list"]` with 3 repo chips (`button[data-repo]`) in order (`acme/app` labeled `acme/app`, `Other/APP` labeled `Other/APP`, `maxharris1/coo` labeled `coo`) followed by the `Unblocks others` chip (`button[data-filter="unblocks"]`), all `aria-pressed="false"`, and no chip for `maxharris1/driver-only`. `Yours` count is `4` across 3 headings (`A question for you` count 2: `acme/app#1`, `other/app#3`; `Stopped, needs a call` count 1: `acme/app#2`; `A plan to approve` count 1: `maxharris1/coo#4`). Existing click, `Enter`, and `Space` row picks open `#in-card`.
- `inbox-repos-filter` filters to `acme/app` when the `acme/app` chip is pressed (`aria-pressed="true"`), leaving `A question for you` count 1 (`acme/app#1`) and `Stopped, needs a call` count 1 (`acme/app#2`), omitting `A plan to approve`, keeping `Yours` at `4`, and resetting `#in-card` to `Pick a row to see exactly what is asked.` with no `aria-current` when a previously picked row from another repo is hidden. Clicking `acme/app#1` then `acme/app#2` opens `acme stuck`, and clicking `acme/app#2` then `acme/app#1` opens `acme question`. Pressing `acme/app` again restores all 4 rows, all 3 headings, `aria-pressed="false"` on every chip, and `Yours` count `4`.
- `inbox-repos-unblocks` filters to rows that hold up a queued feeder item when `Unblocks others` is pressed (`aria-pressed="true"`): it keeps `acme/app#1` (a ticket hold by `acme/app#50`) and `other/app#3` (a file hold by `Other/APP#51`) under `A question for you` count 2, and drops `acme/app#2` (no hold) and `maxharris1/coo#4` (only a `critical-path-blocker` flag), omitting `Stopped, needs a call` and `A plan to approve`, with `Yours` still `4`. Pressing `acme/app` as well keeps only `acme/app#1`, the rows both chips match, with both chips `aria-pressed="true"`. Pressing `coo` instead shows `Nothing matches these chips.`. Pressing `Unblocks others` again with `coo` still pressed shows `maxharris1/coo#4` alone.
- `inbox-repos-empty-poll` keeps the chip row visible on `/inbox-repos-empty/inbox.html` when `acme/app` is selected and a poll clears all `acme/app` waits, with `acme/app` still `aria-pressed="true"` alongside `Other/APP` and `coo` and `#in-list` showing `Nothing matches these chips.`. Pressing `acme/app` again clears the filter, drops the `acme/app` chip, shortens `Other/APP` to `APP`, and shows `other/app#3` and `maxharris1/coo#4`.

## How to get to it (user POV)

- The default boot of `deploy/qa-dashboard-lane.py`, the one `factory.md`'s `qa.lane.boot` runs, serves the inbox-repos sites under `/inbox-repos/` and `/inbox-repos-empty/` on the seeded dashboard's own origin and prints `inbox repos: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos/inbox.html` and `inbox repos empty: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos-empty/inbox.html`.
- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos/inbox.html` directly for initial chip rendering, filtering, clearing, and hidden-pick clear checks.
- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos-empty/inbox.html` directly for the empty-after-poll check.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with its default boot. No pack is needed.
- `Doctor` in `../SKILL.md` passes, and `curl -fsS -o /dev/null http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos/status.json` and `curl -fsS -o /dev/null http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-repos-empty/status.json` both succeed.

Locate repo chips with `[role="group"][aria-label="Filter the list"] button[data-repo]`, group rows with `#in-list section.in-group[aria-label="<heading>"] li.in-row`, and the `Yours` counter with `[data-owner="yours"] .in-own-n`.

- **Initial load.** Open `/inbox-repos/inbox.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Confirm `[role="group"][aria-label="Filter the list"]` has 3 repo chips (`button[data-repo]`) in order (`data-repo="acme/app"` labeled `acme/app`, `data-repo="Other/APP"` labeled `Other/APP`, `data-repo="maxharris1/coo"` labeled `coo`) followed by the `Unblocks others` chip (`data-filter="unblocks"`), all `aria-pressed="false"`, and no chip for `maxharris1/driver-only`. Confirm 3 headings appear (`A question for you` count `2`: `acme/app#1`, `other/app#3`; `Stopped, needs a call` count `1`: `acme/app#2`; `A plan to approve` count `1`: `maxharris1/coo#4`), and `Yours` count is `4`. Confirm click, `Enter`, and `Space` row picks open `#in-card`. Save `initial.png` in the evidence directory.
- **Filtering, clearing, Yours count, and hidden-pick clear.** On `/inbox-repos/inbox.html`, pick `other/app#3` and confirm `#in-card` shows `other question` with `aria-current="true"` on the row. Press the `acme/app` chip. Confirm `acme/app` has `aria-pressed="true"`, only `acme/app` rows appear (`A question for you` count `1`: `acme/app#1`; `Stopped, needs a call` count `1`: `acme/app#2`), `A plan to approve` is omitted, `Yours` count stays `4`, and `#in-card` resets to `Pick a row to see exactly what is asked.` with no `aria-current`. Click `acme/app#1` then `acme/app#2` and confirm `#in-card` opens `acme stuck`. Click `acme/app#2` then `acme/app#1` and confirm `#in-card` opens `acme question`. Save `filtered.png` in the evidence directory. Press the `acme/app` chip again and confirm the full 4-row list and all 3 headings return, all chips are `aria-pressed="false"`, and `Yours` count stays `4`.
- **Unblocks others, alone and with a repo chip.** Reload `/inbox-repos/inbox.html` and wait as in Initial load. Press the `Unblocks others` chip (`button[data-filter="unblocks"]`). Confirm it has `aria-pressed="true"` and every repo chip `aria-pressed="false"`, `A question for you` count is `2` with `acme/app#1` (ticket hold) and `other/app#3` (file hold), `Stopped, needs a call` is omitted so `acme/app#2` is gone, `A plan to approve` is omitted so the flag-only `maxharris1/coo#4` is gone, and `Yours` count stays `4`. Save `unblocks.png` in the evidence directory. Press the `acme/app` chip. Confirm both `acme/app` and `Unblocks others` have `aria-pressed="true"` and the list holds only `A question for you` count `1` with `acme/app#1`, so `other/app#3` is gone. Save `unblocks-acme.png` in the evidence directory. Press the `coo` chip. Confirm `coo` and `Unblocks others` are `aria-pressed="true"`, `acme/app` is `aria-pressed="false"`, and `#in-list` shows `Nothing matches these chips.`. Press `Unblocks others` again. Confirm it is `aria-pressed="false"` and the list holds only `A plan to approve` count `1` with `maxharris1/coo#4`. Press `coo` again and confirm the full 4-row list returns with every chip `aria-pressed="false"`.
- **Empty-after-poll state.** Open `/inbox-repos-empty/inbox.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Press the `acme/app` chip within 20 s of load. Give no input and do not reload. Wait up to 40 s after the load for the lane's poll (`QA_LANE_POLL_SECONDS`). Confirm the chip row stays visible with `acme/app` still `aria-pressed="true"` alongside `Other/APP` and `coo`, and `#in-list` shows `Nothing matches these chips.`. Save `empty-after-poll.png` in the evidence directory. Press the `acme/app` chip again and confirm the filter clears, the `acme/app` chip drops, `Other/APP` shortens to `APP`, and `#in-list` shows `other/app#3` and `maxharris1/coo#4`.
- **Proof.** Verify zero console errors, zero pageerrors, and zero HTTP `>=400` responses other than `GET /api/session -> 404` and the console error from Chromium's automatic `GET /favicon.ico -> 404` (the lane serves no favicon; Playwright often does not emit a response event for it). Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- `/inbox-repos/` is static and does not mutate on a timer. Each load of `/inbox-repos-empty/inbox.html`, a reload included, shows the initial snapshot again and restarts the 20 s timer. To repeat the empty-after-poll check, reload and wait again.
- Both inbox-repos sites serve `tests/fixtures/dashboard_inbox_repos/status.json` over the seeded snapshot, so `maxharris1/factory#6` does not appear there. The seeded dashboard's `/inbox.html` is unchanged.
- The pack's feeder holds `acme/app#1` by ticket and `Other/APP#3` by file, and its only driver flag marks `maxharris1/coo#4` as `critical-path-blocker`. That flag ranks the row but does not make it pass `Unblocks others`, and it adds one flag to `The driver's` tab.
- `maxharris1/driver-only#5` belongs to the driver, so it is on `The driver's` tab, not under `Yours`, and produces no repo chip.
- Row `data-key` values are lowercased (`other/app#3`), while chip `data-repo` and label text keep `Other/APP`.
- Allow `GET /api/session -> 404` on read-only lane runs. Allow the console error from Chromium's automatic `GET /favicon.ico -> 404`; the dashboard does not serve a favicon.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.

## Source paths

- `deploy/factory-dashboard-http.py`
- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_page.py`
- `lib/dashboard_pages/inbox.py`
- `lib/dashboard_pages/backlog.py`
- `lib/dashboard_pages/mc_shell.py`
- `lib/dashboard_pages/shell.py`
- `lib/dashboard_static/js/inbox.js`
- `lib/dashboard_static/js/backlog.js`
- `lib/dashboard_static/js/mc_shell.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/inbox.css`
- `lib/dashboard_static/css/mc_shell.css`
- `tests/fixtures/dashboard_inbox_repos/status.json`
