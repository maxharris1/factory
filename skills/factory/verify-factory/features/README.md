# factory verification map

This folder lists the maintained verification journeys for the factory dashboard and scratch-DB `orch` CLI. Read this index first, then follow the matching journey file.

## Baseline

- Launch the dashboard or scratch database with `Launch` in `../SKILL.md` and pass `Doctor` before driving any journey.
- Never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).
- Use the default seeded boot from `deploy/qa-dashboard-lane.py` for Mission Control and scratch-DB CLI journeys. Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` for backlog-gate journeys and `QA_LANE_PACK=tests/fixtures/dashboard_inbox_order/status.json` for the inbox-order journey.
- Adopt the lane booted by `factory.md`'s `qa.lane.boot` for this run or launched via `Launch` in `../SKILL.md` without starting another instance; never drive an unrelated instance.

## Journeys

- [Dashboard Mission Control](./dashboard-mission-control.md) covers `/floor.html`, `/inbox.html`, `/tickets.html`, `/report.html`, and `/machine.html` against the default lane seed.
- [Dashboard Inbox Order](./dashboard-inbox-order.md) covers the `/inbox.html` order inside each kind (critical path, then urgent, then longest wait) on load and after a poll, plus the driver passed list and bulk another-round card, with the inbox-order fixture pack.
- [Dashboard Backlog Gates](./dashboard-backlog-gates.md) covers `/backlog.html` counters, gate expansion, project filters, start queue, and fed-today rows with the backlog fixture pack.
- [CLI Scratch DB](./cli-scratch-db.md) covers read-only `bin/orch` commands: `check-config` validates config files without `--db`, while `status`, `trace`, `harness-report`, and `dashboard snapshot` read `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`.
