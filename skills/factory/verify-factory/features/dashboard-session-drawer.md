# Dashboard Session Drawer

An operator opens the Session Drawer from a running Floor tile on a lane with GitHub sign-in enabled. Signed out, the drawer offers sign-in and opens no stream. Signed in, it follows a job's stream with a `LIVE` badge, closes the stream when the drawer closes or switches jobs, shows `No live transcript recorded for this run` for a job without a stream or with a stream that answers 404, and flips to `REPLAY` when the stream sends `end`.

## Sub-features

- `session-drawer-signin` shows the read-only notice and the `Sign in with GitHub` button in the drawer while signed out, and opens no `/api/jobs/*/stream` request.
- `session-drawer-live` connects the signed-in drawer to `/api/jobs/<job>/stream`, shows the `LIVE` badge, and renders each new frame once.
- `session-drawer-close` closes the stream on Escape, the backdrop, the `Close` button, and a switch to another job.
- `session-drawer-empty` shows `No live transcript recorded for this run` for a job with `has_stream: false` (no stream request) and for a job whose stream answers 404 before its first frame.
- `session-drawer-replay` turns `LIVE` into `REPLAY` and closes the stream when the stream sends `end`, and keeps `REPLAY` across polls.

## How to get to it (user POV)

- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/floor.html` on the lane booted with `QA_LANE_AUTH=1`.
- Click the `Live` button beside a running job's tile in the `pc` slot row.

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with `QA_LANE_AUTH=1` (no `QA_LANE_PACK`). That boot turns GitHub actions on against a fake GitHub on loopback that approves every device code, so sign-in needs no human and no real account. It serves the snapshot straight from the scratch database and streams from fixture replay files under `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/replay`. Before `ready:` it prints one line naming three running jobs, `live: <job> missing: <job> none: <job>`. `live` has 3 stream frames, `missing` has a replay directory with no stream file (its stream answers 404), and `none` has no replay directory (`has_stream: false`).
- `Doctor` in `../SKILL.md` passes.
- Before the first navigation, add a Playwright init script that wraps `window.EventSource` and keeps each constructed source in `window.__sources` as `{url, source}`, so the journey can read each source's `readyState` (`1` open, `2` closed).

- **Signed out.** Open `/floor.html` and wait as Mission Control does for `#link-text` to read `LIVE`. Click the `Live` button `button[data-drawer-job="<live>"]`. Confirm the drawer `#session-drawer` shows `Read-only view. Sign in with GitHub to watch the live transcript.` and a `Sign in with GitHub` button, `window.__sources` is empty, and no `/api/jobs/*/stream` request was made.
- **Sign in and watch live.** Click `Sign in with GitHub` inside the drawer. Confirm the code `QALN-0001` appears, then within 15 s the badge `.sd-badge` reads `LIVE` and the list holds 3 `.sd-frame` items. Run `python3 deploy/qa-dashboard-lane.py stream emit` with the lane's `QA_LANE_DIR`; it prints `emitted seq 4`. Confirm a 4th `.sd-frame` (`data-seq="4"`) appears once.
- **Close.** Press Escape. Confirm the drawer is hidden and the source for `<live>` has `readyState` `2`.
- **No stream.** Click `button[data-drawer-job="<none>"]`. Confirm `No live transcript recorded for this run` and that `window.__sources` gained no entry. Close with a click on the backdrop `.sd-backdrop`.
- **Stream 404.** Click `button[data-drawer-job="<missing>"]`. Confirm one request to `/api/jobs/<missing>/stream` answers 404, its source reaches `readyState` `2`, and the drawer shows `No live transcript recorded for this run`. Close with the `Close` button.
- **Job change.** Open `<live>` again and wait for its 4 frames. The page behind the open drawer is inert, so dispatch a click on `button[data-drawer-job="<none>"]` (`locator.dispatchEvent('click')`). Confirm the `<live>` source now has `readyState` `2` and the drawer shows `No live transcript recorded for this run` for `<none>`. Press Escape.
- **End turns LIVE into REPLAY.** Open `<live>` again and wait for `LIVE` and 4 frames. Run `python3 deploy/qa-dashboard-lane.py stream end` with the lane's `QA_LANE_DIR`; it prints `ended`. Within 10 s confirm the badge reads `REPLAY`, the 4 frames remain, and the newest source has `readyState` `2`. Wait 3 s (two polls) and confirm the badge still reads `REPLAY`.
- **Proof.** Verify zero pageerrors and zero HTTP `>=400` responses other than `GET /api/jobs/<missing>/stream -> 404`. `GET /api/session -> 404` does not occur on this boot, because `/api/session` answers 200. Allow the console error from Chromium's automatic `GET /favicon.ico -> 404` and the one for the `<missing>` stream. Both read `Failed to load resource: the server responded with a status of 404 (Not Found)`, so allow a console error only when Playwright's `location.url` ends with `/favicon.ico` or `/api/jobs/<missing>/stream`. Save `after-screenshot.png` and `pass-test-output.txt` in the evidence directory.

## Gotchas

- The `QA_LANE_AUTH=1` boot replaces the default seeded boot on the same port; it serves no `/inbox-order/` or `/inbox-repos/` sites. Run the other dashboard journeys on the default boot.
- Each boot creates new job ids. Read them from the `live: … missing: … none: …` line in the lane's stdout; never hard-code them.
- The signed-in drawer connects on the next 1.5 s poll after sign-in, not at the click.
- `stream emit` and `stream end` only change the `<live>` job's fixture. `stream end` cannot be undone; boot the lane again to repeat the journey.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms and an open stream never goes idle.

## Source paths

- `deploy/factory-dashboard-http.py`
- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_direct.py`
- `lib/dashboard_telemetry.py`
- `lib/dashboard_page.py`
- `lib/dashboard_pages/floor.py`
- `lib/dashboard_pages/session_drawer.py`
- `lib/dashboard_static/js/floor.js`
- `lib/dashboard_static/js/session_drawer.js`
- `lib/dashboard_static/js/common_github.js`
- `lib/dashboard_static/js/common_tail.js`
- `lib/dashboard_static/css/session_drawer.css`
