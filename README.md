# factory

Factory takes a ticket from plan to merged pull request. Claude, Codex and Cursor
agents plan, build, review and test the work, and a dispatcher decides when each
step may run.

## How it works

1. **Plan.** A planner turns the ticket into a scoped brief, and splits large tickets into parts.
2. **Build.** A builder works on its own branch and hands back evidence for what changed.
3. **Review and QA.** Separate agents review the change and exercise it in an isolated environment.
4. **Merge.** A queue checks approval, CI and holds on the exact revision before it lands.

The [vision](knowledge-base/VISION.md) says what counts as success. The
[architecture](knowledge-base/ARCHITECTURE.md) traces one change through the code.
The [state chart](docs/state-chart.svg) shows every state a ticket can be in. The [knowledge base](knowledge-base/README.md) indexes the rest.

## Commands

```bash
python scripts/check_invariants.py --check-prose
python bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
python bin/orch --help
env -u ORCH_DB pytest -q <test_files>
bash model/check.sh
```

## Dashboard

A private dashboard shows the floor, backlog, tickets and merge queue. Its `http.env`,
replay root, steer spool and sandbox rules are in [dashboard setup](docs/architecture/dashboard.md).
