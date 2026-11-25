#!/usr/bin/env bash
# sbs_hls_nvidia.sh - side-by-side comparison (SOURCE | DERIVED) as live HLS
# with an EVENT playlist (all segments kept, rewind possible), on an NVIDIA
# GPU: NVDEC decode, yadif_cuda, scale_cuda, overlay_cuda, h264_nvenc.
#
# Usage:
#   ./sbs_hls_nvidia.sh SOURCE DERIVED [OUT_DIR]
#
# Optional env vars:
#   LOOP=1        loop both inputs forever (playlist then grows forever)
#   PRESET=p5     NVENC preset p1 (fastest) .. p7 (best quality)
#   AUDIO=0       audio from input 0 (source) or 1 (derived)
#   GPU=0         GPU index (as seen after CUDA_VISIBLE_DEVICES)
#   FONT=...      TTF font for the timecode
#   VBIT=5M       video bitrate (CBR) — fass passes it from the
#                 'bitrate play2 (kbps)' config field
#   VBUF=10M      video buffer size (the script's 2x VBIT)
#
# Output: OUT_DIR/stream.m3u8 + seg_NNNNN.ts
#         (H.264 1080p60, GOP 20, 5 Mbps CBR + AAC 128k, MPEG-TS segments)

set -euo pipefail

[ $# -ge 2 ] || { echo "Usage: $0 SOURCE DERIVED [OUT_DIR]"; exit 1; }
SRC=$1
DER=$2
OUT=${3:-hls_out}
PRESET=${PRESET:-p5}
AUDIO=${AUDIO:-0}
GPU=${GPU:-0}
FONT=${FONT:-/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf}

# Output parameters
FPS=60
OW=1920
OH=1080
VBIT=${VBIT:-5M}
VBUF=${VBUF:-10M}
GOP=20            # I(IDR) frame every 20 frames
SEG=2             # 2 s = 120 frames = 6 GOPs, segments cut on IDR

# --- 1) Find the bigger resolution (by pixel count) --------------------------
probe() {
  # tr -d '\r': Windows ffprobe prints CRLF — a trailing CR in H1/H2
  # kills the (( )) arithmetic below (native Windows play2, 2026-11-25;
  # a no-op on Linux)
  ffprobe -v error -select_streams v:0 \
    -show_entries stream=width,height -of csv=s=x:p=0 "$1" | tr -d '\r'
}
IFS=x read -r W1 H1 < <(probe "$SRC")
IFS=x read -r W2 H2 < <(probe "$DER")

if (( W1 * H1 >= W2 * H2 )); then W=$W1; H=$H1; else W=$W2; H=$H2; fi

# --- 2) Layout ---------------------------------------------------------------
# Two equal tiles (aspect of the bigger input), each inside a 1 px frame
# (input = green, output = blue), 20 px gap between the frames, a label under
# each tile, timecode at the bottom. Tile offsets are even (NV12 chroma).
GAP=20
TOP=60                               # top margin
BOT=180                              # bottom area: labels + timecode
AW=$(( (OW - GAP - 6) / 2 ))         # max tile width (frames + rounding)
AH=$(( OH - TOP - BOT - 2 ))         # max tile height
if (( W * AH >= AW * H )); then
  TW=$AW; TH=$(( H * AW / W ))
else
  TH=$AH; TW=$(( W * AH / H ))
fi
TW=$(( TW / 2 * 2 )); TH=$(( TH / 2 * 2 ))
X0=$(( ((OW - 2 * TW - 4 - GAP) / 2 + 2) / 2 * 2 ))   # left tile x
X1=$(( X0 + TW + 2 + GAP ))                          # right tile x
Y0=$(( (TOP + 1 + (AH - TH) / 2) / 2 * 2 ))          # tile y
LY=$(( Y0 + TH + 15 ))                               # label y

echo "source:  ${W1}x${H1}"
echo "derived: ${W2}x${H2}"
echo "layout:  tiles 2x ${TW}x${TH} at x=${X0},${X1} y=${Y0} on ${OW}x${OH}"

# --- 3) Filter graph ---------------------------------------------------------
# Canvas (CPU, cheap): black 1920x1080 @60 with both frames, labels and the
# timecode in seconds, uploaded to GPU. Per input: NV12 + pinned color tags,
# upload, yadif_cuda (only frames flagged interlaced, one frame per field),
# 60 fps, scale_cuda to tile size. Tiles are overlaid inside their frames.
COLOR="setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709"
TC="drawtext=fontfile='${FONT}':text='%{eif\:trunc(t)\:d}.%{eif\:t*100-100*trunc(t)\:d\:2} s':\
fontsize=48:fontcolor=white:box=1:boxcolor=black@0.6:boxborderw=10:x=(w-tw)/2:y=h-th-30"

CANVAS="color=c=black:s=${OW}x${OH}:r=${FPS},format=yuv420p,\
drawbox=x=$((X0 - 1)):y=$((Y0 - 1)):w=$((TW + 2)):h=$((TH + 2)):color=0x00FF00:t=1,\
drawbox=x=$((X1 - 1)):y=$((Y0 - 1)):w=$((TW + 2)):h=$((TH + 2)):color=0x0000FF:t=1,\
drawtext=fontfile='${FONT}':text=input:fontsize=36:fontcolor=white:x=${X0}+(${TW}-tw)/2:y=${LY},\
drawtext=fontfile='${FONT}':text=output:fontsize=36:fontcolor=white:x=${X1}+(${TW}-tw)/2:y=${LY},\
${TC}"

NORM="format=nv12,${COLOR},hwupload_cuda,\
yadif_cuda=mode=send_field:parity=auto:deint=interlaced,\
fps=${FPS},\
scale_cuda=${TW}:${TH}:interp_algo=lanczos:format=nv12"

FILTER="${CANVAS},format=nv12,${COLOR},hwupload_cuda[bg];\
[0:v]${NORM}[a];\
[1:v]${NORM}[b];\
[bg][a]overlay_cuda=x=${X0}:y=${Y0}:shortest=1[t];\
[t][b]overlay_cuda=x=${X1}:y=${Y0}:shortest=1,setsar=1[v]"

# --- 4) Encode + live HLS (EVENT) --------------------------------------------
# -reinit_filter 0: never rebuild the graph mid-run (rebuilds caused the
# left/right desync and the overlay_cuda CUDA context errors).
LOOPOPT=()
[ "${LOOP:-0}" = "1" ] && LOOPOPT=(-stream_loop -1)
HW=(-reinit_filter 0 -hwaccel cuda -hwaccel_device gpu)

mkdir -p "$OUT"

ffmpeg -hide_banner -y \
  -init_hw_device cuda=gpu:"$GPU" -filter_hw_device gpu \
  "${HW[@]}" "${LOOPOPT[@]}" -re -i "$SRC" \
  "${HW[@]}" "${LOOPOPT[@]}" -re -i "$DER" \
  -filter_complex "$FILTER" \
  -map "[v]" -map "${AUDIO}:a:0?" \
  -c:v h264_nvenc -preset "$PRESET" -tune hq -profile:v high \
  -rc cbr -b:v "$VBIT" -maxrate "$VBIT" -bufsize "$VBUF" \
  -g "$GOP" -no-scenecut 1 -forced-idr 1 -bf 3 \
  -c:a aac -b:a 128k -ar 48000 -ac 2 \
  -f hls \
  -hls_time "$SEG" \
  -hls_playlist_type event \
  -hls_flags independent_segments \
  -hls_segment_type mpegts \
  -hls_segment_filename "$OUT/seg_%05d.ts" \
  "$OUT/stream.m3u8"
