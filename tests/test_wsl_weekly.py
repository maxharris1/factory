import base64
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from lib import maint_weekly
from lib.queue import SQLiteJobQueue

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "wsl-weekly" / "wsl-steps.sh"
DISPATCHER_DB = "/home/factory/.local/state/factory/orch.db"


def run_step(step, record, stdin_file=None):
    prelude = f"""
id() {{ echo factory; }}
cd() {{ :; }}
orch() {{
  local db=${{ORCH_DB:-}} a=("$@") i
  for ((i = 0; i < ${{#a[@]}}; i++)); do [ "${{a[i]}}" = --db ] && db=${{a[i+1]:-}}; done
  {{ printf '%s\\n' "$@"; printf 'resolved=%s\\n' "$db"; }} > {shlex.quote(str(record))}
  {f"cat > {shlex.quote(str(stdin_file))}" if stdin_file else ":"}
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


def test_record_pipes_the_decoded_run_to_orch_maint_weekly_record(tmp_path):
    record, stdin = tmp_path / "orch-call", tmp_path / "stdin"
    payload = json.dumps({"run_id": "20261129T0400", "outcome": "skipped", "reason": "dry run"})
    result = run_step(f"record {base64.b64encode(payload.encode()).decode()}", record, stdin)
    assert result.returncode == 0, result.stderr
    assert record.read_text().splitlines() == [
        "maint-weekly", "record", "--db", DISPATCHER_DB, f"resolved={DISPATCHER_DB}"]
    assert stdin.read_text() == payload


WEEKLY = SCRIPT.with_name("weekly.ps1")
KEEPALIVE = "GrokBot WSL Bots"
HARNESS = r"""
$cfg = $env:WEEKLY_CFG | ConvertFrom-Json
$global:Now = [datetime]$cfg.start
$global:Drains = [Collections.Queue]::new([object[]]@($cfg.drain))
$global:TaskState = 'Ready'
function Ev($e) { Add-Content -Path $env:WEEKLY_EVENTS -Value $e }
function Get-Date { param([string]$Format) if ($Format) { $global:Now.ToString($Format) } else { $global:Now } }
function Start-Sleep { param([int]$Seconds) $global:Now = $global:Now.AddSeconds($Seconds + $cfg.sleep_extra) }
function Get-TimeZone { [pscustomobject]@{ Id = 'test' } }
function Disable-ScheduledTask {
  [CmdletBinding()] param([string]$TaskName)
  Ev "disable $TaskName"
  if ($cfg.disable -eq 'throw') { throw 'Access denied' }
  if ($cfg.disable -ne 'noop') { $global:TaskState = 'Disabled' }
}
function Enable-ScheduledTask { [CmdletBinding()] param([string]$TaskName) Ev "enable $TaskName"; $global:TaskState = 'Ready' }
function Get-ScheduledTask { [CmdletBinding()] param([string]$TaskName) [pscustomobject]@{ State = $global:TaskState } }
function diskpart {
  if ((Get-Content -Raw $args[1]) -notmatch 'compact vdisk') { return }
  Ev 'compact'
  $global:LASTEXITCODE = $cfg.diskpart
  if ($cfg.diskpart -eq 0) { 'DiskPart successfully compacted the virtual disk file.' } else { 'DiskPart has encountered an error.' }
}
function wsl.exe {
  $global:LASTEXITCODE = 0
  if ($args -contains '--running') { return '' }
  $step = if ($args -contains '--shutdown') { 'shutdown' } elseif ($args -contains '/bin/true') { 'wsl-start' }
          elseif ([string]$args[-1] -match ' -- (\S+)') { $Matches[1] } else { return }
  Ev $step
  if ($step -eq $cfg.throw_on) { throw "$step blew up" }
  $global:LASTEXITCODE = switch ($step) {
    'drain' { if ($global:Drains.Count) { $global:Drains.Dequeue() } else { $cfg.drain_rest } }
    'dbbackup' { $cfg.dbbackup }
    'start-services' { $cfg.start_services }
    'record' { $cfg.record }
    default { 0 }
  }
  if ($step -eq 'usage') { '1073741824' }
  if ($step -eq 'dbbackup' -and $cfg.dbbackup) { 'backing up', 'orch db-backup: database disk image is malformed', '' }
  if ($step -eq 'record' -and [string]$args[-1] -match ' -- record (\S+)') {
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[1])) | Add-Content -Path $env:WEEKLY_RECORD
  }
}
& $env:WEEKLY_SCRIPT -Base $env:WEEKLY_BASE -Vhdx $env:WEEKLY_VHDX
exit $LASTEXITCODE
"""

WINDOW_SCENARIOS = {
    "compacted": ({}, "shrunk"),
    "backup-failed": ({"dbbackup": 1}, "failed"),
    "busy-at-cutoff": ({"drain": [], "drain_rest": 10}, "skipped"),
    "busy-while-stopping": ({"drain": [0, 10], "drain_rest": 10}, "skipped"),
    "compact-failed": ({"diskpart": 1}, "failed"),
    "services-restart-failed": ({"start_services": 1}, "failed"),
    "shutdown-threw": ({"throw_on": "shutdown"}, "failed"),
    "services-restart-threw": ({"throw_on": "start-services"}, "failed"),
    "pidns-threw": ({"throw_on": "pidns"}, "failed"),
}
WINDOW_STEPS = ("drain", "dbbackup", "stop-services", "shutdown", "compact",
                "wsl-start", "pidns", "start-services")
SHRINK_STEPS = ("stop-services", "shutdown", "compact")
SIZES = {"vhdx_before": 4096, "vhdx_after": 4096, "used_before": 2**30, "used_after": 2**30}


def run_weekly(tmp_path, code, **scenario):
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh is not installed")
    cfg = {"start": "2026-11-29T04:00:00", "sleep_extra": 0, "drain": [0, 0], "drain_rest": 0, "dbbackup": 0, "diskpart": 0,
           "start_services": 0, "throw_on": None, "disable": "ok", "record": 0, **scenario}
    base = tmp_path / "maint-weekly"
    base.mkdir()
    Path(f"{base}\\wsl-steps.sh").write_text("")
    vhdx = tmp_path / "ext4.vhdx"
    vhdx.write_bytes(b"\0" * 4096)
    harness = tmp_path / "harness.ps1"
    harness.write_text(HARNESS)
    events = tmp_path / "events"
    events.touch()
    record = tmp_path / "record.json"
    env = {**os.environ, "WEEKLY_CFG": json.dumps(cfg), "WEEKLY_EVENTS": str(events), "WEEKLY_RECORD": str(record),
           "WEEKLY_SCRIPT": str(WEEKLY), "WEEKLY_BASE": str(base), "WEEKLY_VHDX": str(vhdx)}
    result = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                            env=env, capture_output=True, text=True, timeout=60)
    log = "".join(f.read_text() for f in (base / "logs").glob("*.log"))
    assert result.returncode == code and "=== done" in log, result.stdout + result.stderr + log
    [run] = [json.loads(line) for line in record.read_text().splitlines()]
    assert {k: run[k] for k in SIZES} == SIZES, run
    maint_weekly.parse_run(run)
    return events.read_text().splitlines(), log, run


@pytest.mark.parametrize("scenario,outcome", WINDOW_SCENARIOS.values(), ids=WINDOW_SCENARIOS.keys())
def test_keepalive_is_off_for_the_whole_window_and_always_comes_back(tmp_path, scenario, outcome):
    events, _, run = run_weekly(tmp_path, 1 if outcome == "failed" else 0, **scenario)
    assert run["outcome"] == outcome, run
    toggles = [e for e in events if e.endswith(KEEPALIVE)]
    assert toggles == [f"disable {KEEPALIVE}", f"enable {KEEPALIVE}"], events
    window = [i for i, e in enumerate(events) if e in WINDOW_STEPS]
    assert events.index(toggles[0]) < window[0], events
    assert events.index(toggles[1]) > window[-1], events


@pytest.mark.parametrize("disable", ["throw", "noop"])
def test_maintenance_is_skipped_when_the_keepalive_stays_enabled(tmp_path, disable):
    events, log, run = run_weekly(tmp_path, 1, disable=disable)
    assert not [e for e in events if e in WINDOW_STEPS], events
    assert [e for e in events if e.endswith(KEEPALIVE)] == [f"disable {KEEPALIVE}", f"enable {KEEPALIVE}"], events
    assert run["outcome"] == "failed" and "keepalive disable failed" in run["reason"], run


def test_a_failed_backup_fails_the_job_and_names_the_error(tmp_path):
    events, log, run = run_weekly(tmp_path, 1, dbbackup=1)
    assert run["outcome"] == "failed", run
    assert run["reason"] == "db-backup failed (exit 1): orch db-backup: database disk image is malformed", run
    assert run["reason"] in log
    assert not [e for e in events if e in SHRINK_STEPS], events


def test_busy_at_the_cutoff_is_a_skip_that_names_it(tmp_path):
    events, _, run = run_weekly(tmp_path, 0, drain=[], drain_rest=10)
    assert run["outcome"] == "skipped" and "busy" in run["reason"], run
    assert not [e for e in events if e in SHRINK_STEPS], events


def test_a_compacted_run_is_shrunk(tmp_path):
    events, _, run = run_weekly(tmp_path, 0)
    assert run["outcome"] == "shrunk", run
    assert [e for e in events if e in SHRINK_STEPS] == list(SHRINK_STEPS), events


def test_a_failed_record_step_fails_the_job(tmp_path):
    _, log, run = run_weekly(tmp_path, 1, record=1)
    assert run["outcome"] == "shrunk", run
    assert "record failed (exit 1)" in log, log


def test_a_busy_run_that_crosses_the_cutoff_between_checks_is_a_named_skip(tmp_path):
    events, _, run = run_weekly(tmp_path, 0, start="2026-11-29T06:44:59", sleep_extra=1, drain=[], drain_rest=10)
    assert run["outcome"] == "skipped" and run["reason"] == "busy at the 7:00 AM cutoff", run
    assert not [e for e in events if e in SHRINK_STEPS], events


def test_two_failed_runs_in_one_minute_each_wake_the_driver_once(tmp_path):
    runs = []
    for start in ("2026-11-29T04:00:05", "2026-11-29T04:00:49"):
        (tmp_path / start).mkdir()
        runs.append(run_weekly(tmp_path / start, 1, start=start, dbbackup=1)[2])
    db = tmp_path / "orch.db"
    job_queue = SQLiteJobQueue(db, clock=lambda: 0.0)
    for run in (*runs, runs[0]):
        maint_weekly.record(db, maint_weekly.parse_run(run), "owner/factory", 0.0)
    with job_queue.connect() as connection:
        [(count,)] = connection.execute("SELECT COUNT(*) FROM jobs WHERE action = 'maint-weekly-failed'")
    assert count == 2, runs
