@echo off
setlocal
cd /d "%~dp0"
docker info >nul 2>&1
if errorlevel 1 (
    docker desktop start --timeout 120
    if errorlevel 1 goto failed
)
docker compose up -d --wait --wait-timeout 90
if errorlevel 1 goto failed
if /i not "%~1"=="--no-browser" start "" "http://127.0.0.1:8765/"
exit /b 0

:failed
echo Could not start the library. Check Docker Desktop and port 8765.
if /i not "%~1"=="--no-browser" pause
exit /b 1
