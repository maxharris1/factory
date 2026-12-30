# Dashboard Inbox Linear Branch

An operator opens `/inbox-linear-branch/inbox.html` on the lane's dashboard origin and looks at the driver's flags. A Linear ticket with a go has a branch name the factory cannot use, so no build starts and a `linear-branch-held` flag names the ticket and the reason. Once Linear has a usable name, the flag clears and the build is queued, without a reload.

## Sub-features

- `inbox-linear-branch-held` shows one `linear-branch-held` flag for `factory#FAC-311` whose text gives the name and says it contains `'..'`.
- `inbox-linear-branch-no-start` shows no job for `factory#FAC-311` while the flag is up.
- `inbox-linear-branch-cleared` drops the flag after the name is corrected and lists the queued build of `factory#FAC-311`.

## How to get to it (user POV)

- The default boot of `deploy/qa-dashboard-lane.py`, the one `factory.md`'s `qa.lane.boot` runs, serves this site under `/inbox-linear-branch/` on the seeded dashboard's own origin and prints `inbox linear branch: http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-linear-branch/inbox.html`.
- Open `http://127.0.0.1:${QA_LANE_PORT:-8787}/inbox-linear-branch/inbox.html` and click `The driver's` (`[data-owner="driver"]`).

## Driving it with verify-factory

Preconditions:

- `deploy/qa-dashboard-lane.py` is running with its default boot. No pack is needed.
- `Doctor` in `../SKILL.md` passes.

Collect browser events on the context, as `Browser-error check` in `../SKILL.md` shows, before the first navigation. The flag is `#in-driver section.in-cause[data-cause="linear-branch-held"]`.

- **Held.** Open `/inbox-linear-branch/inbox.html` and wait as `Drive` in `../SKILL.md` says. Click `The driver's` (`[data-owner="driver"]`). Within 20 s of the load, confirm there is exactly one flag, and that its `.in-what` text is `factory#FAC-311 · FAC-311 gitBranchName 'Max/Team/FAC-311..Fix' contains '..'`. Confirm `/inbox-linear-branch/status.json` lists no job for `FAC-311` in `queued` or `running`. Save `held.png` in the evidence directory.
- **Cleared.** Give no input and do not reload. The lane publishes the snapshot taken after the name is corrected 20 s after each load of `/inbox-linear-branch/inbox.html` (`QA_LANE_POLL_SECONDS`). Wait up to 40 s after the load for the flag to disappear and `#in-driver` to read `Nothing is flagged for the driver.`. Confirm `queued` in `/inbox-linear-branch/status.json` now lists one `build` for `FAC-311`. Save `cleared.png` in the evidence directory.
- **Proof.** Save `after-screenshot.png`, `$EVIDENCE/browser-events.json`, and `pass-test-output.txt` in the evidence directory using the recipe and `/favicon.ico` route in `Browser-error check` in `../SKILL.md`, then run `browser_errors.py --origin` as shown there with `--read-only` so its `--summary` line appends to `pass-test-output.txt`. It must exit `0`.

## Gotchas

- The lane's snapshots come from the factory's own poll source and dispatcher against a scratch database. Only the Linear and GitHub replies are faked, so no tracker is read or written.
- Each load of `/inbox-linear-branch/inbox.html`, a reload included, shows the held state again and restarts the 20 s timer. Reading `status.json` does not.
- Never wait for Playwright `networkidle`, because `common_tail.js` polls `/status.json` every 1500 ms.

## Source paths

- `deploy/qa-dashboard-lane.py`
- `lib/dashboard.py`
- `lib/dashboard_pages/inbox.py`
- `lib/dashboard_static/js/inbox.js`
- `lib/dispatch/comments.py`
- `lib/poll/source.py`
