# Dashboard Inbox Order

An approver opens `/inbox-order/inbox.html` on the lane's dashboard origin. Inside each kind of call, the rows that hold up other work come first, then urgent rows, then the rest by longest wait, with unknown age last. A poll that changes an urgent mark or a blocker reorders the list without a reload. The driver's passed list still lists the longest wait first. The bulk another-round card lists the repeats in the group's shown order.

## Sub-features

- `inbox-order-initial` lists `A question for you` as `acme/app#4`, `acme/app#78`, `acme/app#2`, `acme/app#1`, `acme/app#8`, `acme/app#9`, `Review stopped on a repeat` as `acme/app#R-3`, `acme/app#R-1`, `acme/app#R-2`, and `Stopped, needs a call` as `acme/app#10`, `acme/app#11`.
- `inbox-order-poll` lists `A question for you` as `acme/app#78`, `acme/app#1`, `acme/app#2`, `acme/app#8`, `acme/app#4`, `acme/app#9` after the lane's poll marks `acme/app#1` urgent and feeds feeder item `#50`, which lifts its hold on `acme/app#4`.
- `inbox-order-passed` lists `Passed to the driver by you` as `acme/app#21`, `acme/app#20`, even though `acme/app#20` is urgent and holds up a feeder item.
- `inbox-order-bulk` lists the bulk another-round card as `app#R-3`, `app#R-1`, `app#R-2`, the order `Review stopped on a repeat` shows.
- `inbox-order-keys` moves the selection with `j`, `k` and `s` through the rows in page order (`Review stopped on a repeat` first) with no POST, clicks the card's Nth choice or option with `1`-`9`, passes the row to the driver with the note bar's text on `d`, ignores keys typed in the note bar, and shows a `Skip` button on the card that moves to the next row on a 390 px phone.

## How to get to it (user POV)

- The default boot of `deploy/qa-dashboard-lane.py`, the one `factory.md`'s `qa.lane.boot` runs, serves the inbox-order site under `/inbox-order/` on the seeded dashboard's own origin and prints `inbox order: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-order/inbox.html`.
- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-order/inbox.html` directly.
- Click `The driver's` (`[data-owner="driver"]`) for the passed list.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with its default boot. No pack is needed.
- `Doctor` in `../SKILL.md` passes, and `curl -fsS -o /dev/null http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-order/status.json` succeeds.

The site's rows are in `acme/app`. Read each group's order from the `data-key` attributes of `#in-list section.in-group[aria-label="<heading>"] li.in-row`.

- **Initial load.** Open `/inbox-order/inbox.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Within 20 s of the load, confirm the three groups list the `inbox-order-initial` order. `acme/app#4` holds up feeder item `#50`. `acme/app#78` is PR 78 for issue `#77`, which has a `critical-path-blocker` flag. `acme/app#2` is urgent. `acme/app#8` has a `ci-silent` flag and stays in wait order. Save `initial.png` in the evidence directory.
- **Poll.** Give no input and do not reload. The lane publishes the next snapshot 20 s after each load of `/inbox-order/inbox.html` (`QA_LANE_POLL_SECONDS`), and the page picks it up on its next poll. Wait up to 40 s after the load for `A question for you` to list the `inbox-order-poll` order. The other two groups keep their order. Save `after-poll.png` in the evidence directory.
- **Driver passed list.** Click `The driver's` (`[data-owner="driver"]`). Confirm `#in-driver` shows `Passed to the driver by you`, listing `acme/app#21` (wait 8m 20s) before `acme/app#20` (wait 10s). Click `Yours` (`[data-owner="yours"]`) to return.
- **Bulk another-round card.** Signed out, confirm no group head has a `Pass group to driver` (`[data-run="pass"]`) or `Another round for repeats` (`[data-run="round"]`) button. Opening the card needs the approver's GitHub session, so mark that step `needs-human`. Signed in, confirm the `Review stopped on a repeat` head holds `Pass group to driver` then `Another round for repeats` side by side. Click `Another round for repeats` and confirm the card lists `app#R-3`, `app#R-1`, `app#R-2`, then click `Cancel` without sending.
- **Keys.** Signed out at 1440 px, open `/inbox-order/inbox.html` and wait as in Initial load. The page lists `Review stopped on a repeat` before `A question for you`. With nothing picked, press `j`, `j`, `k`, `s` on the page body. After each press, read `#in-list li.in-row[aria-current="true"]`'s `data-key`: `acme/app#R-3`, `acme/app#R-1`, `acme/app#R-3`, `acme/app#R-1`. Click `acme/app#R-2` and press `j`: `acme/app#4`, the first row of the next group. Confirm no `POST` was sent.
- **Digit keys, `d` and the text-field guard with a stubbed writer.** Signed-in, never against a real writer. In a fresh browser context before the first navigation, route: `**/api/session` fulfills `200` with `{"signed_in": true, "login": "qa", "csrf": "qa"}`; `**/api/act` records each request body and fulfills `201` with `{"url": "http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-order/inbox.html#comment-4"}`; `**/api/settings` records each request body and fulfills `202` with `{"id": "qa-keys-1", "requested_at": "<now, UTC ISO>"}`; `**/api/ask*` fulfills `200` with `{"id": "C4", "author": "qa-bot", "created_at": "2026-11-30T10:00:00Z", "url": "http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-order/inbox.html#comment-4", "text": "", "truncated": false, "parsed": {"kind": "questions", "questions": [{"text": "Which store?", "options": ["sqlite", "postgres"], "default": "sqlite", "tag": "product"}]}}`; `**/inbox-order/status.json` fetches the lane's body with `route.fetch()` and fulfills it with `acme/app#4`'s `actions` set to `["answer", "close", "hand-off"]`, its `wait.comment_id` set to `"C4"`, and `generated_at_epoch` set to the lane's value plus `2`, because the page redraws only on a new epoch. Open `/inbox-order/inbox.html` and wait as in Initial load. Click `acme/app#4` and wait for `#in-card` to show 2 `button.in-q-choice` (`sqlite`, `postgres`) before the `Custom reply`, `Close` and `Hand off` options. Focus `input[data-note="bar"]`, press `j` and `2`, and confirm `aria-current` stays on `acme/app#4` and `#in-toast` shows nothing; then clear the bar and click `#in-card .in-card-title` to leave it. Press `2` and confirm the toast reads `Answer on app#4 sends in 5 seconds.`, then click `Undo`. Press `4` and confirm `Close on app#4 sends in 5 seconds.`, then click `Undo`. Press `9` and confirm no toast. No `/api/act` POST has occurred yet. Press `1` and click `Send now`. Confirm exactly one recorded `/api/act` body, `{"repo": "acme/app", "ticket_id": "4", "action": "answer", "expect_state": "waiting-max", "expect_why": "question", "words": "**Question**\nWhich store?\n\n**Answer**\nsqlite", "expect_comment_id": "C4"}`. Save `digit-keys.png` in the evidence directory. Click `acme/app#78`, type `qa key note` into `input[data-note="bar"]`, click `#in-card .in-card-title` to leave the bar, and press `d`. Confirm exactly one recorded `/api/settings` body, `{"target": "owner", "op": "pass", "repo": "acme/app", "ticket_id": "78", "subject": "wait", "expect": {"state": "waiting-max", "why": "question", "comment_id": null}, "note": "qa key note"}`, and that `#in-card .in-pass-out.ok` reads `Queued. Applies within about 2 minutes.`. Save `d-key.png` in the evidence directory.
- **Phone Skip.** At a 390 px wide viewport, reload `/inbox-order/inbox.html` and wait as in Initial load. Within 20 s of the load, before the lane's poll (`QA_LANE_POLL_SECONDS`) reorders `A question for you`, tap `acme/app#4`, confirm the card shows a `Skip` button (`#in-card button.in-skip`), tap it, and confirm `aria-current` moves to `acme/app#78` with no `POST`. After the poll `acme/app#4` sits before `acme/app#9`, so a late tap lands there instead; reload and repeat. Save `phone-skip.png` in the evidence directory.
- **Proof.** Verify zero console errors, zero pageerrors, and zero HTTP `>=400` responses other than `GET /api/session -> 404` and the console error from Chromium's automatic `GET /favicon.ico -> 404` (the lane serves no favicon; Playwright often does not emit a response event for it). Both lines are `Failed to load resource: the server responded with a status of 404 (Not Found)` and omit the URL; allow a console error only when Playwright's `location.url` ends with `/api/session` or `/favicon.ico`. Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- Each load of `/inbox-order/inbox.html`, a reload included, shows the initial order again and restarts the 20 s timer. To repeat the poll check, reload and wait again.
- The inbox-order site serves `tests/fixtures/dashboard_inbox_order/status.json` over the seeded snapshot, so `maxharris1/factory#6` does not appear there. The seeded dashboard's `/inbox.html` is unchanged.
- `acme/app#20` and `acme/app#21` belong to the driver, so they are on the driver tab, not under `Yours`.
- Allow `GET /api/session -> 404` on read-only lane runs. Allow the console error from Chromium's automatic `GET /favicon.ico -> 404`; the dashboard does not serve a favicon. Chromium logs that same console error for `/api/session`. The text omits the URL, so allow it only when Playwright's `location.url` ends with `/api/session` or `/favicon.ico`.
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
- `lib/dashboard_static/js/mc_shell.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/inbox.css`
- `lib/dashboard_static/css/mc_shell.css`
- `tests/fixtures/dashboard_inbox_order/status.json`
