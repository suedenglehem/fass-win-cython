# fass serve launcher (native Windows) — the serve.sh equivalent:
# idempotent, pidfile-tracked, exact-PID only.
#
#   powershell -ExecutionPolicy Bypass -File windows\serve.ps1
#   powershell -ExecutionPolicy Bypass -File windows\serve.ps1 -Force
#
# Never pattern-kills: the current server is found via the pidfile, then
# (only as a fallback) by an exact command-line match for THIS venv's
# python running `-m fass serve`. If the port is held by an unrelated
# process the script refuses and exits 1.
#
# Stop manually:  Stop-Process -Id (Get-Content $env:TEMP\fass-serve.pid)
# Overrides:      -Host 0.0.0.0  -Port 8000  (or FASS_HOST / FASS_PORT)
param(
    [string]$Host_ = $env:FASS_HOST,
    [int]$Port = 0,
    [switch]$Force
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
if (-not $Host_) { $Host_ = "0.0.0.0" }
if (-not $Port) { $Port = if ($env:FASS_PORT) { [int]$env:FASS_PORT } else { 8000 } }
$PY = Join-Path $Repo ".venv\Scripts\python.exe"
$PIDFILE = Join-Path $env:TEMP "fass-serve.pid"
$LOG = Join-Path $env:TEMP "fass-serve.log"

function Test-Health {
    try {
        $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$Port/healthz" `
              -TimeoutSec 2 -ErrorAction Stop
        return $r.StatusCode -eq 200
    } catch { return $false }
}

function Test-OurServer([int]$Pid_) {
    # exact identity: this venv's python running `-m fass serve`
    try {
        $c = (Get-CimInstance Win32_Process -Filter "ProcessId = $Pid_" `
             -ErrorAction Stop).CommandLine
    } catch { return $false }
    if (-not $c) { return $false }
    $c.Replace('"', '') -match ([regex]::Escape($PY) + '\s+-m\s+fass\s+serve')
}

function Find-Pid {
    if (Test-Path $PIDFILE) {
        $p = (Get-Content $PIDFILE -ErrorAction SilentlyContinue |
              Select-Object -First 1)
        if ($p -and (Test-OurServer ([int]$p))) { return [int]$p }
    }
    foreach ($proc_ in Get-CimInstance Win32_Process -Filter "Name = 'python.exe'") {
        $cl = $proc_.CommandLine -replace '"', ''
        if ($cl -match ([regex]::Escape($PY) + '\s+-m\s+fass\s+serve')) {
            return $proc_.ProcessId
        }
    }
    return $null
}

$pid_ = Find-Pid

if ((Test-Health) -and -not $Force) {
    Write-Host "`nfass already healthy on ${Host_}:$Port$(if ($pid_) {" — PID $pid_"}). Nothing to do."
    exit 0
}

if ($pid_) {
    Write-Host "`nstopping current server PID $pid_ by exact PID"
    Stop-Process -Id $pid_ -ErrorAction SilentlyContinue
    $n = 0
    while ((Get-Process -Id $pid_ -ErrorAction SilentlyContinue) -and $n -lt 40) {
        Start-Sleep -Milliseconds 250; $n++
    }
    if (Get-Process -Id $pid_ -ErrorAction SilentlyContinue) {
        Write-Error "PID $pid_ ignored the stop — aborting (not force-killing, not relaunching)"
        exit 1
    }
}

if (Test-Health) {
    Write-Error "port $Port answers /healthz from a process we do not own — refusing to touch it"
    exit 1
}
if (-not (Test-Path $PY)) {
    Write-Error "missing $PY — run windows\win-setup.ps1 first"
    exit 1
}

Write-Host "`nlaunching fass serve on ${Host_}:$Port (log: $LOG)"
# the bundled windows\ffmpeg / TSDuck dirs join this process' PATH and
# are inherited by the server (and by every ffmpeg it spawns)
# NOTE the sort keys on the BUILD dir name (…-fdk-… / …-full_build…): the
# old form globbed windows\ffmpeg-*\bin and keyed on $_.Name — every hit is
# named "bin", so no build ever matched *fdk* and the order fell to
# filesystem enumeration (found 2026-12-02: that put the vca-static build
# FIRST, so the server ran the static build while printing the *fdk*
# preference).
$wbin = @(Get-ChildItem (Join-Path $Repo "windows\ffmpeg-*") -Directory -ErrorAction SilentlyContinue |
          Where-Object { Test-Path (Join-Path $_.FullName "bin\ffmpeg.exe") } |
          Sort-Object { if ($_.Name -like "*fdk*") { 0 }
                        elseif ($_.Name -like "*full_build*") { 1 }
                        else { 2 } } |
          ForEach-Object { (Join-Path $_.FullName "bin") })
if (Test-Path (Join-Path $Repo "windows\tduck\TSDuck\bin")) {
    $wbin += (Join-Path $Repo "windows\tduck\TSDuck\bin")
}
if (Test-Path (Join-Path $Repo "windows\mediainfo\MediaInfo.exe")) {
    $wbin += (Join-Path $Repo "windows\mediainfo")
}
# Which bundled build the server — and every ffmpeg it spawns — runs
# (Dede 2026-12-02: "switch to dynamic build on windows, it has libvmaf").
# The *fdk* dynamic build is PRIMARY: it carries the libvmaf filter AND its
# model/ library, which the vca-static build has no model dir for. Since
# 2026-12-02 the pinned dynamic-fdk-cuda75-ptx release ALSO carries the
# fork's vca/vca_cuda filters (build/vca-parity.sh 12/12 vs the static
# build), so on a current install vca, vmaf and libfdk_aac all come from
# THIS one binary. The VCA-FFmpeg build stays on PATH as the SECOND entry
# for installs that fetched an older (pre-VCA) fdk zip: FASS_FFMPEG_PREFER=vca
# puts THAT build first (vmaf then scores on whatever the vca build carries).
# FASS_FFMPEG_PREFER=vca|fdk.
$vcas = @($wbin | Where-Object {
    $exe = Join-Path $_ "ffmpeg.exe"
    (Test-Path $exe) -and ((& $exe -hide_banner -filters 2>$null | Select-String " vca" -Quiet))
})
$prefer = if ($env:FASS_FFMPEG_PREFER) { $env:FASS_FFMPEG_PREFER.Trim().ToLower() } else { "fdk" }
if (($wbin.Count -gt 1) -and $vcas) {
    if ($prefer -eq "vca") {
        $wbin = $vcas + @($wbin | Where-Object { $vcas -notcontains $_ })
        Write-Host "ffmpeg preference: vca build FIRST on PATH (FASS_FFMPEG_PREFER=vca)"
    } else {
        Write-Host "ffmpeg preference: *fdk* build FIRST (libvmaf + its model library + vca/vca_cuda since 2026-12-02 - the Files tab's vca item runs here); the vca-static build stays on PATH as the fallback for pre-VCA fdk zips"
    }
}
if ($wbin) { $env:PATH = ($wbin -join ";") + ";" + $env:PATH }

# the volume pair (the native stand-in for the container's /input and
# /output): without it a bare input name resolves against the repo root
# and every run fails "No such file". Existing env wins (serve.ps1 is a
# passive reader, same rule as the library).
foreach ($pair in @(@("FASS_INPUT_DIR", "media\input"),
                    @("FASS_OUTPUT_DIR", "media\output"))) {
    if (-not (Get-Item -ErrorAction SilentlyContinue "Env:$($pair[0])")) {
        $dir = Join-Path $Repo $pair[1]
        New-Item -ItemType Directory -Force $dir | Out-Null
        Set-Item "Env:$($pair[0])" $dir
    }
}

# Execution is the DEPLOYMENT posture: the docker image bakes
# FASS_ALLOW_EXECUTE=1, and a native service is a deployment too — fass
# generates AND runs ffmpeg. Existing env wins; opt out with
# FASS_ALLOW_EXECUTE=0 in the environment before launching.
if (-not (Get-Item -ErrorAction SilentlyContinue "Env:FASS_ALLOW_EXECUTE")) {
    Set-Item "Env:FASS_ALLOW_EXECUTE" "1"
}

# GPU pin (windows\install.ps1 asks which card fass may use and stores its
# host index in .fass-gpu-pin): exporting CUDA_VISIBLE_DEVICES=<picked>
# here makes THAT card id 0 for the server and for every ffmpeg/tsp it
# spawns — the pin the user granted, and the reason gpu.device is "0".
# No pin file (no GPUs, or GPUs kept off) = nothing exported. Existing
# env wins (passive reader, same rule as the volume pair).
$pinFile = Join-Path $Repo ".fass-gpu-pin"
if ((Test-Path $pinFile) -and -not (Get-Item -ErrorAction SilentlyContinue "Env:CUDA_VISIBLE_DEVICES")) {
    $pin = (Get-Content $pinFile -Raw -ErrorAction SilentlyContinue).Trim()
    if ($pin) {
        Set-Item "Env:CUDA_VISIBLE_DEVICES" $pin
        Write-Host "GPU pin: CUDA_VISIBLE_DEVICES=$pin (card $pin is id 0 for fass and its ffmpeg)"
    }
}

# VMAF models: the fdk build's libvmaf has NO built-in models ("no such
# built-in model: vmaf_v0.6.1"), so scoring needs the model file. The
# value rides the libvmaf model= string, whose own parser splits on ':'
# — a drive path (H:\...) dies there — so it is repo-relative with '/'
# separators (the server's cwd is $Repo). The model dir is found at the
# main ffmpeg install (same *fdk* preference as the PATH order).
# Existing env wins.
if (-not (Get-Item -ErrorAction SilentlyContinue "Env:FASS_VMAF_MODEL")) {
    $mdir = Get-ChildItem (Join-Path $Repo "windows\ffmpeg-*") -Directory -ErrorAction SilentlyContinue |
            Sort-Object { if ($_.Name -like "*fdk*") { 0 } elseif ($_.Name -like "*full_build*") { 1 } else { 2 } } |
            Where-Object { Test-Path (Join-Path $_.FullName "model\vmaf_v0.6.1.json") } |
            Select-Object -First 1
    if ($mdir) {
        Set-Item "Env:FASS_VMAF_MODEL" ("windows/" + $mdir.Name + "/model/vmaf_v0.6.1.json")
        if (Test-Path (Join-Path $mdir.FullName "model\vmaf_4k_v0.6.1.json")) {
            Set-Item "Env:FASS_VMAF_MODEL_4K" ("windows/" + $mdir.Name + "/model/vmaf_4k_v0.6.1.json")
        }
    }
}

# VMAF v1.0.16 model library (the Config tab's "vmaf 1.0" categories):
# v1 models are NOT in libvmaf's built-in registry and the ffmpeg builds
# ship only v0.6.1 (+4k) — fass loads a v1 model by path from
# FASS_VMAF_MODEL_DIR. The repo's docker/models/ carries the whole set
# (v0.6.1/neg/4k + all four v1.0.16 category files); pointing the dir
# there makes every model resolve from ONE place on the native deployment
# too. Repo-relative, '/' separators (same model=-parser reason as above;
# the server's cwd is $Repo). Existing env wins.
if (-not (Get-Item -ErrorAction SilentlyContinue "Env:FASS_VMAF_MODEL_DIR")) {
    if (Test-Path (Join-Path $Repo "docker\models\vmaf_v1.0.16_3d0h.json")) {
        Set-Item "Env:FASS_VMAF_MODEL_DIR" "docker/models"
    }
}

$p = Start-Process -FilePath $PY `
     -ArgumentList @("-m", "fass", "serve", "--host", $Host_, "--port", "$Port") `
     -WorkingDirectory $Repo `
     -RedirectStandardOutput $LOG -RedirectStandardError "$LOG.err" `
     -WindowStyle Hidden -PassThru
$pid_ = $p.Id
$pid_ | Set-Content $PIDFILE

$up = $false
for ($i = 0; $i -lt 40; $i++) {
    if (Test-Health) { $up = $true; break }
    if (-not (Get-Process -Id $pid_ -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 250
}
if ($up) {
    Write-Host "`nup — PID $pid_ (pidfile: $PIDFILE)"
    Write-Host "web UI: http://localhost:$Port"
    exit 0
}
Write-Error "server PID $pid_ did not become healthy within 10 s — last log lines:"
if (Test-Path $LOG)     { Get-Content $LOG     -Tail 20 }
if (Test-Path "$LOG.err") { Get-Content "$LOG.err" -Tail 20 }
exit 1
