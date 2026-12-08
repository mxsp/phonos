<#
Phonos Local Remote Worker - setup and control (Windows, needs Docker Desktop and Python 3.9+).

  powershell -ExecutionPolicy Bypass -File phonos-worker.ps1 setup      install, pair with Phonos, start in the background
  ... phonos-worker.ps1 start | stop | restart
  ... phonos-worker.ps1 status        pairing, process, port, certificate
  ... phonos-worker.ps1 logs [-Follow]
  ... phonos-worker.ps1 autostart on|off   start at logon (scheduled task)
  ... phonos-worker.ps1 update        fetch the latest worker from Phonos and restart
  ... phonos-worker.ps1 tunnel on|off|status   link over the internet through a Cloudflare Tunnel
  ... phonos-worker.ps1 reset         forget the pairing (pair again with setup)
  ... phonos-worker.ps1 uninstall [-PurgeModels]

Options: -Server URL  -Port N (default 2377)  -Name NAME  -Foreground  -Yes
         -Tunnel quick|named  -TunnelHostname HOST  -TunnelToken TOKEN  -NoLan
A tunnel needs your explicit, typed confirmation once, and Phonos must allow internet workers.
Everything lives in %USERPROFILE%\.phonos-worker (override with PHONOS_WORKER_HOME).
#>
param(
    [Parameter(Position = 0)][string]$Command = "help",
    [Parameter(Position = 1)][string]$Arg = "",
    [string]$Server = "",
    [int]$Port = 0,
    [string]$Name = "",
    [ValidateSet("", "off", "quick", "named")][string]$Tunnel = "",
    [string]$TunnelHostname = "",
    [string]$TunnelToken = "",
    [switch]$NoLan,
    [switch]$Foreground,
    [switch]$Follow,
    [switch]$Yes,
    [switch]$PurgeModels
)
# Continue, not Stop: in Windows PowerShell 5.1 redirecting a native command's stderr under Stop throws.
$ErrorActionPreference = "Continue"

$PhonosUrlDefault = "__PHONOS_URL__"   # filled in when this script is downloaded from Phonos
$WH = if ($env:PHONOS_WORKER_HOME) { $env:PHONOS_WORKER_HOME } else { Join-Path $env:USERPROFILE ".phonos-worker" }
$Venv = Join-Path $WH "venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$Worker = Join-Path $WH "phonos_local_worker.py"
$Conf = Join-Path $WH "worker.conf"
$Log = Join-Path $WH "worker.log"
$PidFile = Join-Path $WH "worker.pid"
$TaskName = "Phonos Local Remote Worker"
$ScriptFile = $MyInvocation.MyCommand.Path

function Say($m) { Write-Host $m }
function Fail($m) { Write-Host "phonos-worker: $m" -ForegroundColor Red; exit 1 }

# ------------------------------------------------------------------ config
if (Test-Path $Conf) {
    foreach ($line in Get-Content $Conf) {
        $k, $v = $line -split "=", 2
        switch ($k) {
            "SERVER" { if (-not $Server) { $Server = $v } }
            "PORT" { if (-not $Port) { $Port = [int]$v } }
            "NAME" { if (-not $Name) { $Name = $v } }
            "TUNNEL" { if (-not $Tunnel) { $Tunnel = $v } }
            "TUNNEL_HOSTNAME" { if (-not $TunnelHostname) { $TunnelHostname = $v } }
            "TUNNEL_TOKEN" { if (-not $TunnelToken) { $TunnelToken = $v } }
            "NO_LAN" { if (-not $NoLan -and $v -eq "1") { $NoLan = [switch]$true } }
        }
    }
}
if (-not $Server -and -not $PhonosUrlDefault.StartsWith("__")) { $Server = $PhonosUrlDefault }
$Server = $Server.TrimEnd("/")
if (-not $Port) { $Port = 2377 }
if (-not $Name) { $Name = $env:COMPUTERNAME }
$Name = ($Name -replace '["`$\r\n]', "")
if ($Name.Length -gt 80) { $Name = $Name.Substring(0, 80) }
if (-not $Tunnel) { $Tunnel = "off" }
if ($TunnelHostname -and $TunnelHostname -notmatch '^[A-Za-z0-9.-]+$') { Write-Host "phonos-worker: -TunnelHostname must be a plain host name" -ForegroundColor Red; exit 1 }

function Save-Conf {
    # may hold the named tunnel's token: readable by this user only
    Set-Content -Path $Conf -Encoding ASCII -Value @("SERVER=$Server", "PORT=$Port", "NAME=$Name", "TUNNEL=$Tunnel",
        "TUNNEL_HOSTNAME=$TunnelHostname", "TUNNEL_TOKEN=$TunnelToken", "NO_LAN=$(if ($NoLan) { 1 } else { 0 })")
    try { & icacls $Conf /inheritance:r /grant:r "${env:USERNAME}:(R,W)" *> $null } catch { }
}

function Tunnel-Args {
    $a = @()
    if ($Tunnel -ne "off") {
        $a += @("--tunnel", $Tunnel, "--allow-internet")
        if ($TunnelHostname) { $a += @("--tunnel-hostname", $TunnelHostname) }
    }
    if ($NoLan) { $a += "--no-lan" }
    # the token travels in the environment (inherited by the worker), never on the command line
    if ($TunnelToken) { $env:PHONOS_TUNNEL_TOKEN = $TunnelToken }
    return $a
}

function Worker-Args([switch]$WithLog) {
    $a = @("-u", "`"$Worker`"", "--port", "$Port", "--name", "`"$Name`"", "--state-dir", "`"$WH`"")
    if ($Server) { $a += @("--server", $Server) }
    $a += Tunnel-Args
    if ($WithLog) { $a += @("--log-file", "`"$Log`"") }
    return $a
}

function Find-Python {
    foreach ($c in @(@("py", "-3"), @("python"), @("python3"))) {
        $exe = Get-Command $c[0] -ErrorAction SilentlyContinue
        if (-not $exe) { continue }
        $rest = @($c | Select-Object -Skip 1)
        try {
            & $exe.Source @rest -c "import sys; sys.exit(sys.version_info < (3, 9))" 2>$null
            if ($LASTEXITCODE -eq 0) { return @($exe.Source) + $rest }
        } catch { }
    }
    return $null
}

function Test-Paired {
    if (-not ((Test-Path $Py) -and (Test-Path $Worker))) { return $false }
    & $Py $Worker --state-dir $WH --status *> $null
    return ($LASTEXITCODE -eq 0)
}

function Get-RunningProcess {
    if (-not (Test-Path $PidFile)) { return $null }
    $id = Get-Content $PidFile -ErrorAction SilentlyContinue
    if (-not $id) { return $null }
    $p = Get-Process -Id ([int]$id) -ErrorAction SilentlyContinue
    if ($p -and $p.Path -and ($p.Path -like "$Venv*")) { return $p }
    return $null
}

function Test-Docker {
    $d = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $d) { Say "Docker was not found. Install Docker Desktop first: https://docs.docker.com/desktop/setup/install/windows-install/"; return $false }
    & docker info *> $null
    if ($LASTEXITCODE -ne 0) { Say "Docker is installed but not running. Start Docker Desktop and run this again."; return $false }
    return $true
}

function Get-WorkerScript {
    $here = Split-Path -Parent $ScriptFile
    $new = "$Worker.new"
    if ((Test-Path (Join-Path $here "phonos_local_worker.py")) -and ($here -ne $WH)) {
        Copy-Item (Join-Path $here "phonos_local_worker.py") $new -Force
    } elseif (Test-Path (Join-Path $here "..\..\phonos_local_worker.py")) {
        Copy-Item (Join-Path $here "..\..\phonos_local_worker.py") $new -Force
    } elseif ($Server) {
        Say "Downloading the worker from $Server"
        try { Invoke-WebRequest -UseBasicParsing -Uri "$Server/api/remote-workers/v1/script" -OutFile $new }
        catch { Say "Download from $Server failed: $($_.Exception.Message)"; return $false }
    } elseif (Test-Path $Worker) {
        return $true
    } else {
        Say "Where is Phonos? Run again with -Server http://<phonos-ip>:5041"; return $false
    }
    if (-not (Select-String -Path $new -Pattern "Phonos Local Remote Worker" -Quiet)) {
        Remove-Item $new -Force; Say "The downloaded file is not the Phonos worker."; return $false
    }
    Move-Item $new $Worker -Force
    if ($ScriptFile -and ($ScriptFile -ne (Join-Path $WH "phonos-worker.ps1"))) {
        Copy-Item $ScriptFile (Join-Path $WH "phonos-worker.ps1") -Force
    }
    return $true
}

function Invoke-PairOnly {
    $a = @($Worker, "--port", "$Port", "--name", $Name, "--state-dir", $WH, "--pair-only")
    if ($Server) { $a += @("--server", $Server) }
    $a += Tunnel-Args
    & $Py -u @a
    return ($LASTEXITCODE -eq 0)
}

# ------------------------------------------------------------------ Cloudflare Tunnel
function Test-TunnelSettings {
    if ($Tunnel -eq "named") {
        if (-not $TunnelHostname) { Fail "-Tunnel named needs -TunnelHostname (the public host routed to http://localhost:$($Port + 1))" }
        if (-not $TunnelToken) {
            $sec = Read-Host "Tunnel token (from the Cloudflare dashboard)" -AsSecureString
            $script:TunnelToken = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
            if (-not $script:TunnelToken) { Fail "No token given." }
        }
    }
}

function Get-Cloudflared {
    $local = Join-Path $WH "bin\cloudflared.exe"
    if (Test-Path $local) { return $true }
    if (Get-Command cloudflared -ErrorAction SilentlyContinue) { return $true }
    $arch = if ([Environment]::Is64BitOperatingSystem) { "amd64" } else { "386" }
    $url = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-$arch.exe"
    Confirm-Action "cloudflared is needed for the tunnel. Download the official Cloudflare release ($url) into $WH\bin?"
    New-Item -ItemType Directory -Force -Path (Join-Path $WH "bin") | Out-Null
    try { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile "$local.new"; Move-Item "$local.new" $local -Force }
    catch { Say "Downloading cloudflared failed: $($_.Exception.Message)"; return $false }
    & $local --version *> $null
    if ($LASTEXITCODE -ne 0) { Remove-Item $local -Force; Say "The downloaded cloudflared does not run on this machine."; return $false }
    Say ("Installed " + ((& $local --version 2>&1) | Select-Object -First 1))
    return $true
}

function Get-TunnelAddress {
    if ($Tunnel -eq "named") { return "https://$TunnelHostname" }
    if (-not (Test-Path $Log)) { return "" }
    $m = Select-String -Path $Log -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' -AllMatches | Select-Object -Last 1
    if ($m) { return $m.Matches[-1].Value }
    return ""
}

function Cmd-Tunnel {
    Require-Installed
    $was = [bool](Get-RunningProcess)
    switch ($Arg) {
        "on" {
            if ($Tunnel -eq "off") { $script:Tunnel = "quick" }
            Test-TunnelSettings
            if (-not (Get-Cloudflared)) { exit 1 }
            Say "Opening an internet link needs your confirmation (asked once by the worker)."
            if (-not (Invoke-PairOnly)) { Fail "The internet link was not confirmed; nothing changed." }
            Save-Conf
            Say "Tunnel: $Tunnel$(if ($Tunnel -eq 'named') { " ($TunnelHostname)" })."
            Say "Phonos must allow it too: Model Library -> Machines in your network -> 'Allow remote workers over the internet'."
            if ($was) { Cmd-Stop | Out-Null; Cmd-Start } else { Say "Start the worker with: phonos-worker.ps1 start" }
        }
        "off" {
            $script:Tunnel = "off"; $script:TunnelHostname = ""; $script:TunnelToken = ""; $script:NoLan = [switch]$false
            Remove-Item (Join-Path $WH "internet-consent.json") -ErrorAction SilentlyContinue
            Save-Conf
            Say "Tunnel off, the internet confirmation is withdrawn. The worker is reachable on your local network only."
            if ($was) { Cmd-Stop | Out-Null; Cmd-Start }
        }
        default {
            if ($Tunnel -eq "off") { Say "Tunnel: off (local network only)"; return }
            Say "Tunnel: $Tunnel$(if ($TunnelHostname) { " · $TunnelHostname" })$(if ($NoLan) { ' · not listening on the LAN' })"
            Say ("Internet link confirmed: " + $(if (Test-Path (Join-Path $WH "internet-consent.json")) { "yes" } else { "no (run: phonos-worker.ps1 tunnel on)" }))
            $addr = Get-TunnelAddress
            Say ("Address: " + $(if ($addr) { $addr } else { "not known yet" }))
        }
    }
}

function Require-Installed {
    if (-not ((Test-Path $Py) -and (Test-Path $Worker))) { Fail "Not set up yet. Run: phonos-worker.ps1 setup -Server http://<phonos-ip>:5041" }
}

# ------------------------------------------------------------------ commands
function Cmd-Setup {
    Say "== Phonos Local Remote Worker setup =="
    $py = Find-Python
    if (-not $py) { Fail "Python 3.9 or newer is needed. Install it from https://www.python.org/downloads/ (tick 'Add to PATH'), then run setup again." }
    $pyRest = @($py | Select-Object -Skip 1)
    Say ("Python: " + (& $py[0] @pyRest -c "import platform; print(platform.python_version())"))
    if (-not (Test-Docker)) { exit 1 }
    Say ("Docker: " + (& docker version --format "{{.Server.Version}}" 2>$null))
    New-Item -ItemType Directory -Force -Path $WH | Out-Null
    if (-not (Test-Path $Py)) {
        Say "Creating a private Python environment in $Venv"
        & $py[0] @pyRest -m venv $Venv
        if ($LASTEXITCODE -ne 0) { Fail "Could not create the Python environment." }
    }
    & $Py -m pip install --quiet --disable-pip-version-check --upgrade cryptography
    if ($LASTEXITCODE -ne 0) { Fail "Installing the 'cryptography' package failed (see the pip output above)." }
    if (-not (Get-WorkerScript)) { exit 1 }
    if ($Tunnel -ne "off") {
        Test-TunnelSettings
        if (-not (Get-Cloudflared)) { exit 1 }
    }

    if (Test-Paired) {
        Say "Already paired:"; & $Py $Worker --state-dir $WH --status
        if ($Tunnel -ne "off" -and -not (Invoke-PairOnly)) { Fail "The internet link was not confirmed." }
    } else {
        Say ""
        Say "Pairing: confirm the code in Phonos -> Server Settings -> Model Library -> Machines in your network."
        if (-not (Invoke-PairOnly)) { Fail "Pairing did not complete." }
    }
    try { $st = Get-Content (Join-Path $WH "state.json") -Raw | ConvertFrom-Json; if ($st.server_url) { $script:Server = $st.server_url } } catch { }
    Save-Conf
    Cmd-Start
    Say ""
    Say "Done. This machine is a deploy target in the Phonos Model Library."
    Say "Start it at logon:   powershell -ExecutionPolicy Bypass -File `"$WH\phonos-worker.ps1`" autostart on"
    Say "Status / logs:       ... phonos-worker.ps1 status | logs"
    Say "Phonos must be able to reach TCP port $Port on this machine: allow it in Windows Firewall if asked."
}

function Cmd-Start {
    Require-Installed
    if (Get-RunningProcess) { Say "Already running."; return }
    if (-not (Test-Paired)) {
        Say "Not paired yet; pairing first."
        if (-not (Invoke-PairOnly)) { Fail "Pairing did not complete." }
    }
    if ($Foreground) {
        $a = @($Worker, "--port", "$Port", "--name", $Name, "--state-dir", $WH)
        if ($Server) { $a += @("--server", $Server) }
        $a += Tunnel-Args
        & $Py -u @a
        return
    }
    $p = Start-Process -FilePath $Py -ArgumentList (Worker-Args -WithLog) -WindowStyle Hidden -PassThru
    Set-Content -Path $PidFile -Value $p.Id -Encoding ASCII
    Start-Sleep -Seconds 3
    if (Get-RunningProcess) {
        Say "Started in the background (pid $($p.Id), port $Port). Log: $Log"
    } else {
        Say "The worker exited right away. Last log lines:"
        if (Test-Path $Log) { Get-Content $Log -Tail 15 }
        Remove-Item $PidFile -ErrorAction SilentlyContinue
        exit 1
    }
}

function Cmd-Stop {
    $p = Get-RunningProcess
    if ($p) { Stop-Process -Id $p.Id -Force; Say "Stopped." } else { Say "Not running." }
    Remove-Item $PidFile -ErrorAction SilentlyContinue
}

function Cmd-Status {
    if (-not ((Test-Path $Py) -and (Test-Path $Worker))) { Say "Not set up. Run: phonos-worker.ps1 setup"; exit 1 }
    & $Py $Worker --state-dir $WH --status
    $paired = $LASTEXITCODE
    $p = Get-RunningProcess
    if ($p) { Say "Process: running (pid $($p.Id))" } else { Say "Process: not running" }
    $listen = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($listen) { Say "Port ${Port}: listening" }
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { Say "Autostart: on (scheduled task at logon)" } else { Say "Autostart: off" }
    if ($Tunnel -ne "off") {
        $addr = Get-TunnelAddress
        Say "Tunnel: $Tunnel · $(if ($addr) { $addr } else { 'address not known yet' })"
    } else { Say "Tunnel: off (local network only)" }
    Say "Data: $WH"
    exit $paired
}

function Cmd-Logs {
    if (-not (Test-Path $Log)) { Say "No log yet ($Log)."; return }
    if ($Follow) { Get-Content $Log -Tail 50 -Wait } else { Get-Content $Log -Tail 50 }
}

function Cmd-Autostart {
    Require-Installed
    if ($Arg -eq "on") {
        $self = Join-Path $WH "phonos-worker.ps1"
        $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$self`" start"
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
        Say "Autostart on: the worker starts when $env:USERNAME logs on (Docker Desktop must start too)."
    } elseif ($Arg -eq "off") {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        Say "Autostart off."
    } else { Fail "usage: phonos-worker.ps1 autostart on|off" }
}

function Cmd-Update {
    Require-Installed
    $was = [bool](Get-RunningProcess)
    & $Py -m pip install --quiet --disable-pip-version-check --upgrade cryptography
    if (-not (Get-WorkerScript)) { exit 1 }
    Say "Worker updated."
    if ($was) { Cmd-Stop | Out-Null; Cmd-Start }
}

function Confirm-Action($q) {
    if ($Yes) { return }
    $ans = Read-Host "$q [y/N]"
    if ($ans -notmatch '^(y|yes)$') { Say "Cancelled."; exit 1 }
}

function Cmd-Reset {
    Require-Installed
    Confirm-Action "Forget the pairing with Phonos on this machine?"
    Cmd-Stop | Out-Null
    Remove-Item (Join-Path $WH "state.json") -ErrorAction SilentlyContinue
    Say "Pairing forgotten. Remove the machine in Phonos (Model Library -> Machines) if it is still listed, then run setup again."
}

function Cmd-Uninstall {
    if ($PurgeModels) { Confirm-Action "Uninstall the worker AND delete every Phonos model container and its downloaded weights on this machine?" }
    else { Confirm-Action "Uninstall the worker (model containers and weights stay; add -PurgeModels to delete them)?" }
    Cmd-Stop | Out-Null
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    if ($PurgeModels -and (Get-Command docker -ErrorAction SilentlyContinue)) {
        $ids = & docker ps -aq --filter label=phonos.model
        if ($ids) { & docker rm -f @ids | Out-Null; Say "Removed model containers." }
        $vols = & docker volume ls -q | Where-Object { $_ -like "phonos-model-*" }
        if ($vols) { & docker volume rm @vols | Out-Null; Say "Removed model weights volumes." }
        $imgs = & docker images -q "phonos/model-*" | Sort-Object -Unique
        if ($imgs) { & docker rmi -f @imgs 2>$null | Out-Null; Say "Removed model images." }
    }
    Remove-Item $WH -Recurse -Force -ErrorAction SilentlyContinue
    Say "Uninstalled. Remove the machine in Phonos (Model Library -> Machines) as well."
}

switch ($Command.ToLower()) {
    { $_ -in "setup", "install" } { Cmd-Setup; break }
    "start" { Cmd-Start; break }
    "stop" { Cmd-Stop; break }
    "restart" { Cmd-Stop | Out-Null; Cmd-Start; break }
    "status" { Cmd-Status; break }
    { $_ -in "logs", "log" } { Cmd-Logs; break }
    "autostart" { Cmd-Autostart; break }
    "update" { Cmd-Update; break }
    "tunnel" { Cmd-Tunnel; break }
    "reset" { Cmd-Reset; break }
    "uninstall" { Cmd-Uninstall; break }
    default { (Get-Content $ScriptFile -TotalCount 17 | Select-Object -Skip 1) -join "`n" | Write-Host }
}
