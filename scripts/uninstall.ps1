<#
.SYNOPSIS
  Uninstall OVCM for the current Windows user.

.DESCRIPTION
  Stops the ovcm process started from this user's OVCM home (only that process),
  then removes the runtime (virtual environment and command shim).
  Configuration, keys, the job ledger and artifacts are KEPT unless -PurgeData is given,
  and even then you are asked to confirm and shown exactly what will be deleted.
  An artifact directory you placed elsewhere (e.g. on D:) is never deleted by this script.
#>
[CmdletBinding()]
param([switch]$PurgeData)
# Native programs are checked by exit code; see install.ps1 for why this is not "Stop".
$ErrorActionPreference = "Continue"
$Runtime = Join-Path $env:LOCALAPPDATA "ovcm-runtime"
$Home_ = Join-Path $env:LOCALAPPDATA "ovcm"
$Exe = Join-Path $Runtime "venv\Scripts\ovcm.exe"

if (Test-Path $Exe) {
  & $Exe stop 2>$null
  & $Exe autostart disable 2>$null   # remove the sign-in entry so nothing points at a deleted runtime
}
if (Test-Path $Runtime) {
  Remove-Item -Recurse -Force -Confirm:$false -ErrorAction Stop $Runtime
  Write-Host "Removed runtime: $Runtime"
}
$Bin = Join-Path $Runtime "bin"
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -and ($userPath -split ';' | Where-Object { $_ -eq $Bin })) {
  [Environment]::SetEnvironmentVariable("Path", (($userPath -split ';' | Where-Object { $_ -ne $Bin }) -join ';'), "User")
  Write-Host "Removed $Bin from your user PATH."
}

if (-not $PurgeData) {
  Write-Host "Kept configuration, keys, ledger and artifacts in $Home_ (re-install picks them up)."
  Write-Host "To delete them as well: uninstall.ps1 -PurgeData"
  exit 0
}
if (Test-Path $Home_) {
  $cfg = Join-Path $Home_ "config.json"
  if (Test-Path $cfg) {
    $dataDir = (Get-Content $cfg -Raw | ConvertFrom-Json)
    $external = $null
    if ($dataDir.master) { $external = $dataDir.master.data_dir } elseif ($dataDir.worker) { $external = $dataDir.worker.data_dir }
    if ($external -and -not ($external.StartsWith($Home_))) {
      Write-Host "Note: data directory $external is outside $Home_ and will NOT be deleted."
    }
  }
  Write-Host "This permanently deletes $Home_ (configuration, CA and node keys, job ledger, local artifacts)."
  $answer = Read-Host "Type DELETE to confirm"
  if ($answer -ceq "DELETE") {
    Remove-Item -Recurse -Force -Confirm:$false -ErrorAction Stop $Home_
    Write-Host "Deleted $Home_"
  } else {
    Write-Host "Not deleted."
  }
}
