import shlex
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "wsl-weekly" / "wsl-steps.sh"
DISPATCHER_DB = "/home/factory/.local/state/factory/orch.db"


def run_step(step, record):
    prelude = f"""
id() {{ echo factory; }}
cd() {{ :; }}
orch() {{
  local db=${{ORCH_DB:-}} a=("$@") i
  for ((i = 0; i < ${{#a[@]}}; i++)); do [ "${{a[i]}}" = --db ] && db=${{a[i+1]:-}}; done
  {{ printf '%s\\n' "$@"; printf 'resolved=%s\\n' "$db"; }} > {shlex.quote(str(record))}
  [ -n "$db" ] || {{ echo "pass --db or set ORCH_DB to the dispatcher database" >&2; return 1; }}
}}
"""
    cmd = f"{prelude}\n. {shlex.quote(str(SCRIPT))} {step}"
    return subprocess.run(["env", "-i", "/bin/bash", "-c", cmd], capture_output=True, text=True)


def test_dbbackup_backs_up_dispatcher_db_with_empty_env(tmp_path):
    record = tmp_path / "orch-call"
    result = run_step("dbbackup", record)
    assert result.returncode == 0, result.stderr
    lines = record.read_text().splitlines()
    assert lines[:2] == ["db-backup", "weekly-compact"]
    assert lines[-1] == f"resolved={DISPATCHER_DB}"
