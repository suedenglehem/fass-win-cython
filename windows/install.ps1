# fass installer - picks the deployment, probes the GPU path.
#
#   powershell -ExecutionPolicy Bypass -File windows\install.ps1
#   (non-interactive: -Mode native|docker  -Gpu ask|yes|no)
#
# Flow:
#   1. ask: NATIVE install (compiled .pyd + local venv, windows\serve.ps1)
#      or DOCKER install (compose stack on 18000/18100)
#   2. probe host GPUs (nvidia-smi)
#   3. docker path: probe Docker Desktop's GPU support (enableGPUSupport)
#   4. GPUs exist but docker GPU support is off -> explain and offer:
#        [E] run windows\enable-docker-gpu.ps1 (the one-shot enabler)
#        [G] flip the GUI toggle yourself (Settings > Resources > Advanced)
#        [K] keep GPUs off for fass - the cards stay for other work
#            (e.g. local LLMs); the stack runs CPU-only
#   5. run the matching compose file (base = no GPU; + compose.cython.gpu.yaml
#      = GPU) and flip config.json gpu.enabled to match.

param(
    [ValidateSet("ask","native","docker")] [string]$Mode = "ask",
    [ValidateSet("ask","yes","no")]       [string]$Gpu  = "ask"
)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Ask($q, $default) {
    $r = Read-Host "$q [$default]"
    if ([string]::IsNullOrWhiteSpace($r)) { return $default } else { return $r.Trim().ToLower() }
}

# ---------------------------------------------------------------- choice
if ($Mode -eq "ask") {
    Write-Host "How do you want to run fass?" -ForegroundColor Cyan
    Write-Host "  1) NATIVE - compiled Windows build (this folder, .venv, windows\serve.ps1)"
    Write-Host "  2) DOCKER - compose stack (web UI 18000, RAG 18100)"
    $Mode = Ask "native / docker" "native"
}

# ---------------------------------------------------------------- GPU probe
Step "GPU probe"
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
$cards = @()
if ($smi) { $cards = @(& nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Where-Object { $_ }) }
if ($cards.Count -gt 0) {
    Write-Host ("host GPUs: " + ($cards -join "; ")) -ForegroundColor Green
} else {
    Write-Host "no NVIDIA GPU visible on this host (nvidia-smi missing or listed nothing)" -ForegroundColor Yellow
}

if ($Mode -eq "native") {
    Write-Host "`nnative path: windows\win-setup.ps1 probes the GPU + NVENC filters itself" -ForegroundColor Cyan
    & powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "win-setup.ps1")
    exit $LASTEXITCODE
}

# ---------------------------------------------------------------- docker path
Step "docker probe"
$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    Write-Host "docker CLI not found - install Docker Desktop (WSL2 backend) and re-run." -ForegroundColor Red
    exit 1
}
docker version --format "{{.Server.Version}}" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Docker daemon not reachable - start Docker Desktop and re-run." -ForegroundColor Red
    exit 1
}
$composeFiles = @(
    "docker\compose.cython.yaml",
    "docker\compose.cython.gpu.yaml"
)
foreach ($f in $composeFiles) {
    if (-not (Test-Path $f)) {
        Write-Host "missing $f - the docker deployment ships with the source repo (docker/)." -ForegroundColor Red
        exit 1
    }
}

# GPU decision for the docker stack
$useGpu = $false
if ($cards.Count -eq 0) {
    Write-Host "no host GPU -> CPU-only stack (base compose file)." -ForegroundColor Yellow
} else {
    $store = Join-Path $env:APPDATA "Docker\settings-store.json"
    $gpuOn = $false
    if (Test-Path $store) {
        $s = Get-Content $store -Raw | ConvertFrom-Json
        $gpuOn = ($s.enableGPUSupport -eq $true)
    }
    if ($gpuOn) {
        Write-Host "Docker Desktop GPU support: ON" -ForegroundColor Green
        $useGpu = ($Gpu -ne "no")
    } else {
        Write-Host "Your GPUs exist but Docker Desktop GPU support is OFF - containers would"
        Write-Host "not see them. Options:"
        Write-Host "  e) run windows\enable-docker-gpu.ps1 (sets the setting + restarts Docker)"
        Write-Host "  g) flip it yourself: Docker Desktop > Settings > Resources > Advanced > GPU support"
        Write-Host "  k) keep GPUs OFF for fass (cards stay for local LLMs etc.) - CPU-only stack"
        $a = if ($Gpu -eq "yes") { "e" } elseif ($Gpu -eq "no") { "k" } else { Ask "e / g / k" "k" }
        switch ($a) {
            "e" {
                & powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "enable-docker-gpu.ps1")
                if ($LASTEXITCODE -ne 0) { Write-Host "enabler failed - falling back to CPU-only" -ForegroundColor Yellow }
                else { $useGpu = $true }
            }
            "g" {
                Write-Host "Open Docker Desktop > Settings > Resources > Advanced > GPU support > ON > Apply & restart,"
                Write-Host "then re-run windows\install.ps1 -Mode docker -Gpu yes."
                exit 0
            }
            default { Write-Host "GPU kept off for fass (CPU-only stack)." -ForegroundColor Cyan }
        }
    }
}

# config.json gpu.enabled must match the chosen mode (the UI's GPU toggle)
Step "config: gpu.enabled"
$cfg = "docker-data-cython\config\config.json"
if (Test-Path $cfg) {
    $raw = Get-Content $cfg -Raw
    $want = if ($useGpu) { "true" } else { "false" }
    $fixed = $raw -replace '("gpu"\s*:\s*\{[^}]*?"enabled"\s*:\s*)(true|false)', "`$1$want"
    if ($fixed -ne $raw) {
        Set-Content $cfg $fixed -Encoding UTF8
        Write-Host "gpu.enabled -> $want"
    } else { Write-Host "gpu.enabled already $want" }
} else {
    Write-Host "no $cfg yet - the stack seeds it on first up; set it from the Config tab" -ForegroundColor Yellow
}

# config.json streaming.http_base_url must point at the fass-http sidecar
# (the Player tab builds stream URLs as <base>/http/<run-id>/...). The
# built-in default is the source stack's http://localhost:8080 - on this
# stack the sidecar answers on 18001.
Step "config: streaming.http_base_url"
if (Test-Path $cfg) {
    $raw = Get-Content $cfg -Raw
    $fixed = $raw
    if ($fixed -match '"http_base_url"\s*:\s*""') {
        # seeded empty (the config default) = no sidecar -> point at ours
        $fixed = $fixed -replace '"http_base_url"\s*:\s*""', '"http_base_url": "http://127.0.0.1:18001"'
    } elseif ($fixed -notmatch '"http_base_url"') {
        $fixed = $fixed -replace '("streaming"\s*:\s*\{)', '$1"http_base_url": "http://127.0.0.1:18001", '
    }
    if ($fixed -ne $raw) {
        Set-Content $cfg $fixed -Encoding UTF8
        Write-Host "streaming.http_base_url -> http://127.0.0.1:18001 (the fass-http sidecar)"
    } else { Write-Host "streaming.http_base_url already set (leave as-is)" }
}

# bring the stack up with the right file set
# ($args is a RESERVED automatic variable - never splat it; $dargs is ours)
Step "docker compose up"
$dargs = @("compose", "-p", "fass-cython", "-f", "docker\compose.cython.yaml")
if ($useGpu) { $dargs += @("-f", "docker\compose.cython.gpu.yaml") }
$dargs += @("up", "-d")
Write-Host ("docker " + ($dargs -join " ")) -ForegroundColor Cyan
& docker @dargs
exit $LASTEXITCODE
