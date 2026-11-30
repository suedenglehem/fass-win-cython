# fass-rag launcher (native Windows) - the dockerized RAG service for the
# NATIVE fass server. Idempotent: pulls the public corpus-baked image once,
# creates the container, starts it, waits for readiness.
#
#   powershell -ExecutionPolicy Bypass -File windows\rag-serve.ps1
#   powershell -File windows\rag-serve.ps1 -Stop        # docker stop only
#   powershell -File windows\rag-serve.ps1 -Remove      # remove the container
#   powershell -File windows\rag-serve.ps1 -Force       # recreate from $Image
#
# The image (boris271142/fass-rag) carries the pinned ffmpeg corpora + the
# ingested FTS5 index baked in (docker/Dockerfile.rag bakes rag/corpus/ at
# build time) - NO volumes needed. The port binds 127.0.0.1 only: the
# service is for this machine's fass server, mirroring its own
# localhost-bound default (compose keeps it unpublished entirely).
#
# Point fass at it: the Config tab's RAG section (enabled + url
# http://127.0.0.1:8100) - live, no restart - or the FASS_RAG_URL env.
param(
    [string]$Image = "boris271142/fass-rag:latest",
    [string]$Name = "fass-rag",
    [int]$Port = 8100,
    [switch]$Stop,
    [switch]$Remove,
    [switch]$Force
)
$ErrorActionPreference = "Stop"

function Test-Readyz {
    try {
        $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/readyz" `
              -TimeoutSec 3 -ErrorAction Stop
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Get-State {
    $s = docker ps -a --filter "name=^${Name}$" --format "{{.State}}`t{{.Image}}" 2>$null
    if (-not $s) { return $null }
    return ($s | Select-Object -First 1)
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Error "docker not on PATH - no dockerized RAG without Docker Desktop"
    exit 1
}
docker version --format "{{.Server.Version}}" 2>$null | Out-Null
if ($LASTEXITCODE) { Write-Error "docker daemon not running - start Docker Desktop"; exit 1 }

$state = Get-State
if ($Stop) {
    if ($state) { docker stop $Name | Out-Null; Write-Host "stopped $Name" }
    else        { Write-Host "no container $Name" }
    exit 0
}
if ($Remove) {
    if ($state) { docker rm -f $Name | Out-Null; Write-Host "removed $Name" }
    else        { Write-Host "no container $Name" }
    exit 0
}

if ($state -and $Force) {
    Write-Host "removing $Name for -Force recreate"
    docker rm -f $Name | Out-Null
    $state = $null
}

if (-not $state) {
    # create: same service contract as docker/compose.yaml fass-rag (env,
    # healthcheck), plus the 127.0.0.1 port publish native needs
    docker image inspect $Image 2>$null | Out-Null
    if (-not $?) {
        Write-Host "pulling $Image (corpus index is baked in)"
        docker pull $Image
        if ($LASTEXITCODE) { Write-Error "pull failed: $Image"; exit 1 }
    }
    Write-Host "creating $Name ($Image, 127.0.0.1:$Port -> 8100)"
    docker run -d --name $Name `
        -e FASS_RAG_DATA=/data -e FASS_RAG_BIND=0.0.0.0:8100 `
        -p "127.0.0.1:${Port}:8100" `
        --health-cmd "rag-health" --health-interval 30s `
        --restart unless-stopped `
        $Image | Out-Null
    if ($LASTEXITCODE) { Write-Error "docker run failed"; exit 1 }
}
elseif ($state -notmatch "^running") {
    Write-Host "starting existing $Name"
    docker start $Name | Out-Null
    if ($LASTEXITCODE) { Write-Error "docker start failed"; exit 1 }
}

# corpus load (index mmap + generation pick) is fast but the first
# /readyz also waits for uvicorn - allow 60 s
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    if (Test-Readyz) { $ready = $true; break }
    Start-Sleep -Milliseconds 1000
}
if ($ready) {
    $info = (Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/readyz" -TimeoutSec 3).Content
    Write-Host "`nfass-rag ready on 127.0.0.1:$Port"
    Write-Host "  $info"
    Write-Host @"

  point fass at it: Config tab - RAG - enabled ON, url
  http://127.0.0.1:$Port   (live, no restart). Fails open if the
  container dies: generation keeps working without evidence.
"@
    exit 0
}
Write-Error "fass-rag did not become ready within 60 s - last container log lines:"
docker logs --tail 20 $Name
exit 1
