@echo off
rem fass installer: picks native (this folder: venv + deps + fdk ffmpeg)
rem or docker (compose stack). Probes GPUs and Docker Desktop GPU support.
rem Run by double-clicking, from cmd, or: H:\vscode\fass-win-cython\setup.cmd
rem Non-interactive: setup.cmd native   /   setup.cmd docker
cd /d "%~dp0"
set MODE=ask
if /i "%~1"=="native" set MODE=native
if /i "%~1"=="docker" set MODE=docker
powershell -ExecutionPolicy Bypass -File windows\install.ps1 -Mode %MODE%
set RC=%ERRORLEVEL%
echo.
if %RC%==0 (echo install OK) else (echo install FAILED, exit code %RC%)
exit /b %RC%
