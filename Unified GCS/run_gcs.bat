@echo off
REM Start Unified GCS on Windows
cd /d "%~dp0"
py main.py
if errorlevel 1 pause
