# Enable NVIDIA GPU support in Docker Desktop (WSL2 GPU paravirtualization).
#
#   powershell -ExecutionPolicy Bypass -File windows\enable-docker-gpu.ps1
#
# What it does:
#   1. checks the host has an NVIDIA GPU (nvidia-smi)
#   2. checks Docker Desktop is installed and its daemon is reachable
#   3. sets enableGPUSupport=true in Docker Desktop's settings-store.json
#      (stops Docker Desktop first - it rewrites the file on exit), then
#      relaunches it and waits for the daemon
#   4. verifies a container can reserve the nvidia device (deploy.devices)
#      and sees /dev/dxg
#
# GUI equivalent (same setting, if you prefer clicking): Docker Desktop ->
# Settings -> Resources -> Advanced -> "GPU support" -> ON -> Apply &
# restart. Requires the WSL2 backend (this machine uses it).
#
# Nothing here needs admin rights. Reversible: set the key back to false
# in %APPDATA%\Docker\settings-store.json, or flip the GUI toggle.

$ErrorActionPreference = "Stop"

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Die($msg)  { Write-Host "FAILED: $msg" -ForegroundColor Red; exit 1 }

Step "host GPU"
$smi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if (-not $smi) { Die "no nvidia-smi on PATH - this host has no NVIDIA GPU to expose" }
$cards = & nvidia-smi --query-gpu=name --format=csv,noheader 2>$null
if (-not $cards) { Die "nvidia-smi listed no GPU" }
Write-Host ($cards | Out-String).Trim()

Step "Docker Desktop"
$store = Join-Path $env:APPDATA "Docker\settings-store.json"
if (-not (Test-Path $store)) { Die "no Docker Desktop settings at $store - install Docker Desktop first" }
$dd = Get-Process "Docker Desktop" -ErrorAction SilentlyContinue
if (-not $dd) { Write-Host "Docker Desktop is not running - starting it" -ForegroundColor Yellow }

$settings = Get-Content $store -Raw | ConvertFrom-Json
if ($settings.enableGPUSupport -eq $true) {
    Write-Host "enableGPUSupport is already true - nothing to write" -ForegroundColor Green
} else {
    Step "stop Docker Desktop (it rewrites settings on exit)"
    if ($dd) {
        taskkill /IM "Docker Desktop.exe" /T /F | Out-Null
        Start-Sleep -Seconds 5
    }
    Step "set enableGPUSupport=true"
    Add-Member -InputObject $settings -MemberType NoteProperty -Name enableGPUSupport -Value $true -Force
    $settings | ConvertTo-Json -Depth 10 | Set-Content $store -Encoding UTF8
    Write-Host "written: enableGPUSupport=true"

    Step "relaunch Docker Desktop and wait for the daemon"
    $exe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    if (-not (Test-Path $exe)) { Die "Docker Desktop.exe not at $exe - relaunch it manually" }
    Start-Process $exe
    $deadline = (Get-Date).AddSeconds(180)
    $up = $false
    while ((Get-Date) -lt $deadline) {
        docker version --format "{{.Server.Version}}" 2>$null | Out-Null
        if ($?) { $up = $true; break }
        Start-Sleep -Seconds 10
    }
    if (-not $up) { Die "Docker daemon did not come up within 180s - open Docker Desktop and retry" }
    Write-Host "daemon up"
}

Step "verify: container sees the GPU (deploy.devices + /dev/dxg)"
$probe = Join-Path $env:TEMP "fass-gpu-verify.yaml"
@'
name: fass-gpu-verify
services:
  probe:
    image: alpine:3.20
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
    volumes:
      - /usr/lib/wsl/lib:/wsllib:ro
    command: ["sh", "-c", "test -c /dev/dxg && ls /wsllib/libnvidia-encode.so.1 && ls /wsllib/nvidia-smi"]
'@ | Set-Content $probe -Encoding UTF8
$out = docker compose -f $probe run --rm probe 2>&1 | Out-String
Remove-Item $probe -ErrorAction SilentlyContinue
if ($out -match "libnvidia-encode\.so\.1" -and $out -match "nvidia-smi") {
    Write-Host "`nGPU support is LIVE: /dev/dxg + NVENC libs + nvidia-smi visible in containers." -ForegroundColor Green
    Write-Host "Run the fass docker stack WITH the GPU overlay: docker/compose.cython.gpu.yaml"
    Write-Host "And set config.json gpu.enabled=true (the Config tab owns it)."
} else {
    Write-Host "The setting is written, but the container probe did NOT see the GPU libs:" -ForegroundColor Yellow
    Write-Host $out
    Write-Host "Check: WSL2 backend on (Settings > Resources > WSL), NVIDIA driver up to date, then re-run this script."
    exit 2
}
