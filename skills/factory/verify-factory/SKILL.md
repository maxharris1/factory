---
name: verify-factory
description: Start the factory dashboard and scratch-DB orch CLI locally and drive them like a user does, with evidence. Use to prove a dashboard or CLI change, run a feature-map journey, or when a QA brief names verify-factory.
---

# Verify factory

Drive the factory Mission Control dashboard in headless Chromium and inspect the `orch` CLI against an isolated scratch database. The journeys live in `features/`. Read `features/README.md` first. Run every command against a scratch database under `${QA_LANE_DIR:-/tmp/factory-qa-lane}` (or a fresh temp directory under `${TMPDIR:-/tmp}`), and never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).

## Launch

Unset all live-database environment variables before launching the dashboard or running `bin/orch`:

```bash
unset ORCH_DB ORCH_STATE_DIR ORCH_DASHBOARD_DIR ORCH_POLL_LOG ORCH_DB_BACKUP
```

For [dashboard-qa-run](features/dashboard-qa-run.md#check-the-failed-proof-on-ticket-7), builders and QA can use `scripts/verify_dashboard.py` before launch.

In a cloud QA lane where `factory.md`'s `qa.lane.boot` already started `deploy/qa-dashboard-lane.py` on `http://127.0.0.1:8787/` with scratch state in `/tmp/factory-qa-lane/run` and packages in `/tmp/factory-qa-lane/pkgs`, adopt that scratch root and dependency path without starting another instance:

```bash
export QA_LANE_DIR="${QA_LANE_DIR:-/tmp/factory-qa-lane}"
export QA_LANE_PORT="${QA_LANE_PORT:-8787}"
if [ -d "$QA_LANE_DIR/pkgs" ]; then
  export PYTHONPATH="$QA_LANE_DIR/pkgs${PYTHONPATH:+:$PYTHONPATH}"
fi
```

For local runs where no lane was booted by `qa.lane.boot`, start the dashboard and seeded scratch database on loopback:

```bash
QA_LANE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/verify-factory.XXXXXX")
QA_LANE_PORT=${QA_LANE_PORT:-8787}
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  QA_LANE_DIR="$QA_LANE_DIR" QA_LANE_PORT="$QA_LANE_PORT" \
  python3 deploy/qa-dashboard-lane.py >"$QA_LANE_DIR/lane.log" 2>&1 &
LANE_PID=$!
```

Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` when running backlog-gate journeys. The default boot serves `/inbox-order/`, `/inbox-repos/`, `/inbox-repos-empty/`, the sign-in lane at `/session-drawer/` and the signed-in inbox at `/inbox-acts/` on one port. It prints `inbox order: <url>`, `inbox repos: <url>`, `inbox repos empty: <url>`, `session drawer: <url>`, `inbox acts: <url>`, and the sign-in lane's `live: … missing: … none: … replay: …` job line before `ready:`. Opening `/session-drawer/` sends that browser's later requests to a second scratch database with a fake GitHub on loopback. For the sign-in lane's live job, `Emit frame` adds narration, `Advance plan` completes the plan and `End stream` ends the stream. `Report QA run` reports the run named in `#drawer-qa-live-run`, so the Ticket page's QA view at `/ticket.html#t=maxharris1%2Ffactory%234&qa=<run>` turns from waiting to graded. On `/inbox-acts/`, `Open the inbox` shows `/inbox.html` on a scratch database of waiting rows, sign-in is `qa-approver` against that lane's own fake GitHub, and `/inbox-acts/` lists each posted act from the lane's audit file and comment log. Wait for stdout line `ready: http://127.0.0.1:${QA_LANE_PORT}/` and a passing Doctor check.

For standalone CLI checks without the HTTP server, reuse `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db` seeded by `deploy/qa-dashboard-lane.py` or initialize an empty scratch database with a non-placeholder `--orch` file:

```bash
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 bin/orch init-db --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --orch "${QA_LANE_DIR:-/tmp/factory-qa-lane}/orch.yml"
```

## Doctor

Run this read-only check before the first journey and after any failure. Adopt the lane booted by `factory.md`'s `qa.lane.boot` or started in `Launch` without starting another instance; never drive an unrelated instance.

1. Confirm `ORCH_DB` is unset or resolves strictly inside `${QA_LANE_DIR:-/tmp/factory-qa-lane}`, never `~/.local/state/factory/orch.db` or `/srv/orch/...`.
2. Confirm HTTP `200` on `/status.json`, `/tickets.json`, and `/evals.json` at `http://127.0.0.1:${QA_LANE_PORT:-8787}`:

```bash
(
  set -euo pipefail
  for path in /status.json /tickets.json /evals.json; do
    curl -fsS -o /dev/null "http://127.0.0.1:${QA_LANE_PORT:-8787}${path}"
  done
)
```

3. Confirm scratch-DB CLI read and config validation both exit `0`:

```bash
(
  set -euo pipefail
  QA_LANE_DIR="${QA_LANE_DIR:-/tmp/factory-qa-lane}"
  if [ -d "$QA_LANE_DIR/pkgs" ]; then
    export PYTHONPATH="$QA_LANE_DIR/pkgs${PYTHONPATH:+:$PYTHONPATH}"
  fi
  env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
    python3 bin/orch status --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --orch orch.yml --machines machines.yml
  env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
    python3 bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
)
```

## Drive

Browser verification at `http://127.0.0.1:${QA_LANE_PORT:-8787}`:

- Give input only by clicks, typing, and navigation in headless Chromium. Reuse the existing Playwright browser cache and never download browsers into a fresh cache path.
- Locate elements by ARIA role and accessible name or stable `data-*` attributes (`data-owner`, `data-tk-view`, `data-window`, `data-action`, `data-project`, `data-counter`, `data-stage`, `data-key`).
- Mission Control pages live at `/` (`index.html`, the Floor), `/inbox.html`, `/tickets.html`, `/backlog.html`, `/ticket.html?ticket=<encoded>` (or `/ticket.html#t=<encoded>`), `/report.html`, `/machine.html`, and `/accounts.html`. Ticket links navigate to `ticket.html#t=<encoded>`.
- Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` plus `document.fonts.ready`. Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms. Note that `#link-text` switches to `STALE` after 180 s without a snapshot refresh.
- Judge browser errors with the browser-error check below. Mark any journey requiring real GitHub OAuth or `/api/act`, `/api/comment`, `/api/settings`, or `/api/ask` as `needs-human`, unless its step routes those requests in the browser, as the group-pass step of `features/dashboard-inbox-repos.md` does. The `/session-drawer/` and `/inbox-acts/` lanes' sign-in and `/api/act` go to their loopback fake GitHub, so the Ticket Run, QA Run, QA Lane and inbox-acts journeys run unattended.

Browser-error check. `deploy/qa-dashboard-lane.py` starts `deploy/factory-dashboard-http.py` with `actions=None`, so each page load's `ghStart()` gets `GET /api/session -> 404`, and Chromium echoes it as a console error at that URL. On such a read-only lane, the check allows only that exact response and one matching echo per response. It fails on every other HTTP `>=400` response, console error (Chromium reports CSP violations as console errors), and pageerror. Collect the events on the browser context before the first navigation, so every page and popup the journey opens is covered, and keep collecting through every reload. Never subscribe on one `page`, because its events miss every other tab:

```js
const events = [];
await context.route('**/favicon.ico', route => route.fulfill({ status: 204 }));
context.on('response', r => { if (r.status() >= 400) events.push({ kind: 'response', method: r.request().method(), url: r.url(), status: r.status() }); });
context.on('console', m => { if (m.type() === 'error') events.push({ kind: 'console', type: m.type(), text: m.text(), url: m.location().url }); });
context.on('weberror', e => events.push({ kind: 'pageerror', text: String(e.error()) }));
```

The lane serves no favicon, and new-headless Chromium logs a console error for its automatic `/favicon.ico` request with no response event, so the route answers that request instead. After the journey, write `events` to `$EVIDENCE/browser-events.json`, where `EVIDENCE` is the evidence directory, and judge the whole log at once, because a response and its echo arrive in either order:

```bash
python3 -B skills/factory/verify-factory/browser_errors.py --origin "http://127.0.0.1:${QA_LANE_PORT:-8787}" --read-only "$EVIDENCE/browser-events.json"
```

It prints the `allowed` and `unexpected` events and exits `0` only when `unexpected` is empty. Copy its output into `pass-test-output.txt`. Drop `--read-only` when the lane serves `/api/session`. When a journey causes an error response on purpose, pass `--expect METHOD PATH STATUS` once for each such response, such as `--expect POST /api/act 409`, instead of editing the log. Each expected response must appear exactly once, with at most one matching console echo, and the check reports any that never arrived in `missing`.

Scratch-DB `orch` CLI verification:

- Always unset `ORCH_DB`, `ORCH_STATE_DIR`, `ORCH_DASHBOARD_DIR`, `ORCH_POLL_LOG`, and `ORCH_DB_BACKUP`, and prepend `${QA_LANE_DIR:-/tmp/factory-qa-lane}/pkgs` to `PYTHONPATH` when that directory exists.
- Pass `--db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db"` to DB-backed commands (`status`, `trace`, `harness-report`, `dashboard snapshot --out ... --evals-dir ...`, and `init-db`).
- Run `check-config` without `--db` (`check-config` validates config files only and takes no `--db` flag).
- Never run mutating or remote-SSH commands (`orch job`, `orch accounts signin-broker`, `orch settings apply`, `orch prune`, or `orch health` against production `machines.yml`).

## Evidence

- In a cloud QA lane, save artifacts to `/tmp/swarm-<pr>/worker-<lane>/<flow-id>/` (`after-screenshot.png` and `pass-test-output.txt`, plus CLI transcripts when applicable).
- Locally, save artifacts to a caller-provided directory outside `${QA_LANE_DIR:-/tmp/factory-qa-lane}` (for example `artifacts/<journey>/` or a separate evidence directory under `${TMPDIR:-/tmp}`).
- Record the journey id, entry point, observed DOM or CLI stdout and stderr, and exit code. Never delete evidence during cleanup.

## Cleanup

- Stop only a lane process ID started by this run: `[ -n "${LANE_PID:-}" ] && kill "$LANE_PID" && wait "$LANE_PID" 2>/dev/null || true`. Never kill by process name (`pkill` or `killall`).
- Delete only a local scratch directory created by this run under `${TMPDIR:-/tmp}` (never an empty path or a cloud QA lane owned by `qa.lane.boot`): `[ -n "${LANE_PID:-}" ] && [ -n "${QA_LANE_DIR:-}" ] && rm -rf "$QA_LANE_DIR"`.
- Leave the evidence directory untouched and verify its artifacts remain readable.
