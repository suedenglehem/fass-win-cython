# sbs_hls_nvidia.ps1 - side-by-side comparison (SOURCE | DERIVED) as live
# HLS with an EVENT playlist (all segments kept, rewind possible), on an
# NVIDIA GPU: NVDEC decode, yadif_cuda, scale_cuda, overlay_cuda, h264_nvenc.
#
# The PowerShell twin of sbs_hls_nvidia.sh for NATIVE Windows (2026-11-26).
# Same reason it exists as sbs_hls_cpu.ps1: the dist ships ffmpeg but NOT a
# bash, and a user's box is not assumed to have Git for Windows; a "bash"
# that IS on PATH is the WSL launcher landmine. Windows PowerShell is on
# every Win10. Unlike the CPU case, the GPU twin only MEANS something with
# a CUDA-filter build (see below) — the fass play2 endpoint picks it only
# when the ffmpeg it probes actually has the whole yadif_cuda/scale_cuda/
# overlay_cuda + h264_nvenc pipeline. fass launches it as:
#   powershell -NoProfile -ExecutionPolicy Bypass -File THIS SRC DER OUT
#
# Same pipeline, same contract as the .sh — keep the two in sync:
#   .\sbs_hls_nvidia.ps1 SOURCE DERIVED [OUT_DIR]
#
# Which ffmpeg? The one on PATH, exactly like the CPU twin — the same build
# the fass endpoint probed (the probe and the run can never diverge). The
# bundled fdk build has the NVENC encoder but NO CUDA filters, so there
# the endpoint picks the CPU twin; start fass with a CUDA-filter build
# first on PATH and this twin runs it on the GPU.
#
# Optional env vars (same names as the .sh):
#   LOOP=1        loop both inputs forever (playlist then grows forever)
#   PRESET=p5     NVENC preset p1 (fastest) .. p7 (best quality)
#   AUDIO=0       audio from input 0 (source) or 1 (derived)
#   GPU=0         GPU index (as seen after CUDA_VISIBLE_DEVICES)
#   FONT=...      TTF font for the timecode — the drive-letter colon
#                 escaped (C\:/...); fass passes it exactly that way
#   VBIT=5M       video bitrate (CBR) — fass passes '<kbps>k' from the
#                 'bitrate play2 (kbps)' config field
#   VBUF=10M      video buffer size (the script's 2x VBIT)
#
# Output: OUT_DIR/stream.m3u8 + seg_NNNNN.ts
#         (H.264 1080p60, GOP 20, 5 Mbps CBR + AAC 128k, MPEG-TS segments)

param(
    [Parameter(Mandatory = $true, Position = 0)][string]$Src,
    [Parameter(Mandatory = $true, Position = 1)][string]$Der,
    [Parameter(Position = 2)][string]$Out = "hls_out"
)
$ErrorActionPreference = "Stop"

# --- options (env, same contract as the .sh) -------------------------------
$PRESET = if ($env:PRESET) { $env:PRESET } else { "p5" }
$AUDIO  = if ($env:AUDIO)  { $env:AUDIO }  else { "0" }
$GPU    = if ($env:GPU)    { $env:GPU }    else { "0" }
# drawtext needs a fontfile; the .sh's Linux default does not exist here
if (-not $env:FONT) { $env:FONT = "C:/Windows/Fonts/arial.ttf" }
# the filtergraph parser wants the drive-letter colon escaped (C\:/...)
if ($env:FONT -notlike '*\:*') { $env:FONT = $env:FONT -replace ':', '\:' }

$FPS = 60
$OW = 1920
$OH = 1080
$VBIT = if ($env:VBIT) { $env:VBIT } else { "5M" }
$VBUF = if ($env:VBUF) { $env:VBUF } else { "10M" }
$GOP = 20            # I(IDR) frame every 20 frames
$SEG = 2             # 2 s = 120 frames = 6 GOPs, segments cut on IDR

# --- 1) Find the bigger resolution (by pixel count) ------------------------
function Get-Res([string]$file) {
    # ffprobe prints the CSV line; [int] casts strip any CR (Windows CRLF)
    $line = (ffprobe -v error -select_streams v:0 `
        -show_entries stream=width,height -of csv=s=x:p=0 "$file").Trim()
    $p = $line -split 'x'
    return @([int]$p[0], [int]$p[1])
}
$r1 = Get-Res $Src; $r2 = Get-Res $Der
$W1 = $r1[0]; $H1 = $r1[1]; $W2 = $r2[0]; $H2 = $r2[1]
if ($W1 * $H1 -ge $W2 * $H2) { $W = $W1; $H = $H1 } else { $W = $W2; $H = $H2 }
Write-Output "source:  ${W1}x${H1}"
Write-Output "derived: ${W2}x${H2}"

# --- 2) Layout (mirrors the .sh exactly) -----------------------------------
# Two equal tiles (aspect of the bigger input), each inside a 1 px frame
# (input = green, output = blue), 20 px gap between the frames, a label under
# each tile, timecode at the bottom. Tile offsets are even (NV12 chroma).
$GAP = 20
$TOP = 60                               # top margin
$BOT = 180                              # bottom area: labels + timecode
# [math]::Floor everywhere, NOT [int]: bash's / truncates toward zero while
# [int] rounds (banker's) — the tiles must land on the .sh's exact pixels
$AW = [math]::Floor(($OW - $GAP - 6) / 2)   # max tile width (frames + rounding)
$AH = [math]::Floor(($OH - $TOP - $BOT - 2))  # max tile height
if ($W * $AH -ge $AW * $H) {
    $TW = $AW; $TH = [math]::Floor($H * $AW / $W)
} else {
    $TH = $AH; $TW = [math]::Floor($W * $AH / $H)
}
$TW = 2 * [math]::Floor($TW / 2); $TH = 2 * [math]::Floor($TH / 2)
$X0 = 2 * [math]::Floor(([math]::Floor(($OW - 2 * $TW - 4 - $GAP) / 2) + 2) / 2)  # left tile x
$X1 = $X0 + $TW + 2 + $GAP                                   # right tile x
$Y0 = 2 * [math]::Floor(($TOP + 1 + [math]::Floor(($AH - $TH) / 2)) / 2)           # tile y
$LY = $Y0 + $TH + 15                                         # label y
Write-Output "layout:  tiles 2x ${TW}x${TH} at x=${X0},${X1} y=${Y0} on ${OW}x${OH}"

# --- 3) Filter graph (identical to the .sh) --------------------------------
# Canvas (CPU, cheap): black 1920x1080 @60 with both frames, labels and the
# timecode in seconds, uploaded to GPU. Per input: NV12 + pinned color tags,
# upload, yadif_cuda (only frames flagged interlaced, one frame per field),
# 60 fps, scale_cuda to tile size. Tiles are overlaid inside their frames.
$COLOR = "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709"
$TC = "drawtext=fontfile='${env:FONT}':text='%{eif\:trunc(t)\:d}.%{eif\:t*100-100*trunc(t)\:d\:2} s':fontsize=48:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=10:x=(w-tw)/2:y=h-th-30"

$CANVAS = "color=c=black:s=${OW}x${OH}:r=${FPS},format=yuv420p," +
    "drawbox=x=$($X0 - 1):y=$($Y0 - 1):w=$($TW + 2):h=$($TH + 2):color=0x00FF00:t=1," +
    "drawbox=x=$($X1 - 1):y=$($Y0 - 1):w=$($TW + 2):h=$($TH + 2):color=0x0000FF:t=1," +
    "drawtext=fontfile='${env:FONT}':text=input:fontsize=36:fontcolor=white:x=${X0}+($TW-tw)/2:y=${LY}," +
    "drawtext=fontfile='${env:FONT}':text=output:fontsize=36:fontcolor=white:x=${X1}+($TW-tw)/2:y=${LY}," +
    $TC

$NORM = "format=nv12,${COLOR},hwupload_cuda," +
    "yadif_cuda=mode=send_field:parity=auto:deint=interlaced," +
    "fps=${FPS}," +
    "scale_cuda=${TW}:${TH}:interp_algo=lanczos:format=nv12"

$FILTER = "${CANVAS},format=nv12,${COLOR},hwupload_cuda[bg];" +
    "[0:v]${NORM}[a];" +
    "[1:v]${NORM}[b];" +
    "[bg][a]overlay_cuda=x=${X0}:y=${Y0}:shortest=1[t];" +
    "[t][b]overlay_cuda=x=${X1}:y=${Y0}:shortest=1,setsar=1[v]"

# --- 4) Encode + live HLS (EVENT) ------------------------------------------
# -reinit_filter 0: never rebuild the graph mid-run (rebuilds caused the
# left/right desync and the overlay_cuda CUDA context errors).
$loop = @()
if ($env:LOOP -eq "1") { $loop = @("-stream_loop", "-1") }
$hw = @("-reinit_filter", "0", "-hwaccel", "cuda", "-hwaccel_device", "gpu")
New-Item -ItemType Directory -Force $Out | Out-Null

# the ffmpeg argv as an ARRAY (no shell quoting layer): the filtergraph and
# the Windows paths go through untouched, which is what makes the .ps1 the
# sturdier of the two twins on Windows
$ffargs = @("-hide_banner", "-y")
$ffargs += @("-init_hw_device", "cuda=gpu:$GPU", "-filter_hw_device", "gpu")
foreach ($i in 0, 1) {
    $ffargs += $hw
    $ffargs += $loop
    $ffargs += @("-re", "-i", $(if ($i -eq 0) { $Src } else { $Der }))
}
$ffargs += @(
    "-filter_complex", $FILTER,
    "-map", "[v]", "-map", "${AUDIO}:a:0?",
    "-c:v", "h264_nvenc", "-preset", $PRESET, "-tune", "hq", "-profile:v", "high",
    "-rc", "cbr", "-b:v", $VBIT, "-maxrate", $VBIT, "-bufsize", $VBUF,
    "-g", "$GOP", "-no-scenecut", "1", "-forced-idr", "1", "-bf", "3",
    "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
    "-f", "hls",
    "-hls_time", "$SEG",
    "-hls_playlist_type", "event",
    "-hls_flags", "independent_segments",
    "-hls_segment_type", "mpegts",
    "-hls_segment_filename", "$Out/seg_%05d.ts",
    "$Out/stream.m3u8"
)
# the ffmpeg on PATH, exactly the build the endpoint probed (the CPU twin
# works the same way — probe and run can never diverge). serve.ps1 puts
# the bundled build on PATH; pointing PATH at a CUDA-filter build before
# starting fass makes the GPU variant live for this dist.
& ffmpeg @ffargs
exit $LASTEXITCODE
