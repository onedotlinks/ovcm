# Installing OVCM

One release bundle, `OneDot-OVCM-v0.6.8.zip`, installs on every machine. The same
`ovcm` wheel runs as master or worker; only the bootstrap script differs by OS.

Nothing here needs administrator rights except the **administrator** network
step marked ⚠ (Windows network profile / firewall on the master).

**Fastest check that OVCM works on a machine** (before you set up anything real): install it, then
run `ovcm selftest`. It starts a throw-away master and worker on that machine, runs a verified job
and removes everything, in about half a minute. Do this on every machine you plan to use.

## 0. Prerequisites on every machine

| Need | Why |
|---|---|
| Python **3.14** 64-bit from python.org (per-user install is fine) | the one tested runtime; the lock files are built for it |
| ≥ 5 GiB free on the system drive | OVCM refuses to install or start below this (it never deletes files to make room) |
| Same trusted home/office LAN as the master | no internet exposure, no port forwarding |

Check the bundle before installing (optional; the installer also checks the wheel):

```powershell
# Windows
Get-FileHash .\OneDot-OVCM-v0.6.8.zip -Algorithm SHA256   # compare with OneDot-OVCM-v0.6.8.zip.sha256
```
```sh
# macOS
shasum -a 256 OneDot-OVCM-v0.6.8.zip
```

## Quick setup (recommended): Setup.cmd

In the unpacked release folder, double-click **Setup.cmd** (or run `.\setup.ps1`). It:

* finds Python 3.14, or offers to install it with the Python install manager (3.15 can stay installed);
* installs OVCM for your user (no admin), or **upgrades it in place** if OVCM is already set up;
* on a new **worker**: asks for a name, joins the master with `invite.json` from the same folder
  (and deletes it afterwards), enables auto-start at sign-in, starts the worker;
* on a new **master**: uses this PC's Wi-Fi address, enables auto-start, starts the master.

Non-interactive: `.\setup.ps1 -Role worker -Name laptop1` / `.\setup.ps1 -Role master -Name Master`.
Add `-NoAutoStart` to skip auto-start. The manual steps below do the same thing one by one.

## 1. Install the package (all machines)

Unzip, then from inside the unpacked `OneDot-OVCM-v0.6.8` folder:

**Windows (master and workers)**
```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -AddToPath
```
**macOS (Intel Mac)**
```sh
sh install.sh --add-to-path
```

Expected end of output: `ovcm 0.6.8 (API v1, Python 3.14.x)` followed by the preflight table.
Any `FAIL` line must be fixed before continuing. `WARN` lines are information.
Open a **new** terminal afterwards so `ovcm` is on PATH (or use the full path the installer prints).

Re-running the installer upgrades in place and keeps configuration, keys and data.

## 2. Master (master PC)

Find the master PC's LAN address (`ipconfig` → Wi-Fi IPv4, e.g. `192.168.1.10`). Ideally reserve
it in the router (DHCP reservation) so it does not change. If you also use OVCM at the
office, see §3b: one command per network.

```powershell
ovcm preflight --role master --advertise 192.168.1.10
ovcm init --role master --name master --advertise 192.168.1.10
#   optional: --data-dir <drive>:\ovcm-artifacts   (bulk artifacts on a larger disk; the ledger stays in the OVCM home)
ovcm start
```

`ovcm start` runs in the foreground and logs to the terminal; leave it open (Ctrl+C stops it).
Use `ovcm start --detach` to run it in the background instead.

⚠ **Administrator step: let workers reach port 8443.** Windows currently treats the master PC's
Wi-Fi as a *Public* network, which blocks inbound connections. Pick one (admin PowerShell):

```powershell
# Option A: mark your home Wi-Fi as Private (only on a network you trust)
Set-NetConnectionProfile -InterfaceAlias "Wi-Fi" -NetworkCategory Private
# Then a rule scoped to Private networks, the local subnet, and this one port:
New-NetFirewallRule -DisplayName "OVCM master (LAN 8443)" -Direction Inbound -Protocol TCP `
  -LocalPort 8443 -Profile Private -RemoteAddress LocalSubnet -Action Allow
```
Remove later with `Remove-NetFirewallRule -DisplayName "OVCM master (LAN 8443)"`.
The dashboard port (8444) listens on 127.0.0.1 only and needs no rule.

Create one invite per worker (each is single-use and expires):

```powershell
ovcm invite --expires 15m --out invite-laptop1.json
```

The file contains a one-time secret. Move it by a trusted route (USB stick, local file
share). Do not email it or put it in a cloud folder.

## 3. Each worker

```powershell
ovcm preflight --role worker --master https://192.168.1.10:8443
ovcm init --role worker --name laptop1 --master https://192.168.1.10:8443
ovcm join --invite-file E:\invite-laptop1.json
ovcm start
```

`init` sets conservative budgets from the hardware it finds (CPU slots = physical cores − 1,
memory = min(half of RAM, RAM − 5 GiB)). Override with `--cpu-slots N --memory-mib M`.
Roughly: a 4-thread laptop with 8 GiB gets about 3 slots; a 2-thread laptop or an older Mac with 4-8 GiB gets 1 slot.

Back on the master PC:

```powershell
ovcm nodes
ovcm submit --manifest examples\benchmark.json --wait
```

The result shows `SUCCEEDED`, the worker that ran it, and
`verification: aggregate consistent; blocks [...] recomputed and matched`.

## 3b. Home and office Wi-Fi

OVCM works on more than one network. The master PC has a different IP on each Wi-Fi, so you
tell the master all of them once. It listens on whichever of those addresses it has right
now, switches by itself within about 10 seconds when you change networks, and needs no
restart. Workers keep the full list and use whichever address answers.

**On the master PC, once per network** (connect to that Wi-Fi first and read the IPv4 address
with `ipconfig`):

```powershell
# at first setup you can give both, labelled:
ovcm init --role master --name master --advertise home=192.168.1.10,office=192.168.2.10
# or add a network later, while connected to it (the running master picks it up immediately):
ovcm network add 192.168.2.10 --label office
ovcm network            # address / label / on this network now / listening
```

**Workers** learn new master addresses automatically on their next heartbeat while they
are connected. A worker set up *before* you added the office address, and not connected
since, needs it once by hand (or give both at init with a repeated `--master`):

```powershell
ovcm network add https://192.168.2.10:8443              # on that worker
ovcm init --role worker --name laptop1 --master https://192.168.1.10:8443 --master https://192.168.2.10:8443
```

**A LAN cable between the master PC and a worker** (direct, no router) is used first, with Wi-Fi as the
automatic fallback. Give both ends a fixed address with no gateway, so internet traffic stays on
Wi-Fi (administrator Command Prompt; `netsh interface ipv4 show interfaces` gives the Idx of the
wired adapter):

```
netsh interface ipv4 set address name=<Idx> static 192.168.77.1 255.255.255.0        (master PC)
netsh advfirewall firewall add rule name=OVCMcable dir=in action=allow protocol=TCP localport=8443 remoteip=192.168.77.0/24   (master PC)
netsh interface ipv4 set address name=<Idx> static 192.168.77.2 255.255.255.0        (worker)
```

Then on the master PC: `ovcm network add 192.168.77.1 --label cable --first`. The order of the master's
addresses is a preference (0.6.7 workers): every 60 s a worker moves to the first one that answers,
fails over to the next when it stops answering, and comes back by itself when the cable returns.

What to know before using the office network:

* **The workers must be on the same network as the master PC.** OVCM never goes over the
  internet, so a worker at home cannot reach the master PC at the office.
* **Ask for a fixed IP (DHCP reservation)** on each network. If the master PC gets a new address,
  run `ovcm network add <new-ip>` on it. Connected workers learn it; offline workers need
  `ovcm network add https://<new-ip>:8443` themselves.
* **Many office and guest Wi-Fi networks block laptop-to-laptop traffic** ("client" or "AP
  isolation"). If `ovcm preflight --master https://<master-office-ip>:8443` on a worker says
  `not reachable` while both are on the office Wi-Fi, that is the likely cause. Ask IT, or
  use the home network. OVCM cannot work around it.
* **Firewall:** Windows remembers Public/Private *per network*. Mark the office Wi-Fi Private
  too (Settings → Network & internet → Wi-Fi → that network → Private), but only if you trust
  that network. The firewall rule from §2 (Private profile, local subnet, port 8443) then covers
  both networks with no second rule.
* On a shared office network, anyone on the Wi-Fi can reach port 8443. Everything is still
  TLS with per-node credentials and single-use invites, but the design assumes a private
  trusted LAN. If the office Wi-Fi is shared with many people, prefer running OVCM at home.

## 4. Dashboard

`ovcm dashboard` prints the URL (http://127.0.0.1:8444) and where the admin token file is.
Paste the token once per browser tab. It is reachable only from the master PC itself.

## 5. Keep running: auto-start

```powershell
ovcm autostart enable     # start OVCM silently whenever you sign in (per-user, no admin)
ovcm autostart status
ovcm autostart disable
```
On Windows this is a value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` that runs
`pythonw.exe -m ovcm … start` (no console window; logs go to `%LOCALAPPDATA%\ovcm\logs`).
On macOS it is a LaunchAgent (untested on hardware). `uninstall.ps1` removes it.

### Alternative: Task Scheduler / LaunchAgent by hand

Foreground mode is the default on purpose. Once everything works, the owner may
choose automatic start at login (user-level, no admin):

```powershell
# Windows worker (or master): start at logon, normal user rights
schtasks /Create /TN "OVCM" /SC ONLOGON /RL LIMITED /TR "\"%LOCALAPPDATA%\ovcm-runtime\bin\ovcm.cmd\" start"
schtasks /Delete /TN "OVCM" /F     # to remove
```

macOS: save as `~/Library/LaunchAgents/com.onedot.ovcm.plist`, then
`launchctl load ~/Library/LaunchAgents/com.onedot.ovcm.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.onedot.ovcm</string>
  <key>ProgramArguments</key><array>
    <string>/Users/YOU/Library/Application Support/ovcm-runtime/bin/ovcm</string><string>start</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
```

Workers do not keep a laptop awake. Plug them in and set sleep to "never on power" if
you want them always available. If the master PC sleeps, workers keep their current jobs, retry
the connection, and report results when it wakes. Leases on jobs they could not renew
expire and idempotent jobs are retried.

## Uninstall

See OPERATIONS.md → Rollback.
