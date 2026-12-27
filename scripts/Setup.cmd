@echo off
rem Double-click to set up or upgrade OVCM on this PC (master or worker).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1" %*
pause
