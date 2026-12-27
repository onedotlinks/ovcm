<#
.SYNOPSIS
  One-step OVCM setup or upgrade for this Windows user: master or worker.

.DESCRIPTION
  Run from the unpacked release folder (or double-click Setup.cmd there).
    * Checks for Python 3.14; offers to install it with the Python install manager.
    * Installs or upgrades OVCM (install.ps1: per-user, no admin).
    * Already set up?   -> stops OVCM, upgrades it, starts it again. Configuration kept.
    * New worker        -> init, join with invite.json from this folder (then deletes it), start.
    * New master        -> init with this PC's Wi-Fi address, start.
    * Auto-start at sign-in (per-user, no admin) unless -NoAutoStart.

.EXAMPLE
  .\setup.ps1 -Role worker -Name laptop1
.EXAMPLE
  .\setup.ps1 -Role worker -Name laptop1 -Master https://192.168.1.10:8443,https://192.168.2.10:8443
.EXAMPLE
  .\setup.ps1 -Role master -Name Master -Advertise home=192.168.1.10
.EXAMPLE
  .\setup.ps1            (upgrade an existing master or worker in place)
#>
[CmdletBinding()]
param(
  [ValidateSet("master", "worker")][string]$Role = "",
  [string]$Name = "",
  [string[]]$Master = @(),
  [string]$Advertise = "",
  [string]$InviteFile = "",
  [switch]$NoAutoStart,
  [switch]$NoStart,
  # Worker: allow registered project builds/tests from the master (runs project code here).
  [switch]$AllowProjects
)
$ErrorActionPreference = "Continue"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$OvcmHome = Join-Path $env:LOCALAPPDATA "ovcm"
$Ovcm = Join-Path $env:LOCALAPPDATA "ovcm-runtime\bin\ovcm.cmd"
function Say($m) { Write-Host "`n== $m ==" -ForegroundColor Cyan }
function Fail($m) { Write-Host "ERROR: $m" -ForegroundColor Red; exit 1 }
function Ask($q, $default = "y") {
  $a = Read-Host "$q [$(if ($default -eq 'y') {'Y/n'} else {'y/N'})]"
  if (-not $a) { $a = $default }
  return $a -match '^[yY]'
}

# ---- Python 3.14 -----------------------------------------------------------------
function Find-Py314 {
  foreach ($n in @("python3.14", "python", "python3")) {
    $c = Get-Command $n -ErrorAction SilentlyContinue
    if ($c) {
      $v = & $c.Source -c "import sys,struct;print('%d.%d %d' % (sys.version_info[0], sys.version_info[1], struct.calcsize('P')*8))" 2>$null
      if ($v -eq "3.14 64") { return $c.Source }
    }
  }
  if (Get-Command py -ErrorAction SilentlyContinue) {
    $p = & py -3.14 -c "import sys;print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $p) { return ($p | Select-Object -Last 1).Trim() }
  }
  return $null
}
Say "Python"
$py = Find-Py314
if (-not $py) {
  Write-Host "OVCM needs Python 3.14 (other versions, e.g. 3.15, can stay installed next to it)."
  if ((Get-Command py -ErrorAction SilentlyContinue) -and (Ask "Install Python 3.14 now with the Python install manager (py install 3.14)?")) {
    & py install 3.14
    $py = Find-Py314
  }
  if (-not $py) { Fail "Python 3.14 not found. Install it from https://www.python.org/downloads/windows/ and run setup again." }
}
Write-Host "Python 3.14: $py"

# ---- install / upgrade -------------------------------------------------------------
$existing = Test-Path (Join-Path $OvcmHome "config.json")
if ($existing -and (Test-Path $Ovcm)) {
  Say "Existing OVCM found: stopping it for the upgrade"
  & $Ovcm stop --drain
  # Versions before 0.3.0 do not know --drain (argparse exits with 2): plain stop instead.
  if ($LASTEXITCODE -eq 2) { & $Ovcm stop }
}
Say "Installing OVCM"
powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Here "install.ps1") -Python $py -AddToPath
if ($LASTEXITCODE -ne 0) { Fail "installation failed (see above)" }

if ($existing) {
  $cfg = Get-Content (Join-Path $OvcmHome "config.json") -Raw | ConvertFrom-Json
  Say "Upgraded existing $($cfg.role) '$($cfg.name)'; configuration kept"
  $Role = $cfg.role
} else {
  if (-not $Role) {
    $Role = if (Ask "Set this PC up as a WORKER (n = master)?") { "worker" } else { "master" }
  }
  if (-not $Name) { $Name = Read-Host "Name for this machine in OVCM (e.g. laptop1, laptop2, Master)" }
  if (-not $Name) { Fail "a name is required" }

  if ($Role -eq "master") {
    if (-not $Advertise) {
      $ip = (Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias "Wi-Fi" -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
      if (-not $ip) { $ip = Read-Host "This PC's LAN IPv4 address (see ipconfig)" }
      $label = Read-Host "Label for this network [home]"
      if (-not $label) { $label = "home" }
      $Advertise = "$label=$ip"
    }
    Say "Configuring master '$Name' ($Advertise)"
    & $Ovcm init --role master --name $Name --advertise $Advertise
    if ($LASTEXITCODE -ne 0) { Fail "init failed" }
  } else {
    if (-not $InviteFile) { $InviteFile = Join-Path $Here "invite.json" }
    if (-not (Test-Path $InviteFile)) { Fail "no invite at $InviteFile. On the master run: ovcm invite --expires 2h --out invite.json, and put it next to setup.ps1" }
    $inv = Get-Content $InviteFile -Raw | ConvertFrom-Json
    if ($Master.Count -eq 0) { $Master = @($inv.master_urls) }
    $masters = ($Master | ForEach-Object { $_ -split ',' } | Where-Object { $_ }) -join ','
    Say "Can this PC reach the master?"
    & $Ovcm preflight --role worker --master $masters
    if ($LASTEXITCODE -ne 0) { Fail "preflight failed. Same Wi-Fi as the master? Is the master running (on it: ovcm doctor)?" }
    Say "Configuring worker '$Name'"
    & $Ovcm init --role worker --name $Name --master $masters
    if ($LASTEXITCODE -ne 0) { Fail "init failed" }
    Say "Joining the master"
    $tmp = Join-Path $env:TEMP "ovcm-invite.json"
    Copy-Item $InviteFile $tmp -Force
    & $Ovcm join --invite-file $tmp
    $ok = ($LASTEXITCODE -eq 0)
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    if (-not $ok) { Fail "join refused (expired or already-used invite? make a new one on the master)" }
    Remove-Item $InviteFile -Force -ErrorAction SilentlyContinue   # single-use and now consumed
  }
}

if ($AllowProjects -and $Role -eq "worker") {
  Say "Allowing project builds/tests from the master"
  if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Host "Node.js is not installed: project jobs need Node 24 (https://nodejs.org or: winget install OpenJS.NodeJS.LTS)" -ForegroundColor Yellow
  }
  & $Ovcm projects on
}
if (-not $NoAutoStart) {
  Say "Auto-start at sign-in"
  & $Ovcm autostart enable
}
if (-not $NoStart) {
  Say "Starting"
  & $Ovcm restart   # restart, not start: also replaces an old version that is still running
  Start-Sleep -Seconds 6
  & $Ovcm status
  & $Ovcm doctor
}
Write-Host "`nDone." -ForegroundColor Green
if ($Role -eq "master") { Write-Host "Dashboard: ovcm dashboard" } else { Write-Host "On the master: ovcm nodes" }
Write-Host "Controls on this PC: ovcm status | pause | resume | restart | stop | work | autostart disable"
