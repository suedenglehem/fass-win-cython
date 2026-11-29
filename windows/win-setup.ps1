# fass native-Windows setup — one-time, idempotent.
#
#   powershell -ExecutionPolicy Bypass -File windows\win-setup.ps1
#
# Creates the venv (.venv), installs the runtime deps (requirements.txt), makes
# the volume dirs (media\input, media\output — the native stand-in for
# the container's /input and /output), and probes the binaries the
# deployment expects: the bundled FFmpeg + TSDuck (under windows\),
# nvidia-smi (the GPU path), and the CUDA/NVENC filters in the ffmpeg
# build. Nothing here needs admin rights.
#
# After this, start the service with:  powershell -File windows\serve.ps1
param(
    [string]$Python = "py -3.14"   # override: -Python "python" or a full path
)

$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot
Set-Location $Repo

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }

Step "venv"
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    $bundle = Join-Path $PSScriptRoot "venv-cp314-win64.zip"
    if (Test-Path $bundle) {
        # BUNDLED runtime (user rule 2026-11-27: no Python, no version hunt,
        # no pip on the client): the zip IS the runtime - python.org
        # redistributable 3.14 + every requirements.txt dep, laid out so
        # .venv\Scripts\python.exe works exactly like a venv. Extract, done.
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($bundle, (Join-Path $Repo ".venv"))
        & (Join-Path $Repo ".venv\Scripts\python.exe") -c "import sys; assert sys.version_info[:2] == (3, 14), sys.version"
        if ($LASTEXITCODE) { throw "bundled runtime did not start" }
        Write-Host "    bundled Python 3.14 runtime extracted (no system Python needed)"
    } else {
        # no bundle in the tree (source checkout): classic venv from a system Python
        $py = $Python -split ' ',2
        & $py[0] @($py[1..($py.Count-1)] | Where-Object { $_ }) -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
    }
}
$PY = Join-Path $Repo ".venv\Scripts\python.exe"

Step "install runtime deps (requirements.txt)"
# Compiled distribution: fass/rag ship as .pyd extensions, nothing is
# pip-installed from source — only the third-party runtime deps.
# storage deps (paramiko/boto3) power the remote-volume feature,
# psutil powers the GPU sampler and the kill-tree escalation.
# The bundle ships them all - pip only runs for a classic-venv install.
if (Test-Path ".venv\Lib\site-packages\fastapi") {
    Write-Host "    deps ship in the bundle - pip skipped"
} else {
    & $PY -m pip install -r requirements.txt --quiet --disable-pip-version-check
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

Step "volume dirs"
foreach ($d in "media\input", "media\output") {
    New-Item -ItemType Directory -Force -Path (Join-Path $Repo $d) | Out-Null
    Write-Host "    $d"
}

Step "db config"
# native rule (user 2026-11-26: "standalone must use sqlite3"; reinforced
# 2026-11-28 after native booted on the postgres default): the native
# deployment ALWAYS runs sqlite. Missing config: seed the sqlite + rag
# defaults. EXISTING config: its db section is REPAIRED in place when it
# does not say sqlite — configs written before this seed existed (the
# install/Config-tab flows) carry host/port/user keys and NO engine,
# which defaults to postgres: native has no fass-db service, the connect
# fails open and the Runs history/settings mirror silently never lands.
# The repair sets engine + database only (every other key of the config
# survives; the postgres keys stay for the Config tab's form, sqlite
# ignores them). A deliberate Config-tab switch to postgres stays live
# until the next setup run, which restores the native posture.
$cfg = Join-Path $Repo ".fass-config.json"
if (-not (Test-Path $cfg)) {
    # WriteAllText = UTF-8 WITHOUT BOM (config.py reads plain utf-8 — a BOM
    # from Out-File -Encoding utf8 would make json.loads choke on it).
    # rag enabled by default (same posture as the compose deployment): it
    # fails open until windows\rag-serve.ps1 has the container up.
    # streaming.http_base_url "" = no fass-http sidecar (native has none):
    # the Player-tab URLs derive from the server origin and fass serves
    # the stream tree itself (the /http/ route).
    [IO.File]::WriteAllText($cfg, '{"db": {"engine": "sqlite", "database": "data/fass.db"}, "rag": {"enabled": true, "url": "http://127.0.0.1:8100"}, "streaming": {"http_base_url": ""}}')
    Write-Host "    sqlite + rag defaults written: $cfg"
} else {
    $o = Get-Content $cfg -Raw | ConvertFrom-Json
    $ok = $false
    if (-not $o.PSObject.Properties["db"]) {
        $o | Add-Member NoteProperty db ([pscustomobject]@{ engine = "sqlite"; database = "data/fass.db" })
        $ok = $true
    } elseif ("$($o.db.engine)" -ne "sqlite") {
        if ($o.db.PSObject.Properties["engine"]) { $o.db.engine = "sqlite" } `
            else { $o.db | Add-Member NoteProperty engine "sqlite" }
        if ($o.db.PSObject.Properties["database"]) { $o.db.database = "data/fass.db" } `
            else { $o.db | Add-Member NoteProperty database "data/fass.db" }
        $ok = $true
    }
    # rag (native posture = enabled, same as the compose deployment): a
    # config without a rag section runs RAG-OFF (RagConfig.enabled
    # defaults false), and with the DEFAULT url (http://fass-rag:8100 —
    # the compose service name) it would not reach the native RAG
    # anyway. The repair adds/fixes ONLY these two keys (timeout_ms,
    # top_k, corpus... of an existing section survive); the port follows
    # .fass-ports when install.ps1 moved it.
    $ragPort = 8100
    $ports = Join-Path $Repo ".fass-ports"
    if (Test-Path $ports) {
        $tk = @((Get-Content $ports -Raw) -split '\s+' | Where-Object { $_ })
        if ($tk.Count -ge 2) { $ragPort = $tk[1] }
    }
    $ragUrl = "http://127.0.0.1:" + $ragPort
    if (-not $o.PSObject.Properties["rag"]) {
        $o | Add-Member NoteProperty rag ([pscustomobject]@{ enabled = $true; url = $ragUrl })
        $ok = $true
    } else {
        if (-not [bool]$o.rag.enabled) { $o.rag | Add-Member -Force NoteProperty enabled $true; $ok = $true }
        if ("$($o.rag.url)" -notmatch "127\.0\.0\.1|localhost") {
            $o.rag | Add-Member -Force NoteProperty url $ragUrl
            $ok = $true
        }
    }
    if ($ok) {
        [IO.File]::WriteAllText($cfg, ($o | ConvertTo-Json -Depth 12), (New-Object Text.UTF8Encoding $false))
        Write-Host "    config repaired to the native rule: db=sqlite (data/fass.db), rag=enabled at $ragUrl (all other keys kept)" -ForegroundColor Green
    } else {
        Write-Host "    existing $cfg respected (sqlite + rag)"
    }
}

Step "binaries"
# The bundled builds are NOT committed (they exceed GitHub's 100 MB file
# limit) — fetch them once. Existing dirs are respected, so a custom
# drop-in (e.g. an ffmpeg rebuilt with libfdk_aac) is never overwritten.
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$ProgressPreference = "SilentlyContinue"   # IWR is crawl-slow with the bar on

function Get-Url($url, $out) {
    Write-Host "    fetching $url"
    Invoke-WebRequest -Uri $url -OutFile $out -UseBasicParsing
    if ($LASTEXITCODE) { throw "download failed: $url" }
}

# --- FFmpeg MAIN binary: the custom fdk build (libfdk_aac + NVENC + the
# *_cuda filters, suedenglehem/ffmpeg-sm_75_120-win10) — the deployment's
# primary build. The tag is PINNED (not /releases/latest — that follows
# whichever release was pushed last): the dynamic build is the "everything
# enabled" superset fass is tested against. Before 2026-11-26 the CUDA
# filters in these releases were silently broken (zero shipped); the
# fdk-cuda75-ptx ones carry all 11 incl. yadif/scale/overlay_cuda that
# play2's GPU path (sbs_hls_nvidia.ps1) needs.
$fdk = Get-ChildItem "$Repo\windows\ffmpeg-*" -Directory -ErrorAction SilentlyContinue |
       Where-Object { $_.Name -like "*fdk*" -and (Test-Path (Join-Path $_.FullName "bin\ffmpeg.exe")) } |
       Select-Object -First 1
# Auto-heal a stale pre-VCA build: the fetch respects existing dirs, so a
# build dropped before 2026-11-29 (same name, NO vca filter — e.g. the
# 26-Nov fdk-cuda75-ptx one) survives every re-setup forever and
# right-click VCA dies on "no such filter". A *fdk* dir without vca
# filters is renamed aside (the "old-" prefix keeps it out of every
# ffmpeg-* glob below); the pinned refetch below then lands the build
# that carries them. Delete windows\old-* by hand when you trust it.
if ($fdk) {
    $oldExe = Join-Path $fdk.FullName "bin\ffmpeg.exe"
    if (@(& $oldExe -hide_banner -filters 2>$null | Select-String " vca").Count -lt 2) {
        $asideName = "old-" + $fdk.Name   # Rename-Item wants a leaf name, not a path
        try {
            Rename-Item $fdk.FullName $asideName -ErrorAction Stop
            Write-Host "    stale pre-VCA build renamed aside: $($fdk.Name) -> $asideName (refetching the pinned -ptx build)" -ForegroundColor Yellow
            $fdk = $null
        } catch {
            Write-Host "    pre-VCA build present and cannot be renamed ($($_.Exception.Message)) — right-click VCA will fall back" -ForegroundColor Yellow
        }
    }
}
if (-not $fdk) {
    $rel = Invoke-RestMethod "https://api.github.com/repos/suedenglehem/ffmpeg-sm_75_120-win10/releases/tags/dynamic-fdk-cuda75-ptx" -Headers @{ "User-Agent" = "fass-win-setup"; Accept = "application/vnd.github+json" }
    $asset = $rel.assets | Where-Object { $_.name -like "FFmpeg-fdk-*.zip" } | Select-Object -First 1
    if (-not $asset) { throw "no FFmpeg-fdk-*.zip asset on $($rel.tag_name)" }
    $zip = Join-Path $env:TEMP "ffmpeg-fdk.zip"
    Get-Url $asset.browser_download_url $zip
    $tmp = Join-Path $env:TEMP "ffmpeg-fdk-extract"
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    # the release zip uses backslash entry names — PS 5.1 Expand-Archive
    # silently produces an empty tree for them, so use .NET ZipFile
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $tmp)
    $root = Join-Path $Repo ("windows\" + ($asset.name -replace '\.zip$',''))
    $dest = Join-Path $root "bin"
    New-Item -ItemType Directory -Force $dest | Out-Null
    # layout-agnostic: the ptx zips ship bin\ at the ROOT (both products);
    # older ones nested it under out\bin, the legacy flat zip had the exes
    # at the root. First match wins.
    $srcBin = @("$tmp\bin", (Join-Path $tmp "out\bin")) + @($tmp) |
              Where-Object { Test-Path (Join-Path $_ "ffmpeg.exe") } | Select-Object -First 1
    if (-not $srcBin) { throw "ffmpeg.exe not found in $asset (zip layout changed?)" }
    Copy-Item (Join-Path $srcBin "*") $dest -Recurse -Force
    foreach ($extra in "examples", "README.md") {
        foreach ($base in @($tmp, (Join-Path $tmp "out"))) {
            if (Test-Path (Join-Path $base $extra)) {
                Copy-Item (Join-Path $base $extra) $root -Recurse -Force
                break
            }
        }
    }
    Remove-Item $zip, $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "    main ffmpeg : $dest"
    # sanity: this IS the CUDA-filters build the GPU play2 path needs
    $nvs = & (Join-Path $dest "ffmpeg.exe") -hide_banner -filters 2>$null | Select-String "_cuda" | Measure-Object
    if ($nvs.Count -lt 10) {
        Write-Host "    WARNING: main ffmpeg has $($nvs.Count) *_cuda filters (expected >= 10) — play2 GPU path will fall back to CPU" -ForegroundColor Yellow
    } else {
        Write-Host "    cuda filters: $($nvs.Count) OK"
    }
    # sanity: the VCA filters too (right-click "vca" runs vca/vca_cuda;
    # the -ptx releases carry them since 2026-11-29)
    $nvca = & (Join-Path $dest "ffmpeg.exe") -hide_banner -filters 2>$null | Select-String " vca" | Measure-Object
    if ($nvca.Count -lt 2) {
        Write-Host "    WARNING: main ffmpeg has no vca filters — right-click VCA will fall back / fail; re-fetch (the pinned -ptx build ships them)" -ForegroundColor Yellow
    } else {
        Write-Host "    vca filters : $($nvca.Count) OK"
    }
}

# --- FFmpeg fallback: gyan.dev release-full (the build fass is tested against) ---
$ffDir = Get-ChildItem "$Repo\windows\ffmpeg-*" -Directory -ErrorAction SilentlyContinue |
         Where-Object { Test-Path (Join-Path $_.FullName "bin\ffmpeg.exe") } |
         Sort-Object { if ($_.Name -like "*fdk*") { 0 } elseif ($_.Name -like "*full_build*") { 1 } else { 2 } } |
         Select-Object -First 1
if (-not $ffDir) {
    # a BCJ2-packed .7z needs 7-Zip; find one or fetch the standalone console
    # extractor (7zr.exe, the official command-line 7-Zip from 7-zip.org)
    $seven = @(Get-Command 7z -ErrorAction SilentlyContinue | ForEach-Object Source) +
             @(Get-Command 7zr -ErrorAction SilentlyContinue | ForEach-Object Source) +
             @("$env:ProgramFiles\7-Zip\7z.exe", "${env:ProgramFiles(x86)}\7-Zip\7z.exe") |
             Where-Object { $_ -and (Test-Path $_) }
    if ($seven) { $seven = $seven[0] }
    else {
        $seven = Join-Path $Repo "windows\tools\7zr.exe"
        if (-not (Test-Path $seven)) {
            New-Item -ItemType Directory -Force (Split-Path $seven) | Out-Null
            Get-Url "https://www.7-zip.org/a/7zr.exe" $seven
        }
    }
    $a7z = Join-Path $Repo "windows\ffmpeg-release-full.7z"
    Get-Url "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-full.7z" $a7z
    Write-Host "    extracting (large archive, ~1 min)..."
    & $seven x $a7z "-o$Repo\windows" -y | Out-Null
    if ($LASTEXITCODE) { throw "7z extract failed" }
    Remove-Item $a7z -Force
}

# --- VMAF model files: the fdk build's libvmaf ships WITHOUT built-in
# models ("no such built-in model: vmaf_v0.6.1"), so scoring needs the
# official model files next to the main ffmpeg (serve.ps1 points
# FASS_VMAF_MODEL at model\vmaf_v0.6.1.json there). Netflix/vmaf tag
# v2.3.1, JSON form (the format libvmaf 2+/ffmpeg reads via model=path).
if ($ffDir) {
    $mdir = Join-Path $ffDir.FullName "model"
    New-Item -ItemType Directory -Force $mdir | Out-Null
    foreach ($m in "vmaf_v0.6.1.json", "vmaf_4k_v0.6.1.json") {
        $mf = Join-Path $mdir $m
        if (-not (Test-Path $mf)) {
            Get-Url "https://raw.githubusercontent.com/Netflix/vmaf/v2.3.1/model/$m" $mf
        }
    }
    Write-Host "    vmaf models : $mdir"
}

# --- TSDuck: GitHub latest Win64 portable zip (TSDuck/ drops into tduck\) ---
$tsd = Join-Path $Repo "windows\tduck\TSDuck\bin\tsp.exe"
if (-not (Test-Path $tsd)) {
    $rel = Invoke-RestMethod "https://api.github.com/repos/tsduck/tsduck/releases/latest" -Headers @{ "User-Agent" = "fass-win-setup"; Accept = "application/vnd.github+json" }
    $asset = $rel.assets | Where-Object { $_.name -like "TSDuck-Win64-*-Portable.zip" } | Select-Object -First 1
    if (-not $asset) { throw "no Win64 portable asset on $($rel.tag_name)" }
    $zip = Join-Path $env:TEMP "tsduck-portable.zip"
    Get-Url $asset.browser_download_url $zip
    $tmp = Join-Path $env:TEMP "tsduck-portable"
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
    Expand-Archive $zip $tmp
    # the zip holds a top-level TSDuck\ — it must become windows\tduck\TSDuck
    $dest = Split-Path (Split-Path (Split-Path $tsd))   # windows\tduck
    New-Item -ItemType Directory -Force $dest | Out-Null
    Move-Item (Join-Path $tmp "TSDuck") (Join-Path $dest "TSDuck")
    Remove-Item $zip, $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# --- MediaInfo CLI: official mediaarea.net build (JSON output needs
# >= 18.05 — older machine copies silently answer plain text; the PATH
# preference below shadows them) ---
$mi = Join-Path $Repo "windows\mediainfo\MediaInfo.exe"
if (-not (Test-Path $mi)) {
    $zip = Join-Path $env:TEMP "mediainfo-cli.zip"
    Get-Url "https://mediaarea.net/download/binary/mediainfo/26.10/MediaInfo_CLI_26.10_Windows_x64.zip" $zip
    New-Item -ItemType Directory -Force (Split-Path $mi) | Out-Null
    Expand-Archive $zip (Split-Path $mi)
    Remove-Item $zip -Force -ErrorAction SilentlyContinue
    Write-Host "    mediainfo : $mi"
}

# the bundled builds (serve.ps1 / the CLI prepend these to PATH)
$ff = Get-ChildItem "$Repo\windows\ffmpeg-*\bin\ffmpeg.exe" -ErrorAction SilentlyContinue |
      Sort-Object { if ($_.Directory.Parent.Name -like "*fdk*") { 0 }
                    elseif ($_.Directory.Parent.Name -like "*full_build*") { 1 }
                    else { 2 } } |
      Select-Object -First 1
if ($ff)  { Write-Host "    ffmpeg : $($ff.FullName)" }
else      { Write-Host "    ffmpeg : STILL NOT FOUND under windows\" -ForegroundColor Yellow }
$tsp = Join-Path $Repo "windows\tduck\TSDuck\bin\tsp.exe"
if (Test-Path $tsp) { Write-Host "    tsduck : $tsp" }
else      { Write-Host "    tsduck : STILL NOT FOUND under windows\tduck" -ForegroundColor Yellow }
if (Test-Path $mi) { Write-Host "    mediainfo : $mi" }
foreach ($tool in "nvidia-smi") {
    $c = Get-Command $tool -ErrorAction SilentlyContinue
    if ($c) { Write-Host "    $tool : $($c.Source)" }
    else    { Write-Host "    $tool : not on PATH — GPU features degrade to CPU" -ForegroundColor Yellow }
}

Step "ffmpeg build capabilities (NVENC / CUDA / fdk_aac)"
if ($ff) {
    $caps = & $ff.FullName -hide_banner -encoders 2>$null |
            Select-String "nvenc" | Measure-Object
    $cuda = & $ff.FullName -hide_banner -filters 2>$null |
            Select-String "_cuda|scale_npp" | Measure-Object
    $fdk = & $ff.FullName -hide_banner -encoders 2>$null |
           Select-String "libfdk_aac" | Measure-Object
    $vc = & $ff.FullName -hide_banner -filters 2>$null |
          Select-String " vca" | Measure-Object
    Write-Host "    nvenc encoders : $($caps.Count)   cuda filters : $($cuda.Count)   vca filters : $($vc.Count)"
    if ($vc.Count -lt 2) {
        Write-Host "    WARNING: main ffmpeg has no vca filters — right-click VCA will fall back / fail (the pinned -ptx build ships them)" -ForegroundColor Yellow
    }
    if ($fdk.Count -gt 0) {
        Write-Host "    libfdk_aac     : present" -ForegroundColor Green
    } else {
        Write-Host "    libfdk_aac     : not in this build - fass falls back to native 'aac'"
    }
    if ($caps.Count -eq 0) {
        Write-Host "    WARNING: this ffmpeg has no NVENC — the GPU encode path will not work" -ForegroundColor Yellow
    }
}

Step "done"
# one-command native start: ship the launcher to the repo root (idempotent,
# same copy install.ps1 makes — win-setup may run standalone too)
$fcmd = Join-Path $PSScriptRoot "fass.cmd"
if (Test-Path $fcmd) {
    Copy-Item $fcmd (Join-Path $Repo "fass.cmd") -Force
    Write-Host "    fass.cmd copied to the repo root (the one-command start)"
}
Write-Host @"

  ONE command starts it all :  fass.cmd      (native RAG :8100 + fass :8000)
  (the two launchers, for running them apart:
   start fass  :  powershell -ExecutionPolicy Bypass -File windows\serve.ps1
   start RAG   :  powershell -ExecutionPolicy Bypass -File windows\rag-local.ps1
                  (dockerized fass-rag: windows\rag-serve.ps1, corpus baked in)
                  - or no-Docker: windows\rag-local.ps1 after building
                  the corpus once (see rag\corpus\BUILD-RECIPE.md))
  then open                  :  http://localhost:8000

  volumes: media\input (files to process), media\output (results + the
  sample 'titan.mp4' stays in media\). Override with FASS_INPUT_DIR /
  FASS_OUTPUT_DIR. Bundled binaries: windows\ffmpeg-*\bin, windows\tduck.
"@
