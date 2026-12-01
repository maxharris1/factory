# Weekly WSL cleanup + VHDX compaction for Ubuntu-24.04 (factory orch host).
# Installed as scheduled task 'GrokBot WSL Weekly Compact' (Sundays 4:00 AM, elevated, as the WSL owner).
#   weekly.ps1           cleanup, wait for idle until 7:00 AM, then drain/shutdown/compact/restart
#   weekly.ps1 -DryRun   cleanup in report-only mode + one read-only drain check; no shutdown
param([switch]$DryRun, [string]$base = 'B:\WSL\maint-weekly', [string]$vhdx = 'B:\WSL\Ubuntu-24.04\ext4.vhdx')
$ErrorActionPreference = 'Continue'
$distro = 'Ubuntu-24.04'
$task   = 'GrokBot WSL Bots'
$lnk    = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\factory-local WSL keepalive.lnk"
$dk     = 'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
$dkApp  = 'C:\Program Files\Docker\Docker\Docker Desktop.exe'
New-Item -ItemType Directory -Force "$base\logs" | Out-Null
$log = "$base\logs\$(Get-Date -Format 'yyyy-MM-dd')$(if ($DryRun) {'-dryrun'}).log"
function L($m) { "$(Get-Date -Format 'yyyy-MM-dd h:mm:ss tt') $m" | Add-Content -Path $log -Encoding utf8 }
function Plain($s) { ($s | Out-String) -replace "`0", '' }
$stepsB64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes("$base\wsl-steps.sh"))
function W($user, $step) {
  $o = Plain (& wsl.exe -d $distro -u $user --exec /bin/bash -c "echo $stepsB64 | base64 -d | bash -s -- $step" 2>&1)
  $script:wrc = $LASTEXITCODE
  L "[$step as $user] exit $($script:wrc)`n$($o.TrimEnd())"
  return $o
}
function GB($b) { if ($b) { '{0:N1} GB' -f ([double]$b / 1GB) } else { '?' } }
function VhdxFree { try { $h = [IO.File]::Open($vhdx, 'Open', 'Read', 'None'); $h.Close(); $true } catch { $false } }
function Running { Plain (& wsl.exe -l --running 2>&1) }
function UsedBytes { $u = (W 'root' 'usage').Trim(); if ($u -match '^\d+$') { [int64]$u } else { $null } }
function Finish($outcome, $reason) {
  $vAfter = (Get-Item $vhdx).Length
  $uAfter = UsedBytes
  L "vhdx after: $(GB $vAfter); WSL used after: $(GB $uAfter)"
  $run = [ordered]@{ run_id = $runId; outcome = $outcome; reason = $reason; vhdx_before = $vBefore
                     vhdx_after = $vAfter; used_before = $uBefore; used_after = $uAfter }
  W 'factory' "record $([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($run | ConvertTo-Json -Compress))))" | Out-Null
  $recorded = $wrc -eq 0
  if (-not $recorded) { L "record failed (exit $wrc): maint-weekly-last.txt and the needs-attention flag may be stale" }
  L "=== done: ${outcome}: $reason; vhdx $(GB $vBefore) -> $(GB $vAfter); WSL used $(GB $uBefore) -> $(GB $uAfter)"
  exit $(if ($outcome -eq 'failed' -or -not $recorded) { 1 } else { 0 })
}

$runId = "$(Get-Date -Format 'yyyyMMddTHHmmss')-$([guid]::NewGuid().ToString('N').Substring(0, 8))"
L "=== start $(if ($DryRun) {'(DRY RUN)'}) user=$env:USERNAME tz=$((Get-TimeZone).Id)"
$vBefore = (Get-Item $vhdx).Length
$uBefore = UsedBytes
L "vhdx before: $(GB $vBefore); WSL used before: $(GB $uBefore)"

# (a) cleanup while running
if ($DryRun) { W 'root' 'cleanup --dry-run' | Out-Null } else { W 'root' 'cleanup' | Out-Null }
$uClean = UsedBytes
L "WSL used after cleanup: $(GB $uClean)"

# (b) drain check
if ($DryRun) {
  W 'factory' 'drain' | Out-Null
  $result = "drain=$(if ($wrc -eq 0) {'IDLE'} else {'BUSY'})"
  L "DRY RUN: no shutdown/compact. $result"
  Finish 'skipped' "dry run: cleanup report only; $result"
}
$idle = $false; $compacted = $false; $err = ''; $svc = ''; $skip = ''
# (c) wait for idle, shutdown + compact; always bring things back up
try {
  try {
    Disable-ScheduledTask -TaskName $task -EA Stop | Out-Null
    $state = (Get-ScheduledTask -TaskName $task -EA Stop).State
    L "keepalive task: $state"
    if ("$state" -ne 'Disabled') { throw "task state is $state" }
  } catch { throw "keepalive disable failed: $_" }
  $deadline = (Get-Date).Date.AddHours(7)
  if ((Get-Date) -ge $deadline) { $skip = 'started after 7:00 AM'; L "$skip (late run); cleanup only" }
  while ((Get-Date) -lt $deadline) {
    W 'factory' 'drain' | Out-Null
    if ($wrc -eq 0) {
      $o = W 'factory' 'dbbackup'
      if ($wrc -ne 0) {
        $err = "db-backup failed (exit $wrc): $("$(("$o" -split "`n") | Where-Object { $_.Trim() } | Select-Object -Last 1)".Trim())"
        L "$err; skipping shrink"; break
      }
      W 'factory' 'stop-services' | Out-Null
      W 'factory' 'drain' | Out-Null
      if ($wrc -eq 0) { $idle = $true; break }
      L 'work appeared while stopping services; restarting them and waiting'
      W 'factory' 'start-services' | Out-Null
    }
    if ((Get-Date).AddMinutes(15) -ge $deadline) { break }
    Start-Sleep -Seconds 900
  }
  if (-not ($idle -or $err -or $skip)) { $skip = 'busy at the 7:00 AM cutoff'; L "still $skip; skipping shrink" }
  if ($idle) {
    if (Test-Path $lnk) { Rename-Item $lnk "$lnk.disabled"; L 'startup lnk disabled' }
    if (Test-Path $dk) { $o = Plain (& $dk desktop stop 2>&1); L "docker desktop stop exit $LASTEXITCODE $o" }
    for ($i = 0; $i -lt 24; $i++) { if ((Running) -notmatch 'docker-desktop') { break }; Start-Sleep 5 }
    & wsl.exe --shutdown; Start-Sleep 10
    $r = Running
    if ($r -match 'Ubuntu|docker') { L "still running after shutdown, retrying: $r"; & wsl.exe --shutdown; Start-Sleep 15; $r = Running }
    $free = $false; for ($i = 0; $i -lt 36; $i++) { if (VhdxFree) { $free = $true; break }; Start-Sleep 5 }
    L "after shutdown: $($r.Trim()) | vhdx unlocked: $free"
    if (($r -notmatch 'Ubuntu|docker') -and $free) {
      $b = (Get-Item $vhdx).Length; L "vhdx before compact: $(GB $b)"
      Set-Content "$base\compact.txt" "select vdisk file=`"$vhdx`"`r`nattach vdisk readonly`r`ncompact vdisk`r`ndetach vdisk" -Encoding ascii
      $out = Plain (diskpart /s "$base\compact.txt" 2>&1)
      $compacted = ($LASTEXITCODE -eq 0) -and ($out -match 'successfully compacted')
      L ("diskpart exit $LASTEXITCODE ok=$compacted`n" + ((($out -split "`n") | Where-Object { $_ -notmatch 'percent completed' }) -join "`n"))
      if (-not $compacted) {
        Set-Content "$base\detach.txt" "select vdisk file=`"$vhdx`"`r`ndetach vdisk" -Encoding ascii
        diskpart /s "$base\detach.txt" | Out-Null; L 'detach attempted after failed compact'
      }
    } else { $err = 'WSL did not shut down or vhdx stayed locked; compact skipped'; L $err }
  }
} catch { $err = "error: $_"; L $err }
finally {
  try {
    if ($idle) {
      $o = Plain (& wsl.exe -d $distro -u factory --exec /bin/true 2>&1); L "WSL start exit $LASTEXITCODE $o"
      Start-Sleep 20
      if (Test-Path $dk) {
        $o = Plain (& $dk desktop start --detach 2>&1); L "docker desktop start exit $LASTEXITCODE $o"
        if ($LASTEXITCODE -ne 0 -and (Test-Path $dkApp)) { Start-Process $dkApp; L 'launched Docker Desktop.exe' }
      }
      W 'factory' 'pidns' | Out-Null
      W 'factory' 'start-services' | Out-Null
      $svc = if ($wrc -eq 0) { 'services up' } else { 'SERVICES NOT ALL UP' }
    }
  } catch { $svc = "SERVICES NOT ALL UP (restart error: $_)"; L $svc }
  finally {
    if (Test-Path "$lnk.disabled") { Rename-Item "$lnk.disabled" (Split-Path $lnk -Leaf); L 'startup lnk restored' }
    try { Enable-ScheduledTask -TaskName $task -EA Stop | Out-Null; L "keepalive task: $((Get-ScheduledTask -TaskName $task).State)" } catch { L "keepalive enable failed: $_" }
  }
}
$shrunk = $idle -and $compacted -and $svc -eq 'services up' -and -not $err
$reason = (@($(if ($idle) { if ($compacted) {'compacted'} else {'NOT compacted'} }), $svc, $err, $skip) | Where-Object { $_ }) -join '; '
Finish $(if ($shrunk) {'shrunk'} elseif ($idle -or $err) {'failed'} else {'skipped'}) $reason
