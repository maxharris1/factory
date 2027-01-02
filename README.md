# factory

A team of coding agents that takes a ticket from plan to merged pull request.

![The factory floor: Claude and Codex agents building and reviewing tickets](docs/images/floor.webp)

- **Agents:** Claude, Codex, Gemini and Cursor, on local machines over Tailscale or in the cloud.
- **Routing:** each role gets a model and effort level, [ranked by budget](config/routing.yml).
- **Review:** always by a different model family than the builder.
- **QA:** agents drive the real app and save evidence.
- **Merge:** a queue checks approval, CI and holds on the exact revision.
- **Evals:** replay past work, compare routes on quality and cost, and test reviewers on known good and bad changes.

## How it works

A dispatcher decides when each step may run, and its state machine is [modeled in TLA+](model/Orchestrator.tla). The [architecture](knowledge-base/ARCHITECTURE.md) follows one change through the code, and the [state chart](docs/state-chart.svg) shows every state a ticket can be in. The [vision](knowledge-base/VISION.md) says what counts as success. Everything else is in the [knowledge base](knowledge-base/README.md).

## Commands

```bash
python scripts/check_invariants.py --check-prose
python bin/orch check-config --orch orch.yml --machines machines.yml --factory factory.md --allow-placeholders
python bin/orch --help
env -u ORCH_DB pytest -q <test_files>
bash model/check.sh
```

The dashboard above is private. Its setup is in [dashboard](docs/architecture/dashboard.md).
