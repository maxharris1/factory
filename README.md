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

**`http.env`.** Optional `DASHBOARD_QA_EVIDENCE_DIR` is an absolute directory of QA lane evidence. Lane directories and files must already be group-readable by `cursor-bot` or `factory-dash`, because the bind does not grant permission. The service is not run as user factory and the tree is not made world-readable. `install` exits 78 when that key is set without both `DASHBOARD_DB_PATH` and `DASHBOARD_FACTORY_DIR`, or when the directory is a symlink, not a directory, missing group read or group execute, world-writable, or a group other than `cursor-bot` or `factory-dash`. It does not chmod the evidence directory.

**Replay root.** Set one path as `ORCH_REPLAY_ROOT` in the waiter's environment and as `DASHBOARD_REPLAY_ROOT` in `http.env`. Root provisions `<root>` root-owned 0755 and each `<root>/<bot>` as `<bot>:factory-dash` 2750. Producers publish only `stream.jsonl` there at 0640. Any other owner or mode turns replay off, as does a root or any parent of it that `factory-dash` cannot read and search, since the dashboard opens each one. Raw `events.jsonl` stays private, with no grants. Bots are not in `factory-dash`, so no bot reads another's stream.

The unit is sandboxed: it binds read-only (`BindReadOnlyPaths=`) the pushed directory and, in direct mode, the directory of `DASHBOARD_DB_PATH`, `DASHBOARD_FACTORY_DIR`, the directory of `ORCH_POLL_LOG` and `ORCH_STATE_DIR` when set, and `DASHBOARD_QA_EVIDENCE_DIR` when set. It binds read-write (`BindPaths=`) `DASHBOARD_SETTINGS_SPOOL`, `DASHBOARD_SIGNIN_RELAY`, the directory of `DASHBOARD_ACTIONS_AUDIT` and `DASHBOARD_SESSION_STORE` when each is set. It also sets `PrivateUsers`.
