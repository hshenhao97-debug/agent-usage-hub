@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [Agent Usage Hub] Starting on http://127.0.0.1:8787 ...
python -m backend.app
pause
