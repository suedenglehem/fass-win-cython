# Regenerate fass\static\ffmpeg_full.html for the NATIVE build.
#
# Dede's rule (2026-11-28): the /ffmpeg_full.html page must describe the
# ffmpeg build the deployment ACTUALLY carries. For docker that is the
# base image (scripts\gen_ffmpeg_doc.sh); for a native Windows install it
# is the bundled windows\ffmpeg exe the server puts first on PATH -- the
# very resolution serve.ps1 makes (fdk-preferred, then the vca-carrying
# build promoted to front). Found 2026-11-30: the Windows dist shipped
# the docker page verbatim (header named the Linux image); the native
# build has its own option set and must generate its own page.
#
#   powershell -ExecutionPolicy Bypass -File windows\gen-ffmpeg-doc.ps1
#   powershell ... -Exe D:\own\ffmpeg.exe      # explicit build instead
#
# The page template lives in scripts\gen_ffmpeg_doc.py (shared core --
# docker and native generate the SAME page, different source).
# win-setup.ps1 runs this after the ffmpeg fetch/repair, so an install
# always ends with a page describing the binary it just installed.
param(
    [string]$Exe = ""
)
$ErrorActionPreference = "Stop"
$Repo = Split-Path -Parent $PSScriptRoot

if ($Exe) {
    $ffmpeg = (Resolve-Path $Exe -ErrorAction Stop).Path
} else {
    # the exact serve.ps1 resolution (kept in lockstep with it): the *fdk*
    # build first, full_build second — keyed on the BUILD DIR name (the old
    # form keyed on $_.Name of windows\ffmpeg-*\bin, where every hit is
    # named "bin", so nothing ever matched *fdk* and the order fell to
    # filesystem enumeration). FASS_FFMPEG_PREFER=vca puts the vca-carrying
    # build first, and the page then describes THAT build.
    $wbin = @(Get-ChildItem (Join-Path $Repo "windows\ffmpeg-*") -Directory -ErrorAction SilentlyContinue |
              Where-Object { Test-Path (Join-Path $_.FullName "bin\ffmpeg.exe") } |
              Sort-Object { if ($_.Name -like "*fdk*") { 0 }
                            elseif ($_.Name -like "*full_build*") { 1 }
                            else { 2 } } |
              ForEach-Object { (Join-Path $_.FullName "bin") })
    $prefer = if ($env:FASS_FFMPEG_PREFER) { $env:FASS_FFMPEG_PREFER.Trim().ToLower() } else { "fdk" }
    if ($wbin.Count -gt 1) {
        $vcas = @($wbin | Where-Object {
            $e = Join-Path $_ "ffmpeg.exe"
            (Test-Path $e) -and ((& $e -hide_banner -filters 2>$null | Select-String " vca" -Quiet))
        })
        if ($vcas -and $prefer -eq "vca") { $wbin = $vcas + @($wbin | Where-Object { $vcas -notcontains $_ }) }
    }
    $ffmpeg = if ($wbin) { Join-Path $wbin[0] "ffmpeg.exe" } else { $null }
    if (-not $ffmpeg -or -not (Test-Path $ffmpeg)) {
        Write-Error "no bundled ffmpeg under windows\ffmpeg-*\bin (run win-setup.ps1) and no -Exe given"
        exit 1
    }
}

Write-Host "reading ffmpeg -h full from $ffmpeg ..."
$raw = New-TemporaryFile
$ver = New-TemporaryFile
try {
    & $ffmpeg -hide_banner -h full | Out-File -FilePath $raw -Encoding utf8
    (& $ffmpeg -hide_banner -version 2>$null | Select-Object -First 1) |
        Out-File -FilePath $ver -Encoding utf8
    if (-not (Get-Content $raw -First 1 -EA SilentlyContinue)) {
        Write-Error "empty -h full output from $ffmpeg"
        exit 1
    }

    # shared template needs Python: the repo venv wins, PATH python is the fallback
    $py = Join-Path $Repo ".venv\Scripts\python.exe"
    if (-not (Test-Path $py)) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $cmd) { Write-Error "no python (.venv missing and python not on PATH)"; exit 1 }
        $py = $cmd.Source
    }
    $gen = Join-Path $Repo "scripts\gen_ffmpeg_doc.py"
    if (-not (Test-Path $gen)) {
        Write-Error "missing $gen (the shared page generator)"; exit 1
    }

    # label: repo-relative when the exe lives in the tree, else full path
    if ($ffmpeg.ToLower().StartsWith($Repo.ToLower() + '\')) {
        $rel = $ffmpeg.Substring($Repo.Length).TrimStart('\')
    } else {
        $rel = $ffmpeg
    }
    $env:IMG_TAG   = $rel
    $env:IMG_LABEL = "build"
    $env:SCOPE     = "on this machine (the build the server runs)"
    $env:RAW_FILE  = $raw
    $env:VER_FILE  = $ver
    $env:OUT_FILE  = Join-Path $Repo "fass\static\ffmpeg_full.html"
    $env:GEN_DATE  = (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd")
    & $py $gen
    if ($LASTEXITCODE -ne 0) { Write-Error "generator failed"; exit 1 }
} finally {
    Remove-Item $raw, $ver -ErrorAction SilentlyContinue
}
Write-Host "done - fass\static\ffmpeg_full.html now describes $ffmpeg"
