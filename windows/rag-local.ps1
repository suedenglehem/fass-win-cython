# fass-rag NATIVE launcher - the no-Docker RAG service for the native fass
# server. Runs rag.server from the repo venv against the corpus built by
# rag_build_corpus.py (no docker, no bash, no network beyond the fetch).
#
#   powershell -ExecutionPolicy Bypass -File windows\rag-local.ps1
#   powershell -File windows\rag-local.ps1 -Stop
#   powershell -File windows\rag-local.ps1 -Port 8101   # coexist with docker rag
#
# Idempotent like serve.ps1: the running service is found by pidfile, then
# by an exact command-line match (this venv's python running "-m rag
# server"); if the port answers /readyz from a process we do not own (the
# dockerized fass-rag publishes 127.0.0.1:8100 too) the script refuses and
# exits 1 - start this one on another port and point the Config tab there.
#
# Corpus missing? Build it once:
#   .venv\Scripts\python.exe windows\rag_build_corpus.py --ff windows\ffmpeg-fdk-cuda75-120\bin\ffmpeg.exe
#   .venv\Scripts\python.exe -m rag.ingest --corpus-dir rag\corpus\ffmpeg-9.0.2
param(
    [int]$Port = 8100,
    [switch]$Stop
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
$PY = Join-Path $Repo ".venv\Scripts\python.exe"
$PIDFILE = Join-Path $env:TEMP "fass-rag-local.pid"
$LOG = Join-Path $env:TEMP "fass-rag-local.log"
$CORPUS = Join-Path $Repo "rag\corpus\ffmpeg-9.0.2"

function Test-Readyz {
    try {
        $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/readyz" `
              -TimeoutSec 3 -ErrorAction Stop
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Test-OurRag([int]$P) {
    # exact identity: this venv's python running `-m rag server`
    try {
        $c = (Get-CimInstance Win32_Process -Filter "ProcessId = $P" `
             -ErrorAction Stop).CommandLine
    } catch { return $false }
    if (-not $c) { return $false }
    $c.Replace('"', '') -match ([regex]::Escape($PY) + '\s+-m\s+rag\.server')
}

function Find-Pid {
    if (Test-Path $PIDFILE) {
        $p = (Get-Content $PIDFILE -ErrorAction SilentlyContinue | Select-Object -First 1)
        if ($p -and (Test-OurRag ([int]$p))) { return [int]$p }
    }
    foreach ($proc_ in Get-CimInstance Win32_Process -Filter "Name = 'python.exe'") {
        $cl = $proc_.CommandLine -replace '"', ''
        if ($cl -match ([regex]::Escape($PY) + '\s+-m\s+rag\.server')) {
            return $proc_.ProcessId
        }
    }
    return $null
}

$pid_ = Find-Pid

if ($Stop) {
    if ($pid_) {
        Stop-Process -Id $pid_ -ErrorAction SilentlyContinue
        Write-Host "stopped native fass-rag PID $pid_"
    } else { Write-Host "no native fass-rag running" }
    exit 0
}

if ((Test-Readyz) -and -not $pid_) {
    Write-Error @"
port $Port answers /readyz from a process we do not own - most likely the
dockerized fass-rag (rag-serve.ps1 publishes 127.0.0.1:8100). Refusing to
touch it. Either use that one (Config tab url http://127.0.0.1:$Port) or
start this service on another port: -Port 8101.
"@
    exit 1
}

if ($pid_) {
    Write-Host "stopping current native fass-rag PID $pid_ by exact PID"
    Stop-Process -Id $pid_ -ErrorAction SilentlyContinue
    $n = 0
    while ((Get-Process -Id $pid_ -ErrorAction SilentlyContinue) -and $n -lt 40) {
        Start-Sleep -Milliseconds 250; $n++
    }
    if (Get-Process -Id $pid_ -ErrorAction SilentlyContinue) {
        Write-Error "PID $pid_ ignored the stop - aborting (not force-killing)"
        exit 1
    }
}

if (-not (Test-Path $PY)) {
    Write-Error "missing $PY - run windows\win-setup.ps1 first"
    exit 1
}
if (-not (Test-Path (Join-Path $CORPUS "chunks\manual\generations.json"))) {
    Write-Error @"
corpus not ingested: no index in $CORPUS\chunks - build it once:
  .venv\Scripts\python.exe windows\rag_build_corpus.py --ff windows\ffmpeg-fdk-cuda75-120\bin\ffmpeg.exe
  .venv\Scripts\python.exe -m rag.ingest --corpus-dir rag\corpus\ffmpeg-9.0.2
"@
    exit 1
}

Write-Host "`nlaunching native fass-rag on 127.0.0.1:$Port (log: $LOG)"
$env:FASS_RAG_DATA = Join-Path $Repo "rag\corpus"
$env:FASS_RAG_BIND = "127.0.0.1:$Port"
$env:FASS_RAG_CORPUS = "ffmpeg-9.0.2"
$p = Start-Process -FilePath $PY `
     -ArgumentList @("-m", "rag.server") `
     -WorkingDirectory $Repo `
     -RedirectStandardOutput $LOG -RedirectStandardError "$LOG.err" `
     -WindowStyle Hidden -PassThru
$pid_ = $p.Id
$pid_ | Set-Content $PIDFILE

$up = $false
for ($i = 0; $i -lt 60; $i++) {
    if (Test-Readyz) { $up = $true; break }
    if (-not (Get-Process -Id $pid_ -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}
if ($up) {
    $info = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/readyz" -TimeoutSec 3).Content
    Write-Host "`nnative fass-rag ready on 127.0.0.1:$Port - PID $pid_ (pidfile: $PIDFILE)"
    Write-Host "  $info"
    Write-Host "`npoint fass at it: Config tab - RAG - url http://127.0.0.1:$Port (live)"
    exit 0
}
Write-Warning "native fass-rag PID $pid_ did not become ready within 30 s - last log lines:"
if (Test-Path $LOG)       { Get-Content $LOG -Tail 20 }
if (Test-Path "$LOG.err") { Get-Content "$LOG.err" -Tail 20 }
exit 1
