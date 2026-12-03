---
name: verify-factory
description: Start the factory dashboard and scratch-DB orch CLI locally and drive them like a user does, with evidence. Use to prove a dashboard or CLI change, run a feature-map journey, or when a QA brief names verify-factory.
---

# Verify factory

Drive the factory Mission Control dashboard in headless Chromium and inspect the `orch` CLI against an isolated scratch database. The journeys live in `features/`. Read `features/README.md` first. Run every command against a scratch database under `$QA_LANE_DIR` (or `${TMPDIR:-/tmp}`), and never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).

## Launch

Unset all live-database environment variables before launching the dashboard or running `bin/orch`:

```bash
unset ORCH_DB ORCH_STATE_DIR ORCH_DASHBOARD_DIR ORCH_POLL_LOG ORCH_DB_BACKUP
```

Start the dashboard and seeded scratch database on loopback:

```bash
QA_LANE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/verify-factory.XXXXXX")
QA_LANE_PORT=${QA_LANE_PORT:-8787}
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  QA_LANE_DIR="$QA_LANE_DIR" QA_LANE_PORT="$QA_LANE_PORT" \
  python3 deploy/qa-dashboard-lane.py >"$QA_LANE_DIR/lane.log" 2>&1 &
LANE_PID=$!
```

Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` when running backlog-gate journeys. Wait for stdout line `ready: http://127.0.0.1:${QA_LANE_PORT}/` and a passing Doctor check. In a cloud QA lane, `factory.md`'s `qa.lane.boot` starts `deploy/qa-dashboard-lane.py` on `http://127.0.0.1:8787/` with scratch state in `/tmp/factory-qa-lane/run`.

For standalone CLI checks without the HTTP server, reuse `$QA_LANE_DIR/run/orch.db` seeded by `deploy/qa-dashboard-lane.py` or initialize an empty scratch database with a non-placeholder `--orch` file:

```bash
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 bin/orch init-db --db "$QA_LANE_DIR/run/orch.db" --orch "$QA_LANE_DIR/orch.yml"
```

## Doctor

Run this read-only check before the first journey and after any failure. Never drive an instance that this run did not start.

1. Confirm `ORCH_DB` is unset or resolves strictly inside `$QA_LANE_DIR`, never `~/.local/state/factory/orch.db` or `/srv/orch/...`.
2. Confirm HTTP `200` on `/status.json`, `/tickets.json`, and `/evals.json` at `http://127.0.0.1:${QA_LANE_PORT:-8787}`:

```bash
for path in /status.json /tickets.json /evals.json; do
  curl -fsS -o /dev/null "http://127.0.0.1:${QA_LANE_PORT:-8787}${path}"
done
```

3. Confirm scratch-DB CLI read and config validation both exit `0`:

```bash
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 bin/orch status --db "$QA_LANE_DIR/run/orch.db" --orch orch.yml --machines machines.yml
env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP \
  python3 bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
```

## Drive

Browser verification at `http://127.0.0.1:${QA_LANE_PORT:-8787}`:

- Give input only by clicks, typing, and navigation in headless Chromium. Reuse the existing Playwright browser cache and never download browsers into a fresh cache path.
- Locate elements by ARIA role and accessible name or stable `data-*` attributes (`data-owner`, `data-tk-view`, `data-window`, `data-action`, `data-project`, `data-counter`, `data-stage`, `data-key`).
- Mission Control pages live at `/floor.html`, `/inbox.html`, `/tickets.html`, `/backlog.html`, `/story.html?ticket=<encoded>`, `/report.html`, `/machine.html`, and `/accounts.html`. Root `/` serves classic `index.html`, and ticket links navigate to `ticket.html#t=<encoded>`.
- Wait for `document.readyState === 'complete' && document.getElementById('link-text')?.textContent === 'LIVE'` plus `document.fonts.ready`. Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms. Note that `#link-text` switches to `STALE` after 180 s without a snapshot refresh.
- `deploy/qa-dashboard-lane.py` starts `deploy/factory-dashboard-http.py` with `actions=None`, so page-load `ghStart()` triggers `GET /api/session -> 404`. Allow `GET /api/session -> 404` and fail on any other HTTP `>=400`, console error, pageerror, or CSP violation. Mark any journey requiring GitHub OAuth or `/api/act`, `/api/comment`, `/api/settings`, or `/api/ask` as `needs-human`.

Scratch-DB `orch` CLI verification:

- Always unset `ORCH_DB`, `ORCH_STATE_DIR`, `ORCH_DASHBOARD_DIR`, `ORCH_POLL_LOG`, and `ORCH_DB_BACKUP`, and pass `--db "$QA_LANE_DIR/run/orch.db"` for `status`, `trace`, `harness-report`, `dashboard snapshot --out ... --evals-dir ...`, plus `check-config`.
- Never run mutating or remote-SSH commands (`orch job`, `orch accounts signin-broker`, `orch settings apply`, `orch prune`, or `orch health` against production `machines.yml`).

## Evidence

- In a cloud QA lane, save artifacts to `/tmp/swarm-<pr>/worker-<lane>/<flow-id>/` (`after-screenshot.png` and `pass-test-output.txt`, plus CLI transcripts when applicable).
- Locally, save artifacts to a caller-provided directory outside `$QA_LANE_DIR` (for example `artifacts/<journey>/` or a separate evidence directory under `${TMPDIR:-/tmp}`).
- Record the journey id, entry point, observed DOM or CLI stdout and stderr, and exit code. Never delete evidence during cleanup.

## Cleanup

- Stop only the recorded lane process ID: `kill "$LANE_PID" && wait "$LANE_PID" 2>/dev/null || true`. Never kill by process name (`pkill` or `killall`).
- Delete `$QA_LANE_DIR` under `${TMPDIR:-/tmp}` with `rm -rf "$QA_LANE_DIR"`.
- Leave the evidence directory untouched and verify its artifacts remain readable.
