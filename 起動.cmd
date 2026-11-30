@echo off
setlocal
cd /d "%~dp0"
set PYTHONDONTWRITEBYTECODE=1
py -3 "%~dp0app.py"
if errorlevel 1 pause

