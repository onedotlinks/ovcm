<#
.SYNOPSIS
  Install or upgrade OVCM for the current Windows user (no administrator rights needed).

.DESCRIPTION
  Creates (or reuses) an isolated virtual environment under %LOCALAPPDATA%\ovcm-runtime,
  installs the hash-pinned dependencies from requirements-windows.lock and the bundled
  ovcm wheel, then runs `ovcm preflight`. Safe to re-run: configuration and data under
  %LOCALAPPDATA%\ovcm are never touched. Nothing is downloaded except Python packages
  from PyPI, verified against the lock file's hashes.

.PARAMETER Python
  Path to python.exe 3.14 (x64). Default: found via the `py` launcher, then PATH.

.PARAMETER AddToPath
  Also add the ovcm command folder to the *user* PATH. Off by default.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install.ps1
#>
[CmdletBinding()]
param(
  [string]$Python = "",
  [switch]$AddToPath
)
# "Continue", not "Stop": Windows PowerShell 5.1 turns any stderr text from a native
# program (e.g. a notice from the py launcher) into a terminating error under "Stop".
# Native steps are checked through $LASTEXITCODE instead.
$ErrorActionPreference = "Continue"
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Runtime = Join-Path $env:LOCALAPPDATA "ovcm-runtime"
$Venv = Join-Path $Runtime "venv"
$Bin = Join-Path $Runtime "bin"
$MinFreeGiB = 5

function Fail($msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

# --- locate a tested Python (3.14, 64-bit) --------------------------------------
function Test-Python($exe) {
  try {
    $v = & $exe -c "import sys,struct;print('%d.%d %d' % (sys.version_info[0], sys.version_info[1], struct.calcsize('P')*8))" 2>$null
    return ($LASTEXITCODE -eq 0 -and $v -eq "3.14 64")
  } catch { return $false }
}
if (-not $Python) {
  foreach ($n in @("python3.14", "python", "python3")) {
    $c = Get-Command $n -ErrorAction SilentlyContinue
    if ($c -and (Test-Python $c.Source)) { $Python = $c.Source; break }
  }
  if (-not $Python -and (Get-Command py -ErrorAction SilentlyContinue)) {
    $p = & py -3.14 -c "import sys;print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $p) { $Python = ($p | Select-Object -Last 1).Trim() }
  }
}
if (-not $Python -or -not (Test-Python $Python)) {
  Fail "Python 3.14 (64-bit) not found. Install it from https://www.python.org/downloads/windows/ (per-user install is fine), then re-run. Or pass -Python <path>."
}
Write-Host "Using Python: $Python"

# --- refuse on a nearly full system drive ---------------------------------------
$sys = Get-PSDrive -Name ($env:SystemDrive.TrimEnd(':'))
$freeGiB = [math]::Round($sys.Free / 1GB, 1)
if ($freeGiB -lt $MinFreeGiB) {
  Fail "$($env:SystemDrive) has $freeGiB GiB free; OVCM requires at least $MinFreeGiB GiB. Free space manually first (OVCM never deletes your files)."
}

# --- bundle contents --------------------------------------------------------------
$Wheel = Get-ChildItem -Path $Here -Filter "ovcm-*.whl" | Sort-Object Name | Select-Object -Last 1
$Lock = Join-Path $Here "requirements-windows.lock"
if (-not $Wheel) { Fail "No ovcm-*.whl next to install.ps1. Run this script from the unpacked release folder." }
if (-not (Test-Path $Lock)) { Fail "requirements-windows.lock missing from the release folder." }
$Sums = Join-Path $Here "SHA256SUMS.txt"
if (Test-Path $Sums) {
  $expected = (Get-Content $Sums | Where-Object { $_ -match [regex]::Escape($Wheel.Name) }) -split '\s+' | Select-Object -First 1
  $actual = (Get-FileHash $Wheel.FullName -Algorithm SHA256).Hash.ToLower()
  if ($expected -and $expected.ToLower() -ne $actual) { Fail "Checksum mismatch for $($Wheel.Name). The download may be corrupted." }
  Write-Host "Checksum OK: $($Wheel.Name)"
}

# --- venv (idempotent) ------------------------------------------------------------
New-Item -ItemType Directory -Force -Path $Runtime, $Bin | Out-Null
$VPy = Join-Path $Venv "Scripts\python.exe"
if (-not (Test-Path $VPy) -or -not (Test-Python $VPy)) {
  Write-Host "Creating virtual environment in $Venv"
  & $Python -m venv $Venv
  if ($LASTEXITCODE -ne 0) { Fail "could not create the virtual environment" }
} else {
  Write-Host "Reusing virtual environment in $Venv"
}
& $VPy -m pip install --disable-pip-version-check --no-input --quiet --require-hashes --only-binary=:all: -r $Lock
if ($LASTEXITCODE -ne 0) { Fail "dependency installation failed (see messages above)" }
& $VPy -m pip install --disable-pip-version-check --no-input --quiet --no-deps --force-reinstall $Wheel.FullName
if ($LASTEXITCODE -ne 0) { Fail "ovcm installation failed" }

# --- command shim -----------------------------------------------------------------
$Shim = Join-Path $Bin "ovcm.cmd"
Set-Content -Path $Shim -Encoding ascii -Value "@echo off`r`n`"$Venv\Scripts\ovcm.exe`" %*"
if ($AddToPath) {
  $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
  if (-not ($userPath -split ';' | Where-Object { $_ -eq $Bin })) {
    [Environment]::SetEnvironmentVariable("Path", (($userPath.TrimEnd(';') + ";" + $Bin).TrimStart(';')), "User")
    Write-Host "Added $Bin to your user PATH (open a new terminal to use it)."
  }
}

& $Shim --version
Write-Host ""
& $Shim preflight
Write-Host ""
Write-Host "Installed. Command: $Shim" -ForegroundColor Green
if (-not $AddToPath) { Write-Host "Tip: re-run with -AddToPath to type just 'ovcm', or call the full path above." }
Write-Host "Next (master):  ovcm init --role master --name master --advertise <this-PC-LAN-IP>"
Write-Host "Next (worker):  ovcm init --role worker --name <name> --master https://<master-IP>:8443"
