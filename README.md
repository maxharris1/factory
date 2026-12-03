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
