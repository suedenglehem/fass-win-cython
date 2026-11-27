# Build the bundled native runtime: windows\venv-cp314-win64.zip
# (developer tool - run on the BUILD machine, not on the client).
#
#   powershell -ExecutionPolicy Bypass -File windows\make-venv-bundle.ps1
#
# WHY: the compiled dist's .pyd extensions are cp314-only, and a venv is
# just a pointer to a system Python - so a client install used to mean
# "install Python 3.14 x64 first" (user rule 2026-11-27: no Python, no
# version hunt, no pip on the client's box). This zip IS the runtime:
#
#   Scripts\            python.org redistributable 3.14 layout (python.exe,
#                       python314.dll, Lib\ stdlib, DLLs\, vcruntime*.dll,
#                       LICENSE.txt) with the site-packages merged into
#                       Lib\site-packages\
#   ._pth               sys.path: Lib, Lib\site-packages, the repo root
#                       (hermetic - ignores PYTHONPATH/registry/system Python)
#
# The ._pth puts the repo root (..\..) and site-packages on sys.path, so
# ".venv\Scripts\python.exe -m fass ..." works from the repo root with
# zero system Python, zero env, zero pip. The Scripts\python.exe layout
# is deliberately preserved: serve.ps1 / rag-local.ps1 / the README
# commands keep working unchanged.
#
# The embeddable version is PINNED to the .pyd ABI (3.14.7). win-setup.ps1
# extracts this zip into .venv when it exists; re-run this script after
# any requirements.txt change. ASCII-only source: Windows PowerShell 5.1
# reads BOM-less .ps1 files as ANSI, so non-ASCII chars break parsing.
param(
    [string]$EmbedUrl = "https://www.python.org/ftp/python/3.14.7/python-3.14.7-amd64.zip",
    [string]$EmbedZip = ""    # use a local embeddable zip instead of downloading
)
$ErrorActionPreference = "Stop"
$Repo  = Split-Path -Parent $PSScriptRoot
$PYTAG = "python314"          # keep in lock-step with the .pyd ABI (cp314)
$Out   = Join-Path $PSScriptRoot "venv-cp314-win64.zip"
# Build INSIDE the repo: ._pth mode replaces sys.path entirely (no script
# dir), so the "..\.." repo-root entry must already point at the repo for
# the smoke test to exercise the real extracted layout.
$Build = Join-Path $Repo ".bundle-build"

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }

# ---------------------------------------------------------------- inputs
$SrcSP = Join-Path $Repo ".venv\Lib\site-packages"
if (-not (Test-Path (Join-Path $SrcSP "fastapi"))) {
    throw "no build venv with the runtime deps at .venv (run win-setup.ps1 first)"
}
if (-not $EmbedZip) {
    Step "download embeddable CPython (pinned: $EmbedUrl)"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $ProgressPreference = "SilentlyContinue"
    $EmbedZip = Join-Path $env:TEMP "python-embed.zip"
    Invoke-WebRequest -Uri $EmbedUrl -OutFile $EmbedZip -UseBasicParsing
}
if (-not (Test-Path $EmbedZip)) { throw "no embeddable zip: $EmbedZip" }

# ---------------------------------------------------------------- assemble
Step "assemble bundle tree"
Remove-Item $Build -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $Build | Out-Null
$Scripts = Join-Path $Build "Scripts"
New-Item -ItemType Directory -Force $Scripts | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
# 3.13+ "amd64.zip" is the FULL redistributable layout: python.exe +
# python314.dll + Lib\ (whole stdlib as a dir) + DLLs\ + vcruntime*.dll
# (bundled by python.org) + include/libs/Doc we do not need. It lands
# under Scripts\ so ".venv\Scripts\python.exe" stays the interpreter path.
[IO.Compression.ZipFile]::ExtractToDirectory($EmbedZip, $Scripts)
foreach ($trim in "include", "libs", "Doc", "__install__.json",
                  "Lib\test", "Lib\idlelib", "Lib\tkinter",
                  "DLLs\_tkinter.pyd", "DLLs\tk86t.dll", "DLLs\tcl86t.dll") {
    Remove-Item (Join-Path $Scripts $trim) -Recurse -Force -ErrorAction SilentlyContinue
}
# merge THIS venv's site-packages over the zip's (the zip ships pip/setuptools)
robocopy $SrcSP (Join-Path $Scripts "Lib\site-packages") /E /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "site-packages copy failed ($LASTEXITCODE)" }
$global:LASTEXITCODE = 0
# MS runtime DLLs (redistributable) — the 3.13+ zip bundles them; copy from
# System32 only if the zip lacked them (older layout)
foreach ($dll in "vcruntime140.dll", "vcruntime140_1.dll") {
    if (-not (Test-Path (Join-Path $Scripts $dll))) {
        $src = Join-Path $env:SystemRoot "System32\$dll"
        if (-not (Test-Path $src)) { throw "missing $src (needed by python314.dll)" }
        Copy-Item $src $Scripts -Force
    }
}
# ._pth = the whole sys.path, relative to Scripts\ (the ._pth mode ignores
# PYTHONPATH/PYTHONHOME/registry - a hermetic interpreter):
#   .                  Scripts (python.exe + python314.dll)
#   DLLs             stdlib extension modules (_socket, _ssl, sqlite...)
#   Lib                stdlib
#   Lib\site-packages  all deps (.pth files processed by "import site")
#   ..\..              the repo root  ->  import fass / import rag
#   the last line strips the per-user %APPDATA%\Python site that
#   "import site" adds (sys.flags.no_user_site is read at startup, so a
#   PYTHONNOUSERSITE line is too late) - a client with a pip install
#   --user past must not shadow bundle deps. sys.executable is NOT set
#   during ._pth lines, so the filter keys on APPDATA, not sys.executable.
Set-Content (Join-Path $Scripts "$PYTAG._pth") @(
    ".", "DLLs", "Lib", "Lib\site-packages", "..\..", "import site"
) -Encoding ascii
# sitecustomize runs AFTER site.main() (the only hook that sees the
# user-site entry site added) - drop the %APPDATA%\Python leak there.
Set-Content (Join-Path $Scripts "Lib\site-packages\sitecustomize.py") @'
import sys, os
_u = os.path.normcase(os.path.join(os.environ.get("APPDATA", ""), "Python"))
sys.path[:] = [p for p in sys.path if not os.path.normcase(p).startswith(_u)]
'@ -Encoding ascii

# ---------------------------------------------------------------- smoke test
Step "smoke test (imports through the bundle, from the repo root)"
$py = Join-Path $Scripts "python.exe"
& $py -c "import sys; assert sys.version_info[:2] == (3, 14), sys.version; print('python', sys.version.split()[0], 'prefix', sys.prefix)"
if ($LASTEXITCODE) { throw "bundle interpreter broken" }
Push-Location $Repo
try {
    # no -I: prove the ._pth site-packages entries work. Script lives in the
    # repo root (its dir joins sys.path[0]; the ..\.. entry does that job
    # only AFTER extraction, proven by the win-setup e2e run).
    # Multi-line -c strings die in PS 5.1 native arg passing - use a file.
    $smoke = Join-Path $Repo "_bundle_smoke.py"
    Set-Content $smoke @'
import sys
assert not any("Python31" in p for p in sys.path), f"leaks system Python: {sys.path}"
import fass, rag, fastapi, uvicorn, pydantic, httpx, psutil, mcp
import boto3, botocore, s3transfer, paramiko, cryptography, bcrypt, nacl, jwt
import psycopg2, win32api, cffi, certifi
import socket, ssl, sqlite3, _socket, select
print("imports OK:", fastapi.__version__, boto3.__version__, paramiko.__version__)
print("sys.path:", sys.path)
'@ -Encoding ascii
    & $py $smoke
    if ($LASTEXITCODE) { throw "bundle import smoke test failed" }
    Remove-Item $smoke -Force -ErrorAction SilentlyContinue
    & $py -m pip --version
    if ($LASTEXITCODE) { throw "bundle pip broken" }
} finally {
    Remove-Item $smoke -Force -ErrorAction SilentlyContinue
    Pop-Location
}

# ---------------------------------------------------------------- zip
Step "zip -> $Out"
Remove-Item $Out -Force -ErrorAction SilentlyContinue
[IO.Compression.ZipFile]::CreateFromDirectory($Build, $Out,
    [IO.Compression.CompressionLevel]::Optimal, $false)
$sz  = (Get-Item $Out).Length
$sha = (Get-FileHash $Out -Algorithm SHA256).Hash.ToLower()
Write-Host ("bundle: {0:N1} MB  sha256:{1}" -f ($sz / 1MB), $sha)
if ($sz -gt 95MB) { Write-Host "OVER 95MB - GitHub's 100MB hard file limit is near; trim site-packages" -ForegroundColor Yellow }
