# Dashboard Inbox Order

An approver opens `/inbox.html` with the inbox-order fixture pack loaded. Inside each kind of call, the rows that hold up other work come first, then urgent rows, then the rest by longest wait, with unknown age last. A poll that changes an urgent mark or a blocker reorders the list without a reload. The driver's passed list and the bulk another-round card still list the longest wait first.

## Sub-features

- `inbox-order-initial` lists `A question for you` as `acme/app#4`, `acme/app#78`, `acme/app#2`, `acme/app#1`, `acme/app#8`, `acme/app#9`, `Review stopped on a repeat` as `acme/app#R-3`, `acme/app#R-1`, `acme/app#R-2`, and `Stopped, needs a call` as `acme/app#10`, `acme/app#11`.
- `inbox-order-poll` lists `A question for you` as `acme/app#78`, `acme/app#1`, `acme/app#2`, `acme/app#8`, `acme/app#4`, `acme/app#9` after a poll marks `acme/app#1` urgent and lifts the feeder hold on `acme/app#4`.
- `inbox-order-passed` lists `Passed to the driver by you` as `acme/app#21`, `acme/app#20`, even though `acme/app#20` is urgent and holds up a feeder item.
- `inbox-order-bulk` lists the bulk another-round card as `app#R-1`, `app#R-2`, `app#R-3`, even though `acme/app#R-3` is urgent and holds up a feeder item.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox.html` directly, or click `Inbox` in the Mission Control navigation.
- Click `The driver's` (`[data-owner="driver"]`) for the passed list.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is started with `QA_LANE_PACK=tests/fixtures/dashboard_inbox_order/status.json`.
- `Doctor` in `../SKILL.md` passes.

The pack's rows are in `acme/app`. Read each group's order from the `data-key` attributes of `#in-list section.in-group[aria-label="<heading>"] li.in-row`.

- **Initial load.** Open `/inbox.html`. Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` and `document.fonts.ready`. Confirm the three groups list the `inbox-order-initial` order. `acme/app#4` holds up feeder item `#50`. `acme/app#78` is PR 78 for issue `#77`, which has a `critical-path-blocker` flag. `acme/app#2` is urgent. `acme/app#8` has a `ci-silent` flag and stays in wait order. Save `initial.png` in the evidence directory.
- **Poll.** Rewrite the lane's scratch snapshot with the poll pack and a new `generated_at_epoch`:

```bash
python3 - "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/site/status.json" tests/fixtures/dashboard_inbox_order/poll.json <<'PY'
import json, sys, time
from pathlib import Path
site = Path(sys.argv[1])
snapshot = json.loads(site.read_text(encoding="utf-8"))
snapshot.update(json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")), generated_at_epoch=time.time())
site.write_text(json.dumps(snapshot), encoding="utf-8")
PY
```

  Without reloading, wait up to 10 s for `A question for you` to list the `inbox-order-poll` order. The other two groups keep their order. Save `after-poll.png` in the evidence directory.
- **Driver passed list.** Click `The driver's` (`[data-owner="driver"]`). Confirm `#in-driver` shows `Passed to the driver by you`, listing `acme/app#21` (wait 8m 20s) before `acme/app#20` (wait 10s). Click `Yours` (`[data-owner="yours"]`) to return.
- **Bulk another-round card.** Signed out, confirm `Review stopped on a repeat` has no `Another round for all 3 repeats` button (`.in-bulk-btn`). Opening the card needs the approver's GitHub session, so mark that step `needs-human`. Signed in, click `Another round for all 3 repeats` and confirm the card lists `app#R-1`, `app#R-2`, `app#R-3`, then click `Cancel` without sending.
- **Proof.** Verify zero console errors, zero pageerrors, and zero HTTP `>=400` responses other than `GET /api/session -> 404`. Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- The pack replaces `tickets`, `feeder`, `driver_inbox`, and `attention` in the default seed, so `maxharris1/factory#6` does not appear.
- The poll step rewrites only the scratch `status.json` under `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/site`, never a live dashboard directory. `common_tail.js` redraws when `generated_at_epoch` changes.
- `acme/app#20` and `acme/app#21` belong to the driver, so they are on the driver tab, not under `Yours`.
- Allow `GET /api/session -> 404` on read-only lane runs.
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
- `tests/fixtures/dashboard_inbox_order/poll.json`
