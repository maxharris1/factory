# Dashboard Inbox Acts

An approver signed in with GitHub acts on a waiting row from `/inbox.html`. Clicking an option holds the act behind a 5 s Undo toast, dims the acted row and moves the pick to the next row that is not dimmed. `Undo` sends nothing, takes the dim off and picks the row again. An act that is not undone posts once as the approver. On the default boot's `/inbox-acts/` lane, sign-in goes to a fake GitHub on loopback and the act lands in the lane's own audit file and comment log, so nothing reaches a real repo.

## Sub-features

- `inbox-acts-signin` signs the browser in as `qa-approver` from a row's card with no human and no real account, after which the card offers option buttons (`#in-card [data-act]`).
- `inbox-acts-rows` lists `maxharris1/factory#201` under `Stopped, needs a call` and `maxharris1/factory#202` and `maxharris1/factory#204` under `A question for you` on the `Yours` tab, and `maxharris1/factory#203`, passed to the driver, on `The driver's` tab. `#201` and `#203` offer the self-contained `Requeue`, `Close` and `Hand off`. `#202` and `#204` offer suggested replies (`button.in-choice`) and `Custom reply`, which needs text.
- `inbox-acts-dim` holds a clicked option behind the toast `<label> on factory#<n> sends in 5 seconds.` with `Undo` and `Send now`, and gives the acted row the `in-dim` class.
- `inbox-acts-advance` moves `aria-current` to the next row that is not dimmed when an act is held.
- `inbox-acts-undo` drops the held act on `Undo`: no `POST /api/act`, no dim, and the pick back on the acted row.
- `inbox-acts-sink` posts an act that is not undone once to `/api/act`, which answers 201. The toast then says `Posted. The factory acts on its next poll, usually within 4 minutes.`, and the act shows on `/inbox-acts/` in `#inbox-acts-audit` (result `posted`) and `#inbox-acts-comments` (the comment body).
- `inbox-acts-run-ask` shows only the waiting row’s actions under its finished build on the Ticket page. Sending an answer replaces the buttons with `Answered by qa-approver`.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-acts/` on the default boot. The page switches this browser to the signed-in inbox lane. Click `Open the inbox`.
- Click `leave` (`/inbox-acts/leave`) to switch the browser back to the default lane.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running on the default boot that `factory.md`'s `qa.lane.boot` starts (no `QA_LANE_PACK`). Before `ready:` it prints `inbox acts: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-acts/`. Opening `/inbox-acts/` sets the `qa_lane` cookie, which sends this browser's later requests to a third scratch database with GitHub actions on and an audit file, against its own fake GitHub on loopback. That fake GitHub approves every device code, serves the question comments on `#202` and `#204` (`Raw comment, quotes and QA evidence`), and records each comment in the lane's `comments.jsonl` instead of a repo. Opening `/session-drawer/` switches the browser to the sign-in lane used by Ticket Run, QA Run and QA Lane. Open `/inbox-acts/leave` to return to the default lane.
- `Doctor` in `../SKILL.md` passes.

Collect browser events on the context, as `Browser-error check` in `../SKILL.md` shows, before the first navigation.

- **Rows.** Open `/inbox-acts/`, click `Open the inbox`, and wait as `Drive` in `../SKILL.md` says. Confirm `#in-list` lists `maxharris1/factory#201`, `maxharris1/factory#202` and `maxharris1/factory#204` (`li.in-row[data-key]`). Click `The driver's` (`[data-owner="driver"]`), confirm `#in-driver` lists `maxharris1/factory#203` with the note `Driver: check the schema migration before retrying.`, and click `Yours` (`[data-owner="yours"]`) to go back. Save `rows.png`.
- **Sign in.** Click `maxharris1/factory#201`. Confirm the card reads `Sign in with GitHub to act on this row.` and shows no `[data-act]` button. Click `Sign in with GitHub` in the card. Confirm the code `QALN-0001` appears, then within 15 s the card shows `Requeue`, `Close` and `Hand off` buttons (`[data-act="retry"]`, `[data-act="close"]`, `[data-act="hand-off"]`). Confirm `GET /api/session` answers `{"signed_in": true, "login": "qa-approver", ...}`.
- **Dim and advance.** With `maxharris1/factory#201` picked, click `Requeue`. Confirm `#in-toast` reads `Requeue on factory#201 sends in 5 seconds.` with `Undo` and `Send now`, the `maxharris1/factory#201` row has the class `in-dim`, and `aria-current="true"` has moved to another row. Save `held.png`.
- **Undo.** Within the 5 s, click `Undo`. Confirm the toast is gone, `maxharris1/factory#201` has no `in-dim`, `aria-current="true"` is back on it, and no `POST /api/act` was made, then or in the next 6 s.
- **Send.** Click `maxharris1/factory#202`, then the suggested reply `SQLite local` (`button.in-choice[data-choice-label="SQLite local"]`). Confirm the toast reads `Answer on factory#202 sends in 5 seconds.` and the row is dimmed. Wait 6 s without clicking. Confirm one `POST /api/act` whose JSON body has `"ticket_id": "202"`, `"action": "answer"` and `"expect_comment_id": "9202"` answers 201, and the toast starts `Answer on factory#202. Posted. The factory acts on its next poll, usually within 4 minutes.`. Save `posted.png`.
- **Sink.** Open `/inbox-acts/`. Confirm `#inbox-acts-audit` holds one line with `"login": "qa-approver"`, `"ticket_id": "202"`, `"action": "answer"` and `"result": "posted"`, and `#inbox-acts-comments` holds one comment on `"number": 202` whose body includes `Use SQLite in orch.db for wait briefs.`. Save `sink.png`.
- **Ended build.** In the same signed-in browser, open `/ticket.html#t=maxharris1%2Ffactory%23204` and click the finished `build` cell. Confirm its `handoff` in `/tickets.json` matches the `waiting-max` row’s `wait.comment_id` in `/status.json` (`9204`). Compare all `#run-composer button` labels to the row’s `actions` in order. Expect exactly `Answer`, `Close`, `Hand off` for `answer`, `close`, `hand-off`. Fail on any extra button, including `Open` or `Comment on the PR…`. Save `run-ask.png`.
- **Answer the build.** Click `Answer`, type `Cap at 60 seconds.` and click `Send`. Confirm one `POST /api/act` for ticket `204`, action `answer` and `expect_comment_id` `9204` returns 201. Without reloading, confirm `#run-composer` contains zero buttons and reads `Answered by qa-approver`. Save `run-answered.png`.
- **Proof.** Write the events to `$EVIDENCE/browser-events.json` and judge them with `python3 -B skills/factory/verify-factory/browser_errors.py --origin "http://127.0.0.1:${QA_LANE_PORT:-8787}" "$EVIDENCE/browser-events.json"`, without `--read-only`, because this lane serves `/api/session`. This uses the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`; the `--read-only` flag is for the default lane only. Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- The lane's rows never change: nothing consumes an act, so a posted row stays waiting and loses its dim on the next poll. Restart the lane for a fresh audit file and comment log.
- Sign-in lasts for the browser context. A new context needs `/inbox-acts/` and `Sign in with GitHub` again.
- The cookie also sends `/` and every other page to this lane's database, which holds only the four inbox rows.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `deploy/factory-dashboard-http.py`
- `lib/dashboard_pages/inbox.py`
- `lib/dashboard_static/js/inbox.js`
- `lib/dashboard_static/js/run_end.js`
- `lib/dashboard_static/js/common_github.js`
- `tests/test_qa_dashboard_lane.py`
