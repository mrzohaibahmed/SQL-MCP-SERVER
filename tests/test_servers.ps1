# Start / stop / check the local test database servers used by tests/test_integration.py.
#
#   powershell -ExecutionPolicy Bypass -File tests\test_servers.ps1 start
#   powershell -ExecutionPolicy Bypass -File tests\test_servers.ps1 status
#   powershell -ExecutionPolicy Bypass -File tests\test_servers.ps1 stop
#
# MySQL 8.4.9 (portable ZIP) on 127.0.0.1:3307 and a separate MariaDB 11.4 instance on
# 127.0.0.1:3308 run as ordinary processes from $Root (no Windows service, no admin).
# Your existing MariaDB service (port 3306) and SQL Server Express are not touched;
# the SQL Server tests use the `mcp_test` database on .\SQLEXPRESS.

param([ValidateSet("start", "stop", "status")][string]$Action = "status")

$Root = Join-Path $env:USERPROFILE "mcp-test-servers"
$Servers = @(
    @{ Name = "MySQL 8.4";    Port = 3307
       Exe  = "$Root\mysql-8.4.9\bin\mysqld.exe";  Ini = "$Root\mysql-8.4.9\my.ini"
       Admin = "$Root\mysql-8.4.9\bin\mysqladmin.exe"; Log = "$Root\mysql.log" },
    @{ Name = "MariaDB 11.4"; Port = 3308
       Exe  = "C:\Program Files\MariaDB 11.4\bin\mariadbd.exe"; Ini = "$Root\mariadb-data\my.ini"
       Admin = "C:\Program Files\MariaDB 11.4\bin\mariadb-admin.exe"; Log = "$Root\mariadb.log" }
)

function Test-Port([int]$Port) {
    [bool](Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

foreach ($s in $Servers) {
    switch ($Action) {
        "start" {
            if (Test-Port $s.Port) { "$($s.Name): already running on port $($s.Port)"; continue }
            Start-Process -FilePath $s.Exe -ArgumentList "--defaults-file=`"$($s.Ini)`"", "--console" `
                -WindowStyle Hidden -RedirectStandardError $s.Log
            $deadline = (Get-Date).AddSeconds(60)
            while (-not (Test-Port $s.Port) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
            if (Test-Port $s.Port) { "$($s.Name): started on port $($s.Port)" }
            else { "$($s.Name): did not start, see $($s.Log)" }
        }
        "stop" {
            if (-not (Test-Port $s.Port)) { "$($s.Name): not running"; continue }
            & $s.Admin --host=127.0.0.1 --port=$($s.Port) --user=root shutdown
            "$($s.Name): stopped"
        }
        "status" {
            $state = if (Test-Port $s.Port) { "running" } else { "stopped" }
            "$($s.Name): $state (port $($s.Port))"
        }
    }
}
$mssql = Get-Service -Name 'MSSQL$SQLEXPRESS' -ErrorAction SilentlyContinue
if ($mssql) { "SQL Server Express: $($mssql.Status) (service MSSQL`$SQLEXPRESS)" }
