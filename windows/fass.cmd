@echo off
rem fass native control - ONE command for the whole native system
rem (user rule 2026-11-27 "one command, let it be fass.cmd" + 2026-11-28
rem "options start/stop/status/help, without options show help"):
rem
rem   fass.cmd start    native fass-rag (windows\rag-local.ps1) then the
rem                     fass server (windows\serve.ps1); ports come from
rem                     .fass-ports (written by windows\install.ps1),
rem                     default 8000 fass / 8100 rag
rem   fass.cmd stop     stop both services - exact pidfile PIDs only
rem   fass.cmd status   UP/DOWN from fass /healthz and rag /readyz
rem   fass.cmd help     this text (also what a bare fass.cmd shows)
rem
rem Both launchers are idempotent (pidfile-tracked, exact-PID stops only),
rem so re-running start is always safe. RAG is fail-open: if it does not
rem start, fass still starts (generation degrades, nothing breaks).
rem install.ps1 (native mode) copies THIS file to the repo root; the root
rem copy is the one the user runs:  fass.cmd
setlocal
set "REPO=%~dp0"
rem works from the repo root (installed copy) and from windows\ (the master)
rem (the trailing \ matters: without it %REPO%windows\... glues to
rem "..windows\" — "The argument ... does not exist" from windows\, found 2026-11-30)
if not exist "%REPO%windows\serve.ps1" set "REPO=%REPO%..\"
set "FASSP=8000"
set "RAGP=8100"
if exist "%REPO%.fass-ports" for /f "usebackq tokens=1,2" %%a in ("%REPO%.fass-ports") do (set "FASSP=%%a" & set "RAGP=%%b")
set "OPT=%~1"
if "%OPT%"=="" goto :help
if /i "%OPT%"=="help" goto :help
if /i "%OPT%"=="-h" goto :help
if /i "%OPT%"=="/?" goto :help
if /i "%OPT%"=="start" goto :start
if /i "%OPT%"=="stop" goto :stop
if /i "%OPT%"=="status" goto :status
echo fass.cmd: unknown option "%OPT%"
echo.
goto :help

:start
powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO%windows\rag-local.ps1" -Port %RAGP%
if errorlevel 1 echo [fass.cmd] rag did not start - fass continues without it (fail-open)
powershell -NoProfile -ExecutionPolicy Bypass -File "%REPO%windows\serve.ps1" -Port %FASSP%
exit /b %ERRORLEVEL%

:stop
powershell -NoProfile -Command "foreach($n in 'fass-serve','fass-rag-local'){ $f=Join-Path $env:TEMP ($n+'.pid'); $p=0; if(Test-Path $f){ $p=[int](Get-Content $f -First 1) }; if($p -and (Get-Process -Id $p -EA SilentlyContinue)){ Stop-Process -Id $p; 'stopped '+$n+' PID '+$p } else { $n+' not running' } }"
exit /b 0

:status
powershell -NoProfile -Command "$f=0; try{ $f=(Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:%FASSP%/healthz' -TimeoutSec 2).StatusCode } catch{}; if($f -eq 200){'fass  UP    http://127.0.0.1:%FASSP%'}else{'fass  DOWN  (port %FASSP% answers no /healthz)'}; $r=0; try{ $r=(Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:%RAGP%/readyz' -TimeoutSec 2).StatusCode } catch{}; if($r -eq 200){'rag   UP    http://127.0.0.1:%RAGP%'}else{'rag   DOWN  (port %RAGP% answers no /readyz)'}"
exit /b 0

:help
echo fass.cmd - the native fass system, one command
echo.
echo   fass.cmd start    start native fass-rag + the fass server (idempotent,
echo                     safe to re-run; RAG fail-open)
echo   fass.cmd stop     stop both services (exact pidfile PIDs only)
echo   fass.cmd status   UP/DOWN of fass (/healthz) and rag (/readyz)
echo   fass.cmd help     this text (shown with no option)
echo.
echo ports: .fass-ports (chosen by windows\install.ps1) - default fass :%FASSP%
echo        rag :%RAGP%; web UI http://127.0.0.1:%FASSP%
exit /b 0
