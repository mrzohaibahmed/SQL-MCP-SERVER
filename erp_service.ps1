<#
.SYNOPSIS
    Run the MCP server permanently on an office Windows PC (the Oracle ERP and, in
    multi-database mode, the other databases in .env).

.DESCRIPTION
    install    (as Administrator) Check .env, create MCP_AUTH_TOKEN if missing, test every
               database connection, then register a Windows scheduled task that starts
               "server.py --http" on 127.0.0.1:<Port> at every boot (also when nobody is
               logged on) and restarts it 10 seconds after it stops. Starts it and checks /health.
    uninstall  (as Administrator) Stop the server and remove the scheduled task.
    start      Start the scheduled task.
    stop       Stop the scheduled task and the server process.
    restart    stop + start (use after editing .env).
    status     Task state, health check and the last log lines.
    token      Print MCP_AUTH_TOKEN (to paste into claude.ai).
    run        Internal: what the scheduled task runs. Do not call it yourself.

    The server only listens on 127.0.0.1: nothing on the network can reach it directly.
    Cloudflare Tunnel (installed separately, see ORACLE_ERP_SETUP.md) publishes it as
    https://<your-hostname>/mcp.

    Settings: .env next to this script (DATABASE_URL, MCP_AUTH_TOKEN, ORACLE_SCHEMA, ...).
    Logs:     logs\erp-server.log (current run), logs\erp-server.old.log (previous run),
              logs\erp-service.log (one line per automatic restart).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 install
    powershell -ExecutionPolicy Bypass -File .\erp_service.ps1 status
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('install', 'uninstall', 'start', 'stop', 'restart', 'status', 'token', 'run')]
    [string]$Command = 'status',
    [int]$Port = 8000,
    [string]$TaskName = 'SQL MCP - Oracle ERP'
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Root      = $PSScriptRoot
$LogDir    = Join-Path $Root 'logs'
$EnvFile   = Join-Path $Root '.env'
$ServerLog = Join-Path $LogDir 'erp-server.log'
$OldLog    = Join-Path $LogDir 'erp-server.old.log'
$OutLog    = Join-Path $LogDir 'erp-server.out.log'
$PidFile   = Join-Path $LogDir 'erp-server.pid'
$RunLog    = Join-Path $LogDir 'erp-service.log'
$Health    = "http://127.0.0.1:$Port/health"
$Utf8NoBom = New-Object System.Text.UTF8Encoding $false

# ---------------------------------------------------------------- helpers

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text)   { Write-Host "    OK  $Text" -ForegroundColor Green }
function Write-Bad([string]$Text)  { Write-Host "    !!  $Text" -ForegroundColor Red }

function Get-Python {
    $py = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $py) { return $py }
    throw ("The virtual environment is missing ($py). Create it first: " +
           "py -3.12 -m venv .venv; .\.venv\Scripts\python -m pip install -r requirements.txt")
}

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Assert-Admin {
    if (-not (Test-Admin)) {
        throw "Run this from PowerShell opened with 'Run as administrator'."
    }
}

function Read-DotEnv {
    # Minimal .env reader: KEY=VALUE lines, optional quotes, # comments.
    $values = @{}
    if (-not (Test-Path -LiteralPath $EnvFile)) { return $values }
    foreach ($line in [System.IO.File]::ReadAllLines($EnvFile)) {
        $t = $line.Trim()
        if ($t.Length -gt 0 -and [int]$t[0] -eq 0xFEFF) { $t = $t.Substring(1) }
        if ($t -eq '' -or $t.StartsWith('#')) { continue }
        if ($t.StartsWith('export ')) { $t = $t.Substring(7).Trim() }
        $eq = $t.IndexOf('=')
        if ($eq -lt 1) { continue }
        $key = $t.Substring(0, $eq).Trim()
        $val = $t.Substring($eq + 1).Trim()
        if ($val.Length -ge 2 -and (($val[0] -eq '"' -and $val[-1] -eq '"') -or
                                    ($val[0] -eq "'" -and $val[-1] -eq "'"))) {
            $val = $val.Substring(1, $val.Length - 2)
        } elseif ($val.StartsWith('#')) {
            $val = ''
        } else {
            $hash = $val.IndexOf(' #')
            if ($hash -ge 0) { $val = $val.Substring(0, $hash).TrimEnd() }
        }
        $values[$key] = $val
    }
    return $values
}

function Set-DotEnvValue([string]$Name, [string]$Value) {
    $lines = New-Object System.Collections.Generic.List[string]
    if (Test-Path -LiteralPath $EnvFile) {
        $lines.AddRange([string[]][System.IO.File]::ReadAllLines($EnvFile))
    }
    $pattern = '^\s*(export\s+)?' + [regex]::Escape($Name) + '\s*='
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match $pattern) { $lines[$i] = "$Name=$Value"; $found = $true }
    }
    if (-not $found) { $lines.Add("$Name=$Value") }
    [System.IO.File]::WriteAllText($EnvFile, (($lines -join "`r`n") + "`r`n"), $Utf8NoBom)
}

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri $Health -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200 -and $r.Content -match '"ok"')
    } catch { return $false }
}

function Wait-Health([int]$Seconds = 40) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Health) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

function Read-SharedText([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    $fs = [System.IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite')
    try { return (New-Object System.IO.StreamReader($fs)).ReadToEnd() } finally { $fs.Dispose() }
}

function Show-Tail([string]$Path, [int]$Lines = 15) {
    Write-Host "---- last $Lines lines of $Path" -ForegroundColor DarkGray
    $text = Read-SharedText $Path
    if (-not $text) { Write-Host '    (empty or missing)'; return }
    $text -split "`r?`n" | Where-Object { $_ -ne '' } | Select-Object -Last $Lines |
        ForEach-Object { Write-Host "    $_" }
}

function Get-Task {
    return Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
}

function Stop-ServerProcess {
    # The task runs this script, which runs python: stop python too.
    if (-not (Test-Path -LiteralPath $PidFile)) { return }
    $procId = (Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($procId -match '^\d+$') {
        $proc = Get-Process -Id ([int]$procId) -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -like 'python*') {
            # /T: also the real interpreter that the venv's python.exe launcher starts
            & taskkill.exe /PID $proc.Id /T /F 2>&1 | Out-Null
        }
    }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
}

# ---------------------------------------------------------------- commands

function Invoke-Run {
    # Executed by the scheduled task (as SYSTEM). Runs the server and starts it again
    # 10 seconds after it stops for any reason, until the task itself is stopped.
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
    $py = Get-Python
    $env:HOST = '127.0.0.1'          # never reachable from the network directly
    $env:PORT = "$Port"
    while ($true) {
        if (Test-Path -LiteralPath $ServerLog) {
            Move-Item -LiteralPath $ServerLog -Destination $OldLog -Force   # keep one old log
        }
        $proc = Start-Process -FilePath $py -ArgumentList @('server.py', '--http') `
            -WorkingDirectory $Root -NoNewWindow -PassThru `
            -RedirectStandardError $ServerLog -RedirectStandardOutput $OutLog
        $null = $proc.Handle          # without this, ExitCode stays empty after exit
        [System.IO.File]::WriteAllText($PidFile, "$($proc.Id)", $Utf8NoBom)
        $proc.WaitForExit()
        Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
        $line = "$(Get-Date -Format s) server stopped (exit code $($proc.ExitCode)); restarting in 10 s"
        Add-Content -LiteralPath $RunLog -Value $line -Encoding UTF8
        Start-Sleep -Seconds 10
    }
}

function Invoke-Install {
    Assert-Admin
    $py = Get-Python

    Write-Step 'Checking .env'
    if (-not (Test-Path -LiteralPath $EnvFile)) {
        throw "No .env file in $Root. Copy .env.example to .env and set DATABASE_URL first."
    }
    $dotenv = Read-DotEnv
    $dbKeys = @($dotenv.Keys | Where-Object { $_ -match '^DB_[A-Za-z0-9_]+_URL$' -and $dotenv[$_] } | Sort-Object)
    if ($dbKeys.Count -gt 0) {
        foreach ($k in $dbKeys) {
            $kind = $dotenv[$k].Split(':')[0]
            Write-Ok "$k is set ($kind)"
        }
    } elseif ($dotenv['DATABASE_URL']) {
        Write-Ok "DATABASE_URL is set ($($dotenv['DATABASE_URL'].Split(':')[0]))"
    } else {
        throw 'No database in .env: set DB_<NAME>_URL lines (or DATABASE_URL for one database).'
    }
    $token = $dotenv['MCP_AUTH_TOKEN']
    if (-not $token -or $token.Length -lt 32) {
        $token = (& $py (Join-Path $Root 'generate_token.py') | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or $token.Length -lt 32) { throw 'generate_token.py failed.' }
        Set-DotEnvValue 'MCP_AUTH_TOKEN' $token
        Write-Ok 'Created a new MCP_AUTH_TOKEN in .env'
    } else { Write-Ok 'MCP_AUTH_TOKEN is set' }

    Write-Step 'Testing the database connections (smoke_test.py)'
    $smoke = & $py (Join-Path $Root 'smoke_test.py') 2>&1 | ForEach-Object { "$_" }
    if ($LASTEXITCODE -ne 0) {
        $smoke | Select-Object -Last 25 | ForEach-Object { Write-Host "    $_" }
        throw 'A database connection test failed (details above). Fix .env and run install again.'
    }
    Write-Ok 'Connected to every database'

    Write-Step "Registering the scheduled task '$TaskName'"
    $existing = Get-Task
    if ($existing) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Stop-ServerProcess
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $script = Join-Path $Root 'erp_service.ps1'
    $arguments = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`" run -Port $Port"
    $action    = New-ScheduledTaskAction -Execute $ps -Argument $arguments -WorkingDirectory $Root
    $trigger   = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
        -Principal $principal -Settings $settings `
        -Description "Read-only MCP server for the Oracle ERP on 127.0.0.1:$Port ($Root)" | Out-Null
    Write-Ok 'Starts at every boot, restarts after a failure'

    Write-Step 'Starting'
    Start-ScheduledTask -TaskName $TaskName
    if (Wait-Health) { Write-Ok "Running: $Health" }
    else {
        Write-Bad 'The server did not answer /health within 40 seconds.'
        Show-Tail $ServerLog
        return
    }

    Write-Host ''
    Write-Host 'Done. Next (see ORACLE_ERP_SETUP.md):' -ForegroundColor Green
    Write-Host "  1. In Cloudflare, point your tunnel's public hostname to  http://localhost:$Port"
    Write-Host '  2. In claude.ai add the connector  https://<your-hostname>/mcp'
    Write-Host '     with the token printed by:  .\erp_service.ps1 token'
}

function Invoke-Uninstall {
    Assert-Admin
    if (Get-Task) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Stop-ServerProcess
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Ok "Removed the scheduled task '$TaskName'"
    } else { Write-Ok "No scheduled task '$TaskName' to remove" }
}

function Invoke-Start {
    if (-not (Get-Task)) { throw "Not installed. Run: .\erp_service.ps1 install (as administrator)" }
    Start-ScheduledTask -TaskName $TaskName
    if (Wait-Health) { Write-Ok "Running: $Health" }
    else { Write-Bad 'Not answering yet.'; Show-Tail $ServerLog }
}

function Invoke-Stop {
    if (-not (Get-Task)) { throw "Not installed." }
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Stop-ServerProcess
    Write-Ok 'Stopped (it starts again at the next boot)'
}

function Invoke-Status {
    $task = Get-Task
    if (-not $task) { Write-Bad "Not installed (no scheduled task '$TaskName')." }
    else {
        $info = Get-ScheduledTaskInfo -TaskName $TaskName
        Write-Host "Task:        $TaskName ($($task.State))"
        Write-Host "Last start:  $($info.LastRunTime)   last result: $($info.LastTaskResult)"
    }
    if (Test-Health) { Write-Ok "Health check $Health answers ok" }
    else { Write-Bad "Health check $Health does not answer" }
    $cf = Get-Service -Name 'cloudflared' -ErrorAction SilentlyContinue
    if ($cf) { Write-Host "Cloudflare:  cloudflared service is $($cf.Status)" }
    else { Write-Host 'Cloudflare:  cloudflared service not installed (see ORACLE_ERP_SETUP.md, step 6)' }
    Show-Tail $ServerLog
}

function Invoke-Token {
    $token = (Read-DotEnv)['MCP_AUTH_TOKEN']
    if (-not $token) { throw 'MCP_AUTH_TOKEN is not set in .env (run install first).' }
    Write-Host $token
}

switch ($Command) {
    'install'   { Invoke-Install }
    'uninstall' { Invoke-Uninstall }
    'start'     { Invoke-Start }
    'stop'      { Invoke-Stop }
    'restart'   { Invoke-Stop; Invoke-Start }
    'status'    { Invoke-Status }
    'token'     { Invoke-Token }
    'run'       { Invoke-Run }
}
