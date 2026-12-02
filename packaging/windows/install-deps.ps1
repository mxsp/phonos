# Phonos Windows Dependency Helper (Python 3.12+, Docker Desktop & Redis)
# Uses Microsoft's official winget package manager (avoids unsigned %TEMP% EXE downloads).

param(
    [switch]$InstallPython,
    [switch]$InstallDocker,
    [switch]$InstallRedis
)

$ErrorActionPreference = "Continue"
$LogDir = Join-Path $env:LOCALAPPDATA "Phonos\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "install-deps.log"

function Write-Log([string]$Message) {
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    "$ts  $Message" | Out-File -FilePath $LogFile -Append -Encoding utf8
    Write-Host $Message
}

function Refresh-ProcessPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machinePath;$userPath"
}

function Test-Python311Plus {
    foreach ($candidate in @("python", "python3", "py")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        try {
            $argsList = if ($candidate -eq "py") { @("-3", "--version") } else { @("--version") }
            $out = & $cmd.Source @argsList 2>&1 | Out-String
            if ($out -match "Python\s+(\d+)\.(\d+)") {
                $maj = [int]$Matches[1]; $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                    Write-Log "Python already installed: $($out.Trim())"
                    return $true
                }
            }
        } catch {}
    }
    return $false
}

function Test-DockerInstalled {
    if (Get-Command docker -ErrorAction SilentlyContinue) { return $true }
    if (Test-Path "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe") { return $true }
    return $false
}

function Test-RedisInstalled {
    if (Get-Command redis-server -ErrorAction SilentlyContinue) { return $true }
    if (Get-Command memurai -ErrorAction SilentlyContinue) { return $true }
    if (Test-Path "$env:ProgramFiles\Memurai\memurai.exe") { return $true }
    return $false
}

# Something (Memurai, Redis, or the phonos-redis container) already serves port 6379.
function Test-RedisPortListening {
    try {
        $conn = Get-NetTCPConnection -LocalPort 6379 -State Listen -ErrorAction SilentlyContinue
        if ($conn) { return $true }
    } catch {}
    return $false
}

function Test-DockerRunning {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return $false }
    try {
        & docker info *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

# winget exit codes that mean "nothing left to do" rather than a failure:
# 0x8A15002B no applicable upgrade, 0x8A150061 already installed, 0x8A150109 reboot required to finish.
function Test-WingetSuccess([int]$Code) {
    if ($Code -eq 0) { return $true }
    $hex = ('0x{0:X8}' -f $Code)
    return (@('0x8A15002B', '0x8A150061', '0x8A150109') -contains $hex)
}

$script:WingetExitCode = 0
function Invoke-WingetInstall([string]$Id, [string[]]$ExtraArgs = @()) {
    & $Winget.Source install --id $Id -e --silent --accept-package-agreements --accept-source-agreements @ExtraArgs | Out-Null
    $script:WingetExitCode = $LASTEXITCODE
    if (('0x{0:X8}' -f $script:WingetExitCode) -eq '0x8A150109') {
        Write-Log "$Id installed; a reboot is required to finish the installation."
    }
    return (Test-WingetSuccess $script:WingetExitCode)
}

function Start-PhonosRedisContainer {
    $existing = & docker ps -a --filter "name=^/phonos-redis$" --format "{{.Names}}" 2>$null
    if ($existing) {
        $running = & docker ps --filter "name=^/phonos-redis$" --format "{{.Names}}" 2>$null
        if ($running) {
            Write-Log "Redis container phonos-redis is already running."
            return $true
        }
        Write-Log "Starting existing Redis container phonos-redis..."
        & docker start phonos-redis 2>&1 | Out-Null
    } else {
        Write-Log "Starting local Redis container (phonos-redis on 127.0.0.1:6379)..."
        & docker run -d --name phonos-redis --restart unless-stopped -p 127.0.0.1:6379:6379 redis:7-alpine 2>&1 | Out-Null
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Log "Could not start the phonos-redis container (exit $LASTEXITCODE; is port 6379 already in use?)."
        return $false
    }
    return $true
}

# Start an installed-but-stopped Memurai/Redis Windows service. Returns $true when one is running.
function Start-RedisService {
    foreach ($svcName in @("Memurai", "Redis")) {
        $svc = Get-Service -Name $svcName -ErrorAction SilentlyContinue
        if (-not $svc) { continue }
        if ($svc.Status -ne "Running") {
            try {
                Start-Service -Name $svcName -ErrorAction Stop
                Write-Log "Started the $svcName service."
            } catch {
                Write-Log "Could not start the $svcName service (administrator rights needed?): $($_.Exception.Message)"
            }
            $svc.Refresh()
        }
        return ($svc.Status -eq "Running")
    }
    return $false
}

$Winget = Get-Command winget -ErrorAction SilentlyContinue

if ($InstallPython -and -not (Test-Python311Plus)) {
    if ($Winget) {
        Write-Log "Installing Python 3.12 via winget..."
        if (-not (Invoke-WingetInstall "Python.Python.3.12" @("--scope", "user"))) {
            [void](Invoke-WingetInstall "Python.Python.3.12")
        }
        Refresh-ProcessPath
    } else {
        Write-Log "winget not found. Please install Python 3.12+ from https://www.python.org/downloads/windows/"
    }
}

if ($InstallDocker -and -not (Test-DockerInstalled)) {
    if ($Winget) {
        Write-Log "Installing Docker Desktop via winget (an administrator/UAC prompt may appear)..."
        if (Invoke-WingetInstall "Docker.DockerDesktop") {
            Refresh-ProcessPath
            Write-Log "Docker Desktop installed. Launch it once from the Start menu and accept its terms; sign out and back in if 'docker' reports access denied (docker-users group)."
        } else {
            Write-Log "Docker Desktop install via winget failed (exit $script:WingetExitCode). Install it from https://www.docker.com/products/docker-desktop/"
        }
    } else {
        Write-Log "winget not found. Please install Docker Desktop from https://www.docker.com/products/docker-desktop/"
    }
}

if ($InstallRedis) {
    $RedisDone = $false
    if (Test-RedisPortListening) {
        # Covers re-runs after the container fallback, so Memurai is not installed on top of it.
        Write-Log "A Redis-compatible server is already listening on port 6379; nothing to install."
        $RedisDone = $true
    }
    if (-not $RedisDone -and (Test-DockerRunning)) {
        # Preferred: a real Redis in Docker (Memurai Developer is licensed for development only).
        $RedisDone = Start-PhonosRedisContainer
    }
    if (-not $RedisDone -and (Test-RedisInstalled)) {
        $RedisDone = Start-RedisService
        if (-not $RedisDone) {
            Write-Log "Redis/Memurai is installed but not running; start its service (or reboot) so Phonos can use it."
            $RedisDone = $true  # installed: do not reinstall
        }
    }
    if (-not $RedisDone -and $Winget) {
        Write-Log "Installing Redis-compatible service (Memurai Developer) via winget (an administrator/UAC prompt may appear)..."
        if (Invoke-WingetInstall "Memurai.MemuraiDeveloper") {
            Refresh-ProcessPath
            $RedisDone = $true
            Write-Log "Note: Memurai Developer is for development/testing and must be restarted periodically. For a production lab, start Docker Desktop and re-run setup to use a redis:7 container instead."
        } else {
            Write-Log "Memurai install via winget failed (exit $script:WingetExitCode)."
        }
    }
    if (-not $RedisDone) {
        Write-Log "Redis not available. Start Docker Desktop and re-run setup to create a local Redis container; Phonos will use its in-memory fallback meanwhile."
    }
}

exit 0
