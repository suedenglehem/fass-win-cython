# fass — natural language → validated FFmpeg commands

**Compiled Windows distribution.** This repository contains the fass
product as native code — every Python module is a compiled `.pyd`
extension (Cython, CPython 3.14, Windows amd64). No build toolchain is
needed here: clone, run one setup script, serve.

`fass` turns a plain-English editing request into a **validated** FFmpeg
command — and, by default, stops there: it never executes. A parser
(deterministic rules by default, optional LLM) produces a strict,
schema-bound *edit plan*; a deterministic planner and builder turn the
plan into an argv array. The model never produces shell — argv is the
source of truth, and a POSIX rendering is derived from it, never parsed
back.

```
instruction ──> NLU (rules | llm) ──> EditPlan (strict schema)
                                      │
                    planner (remux vs re-encode, presets, warnings)
                                      │
                            builder ──> argv: list[str]
                                      │
                render_posix (shlex.join) — display/copy only
```

Every request returns one of four structured outcomes — `ready`,
`needs_clarification`, `unsupported`, `error`. Ambiguity is a first-class
answer, never a silent partial plan.

**What it understands** (same product as the source deployment):

- **Trim / cut** (frame-accurate), **resize** (aspect-preserving, exact
  dims, letterbox), **grayscale**, **crop**, **rotate**, **speed**
  (0.25–8×, video and audio together)
- **Filter effects** — brightness / contrast / saturation, fades, blur &
  sharpen, burned-in text or live timecode, volume / loudness
  normalization, low-/high-pass, bass & treble, echo, limiter, delay
- **Transform filters** — audio dynamics (compressor, compand,
  dynaudnorm, declick, silence removal…), video cleanup (deinterlace,
  chromakey, drawbox, arbitrary-angle rotate), frame-rate, color space,
  aspect ratio — every chain validated against the filter registry,
  with semantic-trap warnings
- **Diagnostic analysis** — "detect silences", "how loud is this",
  "detect black frames", "where are the black bars", "detect
  interlacing", "detect frozen frames", "audio statistics"
- **Combiners** — crossfade, hstack/vstack, concatenate, amix, amerge,
  5.1 join
- **Quality comparison** — `compare a.mp4 against b.mp4 with psnr`
  (also ssim, VMAF): the score lands in the run log, nothing is written
- **Two-pass jobs** — shake stabilization (vidstab) and double-pass
  H.264 CPU encodes, run as one job
- **Encoding** — CPU (x264/x265) and NVIDIA **NVENC** (h264/hevc/av1)
  with hardware-decode where the active FFmpeg build supports it; HLS /
  DASH outputs; live stream destinations (`rtmp://`, `rtsp://`,
  `srt://`, `udp://`, …)

It works fully **without any LLM** — the default adapter is a
hand-written deterministic parser covering all of the above; the LLM is
an optional layer for phrasings outside the catalog (Config tab or
`FASS_LLM_*` env; no key ships with this repo).

## Install after cloning (one-time, idempotent, no admin rights)

Requires **Python 3.14 x64** — the shipped `.pyd` extensions are built
for the CPython 3.14 ABI and import under nothing else.

```powershell
git clone git@github.com:suedenglehem/fass-win-cython.git fass-win
cd fass-win
powershell -ExecutionPolicy Bypass -File windows\win-setup.ps1
```

`win-setup.ps1` creates the venv (`.venv`), installs `requirements.txt`
(fastapi, uvicorn, pydantic, …), creates the volume dirs, writes a
sqlite+RAG default config, and **fetches the bundled binaries** (not
committed — GitHub's 100 MB file limit): the custom static **fdk-cuda
FFmpeg** (libfdk_aac + NVENC + libvmaf) from
`suedenglehem/ffmpeg-sm_75_120-win10`, FFmpeg **full_build** from
gyan.dev as fallback, the latest **TSDuck** Win64 portable, **MediaInfo
CLI**, and the **VMAF** model files. Existing `windows\ffmpeg-*`
builds are respected, never overwritten.

Override the interpreter if `py -3.14` is not your launcher:
`-Python "python"` or a full path.

## Run

```powershell
powershell -File windows\serve.ps1        # web UI + JSON API on :8000
powershell -File windows\rag-local.ps1    # RAG doc service on :8100 (optional)
```

`serve.ps1` starts the server hidden, pidfile + log in `%TEMP%`,
`/healthz` probe, refuses foreign port holders, stops the previous
instance by exact PID; re-running it restarts. The bundled binaries are
prepended to PATH for the server and every ffmpeg it spawns. Open
`http://localhost:8000` — a single-page web UI (no CDN): generate,
preflight, files, runs, player, log, RAG, config.

CLI without the server:

```powershell
.venv\Scripts\python.exe -m fass "cut from 00:10 to 00:30 and resize to 720p" clip.mp4
.venv\Scripts\python.exe -m fass "replace the audio with song.mp3" clip.mp4 --asset song=song.mp4
```

**Volumes:** `media\input` (files to process) and `media\output`
(results) are the native stand-ins for the container's `/input` and
`/output`; `serve.ps1` sets `FASS_INPUT_DIR`/`FASS_OUTPUT_DIR`
(pre-set env wins). Native drive paths (`H:\videos\clip.mp4`) work as
input/output names. Execution is the deployment posture here:
`serve.ps1` sets `FASS_ALLOW_EXECUTE=1` (opt out with
`FASS_ALLOW_EXECUTE=0`).

**RAG:** `rag-local.ps1` runs the retrieval service against the ffmpeg
documentation corpus baked into `rag\corpus\` (both ffmpeg versions'
manuals + build facts, FTS5 indexes ingested — starts ready). fass
points at it by default (`http://127.0.0.1:8100`); it fails open —
generation keeps working without evidence. Rebuild an index after
editing corpus docs:
`.venv\Scripts\python.exe -m rag._cli_ingest --corpus-dir rag\corpus\ffmpeg-9.0.2`.

**GPU:** NVENC/NVDEC work on any NVIDIA card with a current driver
(nvidia-smi is read directly). Plans degrade to CPU filters for
whatever the active build's probe does not see.

## What is in this repository

```
fass\         compiled extensions (.pyd) + registry + static UI assets
rag\          compiled retrieval service (.pyd) + baked corpus (docs + indexes)
windows\      win-setup.ps1 / serve.ps1 / rag-local.ps1
requirements.txt
```

All product logic — pipeline, planner, builder, probe, registry,
schema, config, db, NLU, RAG retrieval — is compiled native code.
Five thin adapters ship as source by necessity: FastAPI/FastMCP inspect
handler signatures at import time and `python -m` needs a code object,
which compiled extensions do not provide (`fass/api.py`,
`fass/mcp_server.py`, `fass/__main__.py`, `rag/server.py`,
`rag/_cli_ingest.py`). They are route/schema wiring only.

No API keys or machine-local config ship here — point fass at your LLM
via the Config tab, env vars, or `.fass-config.json`.

## Safety

- argv arrays only — model output is schema-validated, the builder
  emits flags from a fixed vocabulary; no shell, no eval
- **no execution by default** — the service only generates; execution
  is an opt-in per deployment (this distribution sets it, see above).
  Even there, only argv from the builder's own fixed vocabulary can
  run — every flag, codec, format, filter and value is checked against
  the registry before the process starts, and paths resolve into the
  input / output volumes
- run output is served back only when the file lives inside the input
  or output volume — never a path outside them
- asset URLs are limited to an allowlist of streaming schemes
- output never overwrites the input unless the Config tab's overwrite
  option is on (default off)

The full documentation — every UI tab, the HTTP API, the MCP server,
the complete feature catalog — is in the source project's `README.md`.
