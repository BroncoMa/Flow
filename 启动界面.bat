@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set "PY=C:\Users\machengguang\AppData\Local\Programs\Python\Python310\python.exe"
if not exist "%PY%" set "PY=python"

echo ============================================================
echo   ETF Core-Satellite Monitor
echo ============================================================
echo   Starting... browser will open http://localhost:8501
echo   (close this window to stop the service)
echo.

start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 5; Start-Process 'http://localhost:8501'"
"%PY%" -m streamlit run app.py --server.port 8501 --server.headless true --browser.gatherUsageStats false

if errorlevel 1 (
    echo.
    echo [ERROR] Failed to start.
    echo If streamlit is missing, run:
    echo     "%PY%" -m pip install -r requirements.txt
    echo.
    pause
)
