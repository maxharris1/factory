# factory verification map

This folder lists the maintained verification journeys for the factory dashboard and scratch-DB `orch` CLI. Read this index first, then follow the matching journey file.

## Baseline

- Launch the dashboard or scratch database with `Launch` in `../SKILL.md` and pass `Doctor` before driving any journey.
- Never open a live `orch.db` (`~/.local/state/factory/orch.db`, `/srv/orch/...`, or an inherited `$ORCH_DB`).
- Use the default seeded boot from `deploy/qa-dashboard-lane.py` for Mission Control and scratch-DB CLI journeys. Set `QA_LANE_PACK=tests/fixtures/dashboard_backlog/status.json` for backlog-gate journeys.
- Never drive an instance that this run did not start.

## Journeys

- [Dashboard Mission Control](./dashboard-mission-control.md) covers `/floor.html`, `/inbox.html`, `/tickets.html`, `/report.html`, and `/machine.html` against the default lane seed.
- [Dashboard Backlog Gates](./dashboard-backlog-gates.md) covers `/backlog.html` counters, gate expansion, project filters, start queue, and fed-today rows with the backlog fixture pack.
- [CLI Scratch DB](./cli-scratch-db.md) covers read-only `bin/orch` commands (`check-config`, `status`, `trace`, `harness-report`, and `dashboard snapshot`) against `$QA_LANE_DIR/run/orch.db`.
