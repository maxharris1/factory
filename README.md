# factory

Ticket orchestrator (`bin/orch`). [Knowledge base](knowledge-base/README.md)

## Commands

```bash
python scripts/check_invariants.py --check-prose
python bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
python bin/orch --help
env -u ORCH_DB pytest -q <test_files>
bash model/check.sh
```

## Dashboard

Served tailnet-only at `https://pc-wsl-bots.tail68624b.ts.net:8443/`: Floor at `/`, plus Inbox, Backlog, Tickets, Ticket, Report, Machine, Accounts.

**Tickets → [Merge queue](docs/architecture/merge-queue.md)** lists order, checks, base and waits per repo.

**`http.env`.** Optional `DASHBOARD_QA_EVIDENCE_DIR` needs direct-mode keys and an absolute dir; lanes must be group-readable by `cursor-bot` or `factory-dash`. Install exits 78 on missing keys or unsafe/wrong-group dirs (no chmod); binds grant no permissions.

**Replay root.** Match `ORCH_REPLAY_ROOT` to `DASHBOARD_REPLAY_ROOT`: `<root>` root 0755, `<root>/<bot>` `<bot>:factory-dash` 2750, `stream.jsonl` 0640 (wrong owner/mode/traversal disables replay; bots stay isolated). `install` binds it read-only in direct mode, does no chmod, and exits 78 on each unsafe root the unit lists.

**Steer spool.** Optional `DASHBOARD_STEER_SPOOL` matches `ORCH_STEER_SPOOL`; needs GitHub actions, `DASHBOARD_ACTIONS_AUDIT` and `lib.steer_control` (direct mode). Provision an existing non-symlink absolute dir (no world access; group ok). Install exits 78 if unsafe; no mkdir/chmod.

The sandboxed unit binds read-only (`BindReadOnlyPaths=`) the pushed directory and, in direct mode, directories of `DASHBOARD_DB_PATH` and `ORCH_POLL_LOG`, `DASHBOARD_FACTORY_DIR`, `ORCH_STATE_DIR`, `DASHBOARD_QA_EVIDENCE_DIR` and `DASHBOARD_REPLAY_ROOT` when each is set. It binds read-write (`BindPaths=`) `DASHBOARD_SETTINGS_SPOOL`, `DASHBOARD_SIGNIN_RELAY`, `DASHBOARD_STEER_SPOOL`, the parent of `DASHBOARD_ACTIONS_AUDIT` and `DASHBOARD_SESSION_STORE` when set. It sets `PrivateUsers`.
