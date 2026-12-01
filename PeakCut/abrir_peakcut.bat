@echo off
setlocal
cd /d "%~dp0"
curl.exe --fail --silent --max-time 2 http://127.0.0.1:8765/healthz >nul 2>&1
if not errorlevel 1 (
    start "" "http://127.0.0.1:8765/app"
    exit /b 0
)
echo Abra http://127.0.0.1:8765/app no navegador quando o PeakCut iniciar.
".venv\Scripts\python.exe" -X utf8 -m studio.server
if errorlevel 1 pause
