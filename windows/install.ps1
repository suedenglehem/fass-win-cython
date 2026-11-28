# fass installer - picks the deployment, probes the GPU path, asks about
# the LLM and about the GPUs (their PERMISSION is the user's, not ours).
#
#   powershell -ExecutionPolicy Bypass -File windows\install.ps1
#   (non-interactive: -Mode native|docker  -Gpu ask|yes|no  -Llm ask|yes|no)
#
# Flow:
#   1. docker probe: NO docker CLI on the box -> the docker option is not
#      offered at all (native is it). With docker: ask NATIVE or DOCKER
#      (compiled .pyd + local venv, windows\serve.ps1 / compose stack on
#      18000-18100).
#   2. probe host GPUs (nvidia-smi)
#   3. LLM (user rule 2026-11-27): ask "do you have an LLM?"; YES ->
#      configure it now (API flavor anthropic/openai, host, port [default
#      8080], model, key) written into the deployment's config file; NO ->
#      say where to do it later (Config tab).
#   4. GPU permission (user rule 2026-11-27): GPUs exist -> ASK whether
#      fass may use them. NO -> gpu disabled (cards stay for other work,
#      e.g. local LLMs). YES with several cards -> ask WHICH one, reserve
#      it as id 0 (native: the picked index goes to .fass-gpu-pin and
#      serve.ps1 exports CUDA_VISIBLE_DEVICES=<picked>, gpu.device=0;
#      docker: the granted card FIRST in device_ids + FASS_GPU_CVD).
#   5. ports (user rule 2026-11-28): probe the service ports; a port held
#      by another process -> ASK which port to take instead. Native: the
#      pair goes to .fass-ports (fass.cmd reads it) + config rag.url;
#      docker: to docker\.env (FASS_UI_PORT / FASS_RAG_PORT, the compose
#      ports interpolate them). The fass port reminder: 0.0.0.0 + Windows
#      Firewall means LAN peers need a rule (printed, never run).
#   6. docker path: probe Docker Desktop's GPU support (enableGPUSupport);
#      GPUs exist but support is off -> offer:
#        [E] run windows\enable-docker-gpu.ps1 (the one-shot enabler)
#        [G] flip the GUI toggle yourself (Settings > Resources > Advanced)
#        [K] keep GPUs off for fass - CPU-only stack
#   7. run the matching compose file (base = no GPU; + compose.cython.gpu.yaml
#      = GPU) and flip config.json gpu.enabled to match.

param(
    [ValidateSet("ask","native","docker")] [string]$Mode = "ask",
    [ValidateSet("ask","yes","no")]       [string]$Gpu  = "ask",
    [ValidateSet("ask","yes","no")]       [string]$Llm  = "ask",
    [string]$GpuPin = ""                  # granted GPU index (default 0; with -Gpu yes it is fully non-interactive)
)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Ask($q, $default) {
    $r = Read-Host "$q [$default]"
    if ([string]::IsNullOrWhiteSpace($r)) { return $default } else { return $r.Trim().ToLower() }
}
function Ensure-Prop($obj, $name) {
    # a section object on a PSCustomObject, created when absent
    if (-not $obj.PSObject.Properties[$name]) { $obj | Add-Member NoteProperty $name ([pscustomobject]@{}) }
    return $obj.$name
}
function Write-JsonFile($path, $obj) {
    # UTF-8 WITHOUT BOM (config.py reads plain utf-8; ConvertTo-Json
    # escapes non-ASCII to \uXXXX so content survives, formatting changes)
    [IO.File]::WriteAllText($path, ($obj | ConvertTo-Json -Depth 12), (New-Object Text.UTF8Encoding $false))
}
function Set-LlmInConfig($cfgPath) {
    # user rule 2026-11-27: the installer asks about the LLM and, when the
    # user has one, sets it: API flavor (anthropic / openai-compatible),
    # url(host), port (default 8080), model name, key.
    $provider = Ask "API flavor: anthropic (api.anthropic.com) / openai (any OpenAI-compatible endpoint)" "openai"
    $o = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $llm = Ensure-Prop $o "llm"
    $llm | Add-Member NoteProperty provider $provider -Force
    if ($provider -eq "openai") {
        $host_ = (Read-Host "endpoint host (e.g. 127.0.0.1, 192.168.0.24, host.docker.internal)").Trim()
        $portS = Ask "endpoint port" "8080"
        $scheme = Ask "scheme (http / https)" "http"
        $llm | Add-Member NoteProperty host $host_ -Force
        $llm | Add-Member NoteProperty port ([int]$portS) -Force
        $llm | Add-Member NoteProperty scheme $scheme -Force
        Write-Host ("  endpoint: " + $scheme + "://" + $host_ + ":" + $portS + "/v1")
    }
    $model = (Read-Host "model name (as the endpoint lists it, e.g. qwen3-32b)").Trim()
    $key = (Read-Host "API key (Enter for none on local endpoints)").Trim()
    $llm | Add-Member NoteProperty model $model -Force
    $llm | Add-Member NoteProperty api_key $key -Force
    Write-JsonFile $cfgPath $o
    Write-Host "LLM configured in $cfgPath (Config tab -> LLM shows and edits it)" -ForegroundColor Green
}
function Set-GpuInConfig($cfgPath, [bool]$on, [string]$device) {
    $o = Get-Content $cfgPath -Raw | ConvertFrom-Json
    $gpu = Ensure-Prop $o "gpu"
    $gpu | Add-Member NoteProperty enabled $on -Force
    $gpu | Add-Member NoteProperty device $device -Force
    Write-JsonFile $cfgPath $o
}
function Test-PortFree([int]$Port) {
    # a LISTEN on the port (any address) = taken; Get-NetTCPConnection is
    # the PS 5.1 native probe (no admin needed for the listen table)
    return ($null -eq (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue))
}
function Port-Owner([int]$Port) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $c) { return "" }
    $own = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
    if ($own) { return $own.ProcessName }
    return ("PID " + $c.OwningProcess)
}
function Ask-Port([string]$label, [int]$default) {
    # loop until we get a numeric port that is actually free
    $p = Ask ($label + " port") "$default"
    while (-not ($p -match '^\d{1,5}$') -or -not (Test-PortFree ([int]$p))) {
        Write-Host ("  " + $p + " is not a free port on this machine - pick another") -ForegroundColor Yellow
        $p = Ask ($label + " port") "$default"
    }
    return [int]$p
}
function Show-FirewallNote([int]$Port) {
    # serve.ps1 binds 0.0.0.0 (the docker UI port is published on
    # 127.0.0.1 only) -> LAN peers reach the UI only with a Firewall rule.
    # We PRINT the command, never run it (it needs elevation, it is the
    # user's call).
    Write-Host ("fass web UI listens on 0.0.0.0:" + $Port + " - other machines on the LAN reach it only if Windows Firewall allows TCP " + $Port + ":") -ForegroundColor Cyan
    Write-Host ('  netsh advfirewall firewall add rule name="fass ' + $Port + '" dir=in action=allow protocol=TCP localport=' + $Port + "   (elevated shell; skip it for local-only use)") -ForegroundColor Gray
}

# ---------------------------------------------------------------- choice
# docker probe (user rule 2026-11-27): with no docker on the box there is
# no docker option to pick — the choice line is not shown, native is it.
$dockerPresent = [bool](Get-Command docker -ErrorAction SilentlyContinue)
if ($Mode -eq "ask") {
    Write-Host "How do you want to run fass?" -ForegroundColor Cyan
    Write-Host "  1) NATIVE - compiled Windows build (this folder, .venv, windows\serve.ps1)"
    if ($dockerPresent) {
        Write-Host "  2) DOCKER - compose stack (web UI 18000, RAG 18100)"
        $Mode = Ask "native / docker" "native"
    } else {
        Write-Host "docker not found on this machine - NATIVE is the only option." -ForegroundColor Yellow
        $Mode = "native"
    }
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
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $cfg = Join-Path $Repo ".fass-config.json"

    # ---- LLM (user rule 2026-11-27)
    Step "LLM"
    $hasLlm = if ($Llm -eq "ask") { Ask "do you have an LLM endpoint fass should use? (yes/no)" "no" } else { $Llm }
    if ($hasLlm -eq "yes") { Set-LlmInConfig $cfg }
    else { Write-Host "no LLM set - generation runs rule-based. Add it anytime: Config tab -> LLM (provider, host, port, model, key)." -ForegroundColor Cyan }

    # ---- GPU permission (user rule 2026-11-27: ASK before touching the cards)
    Step "GPU permission"
    if ($cards.Count -eq 0) {
        Write-Host "no NVIDIA GPU on this host - fass runs CPU-only (nothing to enable)." -ForegroundColor Yellow
    } else {
        $mayUse = if ($Gpu -eq "ask") { Ask "may fass use the GPU(s) for encoding? (yes/no)" "yes" } else { $Gpu }
        if ($mayGpu = ($mayUse -eq "yes")) {
            $picked = if ($GpuPin) { $GpuPin } elseif ($cards.Count -gt 1) { Ask "GPU index" "0" } else { "0" }
            # the picked host card becomes GPU 0 and the others follow as
            # 1..N (CUDA_VISIBLE_DEVICES is an ORDERED list; serve.ps1
            # exports .fass-gpu-pin verbatim; gpu.device=0 = the granted card)
            $cvd = @($picked) + @(0..($cards.Count - 1) | Where-Object { "$_" -ne $picked }) -join ","
            Set-GpuInConfig $cfg $true "0"
            Set-Content (Join-Path $Repo ".fass-gpu-pin") $cvd -Encoding ascii
            Write-Host ("GPU $picked = container GPU 0, the rest = 1..N (CUDA_VISIBLE_DEVICES=$cvd at serve)") -ForegroundColor Green
        } else {
            Set-GpuInConfig $cfg $false "all"
            Remove-Item (Join-Path $Repo ".fass-gpu-pin") -Force -ErrorAction SilentlyContinue
            Write-Host "GPU kept OFF for fass - the cards stay for other work (local LLMs etc.). Flip it anytime: Config tab -> GPU." -ForegroundColor Cyan
        }
    }

    # one-command native start (user rule 2026-11-27): the master copy lives
    # in windows\, a native install moves it to the repo root — the user
    # starts the whole system (RAG + fass) with a single fass.cmd
    Copy-Item (Join-Path $PSScriptRoot "fass.cmd") (Join-Path $Repo "fass.cmd") -Force

    # ---- ports (user rule 2026-11-28): probe 8000 (fass) + 8100 (rag);
    # a port held by another process -> ASK which port to take. The pair
    # lands in .fass-ports (fass.cmd start/status read it) and rag.url in
    # the config (the server finds its RAG at the chosen port).
    Step "port probe (fass :8000, rag :8100)"
    $portFass = 8000
    $portRag = 8100
    foreach ($probe in @(@(8000, "fass web UI"), @(8100, "native rag"))) {
        if (-not (Test-PortFree $probe[0])) {
            $own = Port-Owner $probe[0]
            Write-Host ($probe[0] + " is already LISTENed by " + $own + " - " + $probe[1] + " needs another port") -ForegroundColor Yellow
            $np = Ask-Port ($probe[1] + " port") $probe[0]
            if ($probe[0] -eq 8000) { $portFass = $np } else { $portRag = $np }
        }
    }
    Set-Content (Join-Path $Repo ".fass-ports") ($portFass.ToString() + " " + $portRag.ToString()) -Encoding ascii
    if ($portRag -ne 8100 -and (Test-Path $cfg)) {
        $o = Get-Content $cfg -Raw | ConvertFrom-Json
        $rag = Ensure-Prop $o "rag"
        $rag | Add-Member NoteProperty url ("http://127.0.0.1:" + $portRag) -Force
        Write-JsonFile $cfg $o
        Write-Host ("rag.url -> http://127.0.0.1:" + $portRag + " (Config tab -> RAG)") -ForegroundColor Green
    }
    Write-Host ("ports: fass " + $portFass + " / rag " + $portRag + " (stored in .fass-ports; fass.cmd uses them)") -ForegroundColor Green
    Show-FirewallNote $portFass
    Write-Host "`nstart everything with ONE command:  fass.cmd start   (RAG :$portRag + fass :$portFass; fass.cmd help lists the options)" -ForegroundColor Green
    exit 0
}

# ---------------------------------------------------------------- docker path
Step "docker probe"
$docker = Get-Command docker -ErrorAction SilentlyContinue
if (-not $docker) {
    Write-Host "docker CLI not found - install Docker Desktop (WSL2 backend) and re-run." -ForegroundColor Red
    exit 1
}
docker version --format "{{.Server.Version}}" > $null 2>$null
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

# ---- ports (user rule 2026-11-28, docker path): probe the published pair
# 18000 (UI) + 18100 (RAG); taken -> ASK which ports to take. compose
# interpolates them from docker\.env (FASS_UI_PORT / FASS_RAG_PORT).
Step "port probe (UI :18000, RAG :18100)"
$portUi = 18000
$portRag = 18100
foreach ($probe in @(@(18000, "fass UI"), @(18100, "RAG"))) {
    if (-not (Test-PortFree $probe[0])) {
        $own = Port-Owner $probe[0]
        Write-Host ($probe[0] + " is already LISTENed by " + $own + " - " + $probe[1] + " needs another port") -ForegroundColor Yellow
        $np = Ask-Port ($probe[1] + " port") $probe[0]
        if ($probe[0] -eq 18000) { $portUi = $np } else { $portRag = $np }
    }
}
Set-EnvKey "FASS_UI_PORT" $portUi
Set-EnvKey "FASS_RAG_PORT" $portRag
Write-Host ("ports: UI " + $portUi + " / RAG " + $portRag + " (docker\.env FASS_UI_PORT / FASS_RAG_PORT)") -ForegroundColor Green
Write-Host ("this stack publishes the UI on 127.0.0.1:" + $portUi + " only (no LAN exposure, no Firewall rule needed). For LAN access, publish it on 0.0.0.0:" + $portUi + " in docker\compose.cython.yaml AND allow TCP " + $portUi + ":") -ForegroundColor Cyan
Write-Host ('  netsh advfirewall firewall add rule name="fass ' + $portUi + '" dir=in action=allow protocol=TCP localport=' + $portUi + "   (elevated shell)") -ForegroundColor Gray

# GPU decision for the docker stack (user rule 2026-11-27: ASK permission;
# granted card goes FIRST in the device_ids list written to
# docker\compose.local.cython.gpu.yaml — device list position = in-container
# index, so granted = container GPU 0 and the rest follow as 1..N; NEVER
# count: all). CUDA_VISIBLE_DEVICES=${FASS_GPU_CVD:-0} (=0) in
# compose.cython.gpu.yaml = the granted card; config gpu.device=0 points at
# it. The compose up below adds the local file when it exists.
$useGpu = $false
$pin = "0"
$envPath = "docker\.env"
function Set-EnvKey([string]$key, [string]$val) {
    # replace-or-append one key in docker/.env (compose reads it for ${...})
    $lines = @()
    if (Test-Path $envPath) { $lines = @(Get-Content $envPath) }
    $done = $false
    $lines = @($lines | ForEach-Object {
        if ($_ -match "^\s*$([regex]::Escape($key))=") { $done = $true; "$key=$val" } else { $_ }
    })
    if (-not $done) { $lines += "$key=$val" }
    [IO.File]::WriteAllLines((Join-Path $Repo $envPath), $lines, (New-Object Text.UTF8Encoding $false))
}
function Remove-EnvKey([string]$key) {
    if (-not (Test-Path $envPath)) { return }
    $lines = @(Get-Content $envPath | Where-Object { $_ -notmatch "^\s*$([regex]::Escape($key))=" })
    [IO.File]::WriteAllLines((Join-Path $Repo $envPath), $lines, (New-Object Text.UTF8Encoding $false))
}
if ($cards.Count -eq 0) {
    Write-Host "no host GPU -> CPU-only stack (base compose file)." -ForegroundColor Yellow
} else {
    $mayUse = if ($Gpu -eq "ask") { Ask "may fass use the GPU(s) for encoding? (yes/no)" "yes" } else { $Gpu }
    if ($mayUse -eq "yes") {
        if ($cards.Count -gt 1 -and -not $GpuPin) {
            Write-Host "which GPU may fass use?" -ForegroundColor Cyan
            for ($i = 0; $i -lt $cards.Count; $i++) { Write-Host ("  " + $i + ") " + $cards[$i]) }
            $pin = Ask "GPU index" "0"
        } elseif ($GpuPin) { $pin = $GpuPin }
        $store = Join-Path $env:APPDATA "Docker\settings-store.json"
        $gpuOn = $false
        if (Test-Path $store) {
            $s = Get-Content $store -Raw | ConvertFrom-Json
            $gpuOn = ($s.enableGPUSupport -eq $true)
        }
        if (-not $gpuOn) {
            Write-Host "Your GPUs exist but Docker Desktop GPU support is OFF - containers would"
            Write-Host "not see them. Options:"
            Write-Host "  e) run windows\enable-docker-gpu.ps1 (sets the setting + restarts Docker)"
            Write-Host "  g) flip it yourself: Docker Desktop > Settings > Resources > Advanced > GPU support"
            Write-Host "  k) keep GPUs OFF for fass (cards stay for local LLMs etc.) - CPU-only stack"
            $a = if ($Gpu -eq "yes") { "e" } else { Ask "e / g / k" "k" }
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
        } else {
            Write-Host "Docker Desktop GPU support: ON" -ForegroundColor Green
            $useGpu = $true
        }
        if ($useGpu) {
            # user rule 2026-11-27: the granted card is container GPU 0 and
            # ALL other cards follow as 1..N. Two parts, both ordered with
            # the granted card FIRST (verified live 2026-11-27: the
            # device_ids LIST exposes the set in host-PCI order; CUDA_
            # VISIBLE_DEVICES=<ordered list> is what renumbers — with
            # device_ids ["1","0"] + CVD=1,0 CUDA idx 0 was the 4060 Ti,
            # idx 1 the 4080 SUPER):
            #   1) device_ids = [picked, ...rest] in the machine-local
            #      docker\compose.local.cython.gpu.yaml (NEVER count: all;
            #      compose merges device lists additively, so the
            #      reservation lives in the local file, same pattern as the
            #      source stack's compose.local.yaml);
            #   2) FASS_GPU_CVD = "picked,rest..." in docker\.env ->
            #      compose.cython.gpu.yaml exports it as CUDA_VISIBLE_DEVICES
            #      -> the granted card is CUDA 0 for ffmpeg NVENC, gpu.device
            #      "0" points at it (identical to the native .fass-gpu-pin).
            $ids = @($pin) + @(0..($cards.Count - 1) | Where-Object { "$_" -ne $pin })
            $idsStr = ($ids | ForEach-Object { '"' + $_ + '"' }) -join ", "
            $cvdStr = $ids -join ","
            $gpuLocal = "docker\compose.local.cython.gpu.yaml"
            [IO.File]::WriteAllText((Join-Path $Repo $gpuLocal), @"
# written by windows\install.ps1 (docker mode, $(Get-Date -Format 'yyyy-MM-dd HH:mm'))
# GPU the user granted fass: host GPU $pin -> container GPU 0; the rest of
# the cards follow in container GPUs 1..N. The device_ids list exposes them
# (NEVER count: all); CUDA_VISIBLE_DEVICES=$cvdStr (docker\.env FASS_GPU_
# CVD, exported by compose.cython.gpu.yaml) is what makes $pin CUDA 0. Edit
# = change the order, then: docker compose -p fass-cython -f
# docker\compose.cython.yaml -f docker\compose.cython.gpu.yaml -f $gpuLocal up -d
services:
  fass:
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              device_ids: [$idsStr]
              capabilities: [gpu]
"@, (New-Object Text.UTF8Encoding $false))
            Set-EnvKey "FASS_GPU_CVD" $cvdStr
            Remove-EnvKey "FASS_GPU_COUNT"
            Remove-EnvKey "FASS_GPU_PIN"
            Write-Host ("GPU list for the container: host GPU $pin = 0, the rest = 1..N (device_ids [$idsStr]; CUDA_VISIBLE_DEVICES=$cvdStr)") -ForegroundColor Green
        }
    } else {
        Write-Host "GPU kept OFF for fass (CPU-only stack) - the cards stay for other work." -ForegroundColor Cyan
    }
}

# ---- LLM (user rule 2026-11-27, docker path: the same ask as native). The
# stack seeds docker-data-cython\config\config.json on its FIRST up, so on a
# fresh box there is no file to write yet — the pointer prints, and the ask
# runs on the NEXT install run (file present) or from the Config tab.
Step "LLM"
$cfg = "docker-data-cython\config\config.json"
if (Test-Path $cfg) {
    $hasLlm = if ($Llm -eq "ask") { Ask "do you have an LLM endpoint fass should use? (yes/no)" "no" } else { $Llm }
    if ($hasLlm -eq "yes") { Set-LlmInConfig $cfg }
    else { Write-Host "no LLM set - generation runs rule-based. Add it anytime: Config tab -> LLM (provider, host, port, model, key)." -ForegroundColor Cyan }
} else {
    Write-Host "no $cfg yet (the stack seeds it on first up) - set the LLM after the stack is up: Config tab -> LLM, then re-run this installer." -ForegroundColor Yellow
}

# config.json gpu.enabled (the UI's GPU toggle) must match the choice;
# with the 2026-11-27 pin rule the encode device is 0 (the granted card is
# in-container id 0 — it is the FIRST entry of the device_ids list).
Step "config: gpu.enabled"
$cfg = "docker-data-cython\config\config.json"
if (Test-Path $cfg) {
    $raw = Get-Content $cfg -Raw
    $want = if ($useGpu) { "true" } else { "false" }
    $fixed = $raw -replace '("gpu"\s*:\s*\{[^}]*?"enabled"\s*:\s*)(true|false)', "`$1$want"
    if ($useGpu) {
        if ($fixed -match '"device"\s*:') {
            $fixed = $fixed -replace '("gpu"\s*:\s*\{[^}]*?"device"\s*:\s*)"[^"]*"', '$1"0"'
        } else {
            $fixed = $fixed -replace '("gpu"\s*:\s*\{)', '$1"device": "0", '
        }
    }
    if ($fixed -ne $raw) {
        [IO.File]::WriteAllText((Join-Path $Repo $cfg), $fixed, (New-Object Text.UTF8Encoding $false))
        Write-Host "gpu.enabled -> $want$(if ($useGpu) { ' + device 0' })"
    } else { Write-Host "gpu.enabled already $want" }
} else {
    Write-Host "no $cfg yet - the stack seeds it on first up; set it from the Config tab" -ForegroundColor Yellow
}

# config.json streaming.http_base_url stays EMPTY on this stack (user
# decision 2026-11-25): no Apache sidecar - the Player tab's URLs are
# same-origin and fass's built-in /http/ route serves the stream tree.
# The key is only ensured present (an older seed may lack it; a stale
# localhost:8080 default is cleared). To use the sidecar instead, set it
# to the sidecar's published URL (see docker/compose.yaml fass-http).
Step "config: streaming.http_base_url"
if (Test-Path $cfg) {
    $raw = Get-Content $cfg -Raw
    $fixed = $raw -replace '"http_base_url"\s*:\s*"http://localhost:8080"', '"http_base_url": ""'
    if ($fixed -notmatch '"http_base_url"') {
        $fixed = $fixed -replace '("streaming"\s*:\s*\{)', '$1"http_base_url": "", '
    }
    if ($fixed -ne $raw) {
        Set-Content $cfg $fixed -Encoding UTF8
        Write-Host "streaming.http_base_url -> empty (fass serves /http/ itself)"
    } else { Write-Host "streaming.http_base_url already set (leave as-is)" }
}

# bring the stack up with the right file set
# ($args is a RESERVED automatic variable - never splat it; $dargs is ours)
Step "docker compose up"
$dargs = @("compose", "-p", "fass-cython", "-f", "docker\compose.cython.yaml")
if ($useGpu) {
    # gpu overlay (wsl libs + CVD) + the machine-local device_ids list
    # (granted card FIRST = container GPU 0, the rest follow as 1..N)
    $dargs += @("-f", "docker\compose.cython.gpu.yaml")
    if (Test-Path "docker\compose.local.cython.gpu.yaml") {
        $dargs += @("-f", "docker\compose.local.cython.gpu.yaml")
    }
}
$dargs += @("up", "-d")
Write-Host ("docker " + ($dargs -join " ")) -ForegroundColor Cyan
& docker @dargs
exit $LASTEXITCODE
