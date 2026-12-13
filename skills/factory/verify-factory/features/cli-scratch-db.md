# CLI Scratch DB

An operator runs read-only `bin/orch` commands with all live-DB environment variables unset: config-only `check-config` (takes no `--db` flag) and DB-backed subcommands against an isolated scratch SQLite database under `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`. Each command validates config, inspects queue and ticket history, or writes a complete static dashboard snapshot into `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot` without touching host state.

## Sub-features

- `cli-check-config` validates `orch.yml`, `machines.yml`, and `factory.md` with placeholder allowance (config-only, takes no `--db` flag).
- `cli-status` reports queue and tracked-ticket summary from `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`.
- `cli-trace` returns structured JSON trace history for seeded ticket `maxharris1/factory#4`.
- `cli-harness-report` returns structured JSON harness metrics from `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db`.
- `cli-dashboard-snapshot` generates `status.json`, `tickets.json`, `evals.json`, `index.html`, and `backlog.html` under `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot`.

## How to get to it (user POV)

- Run `python3 bin/orch <subcommand>` from the repository root with live-DB environment variables unset. Pass `--db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db"` to DB-backed subcommands (`status`, `trace`, `harness-report`, and `dashboard snapshot`), and run `check-config` without `--db` (`check-config` validates config files only and takes no `--db` flag).

## Driving it with verify-factory

Preconditions:

- `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db` and `${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/evals` are seeded by `deploy/qa-dashboard-lane.py` (or initialized via `bin/orch init-db` for an empty-DB smoke check).
- When `${QA_LANE_DIR:-/tmp/factory-qa-lane}/pkgs` exists (as in a cloud QA lane booted by `factory.md`'s `qa.lane.boot`), prepend it to `PYTHONPATH` (`export PYTHONPATH="${QA_LANE_DIR:-/tmp/factory-qa-lane}/pkgs${PYTHONPATH:+:$PYTHONPATH}"`).
- `Doctor` in `../SKILL.md` passes and `ORCH_DB`, `ORCH_STATE_DIR`, `ORCH_DASHBOARD_DIR`, `ORCH_POLL_LOG`, and `ORCH_DB_BACKUP` are unset.

- **Validate config.** Run `env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP python3 bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders`. Confirm exit code `0`.
- **Inspect status.** Run `env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP python3 bin/orch status --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --orch orch.yml --machines machines.yml`. Confirm exit code `0` and stdout summarizes the seeded scratch queue.
- **Trace seeded ticket.** Run `env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP python3 bin/orch trace maxharris1/factory#4 --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --json`. Confirm exit code `0` and valid JSON stdout listing the 3 seeded jobs (`build`, `review`, `fix`).
- **Run harness report.** Run `env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP python3 bin/orch harness-report --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --json`. Confirm exit code `0` and valid JSON stdout.
- **Generate dashboard snapshot.** Run `env -u ORCH_DB -u ORCH_STATE_DIR -u ORCH_DASHBOARD_DIR -u ORCH_POLL_LOG -u ORCH_DB_BACKUP python3 bin/orch dashboard snapshot --db "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/orch.db" --out "${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot" --evals-dir "${QA_LANE_DIR:-/tmp/factory-qa-lane}/run/evals"`. Confirm exit code `0`.
- **Proof.** Verify `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot/status.json`, `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot/tickets.json`, `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot/evals.json`, `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot/index.html`, and `${QA_LANE_DIR:-/tmp/factory-qa-lane}/snapshot/backlog.html` all exist and are non-empty. Save all commands, stdout, stderr, and exit codes to `<evidence-dir>/cli-scratch-db.txt`.

## Gotchas

- Omitting `--db` on DB-backed commands or leaving `ORCH_DB` or `ORCH_STATE_DIR` set can read the host's live database at `~/.local/state/factory/orch.db`.
- Always point `--db`, `--out`, and `--evals-dir` inside `${QA_LANE_DIR:-/tmp/factory-qa-lane}`, never at `/srv/orch/...` or the repository tree.
- Never run mutating or remote-SSH commands (`orch job`, `orch accounts signin-broker`, `orch settings apply`, `orch prune`, or `orch health` against production `machines.yml`).

## Source paths

- `bin/orch`
- `lib/cli.py`
- `lib/commands/common.py`
- `lib/commands/config.py`
- `lib/commands/db.py`
- `lib/commands/job.py`
- `lib/status.py`
- `lib/trace.py`
- `lib/harness_report.py`
- `lib/dashboard_cli.py`
- `lib/dashboard.py`
- `lib/dashboard_evals.py`
- `deploy/qa-dashboard-lane.py`
