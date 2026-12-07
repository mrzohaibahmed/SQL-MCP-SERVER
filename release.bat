@echo off
rem Puts the files cPanel needs into release\mcp-server, ready to upload with WinSCP.
rem Your .env is NOT copied: create a new one on the server (see README, Option C).

setlocal
cd /d "%~dp0"
set OUT=release\mcp-server

if exist release rmdir /s /q release
mkdir "%OUT%" || goto :fail

copy /y server.py "%OUT%\" >nul || goto :fail
copy /y passenger_wsgi.py "%OUT%\" >nul || goto :fail
if exist business_notes.md copy /y business_notes.md "%OUT%\" >nul

rem requirements.txt without the SQL Server, Oracle and test packages (MySQL only)
findstr /v /i /b "pyodbc oracledb pytest # " requirements.txt > "%OUT%\requirements.txt" || goto :fail

echo.
echo Done. Upload everything inside %OUT% to /home/USER/mcp-server with WinSCP:
dir /b "%OUT%"
echo.
echo Then create .env on the server (DATABASE_URL, MCP_AUTH_TOKEN, SERVER_NAME).
pause
exit /b 0

:fail
echo.
echo Something went wrong. Nothing to upload yet.
pause
exit /b 1
