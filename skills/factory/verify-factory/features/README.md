# factory verification map

This folder lists the maintained verification journeys for the factory dashboard and scratch-DB `orch` CLI. Read this index first, then follow the matching journey file.

## Baseline

- Launch the dashboard or scratch database with `Launch` in `../SKILL.md` and pass `Doctor` before driving any journey.
- Never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).
- Use the default seeded boot from `deploy/qa-dashboard-lane.py` for Mission Control and scratch-DB CLI journeys. Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` for backlog-gate journeys. The inbox-order journey uses the default boot's inbox-order site under `/inbox-order/`, and the inbox-repos journey uses `/inbox-repos/` and `/inbox-repos-empty/`. The inbox-capability journey uses `/inbox-capability/`. The Tickets Tree journey uses the default boot's `/tickets-tree/` site (chains in every state) and `/tickets-tree-empty/` site (no chains). The Ticket Run, QA Run and QA Lane journeys use the default boot's sign-in lane under `/session-drawer/`, which turns GitHub sign-in on against a fake GitHub on loopback for the browser that opens it. The inbox-acts journey uses the default boot's signed-in inbox lane under `/inbox-acts/`, which does the same with its own scratch database and keeps each act in the lane's audit file and comment log.
- Adopt the lane booted by `factory.md`'s `qa.lane.boot` for this run or launched via `Launch` in `../SKILL.md` without starting another instance; never drive an unrelated instance.

## Journeys

- [Dashboard Mission Control](./dashboard-mission-control.md) covers `/`, `/inbox.html`, `/tickets.html`, `/report.html`, and `/machine.html` against the default lane seed.
- [Dashboard Inbox Order](./dashboard-inbox-order.md) covers the `/inbox.html` order inside each kind (critical path, then urgent, then longest wait) on load and after a poll, plus the driver passed list, the group-head `Pass group to driver` and `Another round for repeats` buttons, and the bulk another-round card, on the default boot's inbox-order site.
- [Dashboard Inbox Capability](./dashboard-inbox-capability.md) covers a build held for a missing host capability on the default boot's `/inbox-capability/` site: the driver's `capability-unqualified` flag naming Docker, unrelated work running meanwhile, and the flag clearing after a host qualifies.
- [Dashboard Inbox Repo Chips](./dashboard-inbox-repos.md) covers `/inbox.html` single-select repo chips, case-insensitive disambiguation, filtering, the `Unblocks others` chip alone and with a repo chip, a filtered `Pass group to driver` run the signed-in optional note bar against a routed writer, `Let the driver decide` sending the bar's note, hidden-pick reset, and empty-after-poll recovery on the default boot's `/inbox-repos/` and `/inbox-repos-empty/` sites.
- [Dashboard Ticket Run](./dashboard-ticket-run.md) follows an agent run from the Floor through the ticket band, live thread, plan, steering controls and replay to the ended-run card and footer.
- [Dashboard QA Run](./dashboard-qa-run.md) checks the verdict, scenario rows, proof files, lanes, sign-off and ruling on ticket #7, watches a running QA report arrive on #4 and waives QA on the parked runs of #8 and #9.
- [Dashboard QA Lane](./dashboard-qa-lane.md) follows a lane's replay through key frames and plan jumps, checks an expired frame and watches cloud checkpoints arrive.
- [Dashboard Inbox Acts](./dashboard-inbox-acts.md) covers acting on `/inbox.html` signed in as `qa-approver` on the default boot's `/inbox-acts/` lane: the held act behind the Undo toast, the dimmed row, the pick moving to the next row, `Undo`, and the posted act landing in the lane's audit file and comment log. On the Ticket page, it checks that an ended run offers only its ask’s actions and replaces them with `Answered` after a reply.
- [Dashboard Tickets Tree](./dashboard-tickets-tree.md) covers the Tickets page's Tree view on the default boot's `/tickets-tree/` and `/tickets-tree-empty/` sites: the view switch and its memory, the folded frame, tiles, piles, lines and legend, going one day and all the way back and folding again, a poll keeping the state, the layout at 390 wide, the empty state, and the default site's `tree` block.
- [Dashboard Backlog Gates](./dashboard-backlog-gates.md) covers `/backlog.html` counters, gate expansion, project filters, start queue, and fed-today rows with the backlog fixture pack.
- [CLI Scratch DB](./cli-scratch-db.md) covers read-only `bin/orch` commands: `check-config` validates config files without `--db`, while `status`, `trace`, `harness-report`, and `dashboard snapshot` read `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`.
