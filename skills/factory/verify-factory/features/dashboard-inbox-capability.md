# Dashboard Inbox Capability

An operator opens `/inbox-capability/inbox.html` on the lane's dashboard origin and looks at the driver's flags. A build that needs Docker waits under a `capability-unqualified` flag that names the missing capability, while an unrelated build runs. Once a host passes the Docker probe, the flag clears and the held build is placed, without a reload.

## Sub-features

- `inbox-capability-held` shows one `capability-unqualified` flag for `factory#301` whose text ends `Missing: docker`.
- `inbox-capability-unrelated` shows `factory#302`, which needs nothing, on a Floor slot of `qa-host` while `factory#301` stays queued.
- `inbox-capability-cleared` drops the flag after the lane's probe passes and shows `factory#301` on a Floor slot.

## How to get to it (user POV)

- The default boot of `deploy/qa-dashboard-lane.py`, the one `factory.md`'s `qa.lane.boot` runs, serves this site under `/inbox-capability/` on the seeded dashboard's own origin and prints `inbox capability: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-capability/inbox.html`.
- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-capability/inbox.html` and click `The driver's` (`[data-owner="driver"]`).

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with its default boot. No pack is needed.
- `Doctor` in `../SKILL.md` passes.

Collect browser events on the context, as `Browser-error check` in `../SKILL.md` shows, before the first navigation. The flag is `#in-driver section.in-cause[data-cause="capability-unqualified"]`.

- **Held.** Open `/inbox-capability/inbox.html` and wait as `Drive` in `../SKILL.md` says. Click `The driver's` (`[data-owner="driver"]`). Within 20 s of the load, confirm there is exactly one flag, and that its `.in-what` text starts `factory#301` and ends `Missing: docker`. Save `held.png` in the evidence directory.
- **Unrelated work.** Within the same 20 s, open `/inbox-capability/index.html` in a second tab. Confirm the Floor has a tile whose `title` starts `maxharris1/factory#302 · build` and none for `maxharris1/factory#301`. Save `unrelated-running.png` in the evidence directory.
- **Cleared.** Go back to the first tab. Give no input and do not reload. The lane publishes the snapshot taken after the probe passes 20 s after each load of `/inbox-capability/inbox.html` (`QA_LANE_POLL_SECONDS`). Wait up to 40 s after the load for the flag to disappear and `#in-driver` to read `Nothing is flagged for the driver.`. In the second tab, confirm the Floor has tiles for both `maxharris1/factory#301` and `maxharris1/factory#302`. Save `placed.png` in the evidence directory.
- **Proof.** Save `after-screenshot.png`, `$EVIDENCE/browser-events.json`, and `pass-test-output.txt` in the evidence directory using the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`, then run `browser_errors.py --origin` as shown there with `--read-only` so its `--summary` line appends to `pass-test-output.txt`. It must exit `0`.

## Gotchas

- The lane's snapshots come from the factory's own probe and claim code against a scratch database. Only the SSH reply is faked: `docker info` exits 1 for the first snapshot and 0 for the second. No Docker daemon is needed.
- Each load of `/inbox-capability/inbox.html`, a reload included, shows the held state again and restarts the 20 s timer. Loading the Floor does not.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_pages/inbox.py`
- `lib/dashboard_static/js/inbox.js`
- `lib/device_pool.py`
- `lib/qa_proof_placement.py`
