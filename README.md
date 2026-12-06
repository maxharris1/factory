# factory

Multi-agent ticket orchestrator (`bin/orch`).

## Commands

```bash
python scripts/check_invariants.py --check-prose
python bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
python bin/orch --help
env -u ORCH_DB pytest -q <test_files>
bash model/check.sh
```

## Dashboard

**`http.env`.** Optional `DASHBOARD_QA_EVIDENCE_DIR` needs both direct-mode keys and an absolute directory. Lanes must be group-readable by `cursor-bot` or `factory-dash`. Install exits 78 for missing keys, symlinks, missing paths, non-directories, missing group read or execute, world write or wrong group; no chmod. Binds grant no permissions.

**Replay root.** Match waiters' `ORCH_REPLAY_ROOT` to `DASHBOARD_REPLAY_ROOT`. Provision `<root>` root-owned 0755 and `<root>/<bot>` as `<bot>:factory-dash` 2750. Publish only `stream.jsonl` (0640). Wrong owner, mode or levels unreadable/unsearchable by factory-dash disable replay. Bots cannot read each other's streams. `install` binds it read-only in direct mode, does no chmod, and exits 78 on each unsafe root the unit lists.

**Steer spool.** Optional `DASHBOARD_STEER_SPOOL` matches the waiter's `ORCH_STEER_SPOOL`. It needs GitHub actions, `DASHBOARD_ACTIONS_AUDIT` and `lib.steer_control` (direct mode in the installed service). Provision an absolute existing non-symlink directory with no world access; group access allowed. Install exits 78 for unsafe paths or directories; no creation or chmod.

The unit is sandboxed: it binds read-only (`BindReadOnlyPaths=`) the pushed directory and, in direct mode, directories of `DASHBOARD_DB_PATH` and `ORCH_POLL_LOG`, `DASHBOARD_FACTORY_DIR`, `ORCH_STATE_DIR`, `DASHBOARD_QA_EVIDENCE_DIR` and `DASHBOARD_REPLAY_ROOT` when each is set. It binds read-write (`BindPaths=`) `DASHBOARD_SETTINGS_SPOOL`, `DASHBOARD_SIGNIN_RELAY`, `DASHBOARD_STEER_SPOOL`, the directory of `DASHBOARD_ACTIONS_AUDIT` and `DASHBOARD_SESSION_STORE` when set. It sets `PrivateUsers`.
