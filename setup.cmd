@echo off
rem One-shot machine-local setup: venv + deps + fdk ffmpeg build.
rem Run by double-clicking, from cmd, or: H:\vscode\fass-win-cython\setup.cmd
cd /d "%~dp0"
powershell -ExecutionPolicy Bypass -File windows\win-setup.ps1
set RC=%ERRORLEVEL%
echo.
if %RC%==0 (echo setup OK) else (echo setup FAILED, exit code %RC%)
exit /b %RC%
