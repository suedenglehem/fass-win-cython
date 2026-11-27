@echo off
rem fass native start - ONE command for the whole native system
rem (user rule 2026-11-27: "i don't want user to type 2 commands ... it
rem should be just one command, let it be fass.cmd"):
rem   1) native fass-rag doc service  (windows\rag-local.ps1  -> :8100)
rem   2) the fass server + web UI     (windows\serve.ps1      -> :8000)
rem
rem Both launchers are idempotent (pidfile-tracked, exact-PID stops only),
rem so re-running fass.cmd is always safe. RAG is fail-open: if it does not
rem start, fass still starts (generation degrades, nothing breaks).
rem
rem install.ps1 (native mode) copies THIS file to the repo root; the root
rem copy is the one the user runs:  fass.cmd
rem Stop RAG:  powershell -File windows\rag-local.ps1 -Stop
rem Stop fass: windows\serve.ps1 stops/replaces the server on its next run.
setlocal
set "REPO=%~dp0"
rem works from the repo root (installed copy) and from windows\ (the master)
if not exist "%REPO%windows\serve.ps1" set "REPO=%REPO%.."
powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO%windows\rag-local.ps1"
if errorlevel 1 echo [fass.cmd] rag did not start - fass continues without it (fail-open)
powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO%windows\serve.ps1"
exit /b %ERRORLEVEL%
