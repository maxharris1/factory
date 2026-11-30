import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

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


WEEKLY = SCRIPT.with_name("weekly.ps1")
KEEPALIVE = "GrokBot WSL Bots"
HARNESS = r"""
$cfg = $env:WEEKLY_CFG | ConvertFrom-Json
$global:Now = [datetime]'2026-11-29T04:00:00'
$global:Drains = [Collections.Queue]::new([object[]]@($cfg.drain))
function Ev($e) { Add-Content -Path $env:WEEKLY_EVENTS -Value $e }
function Get-Date { param([string]$Format) if ($Format) { $global:Now.ToString($Format) } else { $global:Now } }
function Start-Sleep { param([int]$Seconds) $global:Now = $global:Now.AddSeconds($Seconds) }
function Get-TimeZone { [pscustomobject]@{ Id = 'test' } }
function Disable-ScheduledTask { [CmdletBinding()] param([string]$TaskName) Ev "disable $TaskName" }
function Enable-ScheduledTask { [CmdletBinding()] param([string]$TaskName) Ev "enable $TaskName" }
function Get-ScheduledTask { [CmdletBinding()] param([string]$TaskName) [pscustomobject]@{ State = 'stub' } }
function diskpart {
  if ([IO.File]::ReadAllText($args[1]) -notmatch 'compact vdisk') { return }
  Ev 'compact'
  $global:LASTEXITCODE = $cfg.diskpart
  if ($cfg.diskpart -eq 0) { 'DiskPart successfully compacted the virtual disk file.' } else { 'DiskPart has encountered an error.' }
}
function wsl.exe {
  $global:LASTEXITCODE = 0
  if ($args -contains '--shutdown') { Ev 'shutdown'; if ($cfg.throw_on_shutdown) { throw 'shutdown blew up' }; return }
  if ($args -contains '--running') { return '' }
  if ([string]$args[-1] -notmatch ' -- (\S+)') { return }
  $step = $Matches[1]
  Ev $step
  $global:LASTEXITCODE = switch ($step) {
    'drain' { if ($global:Drains.Count) { $global:Drains.Dequeue() } else { $cfg.drain_rest } }
    'dbbackup' { $cfg.dbbackup }
    'start-services' { $cfg.start_services }
    default { 0 }
  }
  if ($step -eq 'usage') { '1073741824' }
}
& $env:WEEKLY_SCRIPT -Base $env:WEEKLY_BASE -Vhdx $env:WEEKLY_VHDX
"""

WINDOW_SCENARIOS = {
    "compacted": {},
    "backup-failed": {"dbbackup": 1},
    "busy-at-cutoff": {"drain": [], "drain_rest": 10},
    "busy-while-stopping": {"drain": [0, 10], "drain_rest": 10},
    "compact-failed": {"diskpart": 1},
    "services-restart-failed": {"start_services": 1},
    "shutdown-threw": {"throw_on_shutdown": True},
}


def run_weekly(tmp_path, **scenario):
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh is not installed")
    cfg = {"drain": [0, 0], "drain_rest": 0, "dbbackup": 0, "diskpart": 0,
           "start_services": 0, "throw_on_shutdown": False, **scenario}
    base = tmp_path / "maint-weekly"
    base.mkdir()
    Path(f"{base}\\wsl-steps.sh").write_text("")
    vhdx = tmp_path / "ext4.vhdx"
    vhdx.write_bytes(b"\0" * 4096)
    harness = tmp_path / "harness.ps1"
    harness.write_text(HARNESS)
    events = tmp_path / "events"
    events.touch()
    env = {**os.environ, "WEEKLY_CFG": json.dumps(cfg), "WEEKLY_EVENTS": str(events),
           "WEEKLY_SCRIPT": str(WEEKLY), "WEEKLY_BASE": str(base), "WEEKLY_VHDX": str(vhdx)}
    result = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                            env=env, capture_output=True, text=True, timeout=60)
    log = "".join(f.read_text() for f in (base / "logs").glob("*.log"))
    assert result.returncode == 0 and "=== done" in log, result.stdout + result.stderr + log
    return events.read_text().splitlines()


@pytest.mark.parametrize("scenario", WINDOW_SCENARIOS.values(), ids=WINDOW_SCENARIOS.keys())
def test_keepalive_is_off_for_the_whole_window_and_always_comes_back(tmp_path, scenario):
    events = run_weekly(tmp_path, **scenario)
    toggles = [e for e in events if e.endswith(KEEPALIVE)]
    assert toggles == [f"disable {KEEPALIVE}", f"enable {KEEPALIVE}"], events
    window = [i for i, e in enumerate(events)
              if e in ("drain", "dbbackup", "stop-services", "shutdown", "compact")]
    assert events.index(toggles[0]) < window[0], events
    assert events.index(toggles[1]) > window[-1], events
