<#
.SYNOPSIS
    Expose the MCP server to claude.ai through a Cloudflare quick tunnel (testing only).

.DESCRIPTION
    start   Smoke-test the database, start server.py --http on 127.0.0.1:8000, start a
            Cloudflare quick tunnel (https://<random>.trycloudflare.com), check the public
            URL end to end and print what to enter in claude.ai.
    stop    Stop the server and the tunnel started by "start".
    status  Show whether both are running, the public URL and the last log lines.

    Settings come from .env next to this script (DATABASE_URL, MCP_AUTH_TOKEN);
    environment variables take precedence. If MCP_AUTH_TOKEN is missing or shorter than
    32 characters, a new token is generated and saved to .env.

    Logs:  logs\server.log  logs\tunnel.log   State: logs\tunnel_state.json
    The token is printed only at the end of "start"; it is never written to a log.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 start
    powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 status
    powershell -ExecutionPolicy Bypass -File .\tunnel.ps1 stop
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'stop', 'status')]
    [string]$Command = 'status'
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # no progress bars from Invoke-WebRequest

$Root       = $PSScriptRoot
$LogDir     = Join-Path $Root 'logs'
$EnvFile    = Join-Path $Root '.env'
$StateFile  = Join-Path $LogDir 'tunnel_state.json'
$ServerLog  = Join-Path $LogDir 'server.log'
$ServerOut  = Join-Path $LogDir 'server.out.log'
$TunnelLog  = Join-Path $LogDir 'tunnel.log'
$TunnelOut  = Join-Path $LogDir 'tunnel.out.log'
$BindHost   = '127.0.0.1'
$Port       = 8000
$LocalBase  = "http://${BindHost}:$Port"
$Utf8NoBom  = New-Object System.Text.UTF8Encoding $false

# ---------------------------------------------------------------- helpers

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text)   { Write-Host "    OK  $Text" -ForegroundColor Green }
function Write-Bad([string]$Text)  { Write-Host "    !!  $Text" -ForegroundColor Red }

function Get-Python {
    $py = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $py) { return $py }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "Python not found. Create the virtual environment first (see README, section 2)."
}

function Get-Cloudflared {
    $cmd = Get-Command cloudflared -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $local = Join-Path $Root 'tools\cloudflared.exe'
    if (Test-Path -LiteralPath $local) { return $local }
    throw ("cloudflared not found. Download cloudflared-windows-amd64.exe from " +
           "https://github.com/cloudflare/cloudflared/releases/latest and save it as " +
           "tools\cloudflared.exe in this folder.")
}

function Read-DotEnv {
    # Minimal .env reader: KEY=VALUE lines, optional "export ", quotes, # comments.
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
            $val = ''                       # KEY=   # comment  -> empty
        } else {
            $hash = $val.IndexOf(' #')
            if ($hash -ge 0) { $val = $val.Substring(0, $hash).TrimEnd() }
        }
        $values[$key] = $val
    }
    return $values
}

function Get-Setting([hashtable]$DotEnv, [string]$Name) {
    $fromEnv = [Environment]::GetEnvironmentVariable($Name)
    if ($fromEnv -and $fromEnv.Trim()) { return $fromEnv.Trim() }
    if ($DotEnv.ContainsKey($Name) -and $DotEnv[$Name].Trim()) { return $DotEnv[$Name].Trim() }
    return $null
}

function Set-DotEnvValue([string]$Name, [string]$Value) {
    # Replace the NAME=... line in .env, or append one (UTF-8 without BOM).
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

function Read-SharedText([string]$Path) {
    # Read a log that another process still has open for writing.
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    $fs = [System.IO.File]::Open($Path, 'Open', 'Read', 'ReadWrite')
    try {
        $reader = New-Object System.IO.StreamReader($fs)
        return $reader.ReadToEnd()
    } finally { $fs.Dispose() }
}

function Show-Tail([string]$Path, [int]$Lines = 10) {
    Write-Host "---- last $Lines lines of $Path" -ForegroundColor DarkGray
    $text = Read-SharedText $Path
    if (-not $text) { Write-Host '    (empty or missing)'; return }
    $all = $text -split "`r?`n" | Where-Object { $_ -ne '' }
    $all | Select-Object -Last $Lines | ForEach-Object { Write-Host "    $_" }
}

function Test-PortOpen([int]$P) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect('127.0.0.1', $P, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne(500)) { return $false }
        $client.EndConnect($async)
        return $true
    } catch { return $false } finally { $client.Close() }
}

function Test-Health {
    try {
        $r = Invoke-WebRequest -Uri "$LocalBase/health" -UseBasicParsing -TimeoutSec 3
        return ($r.StatusCode -eq 200 -and ($r.Content -replace '\s', '') -eq '{"status":"ok"}')
    } catch { return $false }
}

function Get-LiveProcess($ProcessId, [string]$ExpectedName) {
    if (-not $ProcessId) { return $null }
    $p = Get-Process -Id ([int]$ProcessId) -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -like "$ExpectedName*") { return $p }
    return $null   # gone, or the PID was reused by an unrelated program
}

function Stop-Tree($ProcessId, [string]$ExpectedName) {
    # taskkill /T also ends child processes (the venv python.exe launcher starts
    # the real interpreter as a child).
    if (-not (Get-LiveProcess $ProcessId $ExpectedName)) { return }
    $ErrorActionPreference = 'Continue'   # PS 5.1: native stderr + 'Stop' would throw
    $null = & taskkill.exe /PID ([int]$ProcessId) /T /F 2>&1
}

function Read-State {
    if (-not (Test-Path -LiteralPath $StateFile)) { return $null }
    return (Get-Content -LiteralPath $StateFile -Raw | ConvertFrom-Json)
}

function Find-TunnelUrl {
    $text = Read-SharedText $TunnelLog
    foreach ($m in [regex]::Matches($text, 'https://[a-z0-9-]+\.trycloudflare\.com')) {
        if ($m.Value -ne 'https://api.trycloudflare.com') { return $m.Value }
    }
    return $null
}

# ---------------------------------------------------------------- commands

function Invoke-Stop([switch]$Quiet) {
    $state = Read-State
    if (-not $state) {
        if (-not $Quiet) { Write-Host 'Nothing to stop: no saved state (logs\tunnel_state.json).' }
        if (Test-PortOpen $Port) {
            Write-Bad "Port $Port is still in use by another program."
        }
        return
    }
    if (-not $Quiet) { Write-Step 'Stopping tunnel and server' }
    Stop-Tree $state.tunnel_pid 'cloudflared'
    Stop-Tree $state.server_pid 'python'

    $deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $deadline) {
        $alive = (Get-LiveProcess $state.tunnel_pid 'cloudflared') -or
                 (Get-LiveProcess $state.server_pid 'python') -or (Test-PortOpen $Port)
        if (-not $alive) { break }
        Start-Sleep -Milliseconds 300
    }
    $ok = $true
    if (Get-LiveProcess $state.tunnel_pid 'cloudflared') { Write-Bad "tunnel (PID $($state.tunnel_pid)) is still running"; $ok = $false }
    else { Write-Ok "tunnel stopped (PID $($state.tunnel_pid))" }
    if (Get-LiveProcess $state.server_pid 'python') { Write-Bad "server (PID $($state.server_pid)) is still running"; $ok = $false }
    else { Write-Ok "server stopped (PID $($state.server_pid))" }
    if (Test-PortOpen $Port) { Write-Bad "port $Port is still in use"; $ok = $false }
    else { Write-Ok "port $Port is free" }

    if ($ok) {
        Remove-Item -LiteralPath $StateFile -Force
        if (-not $Quiet) { Write-Host 'Both stopped. The public URL no longer works.' }
    } else {
        throw 'Could not stop everything; see the messages above.'
    }
}

function Invoke-Status {
    $state = Read-State
    if (-not $state) {
        Write-Host 'Not running (no logs\tunnel_state.json).'
    } else {
        $server = Get-LiveProcess $state.server_pid 'python'
        $tunnel = Get-LiveProcess $state.tunnel_pid 'cloudflared'
        if ($server) {
            $health = if (Test-Health) { 'health ok' } else { 'NOT answering /health' }
            Write-Host "Server : running  (PID $($state.server_pid), $LocalBase, $health)" -ForegroundColor Green
        } else {
            Write-Host "Server : NOT running (PID $($state.server_pid) ended)" -ForegroundColor Red
        }
        if ($tunnel) {
            Write-Host "Tunnel : running  (PID $($state.tunnel_pid))" -ForegroundColor Green
        } else {
            Write-Host "Tunnel : NOT running (PID $($state.tunnel_pid) ended)" -ForegroundColor Red
        }
        Write-Host "URL    : $($state.mcp_url)"
        Write-Host "Started: $($state.started_at)"
        if (-not ($server -and $tunnel)) {
            Write-Host "Run '.\tunnel.ps1 stop' to clean up, then '.\tunnel.ps1 start'." -ForegroundColor Yellow
        }
    }
    Show-Tail $ServerLog 10
    Show-Tail $TunnelLog 10
}

function Invoke-Start {
    # --- refuse to start twice
    $state = Read-State
    if ($state) {
        if ((Get-LiveProcess $state.server_pid 'python') -or (Get-LiveProcess $state.tunnel_pid 'cloudflared')) {
            throw "Already running ($($state.mcp_url)). Use '.\tunnel.ps1 status' or '.\tunnel.ps1 stop'."
        }
        Remove-Item -LiteralPath $StateFile -Force   # stale state from a crash or reboot
    }
    if (Test-PortOpen $Port) {
        throw "Port $Port is already in use by another program. Stop it first."
    }

    $py = Get-Python
    $cloudflared = Get-Cloudflared
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

    # --- configuration
    Write-Step 'Reading configuration (.env and environment variables)'
    $dotEnv = Read-DotEnv
    if (-not (Get-Setting $dotEnv 'DATABASE_URL')) {
        throw ("DATABASE_URL is not set. Add a line like this to .env:`n" +
               "    DATABASE_URL=mysql+pymysql://user:password@host:3306/dbname")
    }
    if ((Get-Setting $dotEnv 'DATABASE_URL') -match '<[^>]*>') {
        throw ("DATABASE_URL still contains template placeholders such as <cpanel-server-ip>. " +
               "Replace them in .env with your real host, user, password and database name.")
    }
    Write-Ok 'DATABASE_URL is set'
    $token = Get-Setting $dotEnv 'MCP_AUTH_TOKEN'
    $envToken = [Environment]::GetEnvironmentVariable('MCP_AUTH_TOKEN')
    if ($token -and $token.Length -ge 32) {
        Write-Ok 'MCP_AUTH_TOKEN is set'
    } elseif ($envToken -and $envToken.Trim()) {
        throw ('The MCP_AUTH_TOKEN environment variable is shorter than 32 characters. ' +
               'Remove it or set a value from: python generate_token.py')
    } else {
        $reason = if ($token) { "was only $($token.Length) characters (minimum 32)" } else { 'was missing' }
        $token = (& $py (Join-Path $Root 'generate_token.py') | Out-String).Trim()
        if ($LASTEXITCODE -ne 0 -or $token.Length -lt 32) { throw 'generate_token.py failed.' }
        Set-DotEnvValue 'MCP_AUTH_TOKEN' $token
        Write-Host "    MCP_AUTH_TOKEN ${reason}: generated a new one and saved it to .env (shown at the end)." -ForegroundColor Yellow
    }

    # --- 1. database smoke test
    Write-Step 'Smoke test: connecting to the database through the MCP server'
    $ErrorActionPreference = 'Continue'
    $smoke = & $py (Join-Path $Root 'smoke_test.py') 2>&1 | ForEach-Object { "$_" }
    $smokeExit = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    if ($smokeExit -ne 0) {
        $smoke | Select-Object -Last 25 | ForEach-Object { Write-Host "    $_" }
        throw 'Smoke test failed: the server could not use the database (see above). Nothing was started.'
    }
    $toolLine = $smoke | Where-Object { $_ -match '^Server exposes' } | Select-Object -First 1
    Write-Ok "database reachable; $toolLine"

    # Environment for the child processes only (restored afterwards).
    $saved = @{}
    foreach ($name in 'HOST', 'PORT', 'PYTHONUNBUFFERED') {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    $serverProc = $null
    $tunnelProc = $null
    try {
        # --- 2. server
        Write-Step "Starting server.py --http on $LocalBase"
        $env:HOST = $BindHost
        $env:PORT = "$Port"
        $env:PYTHONUNBUFFERED = '1'
        $serverProc = Start-Process -FilePath $py `
            -ArgumentList @("`"$(Join-Path $Root 'server.py')`"", '--http') `
            -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
            -RedirectStandardError $ServerLog -RedirectStandardOutput $ServerOut

        # --- 3. wait for /health
        $deadline = (Get-Date).AddSeconds(30)
        while (-not (Test-Health)) {
            if ($serverProc.HasExited) { Show-Tail $ServerLog 20; throw 'The server exited during startup (see log above).' }
            if ((Get-Date) -gt $deadline) { Show-Tail $ServerLog 20; throw "The server did not answer $LocalBase/health within 30 seconds." }
            Start-Sleep -Milliseconds 500
        }
        Write-Ok "server is up (PID $($serverProc.Id)); /health returns {`"status`":`"ok`"}"

        # --- 4. tunnel
        Write-Step 'Starting Cloudflare quick tunnel'
        $tunnelProc = Start-Process -FilePath $cloudflared `
            -ArgumentList @('tunnel', '--no-autoupdate', '--url', "http://localhost:$Port") `
            -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
            -RedirectStandardError $TunnelLog -RedirectStandardOutput $TunnelOut

        # --- 5. public URL (and a registered connection to Cloudflare's edge)
        $url = $null
        $deadline = (Get-Date).AddSeconds(60)
        while ($true) {
            if (-not $url) { $url = Find-TunnelUrl }
            if ($url -and ((Read-SharedText $TunnelLog) -match 'Registered tunnel connection')) { break }
            if ($tunnelProc.HasExited) { Show-Tail $TunnelLog 20; throw 'cloudflared exited (see log above).' }
            if ((Get-Date) -gt $deadline) {
                Show-Tail $TunnelLog 20
                if ($url) { throw "The tunnel URL appeared but no connection to Cloudflare was registered within 60 seconds." }
                throw 'No https://*.trycloudflare.com URL appeared in logs\tunnel.log within 60 seconds.'
            }
            Start-Sleep -Milliseconds 500
        }
        Write-Ok "tunnel is up (PID $($tunnelProc.Id)): $url"

        # --- 6. end-to-end checks through the public URL
        Write-Step "Checking the public URL $url"
        $ErrorActionPreference = 'Continue'
        $checks = & $py (Join-Path $Root 'check_endpoint.py') $url --wait 60 2>&1 | ForEach-Object { "$_" }
        $checkExit = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        foreach ($line in $checks) {
            if ($line.StartsWith('PASS')) { Write-Ok $line.Substring(4).Trim() }
            else { Write-Bad $line }
        }
        if ($checkExit -ne 0) { throw 'A check through the public URL failed (see above).' }

        # --- 7. state (no token in here)
        $stateObj = [ordered]@{
            server_pid = $serverProc.Id
            tunnel_pid = $tunnelProc.Id
            url        = $url
            mcp_url    = "$url/mcp"
            local_url  = $LocalBase
            started_at = (Get-Date).ToString('yyyy-MM-ddTHH:mm:sszzz')
        }
        [System.IO.File]::WriteAllText($StateFile, ($stateObj | ConvertTo-Json), $Utf8NoBom)
    } catch {
        Write-Bad "$($_.Exception.Message)"
        Write-Step 'Stopping what was started'
        if ($tunnelProc) { Stop-Tree $tunnelProc.Id 'cloudflared' }
        if ($serverProc) { Stop-Tree $serverProc.Id 'python' }
        Start-Sleep -Seconds 1
        if ($tunnelProc) { Write-Host "    tunnel running: $([bool](Get-LiveProcess $tunnelProc.Id 'cloudflared'))" }
        if ($serverProc) { Write-Host "    server running: $([bool](Get-LiveProcess $serverProc.Id 'python'))" }
        Show-Tail $ServerLog 10
        Show-Tail $TunnelLog 10
        exit 1
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
        }
    }

    # --- 8. what to enter in claude.ai (the only place the token is shown)
    Write-Host ''
    Write-Host '=====================================================================' -ForegroundColor Green
    Write-Host ' All checks passed. Add the connector in claude.ai:' -ForegroundColor Green
    Write-Host '   Customize -> Connectors -> Add custom connector' -ForegroundColor Green
    Write-Host '=====================================================================' -ForegroundColor Green
    Write-Host "  Name                 : SQL database (any name)"
    Write-Host "  Remote MCP server URL: $url/mcp"
    Write-Host "  Authentication       : No sign-in"
    Write-Host "  Request header name  : Authorization"
    Write-Host "  Request header value : Bearer $token"
    Write-Host ''
    Write-Host '  The URL changes every time the tunnel restarts: remove the connector'
    Write-Host '  and add it again with the new URL. It works only while this PC is on'
    Write-Host '  and the tunnel is running.  Stop: .\tunnel.ps1 stop   Check: .\tunnel.ps1 status'
    Write-Host ''
}

try {
    switch ($Command) {
        'start'  { Invoke-Start }
        'stop'   { Invoke-Stop }
        'status' { Invoke-Status }
    }
} catch {
    Write-Host ''
    Write-Host "FAILED: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
