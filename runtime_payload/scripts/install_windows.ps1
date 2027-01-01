param(
    [string]$HubUrl = $env:RELAY_HUB_URL,
    [string]$HubToken = $env:RELAY_HUB_TOKEN,
    [string]$MachineName = $env:COMPUTERNAME,
    [string]$PublicUrl = $env:PUBLIC_TUNNEL_URL,
    [int]$Port = 8765,
    [string]$BindHost = "127.0.0.1",
    [bool]$OpenBrowser = $true
)

$ErrorActionPreference = "Stop"

$RootDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$StateDir = Join-Path $env:USERPROFILE ".agent-command"
$RuntimeDir = Join-Path $StateDir "runtime"
$GatewayDir = Join-Path $RuntimeDir "gateway"
$ScriptsDir = Join-Path $RuntimeDir "scripts"
$VenvDir = Join-Path $GatewayDir ".venv"
$DefaultsFile = Join-Path $RootDir "hub.defaults.env"
$VersionFile = Join-Path $RootDir "VERSION"
$PkgVersion = if (Test-Path $VersionFile) { (Get-Content $VersionFile -Raw).Trim() } else { "1.2.0" }

Write-Host "=== Agent Command 1-Click Installer v$PkgVersion (Windows) ==="
New-Item -ItemType Directory -Force -Path $StateDir, $RuntimeDir, $GatewayDir, $ScriptsDir | Out-Null

# Sync gateway & scripts into fixed runtime folder (%USERPROFILE%\.agent-command\runtime) so Downloads cleanup never breaks service
Write-Host "Copying Gateway v$PkgVersion into $RuntimeDir..."
& robocopy (Join-Path $RootDir "gateway") $GatewayDir /MIR /XD ".venv" "__pycache__" ".pytest_cache" | Out-Null
if ($LASTEXITCODE -gt 7) { throw "Failed copying gateway files (robocopy exit $LASTEXITCODE)." }
& robocopy (Join-Path $RootDir "scripts") $ScriptsDir /MIR /XD "__pycache__" | Out-Null
if ($LASTEXITCODE -gt 7) { throw "Failed copying script files (robocopy exit $LASTEXITCODE)." }
if (Test-Path $VersionFile) { Copy-Item $VersionFile (Join-Path $RuntimeDir "VERSION") -Force }

# Load bundled defaults (hub.defaults.env) when explicit args are omitted
if (Test-Path $DefaultsFile) {
    foreach ($rawLine in Get-Content $DefaultsFile -Encoding UTF8) {
        $line = $rawLine.TrimStart([char]0xFEFF)
        if ($line -match '^\s*([^#=]+?)=(.*)$') {
            $k = $matches[1].Trim()
            $v = $matches[2].Trim()
            if ($k -eq "RELAY_HUB_URL" -and [string]::IsNullOrWhiteSpace($HubUrl)) { $HubUrl = $v }
            if ($k -eq "RELAY_HUB_TOKEN" -and [string]::IsNullOrWhiteSpace($HubToken)) { $HubToken = $v }
        }
    }
}

function Test-PythonVersion($exePath) {
    if (-not $exePath) { return $false }
    try {
        & $exePath -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Find-Python311 {
    $candidates = @("py", "python", "python3")
    foreach ($cmd in $candidates) {
        $found = Get-Command $cmd -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
        if ($found -and (Test-PythonVersion $found)) { return $found }
    }
    $localPys = Get-ChildItem -Path "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending
    foreach ($p in $localPys) {
        if (Test-PythonVersion $p.FullName) { return $p.FullName }
    }
    return $null
}

$PythonExe = Find-Python311
if (-not $PythonExe) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Installing Python 3.11 via winget..."
        winget install -e --id Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
        $PythonExe = Find-Python311
    }
}
if (-not $PythonExe) {
    throw "Python 3.10+ not found. Please install Python 3.11+ (with Add to PATH) from https://www.python.org/downloads/windows/"
}

$TaskName = "AgentCommandGateway"
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}
# Stop ALL prior gateway processes (both port listeners and orphaned uvicorn background processes from older ZIP folders)
Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | ForEach-Object {
    Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='cmd.exe'" -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -match "agent_gateway\.app:app" -or $_.CommandLine -match "run_gateway\.cmd" -or $_.CommandLine -match "gateway_watchdog\.pyw"
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Milliseconds 900

Write-Host "Setting up Python virtual environment at $VenvDir..."
if (-not (Test-Path (Join-Path $VenvDir "Scripts\python.exe"))) {
    & $PythonExe -m venv $VenvDir
}
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"

& $VenvPy -m pip install --upgrade pip -q
if ($LASTEXITCODE -ne 0) {
    Write-Host "[WARN] pip upgrade skipped (continuing with existing pip)..."
}
& $VenvPy -m pip install -r (Join-Path $GatewayDir "requirements.txt") -q
if ($LASTEXITCODE -ne 0) {
    throw "pip install requirements failed (exit code $LASTEXITCODE)."
}

$EnvFile = Join-Path $StateDir "gateway.env"
$envMap = @{}
if (Test-Path $EnvFile) {
    foreach ($rawLine in Get-Content $EnvFile -Encoding UTF8) {
        $line = $rawLine.TrimStart([char]0xFEFF)
        if ($line -match '^\s*([^#=]+?)=(.*)$') {
            $k = $matches[1].TrimStart([char]0xFEFF).Trim()
            $v = $matches[2].Trim()
            if ($k) { $envMap[$k] = $v }
        }
    }
}
if ($PublicUrl) { $envMap["PUBLIC_TUNNEL_URL"] = $PublicUrl.TrimEnd('/') }
$useExplicitToken = (-not [string]::IsNullOrWhiteSpace($HubToken)) -and [string]::IsNullOrWhiteSpace($env:HUB_USERNAME)
if ($HubUrl) {
    $cleanHub = $HubUrl.TrimEnd('/')
    if ($envMap["PUBLIC_TUNNEL_URL"] -ne $cleanHub) {
        $envMap["RELAY_HUB_URL"] = $cleanHub
        if ($MachineName) { $envMap["RELAY_MACHINE_NAME"] = $MachineName }
        if ($useExplicitToken) {
            $envMap["RELAY_HUB_TOKEN"] = $HubToken
            if ($env:GATEWAY_API_TOKEN) {
                $envMap["GATEWAY_API_TOKEN"] = $env:GATEWAY_API_TOKEN.Trim()
            } else {
                $envMap["GATEWAY_API_TOKEN"] = $HubToken
            }
        }
    }
}
if ($envMap.Count -gt 0) {
    $outLines = [string[]]@($envMap.GetEnumerator() | Sort-Object Name | ForEach-Object { "$($_.Key)=$($_.Value)" })
    $utf8NoBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllLines($EnvFile, $outLines, $utf8NoBom)
}

# Interactive User Login & per-user Device Enrollment (binds this Windows PC to the logged-in user)
$EnrollScript = Join-Path $ScriptsDir "enroll_device.py"
if ((-not $useExplicitToken) -and (Test-Path $EnrollScript)) {
    $enrollHub = if ($HubUrl) { $HubUrl.TrimEnd('/') } else { "https://agent.hoangquoc.click" }
    $enrollArgs = @($EnrollScript, "--hub-url", $enrollHub)
    if (-not [string]::IsNullOrWhiteSpace($MachineName)) {
        $enrollArgs += @("--machine-name", $MachineName)
    }
    & $VenvPy @enrollArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Dang nhap / gan thiet bi vao tai khoan that bai (exit code $LASTEXITCODE)."
    }
}

# Pre-generate RELAY_MACHINE_ID & pairing QR BEFORE starting background service so there is zero race condition
$QrScript = Join-Path $ScriptsDir "print_pairing_qr.py"
$preQrArgs = @($QrScript)
if (-not [string]::IsNullOrWhiteSpace($PublicUrl)) {
    $preQrArgs += @("--url", $PublicUrl)
}
if (-not [string]::IsNullOrWhiteSpace($MachineName)) {
    $preQrArgs += @("--name", $MachineName)
}
& $VenvPy @preQrArgs

$utf8NoBom = New-Object System.Text.UTF8Encoding $false
$LogFile = Join-Path $StateDir "gateway.log"
$RunnerCmd = Join-Path $StateDir "run_gateway.cmd"
$WatchdogSrc = Join-Path $ScriptsDir "gateway_watchdog.pyw"
$WatchdogDst = Join-Path $StateDir "gateway_watchdog.pyw"
Copy-Item $WatchdogSrc $WatchdogDst -Force

$VenvPyw = Join-Path $VenvDir "Scripts\pythonw.exe"
if (-not (Test-Path $VenvPyw)) {
    $VenvPyw = $VenvPy
}

# Convenience launcher (also completely hidden if double-clicked manually)
$runnerBody = @(
    "@echo off",
    "start `"`" `"$VenvPyw`" `"$WatchdogDst`""
)
[System.IO.File]::WriteAllLines($RunnerCmd, $runnerBody, $utf8NoBom)

$taskStarted = $false
try {
    # Run via pythonw.exe (GUI subsystem) + CREATE_NO_WINDOW -> ZERO black CMD window EVER appears!
    $Action = New-ScheduledTaskAction -Execute $VenvPyw -Argument "`"$WatchdogDst`"" -WorkingDirectory $GatewayDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Highest
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    $taskStarted = $true
    Write-Host "[OK] Scheduled Task '$TaskName' registered in SILENT + RunLevel Highest mode (pythonw.exe, no CMD window)."
} catch {
    Write-Host "[WARN] Cannot register Scheduled Task (non-admin?); launching invisible pythonw daemon & Startup shortcut..."
    $startupDir = [Environment]::GetFolderPath("Startup")
    if ($startupDir) {
        $startupVbs = Join-Path $startupDir "AgentCommandGateway.vbs"
        $vbsLine = "CreateObject(`"WScript.Shell`").Run `"`"`"$VenvPyw`"`" `"`"$WatchdogDst`"`"`", 0, False"
        [System.IO.File]::WriteAllLines($startupVbs, @($vbsLine), $utf8NoBom)
        $oldBat = Join-Path $startupDir "AgentCommandGateway.bat"
        if (Test-Path $oldBat) { Remove-Item $oldBat -Force -ErrorAction SilentlyContinue }
    }
    Start-Process -FilePath $VenvPyw -ArgumentList "`"$WatchdogDst`"" -WorkingDirectory $GatewayDir -WindowStyle Hidden
    $taskStarted = $true
}

# Wait up to 10s for local /health to come online
$healthy = $false
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 2
        if ($resp.StatusCode -eq 200) {
            $healthy = $true
            break
        }
    } catch {}
}

if ($healthy) {
    try {
        $healthData = $resp.Content | ConvertFrom-Json
        $liveVer = $healthData.version
        Write-Host "[OK] Gateway v$liveVer dang chay on dinh tai http://127.0.0.1:$Port"
    } catch {
        Write-Host "[OK] Gateway v$PkgVersion dang chay on dinh tai http://127.0.0.1:$Port"
    }
} else {
    Write-Host "[WARN] Gateway chua phan hoi /health sau 10s. Xem log tai: $LogFile"
}
if ($HubUrl) {
    Write-Host "[Hub] Connected outbound to Hub Relay: $HubUrl (no Cloudflare Tunnel needed on Windows!)"
}

# Best-effort Freefall Voice + Screen MCP runtime setup (isolated venv, non-blocking)
$FreefallSetup = Join-Path $ScriptsDir "setup_freefall.py"
if (Test-Path $FreefallSetup) {
    Write-Host "Setting up Freefall MCP runtime (Windows)..."
    try {
        & $VenvPy $FreefallSetup
    } catch {
        Write-Host "[WARN] Freefall setup skipped: $($_.Exception.Message)"
    }
}

if ($OpenBrowser) {
    $QrHtml = Join-Path $StateDir "pairing_qr.html"
    if (Test-Path $QrHtml) {
        Start-Process $QrHtml
    }
}
