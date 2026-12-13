# factory verification map

This folder lists the maintained verification journeys for the factory dashboard and scratch-DB `orch` CLI. Read this index first, then follow the matching journey file.

## Baseline

- Launch the dashboard or scratch database with `Launch` in `../SKILL.md` and pass `Doctor` before driving any journey.
- Never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).
- Use the default seeded boot from `deploy/qa-dashboard-lane.py` for Mission Control and scratch-DB CLI journeys. Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` for backlog-gate journeys. The inbox-order journey uses the default boot's inbox-order site under `/inbox-order/`, and the inbox-repos journey uses `/inbox-repos/` and `/inbox-repos-empty/`. The session-drawer journey uses the default boot's sign-in lane under `/session-drawer/`, which turns GitHub sign-in on against a fake GitHub on loopback for the browser that opens it. The inbox-acts journey uses the default boot's signed-in inbox lane under `/inbox-acts/`, which does the same with its own scratch database and keeps each act in the lane's audit file and comment log.
- Adopt the lane booted by `factory.md`'s `qa.lane.boot` for this run or launched via `Launch` in `../SKILL.md` without starting another instance; never drive an unrelated instance.

## Journeys

- [Dashboard Mission Control](./dashboard-mission-control.md) covers `/`, `/inbox.html`, `/tickets.html`, `/report.html`, and `/machine.html` against the default lane seed.
- [Dashboard Inbox Order](./dashboard-inbox-order.md) covers the `/inbox.html` order inside each kind (critical path, then urgent, then longest wait) on load and after a poll, plus the driver passed list, the group-head `Pass group to driver` and `Another round for repeats` buttons, and the bulk another-round card, on the default boot's inbox-order site.
- [Dashboard Inbox Repo Chips](./dashboard-inbox-repos.md) covers `/inbox.html` single-select repo chips, case-insensitive disambiguation, filtering, the `Unblocks others` chip alone and with a repo chip, a filtered `Pass group to driver` run the signed-in optional note bar against a routed writer, `Let the driver decide` sending the bar's note, hidden-pick reset, and empty-after-poll recovery on the default boot's `/inbox-repos/` and `/inbox-repos-empty/` sites.
- [Dashboard Session Drawer](./dashboard-session-drawer.md) covers the Session Drawer on `/` with sign-in enabled: the signed-out sign-in prompt, the `LIVE` stream and its frames, the Browser panel with its scrubbable timeline, key-moment ticks and `LIVE`/`Scrubbing` toggle, auto-scroll with `Jump to live`, closing on drawer close and job change, the no-stream and stream-404 fallbacks, and `end` turning `LIVE` into `REPLAY`. It also checks the signed-out QA lane notice with and without sign-in available, including the absence of stream and frame requests. In a signed-in QA lane replay it checks the frame, scrubber, `Plan` jumps and the `qa <round> verdicts` link back, and that a 404 shows `frame expired` in both the stage and thumbnail without a script error.
- [Dashboard Inbox Acts](./dashboard-inbox-acts.md) covers acting on `/inbox.html` signed in as `qa-approver` on the default boot's `/inbox-acts/` lane: the held act behind the Undo toast, the dimmed row, the pick moving to the next row, `Undo`, and the posted act landing in the lane's audit file and comment log.
- [Dashboard Backlog Gates](./dashboard-backlog-gates.md) covers `/backlog.html` counters, gate expansion, project filters, start queue, and fed-today rows with the backlog fixture pack.
- [CLI Scratch DB](./cli-scratch-db.md) covers read-only `bin/orch` commands: `check-config` validates config files without `--db`, while `status`, `trace`, `harness-report`, and `dashboard snapshot` read `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`.
