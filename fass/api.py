"""FastAPI layer over the same generate() the CLI uses (web interface
after the CLI path works end to end).

PRD §9 API contract: POST /v1/commands takes an instruction, an asset map of
local file references, an output filename, a target shell, an optional
previous plan, and optional pre-collected media metadata; it returns the
structured response (status, plan, argv, rendered command, explanation,
defaults, warnings, validation results, clarifications).

Security invariants (PRD §10), all enforced by design here:
- the service NEVER executes generated commands by default — it returns
  argv, period. Execution (M6, docker deployment) is an explicit opt-in
  per deployment via FASS_ALLOW_EXECUTE, runs the argv array with the
  shell disabled, and validates every flag against the builder's
  vocabulary before a process is spawned;
- assets are local paths bound by the client; the model never sees paths;
- no media upload endpoints; nothing leaves the machine;
- target shell is POSIX only — other shells are deferred and a non-POSIX
  value is a validation error, not a best-effort render.

Run:  fass serve [--host 0.0.0.0] [--port 8000]
     (or: uvicorn fass.api:app)
"""

from __future__ import annotations

import asyncio
import base64
import fnmatch
import hmac
from functools import partial
import hashlib
import json
import mimetypes
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, Response)
from pydantic import BaseModel, ConfigDict, Field, model_validator

from fass import (bitrate, dockerctl, execute, gpu, hls, remote, vca, vmaf,
                  winproc, __version__)
from fass.binaries import ffmpeg_bin, ffprobe_bin
from fass.config import (
    BitrateConfig,
    ConfigUnavailable,
    FassConfig,
    LLMConfig,
    RemoteVolumeConfig,
    VCAConfig,
    _patch_of,
    config_path,
    load_config,
    load_config_strict,
    merge_patch,
    resolved_rag,
    save_config,
)
from fass.pipeline import generate
from fass.probe.ffprobe import (
    ffmpeg_available,
    ffprobe_available,
    parse_ffprobe_json,
    probe_ffmpeg,
)
from fass.rag.client import search as rag_search
from fass.registry import (
    REGISTRY,
    all_filter_names,
    format_option_specs,
    filter_names,
    input_schemes,
    output_schemes,
    sample_rates,
    speed_limits,
)
from fass.schema import Asset, AssetKind, EditPlan, guess_kind
from fass.nlu.rules import SUPPORTED_SUMMARY
from fass.ui import UI_HTML


class AssetRef(BaseModel):
    """An asset with an explicit kind (M3b): needed for URL inputs whose
    extension does not reveal the type (e.g. an extensionless stream)."""

    model_config = ConfigDict(extra="forbid")

    # An empty path = 'input file is not set' (main-only; user rule
    # 2026-11-28, generated-media requests). Mirrors Asset.path.
    path: str = Field(min_length=0, max_length=1024)
    kind: AssetKind | None = None


class VvizRequest(BaseModel):
    """POST /v1/vviz body (the Info/Log tab's "bitrate visualisation").

    Runs vviz_py's bitrate/GOP/frame-size chart on one video file of a
    deployment volume. ``file`` is a bare basename of the selected volume —
    the same stance as /v1/mediainfo and the /media routes. vviz reads mp4
    only, so a non-mp4 container with a supported codec (h264/hevc/av1/vp9)
    is losslessly remuxed to a temp mp4 in the output volume first (checked
    for free space), run, then deleted. ``confirm`` gates that remux for long
    files: the first call returns a 409 ``needs_confirm`` warning, the second
    (``confirm=true``) does the remux."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["input", "output"] = "input"
    file: str = Field(min_length=1, max_length=1024)
    confirm: bool = False


class VmafRequest(BaseModel):
    """POST /v1/vmaf body — the FFmpeg tab's "vmaf" button.

    Pointwise VMAF between two files: ``reference`` (the input) and
    ``distorted`` (the output) — bare basenames resolved against the
    input/output volumes like /v1/mediainfo. The distorted side is scaled
    to the reference's pixel size and interlaced sides are deinterlaced
    (yadif) — the 8-branch matrix of drafts/vmaf-pointwise.md. ``mode``
    routes the compute: "auto" (default) takes the GPU ONLY when both
    Config-tab switches are on (gpu.enabled AND gpu.vmaf_gpu — a visible
    card is not permission; it may be busy), otherwise the CPU;
    "cpu"/"gpu" pin it (a pinned "gpu" against the switches is refused
    with the switch named). The first call answers 409 with an
    advisory when the durations differ by more than 0.25 s (score over the
    shorter file on confirm) or the reference is above 4K (score at 4K
    dimensions with the 4K model on confirm); the UI re-POSTs with
    ``confirm: true``."""

    model_config = ConfigDict(extra="forbid")

    reference: str = Field(min_length=1, max_length=1024)
    distorted: str = Field(min_length=1, max_length=1024)
    mode: Literal["auto", "cpu", "gpu"] = "auto"
    confirm: bool = False


class VcaRequest(BaseModel):
    """POST /v1/vca body (the Files-tab right-click "vca" item, task #74).

    Video Complexity Analysis of one file of a deployment volume: the
    fork's ``vca`` (CPU) / ``vca_cuda`` (GPU) filter writes one CSV row
    per frame (mean low-pass DCT energy E, mean |dE| h) and the job
    turns it into the chart the Info tab embeds — no remux, no copy:
    ffmpeg reads the source in place (``-f null``, the CSV is the only
    output), so any container ffmpeg decodes works and there is no 409
    confirm loop. The filter/option set comes from the config ``vca``
    section (Config tab); ``mode`` overrides just the compute: "auto"
    (default) = vca_cuda when an sm_75+ GPU is visible, else the CPU
    filter; "cpu"/"gpu" pin it. HARD rule either way: a file at or
    under vca.cpu_max_s seconds (default 60) always runs on the CPU."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["input", "output"] = "input"
    file: str = Field(min_length=1, max_length=1024)
    mode: Literal["auto", "cpu", "gpu", "config"] = "config"


class BitrateRequest(BaseModel):
    """POST /v1/bitrate body (the Bitrate tab, 2026-12-03).

    Bitrate profile of ONE FILE: ffprobe reads every packet of its FIRST
    VIDEO TRACK (presentation time + size) and the rate over each
    ``interval_s`` window is the bytes of the packets PTS-ing into it,
    times 8, over the window — the elementary-stream rate of that track,
    the number every bitrate graph elsewhere shows. Reading the file
    once is the whole cost (seconds, not real time), which is still why
    it is a job (202 + poll) with a Stop, and why ``limit_s`` exists.
    A window reports when it closes; the file's newest window closes at
    EOF and reports too, over its true span (``partial: true`` on the
    sample when that span is shorter than ``interval_s``) — the curve
    ends where the content ends. Each sample is a window, not an
    instant: ``t`` stamps its start and ``t_end`` its true end, so the
    Bitrate tab draws the sample as a step across ``[t, t_end)`` and the
    line reaches the file's end (a point at ``t`` alone made a 10 s
    file's trace stop at 9 s). ``start_s`` starts the window grid that
    many seconds into the file — EXACTLY (packet times are known), so
    ``start_effective_s`` echoes it and the graph's x axis is the file's
    own seconds."""

    model_config = ConfigDict(extra="forbid")

    target: Literal["input", "output"] = "input"
    file: str = Field(min_length=1, max_length=1024)
    # unset = the config bitrate section
    interval_s: float | None = Field(default=None, ge=0.2, le=10.0)
    limit_s: int | None = Field(default=None, ge=0, le=21600)
    start_s: float | None = Field(
        default=None, ge=0, le=86400,
        description="start measuring this many seconds into the file "
                    "(exact — packet timestamps are read directly; the "
                    "window grid starts here)",
    )


def _strip_i_prefix(path: str) -> str:
    """Input convention (web UI): `-i <file>` names a file in the input
    folder — the `-i ` prefix is accepted everywhere a plain filename is
    (bare names resolve against $FASS_INPUT_DIR / /input at probe and run
    time). Streams and source specs never start with `-i `, so the
    stripping is pass-through for them. An empty path — 'input file is
    not set' (user rule 2026-11-28) — passes through as empty."""
    parts = path.split(None, 1)
    if parts and parts[0] == "-i" and len(parts) > 1:
        return parts[1].strip()
    return path


# --------------------------------------------- vviz (bitrate visualisation)

VVIZ_VIDEO_CODECS = frozenset({"h264", "hevc", "av1", "vp9"})
# Fixed temp basename inside the per-request workdir (vviz writes its HTML
# next to the file it reads; a space-free name avoids vviz's shell=True
# ffprobe call tripping on a user-supplied filename with spaces).
VVIZ_TMP_NAME = "vviz_src.mp4"


def _vviz_py_path() -> str:
    """The vviz_py entry point (FASS_VVIZ_PY; /opt/vviz_py/vviz.py in the
    docker build)."""
    return os.environ.get("FASS_VVIZ_PY", "/opt/vviz_py/vviz.py")


def _vviz_mp4dump() -> str:
    """The mp4dump (Bento4) executable name or path (FASS_VVIZ_MP4DUMP)."""
    return os.environ.get("FASS_VVIZ_MP4DUMP", "mp4dump")


def _vviz_remux_warn_seconds() -> float:
    """Duration above which a non-mp4 remux asks for confirmation
    (FASS_VVIZ_REMUX_WARN_SECONDS; default 1200 = 20 minutes)."""
    try:
        return float(os.environ.get("FASS_VVIZ_REMUX_WARN_SECONDS", "1200"))
    except ValueError:
        return 1200.0


def _vviz_timeout() -> float:
    """Subprocess timeout for the remux and the vviz run (FASS_VVIZ_TIMEOUT;
    default 900s — a copy-speed remux of a long clip plus vviz's per-frame
    analysis)."""
    try:
        return float(os.environ.get("FASS_VVIZ_TIMEOUT", "900"))
    except ValueError:
        return 900.0


def vviz_available() -> bool:
    """True when this build can run vviz: both the vviz_py entry point and
    the mp4dump (Bento4) binary are present. The Info/Log button stays
    available for UI gating on the codec alone, but the endpoint 503s here
    when the tool is not installed (e.g. a dev checkout without the docker
    build)."""
    return (shutil.which(_vviz_mp4dump()) is not None
            and Path(_vviz_py_path()).is_file())


def _vviz_duration(data: dict) -> float | None:
    """The probed container's duration in seconds, or None — vviz needs it to
    gate the long-remux confirmation (the ffprobe report the UI already shows
    carries it under format.duration, else the first video stream's)."""
    try:
        d = (data.get("format") or {}).get("duration")
        if d:
            return float(d)
        for s in (data.get("streams") or []):
            if s.get("codec_type") == "video" and s.get("duration"):
                return float(s["duration"])
    except (TypeError, ValueError):
        return None
    return None


def _vviz_finalize_html(html: str) -> str:
    """Adapt vviz's self-contained chart page for embedding in the fass UI.
    Two things the bare page gets wrong on its own:

    - its plotly target div is ``height:100%``, but the page's html/body and
      the div's wrapper have no height, so the percentage chain cannot
      resolve and the container collapses to zero (plotly then measures 0x0
      and falls back to a 700x450 default — the chart is effectively
      invisible, a blank white page with just the mode bar). Make the whole
      chain full-height, and pin the plot div to the iframe viewport
      (``100vw``/``100vh``) as a structure-independent backstop.
    - plotly.js's mode bar carries "Download Plotly.js HTML" / "Download
      image" buttons; the user wants everything inside the web UI. Hide the
      bar (the UI additionally embeds the page in a sandboxed iframe, so even
      a surviving button could not download or navigate)."""
    tag = ("<style>html,body{height:100%;margin:0}"
           "body>div{height:100%}"
           ".plotly-graph-div{width:100vw!important;height:100vh!important}"
           ".modebar{display:none!important}</style>")
    if "</head>" in html:
        return html.replace("</head>", tag + "</head>", 1)
    return tag + html


def _vviz_run(target: Path, title: str) -> str:
    """Run vviz_py's interactive chart on ``target`` (an mp4) and return the
    self-contained Plotly HTML it writes next to the file. vviz shells out to
    ``ffprobe``/``mp4dump`` (the ``--*-exec`` flags), uses this process's own
    interpreter for its plotly/pandas/scipy imports, and names its output
    ``<target>.html`` — the caller passes a file inside a temp workdir it
    owns and deletes, so the HTML is always readable and always cleaned up."""
    cmd = [sys.executable, _vviz_py_path(), str(target),
           "-f", "interactive",
           "--ffprobe-exec", "ffprobe",
           "--mp4dump-exec", _vviz_mp4dump(),
           "-t", title]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=_vviz_timeout(), check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HTTPException(502, f"vviz failed: {e}")
    if p.returncode != 0:
        raise HTTPException(502, "vviz failed: "
                         + (p.stderr.strip()[-2000:] or f"exit {p.returncode}"))
    html_path = Path(str(target) + ".html")
    if not html_path.is_file():
        raise HTTPException(502, "vviz produced no HTML output: "
                         + (p.stderr.strip()[-500:] or "no .html written"))
    return _vviz_finalize_html(html_path.read_text(encoding="utf-8"))


class CommandRequest(BaseModel):
    """POST /v1/commands body. Malformed bodies → 422 (FastAPI validation)."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=4000)
    assets: dict[str, str | AssetRef] = Field(
        description="asset id -> local path or stream URL "
                    "(http(s)://, rtmp(s)://, rtsp(s)://, srt://, rist://, udp://, rtp://, tcp://); "
                    "a value may be a plain string or {path, kind}; an input may be "
                    "written `-i <file>` (the web UI convention) — <file> is a name in "
                    "the input folder ($FASS_INPUT_DIR / /input), a bare name that "
                    "resolves to a previous run's result in the output folder "
                    "($FASS_OUTPUT_DIR / /output), a subfolder of the input folder "
                    "('output/filename' means /input/output/filename), or a full "
                    "path into the output folder ('/output/filename' — a previous "
                    "run's result, accepted when it exists, for chained "
                    "transcodes); "
                    "must include 'main' (the input video) — allowed to be "
                    "absent only when output_filename is set: the instruction "
                    "may then describe media generated from nothing (a lavfi "
                    "test pattern). For a quality comparison "
                    "(vmaf/psnr/ssim), 'main' is the REFERENCE (the source in the "
                    "input folder) and the DISTORTED clip is auto-detected in the "
                    "output folder (same basename as main, else the only video, "
                    "else the newest top-level video); bind an asset named "
                    "'distorted' to name the distorted file explicitly, or bind a "
                    "second video asset as the reference for the classic flow "
                    "(then 'main' is the distorted clip; the web UI binds "
                    "'distorted' from its Output field)"
    )
    output_filename: str | None = Field(
        default=None, max_length=1024,
        description="output filename, or a stream URL to send the output to "
                    "(rtmp://, rtmps://, rtsp://, rtsps://, srt://, rist://, udp://, rtp://, "
                    "tcp://, http://, https:// — http(s) derive the container from "
                    "the URL path extension, defaulting to mpegts); a name "
                    "starting with '/input/' is written into the input folder "
                    "instead of the output folder, so a later command can "
                    "reference it by bare name (chained ffmpeg processings); "
                    "a relative name with '/' is a subfolder of the output "
                    "folder ('input/filename' means /output/input/filename). "
                    "Leave unset for a quality comparison — nothing is written, "
                    "the metric score is printed in the run log"
    )
    target_shell: Literal["posix"] = "posix"
    previous_plan: EditPlan | None = None
    media: dict | None = Field(
        default=None, description="pre-collected ffprobe JSON for the input"
    )
    adapter: Literal["auto", "rules", "llm"] = "auto"
    preflight: bool = False
    verbose: bool = Field(
        default=False,
        description="verbose log mode: every pass runs with -loglevel verbose "
                    "and the run log is written to the output folder's log/ "
                    "directory (browsable at GET /v1/logs)",
    )
    generation_id: str | None = Field(
        default=None, max_length=64,
        description="client-chosen id for this generation (the web UI sends "
                    "one per Generate click): while this request is in "
                    "flight, POST /v1/commands/cancel with the same id "
                    "aborts it before any LLM reply is used — the response "
                    "then carries status 'cancelled'",
    )


class CancelRequest(BaseModel):
    """POST /v1/commands/cancel body: the generation_id the web UI sent
    with the in-flight POST /v1/commands. 404 when no generation with
    that id is in flight (already finished or unknown id)."""

    model_config = ConfigDict(extra="forbid")

    generation_id: str = Field(min_length=1, max_length=64)


class RunRequest(BaseModel):
    """POST /v1/runs body (M6): the argv ARRAY from a ready command —
    never a shell string. M10.5: a multi-pass plan posts its steps
    (every pass's argv, in execution order, the final pass last) and
    arguments stays the FINAL step's argv. An expert may hand-edit the
    rendered command in the web UI and send it as `command`: it is
    shlex-split server-side and runs through the same validation gate.
    `command` may stand alone — the batch flow (M16.6) rebuilds each
    file's command by string substitution and has no original argv to
    post, so exactly one of `arguments` / `command` must be present."""

    model_config = ConfigDict(extra="forbid")

    arguments: list[str] | None = Field(
        default=None, min_length=2, max_length=256)
    steps: list[list[str]] = Field(
        default_factory=list, max_length=8,
        description="optional: every argv of a multi-pass plan, in "
                    "execution order (the final pass last) — the run "
                    "executes them sequentially in one working directory",
    )
    timeout: float | None = Field(
        default=None, gt=0, le=86400,
        description="optional wall-clock limit in seconds (file outputs "
                    "finish on their own; streams run until stopped; "
                    "with steps the limit applies per step)",
    )
    verbose: bool = Field(
        default=False,
        description="write this run's log to the output folder's log/ "
                    "directory (the command was generated with verbose=true)",
    )
    preflight: bool = Field(
        default=False,
        description="the FFmpeg pane's preflight checkbox was on when the "
                    "run was started (recorded for the pane's boot restore "
                    "of the last run's options)",
    )
    command: str | None = Field(
        default=None,
        description="expert override of the rendered command — shlex-split "
                    "server-side, still validated by start_run",
    )
    serve_http: bool = Field(
        default=False,
        description="the output is destined for the fass-http sidecar "
                    "(M13.6): a bare local playlist (hls/dash) is placed "
                    "in the per-run stream dir {output}/http/<run-id>/ "
                    "so its segments cannot collide with other runs — "
                    "GET /v1/streams lists what the sidecar serves",
    )
    instruction: str | None = Field(
        default=None, max_length=20000,
        description="the natural-language instruction the command was "
                    "generated from — recorded in the run log footer "
                    "above the command, so the log is self-describing",
    )

    @model_validator(mode="after")
    def _steps_consistent(self) -> "RunRequest":
        if self.arguments is None and not (
                self.command and self.command.strip()):
            raise ValueError(
                "either 'arguments' or a non-blank 'command' string is "
                "required")
        for i, step in enumerate(self.steps, 1):
            if len(step) < 2:
                raise ValueError(f"steps[{i - 1}] needs at least two elements")
        if self.steps:
            if self.arguments is None:
                raise ValueError(
                    "a multi-pass run needs the final step's argv in "
                    "'arguments'")
            if self.steps[-1] != self.arguments:
                raise ValueError(
                    "arguments must be the final step's argv "
                    "(steps[-1] == arguments)")
        return self


class NohupRequest(BaseModel):
    """POST /v1/runs/nohup body (2026-12-04, Dede): the COMMAND field's
    text, run as a detached nohup SCRIPT (<run-id>.sh whose output
    appends to <run-id>.log, the log opened with the script itself first).
    NOT an argv array and never ffmpeg-validated — it is the user's own
    command line; the execution gate (FASS_ALLOW_EXECUTE) still rules."""

    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        ..., min_length=1, max_length=65536,
        description="the command-line text to run (multi-line allowed — "
                    "it becomes the script body)")


class HlsPlayRequest(BaseModel):
    """POST /v1/streams/hls-play body (M17): the Files-tab right-click
    'hls play' — transcode one volume file to a single-bitrate HLS stream
    (H.264 1080p50 at the configured video bitrate + AAC-LC 128 k, 2 s
    segments, rolling 5-segment window) into the per-source player-tree
    dir {output}/http/{BASE}/. `dir` is the pane the file was clicked in
    (input OR output); `name` its bare filename."""

    model_config = ConfigDict(extra="forbid")

    dir: Literal["input", "output"]
    name: str = Field(min_length=1, max_length=255)


def _play2_script(use_gpu: bool) -> tuple[str, str] | None:
    """(launcher, script path) for play2, deployment-agnostic (2026-11-25):
    FASS_PLAY2_DIR (explicit override), /opt/play2 (the docker images bake
    the .sh there), the package's own play2/ (the native dist ships the
    scripts inside the app tree), then the repo's tests/double_view
    (source checkout). On Windows the PowerShell twins are looked up FIRST
    and launched with powershell.exe: a bash there is not guaranteed (Git
    for Windows is optional) and a 'bash' that IS on PATH is a trap —
    C:\\Windows\\System32\\bash.exe is the WSL launcher, which runs the
    script in a Linux that never sees H:\\ and dies 127. Windows has .ps1
    twins for BOTH variants; the nvidia one only runs when the ffmpeg on
    PATH really has the CUDA filter pipeline (the endpoint gates that) —
    both twins invoke plain ffmpeg, so the probe and the script always
    see the same build (serve.ps1 puts the bundled one on PATH; pointing
    PATH at a CUDA-filter build makes the GPU variant live). The nvidia
    .sh stays bash-only for Linux/docker. None = not installed."""
    env_dir = os.environ.get("FASS_PLAY2_DIR")
    if os.name == "nt":
        # the CPU twin is the last-resort candidate even for a GPU pick:
        # an older dist tree without the nvidia .ps1 still runs (the
        # endpoint notices by name and reports the downgrade)
        names = (["sbs_hls_nvidia.ps1", "sbs_hls_cpu.ps1"] if use_gpu
                 else ["sbs_hls_cpu.ps1"])
    else:
        names = ["sbs_hls_nvidia.sh" if use_gpu else "sbs_hls_cpu.sh"]
    for name in names:
        cands = []
        if env_dir:
            cands.append(str(Path(env_dir) / name))
        if os.name != "nt":
            cands.append("/opt/play2/" + name)  # kept POSIX: the images
        here = Path(__file__).resolve().parent
        cands.append(str(here / "play2" / name))
        cands.append(str(here.parent / "tests" / "double_view" / name))
        for c in cands:
            if Path(c).is_file():
                return (("powershell" if name.endswith(".ps1")
                         else "bash"), c)
    return None


class Play2Request(BaseModel):
    """POST /v1/streams/play2 body (M25): the FFmpeg-tab 'play2' button —
    live side-by-side HLS of the current Input (left) vs Output (right)
    file, played in the Player tab. Both are bare filenames of their
    volumes (the FFmpeg tab's fields already carry the /input/ and
    /output/ prefixes, which the UI strips before the call)."""

    model_config = ConfigDict(extra="forbid")

    input: str = Field(min_length=1, max_length=255)
    output: str = Field(min_length=1, max_length=255)


class StreamPurgeRequest(BaseModel):
    """POST /v1/streams/purge body (M21): `path` — the playlist's
    output-relative path (e.g. 'http/<BASE>/<BASE>.m3u8') — purges just
    that stream's dir (the Player tab's per-row Purge button); omitted
    (or an empty body) purges the whole http/ tree. M22: `dry_run` —
    validate and count without deleting; the purge confirmation modal
    asks first and shows the file count + on-disk size."""

    model_config = ConfigDict(extra="forbid")

    path: str | None = None
    dry_run: bool = False


class LLMTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_unsaved: bool = False
    llm: LLMConfig | None = None


class RemoteTestRequest(BaseModel):
    """POST /v1/config/remote-test body: the volume and the (unsaved)
    mapping block the Config tab just typed — the llm-test precedent."""
    model_config = ConfigDict(extra="forbid")

    which: Literal["input", "output", "log", "scores"] = "input"
    remote: RemoteVolumeConfig = Field(default_factory=RemoteVolumeConfig)


class RagQueryRequest(BaseModel):
    """POST /v1/rag/query body (M11.2, PRD §9): a direct evidence lookup
    for the RAG tab. A blank (or whitespace-only) query is a 422 — the
    tab must not fire a search that can only return noise."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=2000)
    top_k: int | None = Field(default=None, ge=1,
                              description="chunks requested for this query "
                                          "(the service caps at 8, PRD §5.4)")
    source_kinds: list[str] | None = Field(
        default=None,
        description="which evidence kinds to search: manual (the FFmpeg "
                    "manuals), build_help (this build's own help output). "
                    "Default: both — the option dumps live in build_help.")
    llm: bool = Field(
        default=True,
        description="also ask the configured LLM and append its answer "
                    "(the RAG tab's 'llm' ticker; the tab sends False "
                    "while its ticker is disabled — no LLM detected)")

    @model_validator(mode="after")
    def _query_not_blank(self) -> "RagQueryRequest":
        if not self.query.strip():
            raise ValueError("query must not be whitespace-only")
        if self.source_kinds is not None:
            bad = [k for k in self.source_kinds
                   if k not in ("manual", "build_help")]
            if bad:
                raise ValueError(
                    f"unknown source kind(s): {', '.join(bad)} "
                    "(allowed: manual, build_help)")
        return self


class FrameRequest(BaseModel):
    """POST /v1/files/frame body (Files tab): the first frame of one file of
    a deployment volume, as a 360-px-high JPEG. ``file`` is a safe name in
    ``dir`` — a bare basename, or an http set's manifest subpath
    (clip/clip.m3u8, M22)."""

    model_config = ConfigDict(extra="forbid")

    dir: Literal["input", "output"] = "input"
    file: str = Field(min_length=1, max_length=1024)


class CopyToInputRequest(BaseModel):
    """POST /v1/files/copy-to-input body (Files tab, the 'to input' menu
    item on the OUTPUT pane): the bare basename of a file in the output
    volume to copy into the input volume."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=1024)


class PresetSaveRequest(BaseModel):
    """POST /v1/presets body (the FFmpeg pane's 'Save' button): the whole
    state of one successful generation — instruction, inputs, generated
    command, and everything the result pane shows — frozen into a JSON file
    in the presets dir so the command can be re-loaded with one click. The
    filename is derived server-side (md5 over instruction + inputs +
    command), so re-saving the same generation is idempotent."""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(min_length=1, max_length=4000)
    assets: dict[str, Any] = Field(
        description="asset id -> path/URL or {path, kind} — exactly what the "
                    "UI sent for /v1/commands")
    command: str = Field(min_length=1, max_length=65536)
    output_filename: str | None = Field(default=None, max_length=1024)
    adapter: str | None = None
    preflight: bool = True
    verbose: bool = False
    servehttp: bool = False
    arguments: list[str] | None = None
    summary: list[str] | None = None
    defaults: list[str] | None = None
    warnings: list[str] | None = None
    validation_level: str | None = None
    checks: list[dict] | None = None
    evidence: dict | None = None


# --------------------------------------------- caller regexp bound (M16.4)

# cybedefend fix (regex-denial-of-service, PROVEN): /v1/files `pattern` is
# a full caller regexp run with re.search over EVERY file name inline — one
# catastrophic-backtracking shape pins an API worker thread for minutes per
# file (repeatedly: the whole threadpool). A length cap alone cannot stop
# it — `(a+)+$` is 6 chars — so the PARSED pattern is refused when repeats
# nest (the (a+)+ family) or a repeat quantifies an alternation (the (a|a)+
# family): the two shapes whose backtracking is exponential. Ordinary
# filters (`.mp4$`, `clip[0-9]+`, `^title`) parse into neither and match
# exactly as before; no matcher timeout exists in re, so the bound is
# static, on the pattern itself.
_FILE_PATTERN_MAX_LEN = 256
# sre_parse opcodes are _NamedIntConstant — ints whose .name is the opcode
# ("MAX_REPEAT", "REPEAT_ONE", ...); the walk normalizes every opcode with
# _sre_op() so it works with the ints AND with plain strings (older stdlib).
_REPEAT_OPS = ("MAX_REPEAT", "MIN_REPEAT", "REPEAT_ONE")


def _sre_op(value) -> str:
    return value if isinstance(value, str) else str(getattr(value, "name", ""))


def _contains_branch(node) -> bool:
    """True when the parsed subtree holds a BRANCH (an alternation) at ANY
    depth — inside a repeat this is the (a|a)+ / (a+|b)+ family: overlap-
    ing alternatives under a quantifier backtrack exponentially."""
    if isinstance(node, list):
        return any(_contains_branch(child) for child in node)
    if isinstance(node, tuple) and node:
        if _sre_op(node[0]) == "BRANCH":
            return True
        # the subtree sits in different slots per opcode (SUBPATTERN keeps
        # its body at index 3) — walk every payload slot
        return any(_contains_branch(part) for part in node[1:])
    # re._parser's SubPattern is NOT a list subclass — its items are in .data
    items = getattr(node, "data", None)
    if isinstance(items, list):
        return any(_contains_branch(child) for child in items)
    return False


def _quantifiers_nested(items, depth: int) -> bool:
    """True when the sre-parse sequence `items` nests a quantifier inside
    another quantifier (depth >= 1) or quantifies a branch — the shapes
    whose matching is exponential on adversarial names. Walks the parse
    tree (private but stable stdlib re._parser nodes; a shape we cannot
    classify is refused too, since refusing is the safe direction)."""
    for item in items:
        if not isinstance(item, tuple) or not item:
            continue
        op = _sre_op(item[0])
        if op in _REPEAT_OPS:
            if depth >= 1:
                return True
            payload = item[1] if len(item) > 1 else None
            if op == "repeat_one":
                body = payload  # the repeated sequence itself
            else:
                # (minimum, maximum, SubPattern)
                body = payload[2] if isinstance(payload, tuple) and len(payload) >= 3 else None
            body_items = getattr(body, "data", body if isinstance(body, list) else None)
            if body_items is None:
                return True  # unclassifiable repeat — refuse
            if _quantifiers_nested(body_items, depth + 1):
                return True
            if _contains_branch(body_items):
                return True  # quantified alternation: (a|a)+, (a+|b)+
        elif op == "SUBPATTERN" and depth >= 1:
            # a group inside a repeat: its body carries the repeats that
            # make this nesting catastrophic — walk it at the same depth
            payload = item[1] if len(item) > 1 else None
            body = payload[3] if isinstance(payload, tuple) and len(payload) >= 4 else None
            body_items = getattr(body, "data", body if isinstance(body, list) else None)
            if body_items is not None and _quantifiers_nested(body_items, depth):
                return True
        elif len(item) > 1 and isinstance(item[1], (list, tuple)):
            if _quantifiers_nested(item[1], depth):
                return True
    return False


def _safe_file_pattern(pattern: str) -> re.Pattern:
    """re.compile for the Files-tab filter, after the static ReDoS bound
    above; raises HTTPException(400) with the reason (a bad pattern is
    already the route's documented 400)."""
    if len(pattern) > _FILE_PATTERN_MAX_LEN:
        raise HTTPException(
            400, f"bad pattern: too long ({len(pattern)} > "
                 f"{_FILE_PATTERN_MAX_LEN} chars)")
    try:
        import re._parser as _re_parser  # stdlib (renamed sre_parse)
        parsed = _re_parser.parse(pattern)
    except Exception:  # noqa: BLE001 - let re.compile report real regex errors
        parsed = None
    if parsed is not None and _quantifiers_nested(parsed.data, 0):
        raise HTTPException(
            400, "bad pattern: nested quantifiers or a quantified "
                 "alternation ((a+)+ / (a|a)+ shapes) can backtrack "
                 "exponentially — the Files filter refuses them")
    return re.compile(pattern)


def _llm_status() -> dict:
    """Docker-control availability for the config tab. 'worker' (not
    'manage') is what gates the Apply button: the sidecar does the swap.
    'native' = a deployment that never runs under Docker at all (the
    Windows native service — there is no container to recreate): the
    Config tab then shows one quiet line instead of the socket/sidecar
    explanation, which reads like a fault report but can never be fixed
    there. False on Linux (docker or host-venv): behavior unchanged."""
    native = sys.platform == "win32"
    if not dockerctl.manage_enabled():
        return {"manage": False, "worker": bool(dockerctl.worker_address()),
                "version": None, "container": None, "native": native,
                "error": None if native
                else "docker socket not mounted / FASS_DOCKER_MANAGE not set"}
    try:
        ver = dockerctl.engine_version()
    except dockerctl.DockerError as e:
        return {"manage": False, "worker": bool(dockerctl.worker_address()),
                "version": None, "container": None, "native": native,
                "error": str(e)}
    container = None
    try:
        container = dockerctl.find_container().get("Id", "")[:12]
    except dockerctl.DockerError:
        pass
    return {"manage": True, "worker": bool(dockerctl.worker_address()),
            "version": ver.get("Version"), "container": container,
            "native": native, "error": None}


def _llm_block_changed(old, new) -> bool:
    """Did the LLM endpoint change (a different model may or may not
    think)? The thinking toggle itself is not compared — flipping it is
    not a model switch."""
    return any(getattr(old, k) != getattr(new, k)
               for k in ("provider", "host", "port", "scheme", "model",
                         "api_key"))


def _probe_thinking(llm) -> bool | None:
    """One thinking-capability probe against an (possibly unsaved) LLM
    block: True = the model thinks, False = it does not, None =
    undetected (probe failed or endpoint unconfigured — the toggle
    stays enabled). The probe is a one-word ping, so it gets its own
    shorter timeout — a save must not wait a full request timeout."""
    from fass.nlu.llm import LLMAdapter

    timeout = min(llm.timeout, 30)
    if llm.provider == "openai":
        adapter = LLMAdapter(
            api_key=llm.api_key or None, model=llm.model or None,
            provider="openai", host=llm.host or None, port=llm.port or None,
            scheme=llm.scheme, timeout=timeout,
        )
    else:
        adapter = LLMAdapter(api_key=llm.api_key or None, model=llm.model or None,
                             timeout=timeout)
    if not adapter.available():
        return None
    return adapter.detect_thinking()


# The RAG tab's evidence budget: 6-8 chunks of 2-5KB each, human-readable.
# The pipeline's 4000-char default is sized for LLM context, not the tab.
RAG_TAB_EVIDENCE_CHARS = 24000

# The RAG tab's LLM appendix (user directive, 2026-11-13, reworded
# 2026-11-14): the verbatim query, asked of the configured LLM as
# "<query> check everything about it in ffmpeg documentation". The
# answer is appended to the bottom of the tab's reply when it comes back
# without error. Only requested when the
# tab's 'llm' ticker is on (the endpoint gates this call on body.llm).
# The appendix is an open question, not structured JSON: it runs with
# the Config tab's RAG thinking toggle (llm.rag_thinking — its own
# checkbox, independent of the command-generation 'thinking'; off by
# default), still forced off when the capability probe says the model
# does not think (thinking_supported False). Fail-open like the whole
# RAG layer: no LLM configured -> the field is absent (no field, no
# warning); any call error -> a warning line, never a 5xx.
def _rag_llm_appendix(query: str) -> dict:
    from fass.nlu.llm import LLMAdapter

    llm = load_config().llm
    if llm is None:
        return {}
    think = bool(llm.rag_thinking) and llm.thinking_supported is not False
    if llm.provider == "openai":
        adapter = LLMAdapter(
            api_key=llm.api_key or None, model=llm.model or None,
            provider="openai", host=llm.host or None, port=llm.port or None,
            scheme=llm.scheme, timeout=float(llm.timeout),
            thinking=think,
        )
    else:
        adapter = LLMAdapter(api_key=llm.api_key or None,
                             model=llm.model or None,
                             timeout=float(llm.timeout),
                             thinking=think)
    if not adapter.available():
        return {}
    prompt = query.strip() + " check everything about it in ffmpeg documentation"
    try:
        text = adapter.ask(prompt)
    except Exception as e:  # noqa: BLE001 — fail-open, see the module note
        return {"llm_warning": f"LLM answer unavailable: {e}"}
    if not text:
        return {"llm_warning": "LLM answer unavailable: empty reply"}
    return {"llm_answer": text}


# --------------------------------------------------- log retention (hourly)

LOG_PURGE_INTERVAL_S = 3600  # the cron-like sweep period


async def _log_retention_loop() -> None:
    """Hourly cleanup (M16): purge run/verbose logs older than the
    configured retention (config.log_retention_days; 0 = keep forever).
    The config is re-read on every tick, so a UI change takes effect at
    the next sweep. A bad tick must never kill the loop."""
    while True:
        try:
            days = load_config().log_retention_days
            if days > 0:
                n = execute.purge_old_logs(days)
                if n:
                    print(f"[fass] log retention: purged {n} log(s) older "
                          f"than {days} d", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # a bad tick is skipped, the loop survives
        await asyncio.sleep(LOG_PURGE_INTERVAL_S)


STREAM_PURGE_INTERVAL_S = 3600  # the cron-like sweep period


async def _stream_retention_loop() -> None:
    """Hourly cleanup: purge Player-tab stream dirs whose newest file is
    older than config.hls.cache_lifetime_days (0 = keep forever). The
    config is re-read on every tick, so a UI change takes effect at the
    next sweep. A bad tick must never kill the loop."""
    while True:
        try:
            days = load_config().hls.cache_lifetime_days
            if days > 0:
                n = execute.purge_old_streams(days)
                if n:
                    print(f"[fass] stream retention: purged {n} file(s) "
                          f"older than {days} d", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # a bad tick is skipped, the loop survives
        await asyncio.sleep(STREAM_PURGE_INTERVAL_S)


def _keys_dir() -> Path:
    """The keys dir the /keys route serves (container-local). It is
    regenerated from the config at every boot and on every config
    save — the key bytes are never persisted anywhere else."""
    return Path(os.environ.get("FASS_KEYS_DIR", "/keys"))


def _regen_encryption_keys(cfg: FassConfig) -> None:
    """(Re)generate /keys from the configured keys. Fail-soft: a
    filesystem hiccup must never break startup or a config save."""
    key = (cfg.hls.aes128_key or "").strip().lower()
    d = _keys_dir()
    keyfile = d / "encryption.key"
    infofile = d / "keyinfo.txt"
    try:
        if key:
            d.mkdir(parents=True, exist_ok=True)
            keyfile.write_bytes(bytes.fromhex(key))
            host = os.environ.get("FASS_KEY_HOST", "").strip() \
                or socket.gethostname()
            port = os.environ.get("FASS_KEY_PORT", "8000").strip() or "8000"
            # Two lines: the URI external players fetch + the absolute
            # path the in-container ffmpeg reads. No IV line — ffmpeg
            # then derives the per-segment IV from the segment sequence
            # number (the HLS spec default).
            infofile.write_text(
                f"http://{host}:{port}/keys/encryption.key\n"
                f"{keyfile}\n")
        else:
            # Blank = encryption off: drop any stale files so the /keys
            # route 404s and no encrypted state lingers.
            keyfile.unlink(missing_ok=True)
            infofile.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001
        print(f"[fass] warning: /keys regen failed: {e}", flush=True)


@asynccontextmanager
async def _app_lifespan(app: FastAPI):
    """Starts the hourly retention sweeps (run logs + Player-tab stream
    dirs; each runs once shortly after boot, then hourly) and the
    background CPU/GPU load sampler (the Runs tab's readout); cancels
    them on shutdown."""
    tasks = [asyncio.create_task(_log_retention_loop()),
             asyncio.create_task(_stream_retention_loop())]
    gpu.start_util_sampler()
    # the multicast startup check: once at boot, cached for /v1/env
    mc = multicast_status()
    on = sorted(n for n, o in mc["interfaces"].items() if o)
    if mc["ok"] is True:
        state = "ok"
    elif mc["ok"] is False:
        state = "no interface has the MULTICAST flag"
    else:
        state = "unknown (" + (mc.get("note") or "no data") + ")"
    print(f"[fass] multicast check: {state}"
          + (f" — MULTICAST on: {', '.join(on)}" if on else ""))
    # Encryption keys: /keys is derived from config (hls.aes128_key) —
    # regenerated at every boot so the served key always matches it.
    try:
        _regen_encryption_keys(load_config())
    except Exception:  # noqa: BLE001 — a broken /keys never blocks boot
        pass
    # The database bootstrap (2026-11-17, Dede): write the db setup
    # values into the config when absent, connect, create the schema,
    # seed an empty database from the files, register this worker.
    # Background + daemon — a dead or missing database must never delay
    # or block boot (the UI's 20 s /v1/db/ping poll raises the warning).
    # FASS_DB_BOOTSTRAP=0 disables it (tests, file-only deploys).
    if os.environ.get("FASS_DB_BOOTSTRAP", "") != "0":
        def _db_bootstrap() -> None:
            mod = _dbmod()
            if mod is not None:
                try:
                    mod.bootstrap()
                except Exception:  # noqa: BLE001 — fully fail-open
                    pass
            # the scores ledger's startup reconcile (Dede, 2026-12-03):
            # vanished outputs drop their rows (and score files), a
            # vanished score file downgrades the flag back to not-done
            # — per kind (vmaf and vca)
            try:
                _scores_reconcile()
            except Exception:  # noqa: BLE001 — boot never cares
                pass
        threading.Thread(target=_db_bootstrap, daemon=True).start()
    try:
        yield
    finally:
        gpu.stop_util_sampler()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass


# ------------------------------------------------- volume-folder checks (M16.6e)

# Probe answers are cached per path (a folder does not appear or vanish on
# its own within a minute, and GET /v1/config runs on every page boot).
_volumes_cache: dict[str, tuple[float, bool]] = {}
_VOLUMES_TTL = 60.0


def _volume_path_ok(path: str) -> bool:
    """A volume folder path the Config API accepts: a POSIX absolute path
    (the docker convention), or — on native Windows — a drive path
    ('H:\\media\\input', 'C:/media/input'). Off Windows the rule stays
    exactly the original startswith('/').

    The docker case must NOT trust os.name: inside the fass container the
    answer is 'posix' even when the engine's host is Windows (the folders
    there are drive paths), so a managing deployment probes the drive-path
    shape too — the check itself is still host-agnostic (the engine
    answers). (win port: the os.name gate made every H:\\ volume folder on
    a Windows host unverifiable — silently skipped, never checked.)"""
    if not path:
        return False
    if path.startswith("/"):
        return True
    is_drive = (len(path) >= 2 and path[0].isalpha() and path[1] == ":")
    if is_drive:
        from fass import dockerctl
        if dockerctl.manage_enabled():
            return True
    if os.name == "nt":
        from fass.execute import _is_drive_path
        return _is_drive_path(path)
    return False


def _volume_host_exists(path: str) -> bool | None:
    """Host existence of a volume folder. In a docker deployment the folder
    is a HOST path invisible from the container (the /input mount point
    always exists, even behind a stale mount), so the answer comes through
    the engine (a throwaway probe container); in a bare deployment the
    path is local and stat'ed directly. None = could not be verified."""
    if not _volume_path_ok(path):
        return None
    now = time.monotonic()
    hit = _volumes_cache.get(path)
    if hit and now - hit[0] < _VOLUMES_TTL:
        return hit[1]
    if dockerctl.manage_enabled():
        try:
            exists = dockerctl.host_path_exists(path)
        except dockerctl.DockerError:
            return None
    else:
        exists = os.path.isdir(path)
    _volumes_cache[path] = (now, exists)
    return exists


def _volumes_status(cfg) -> dict[str, bool | None]:
    return {name: _volume_host_exists(getattr(cfg.volumes, name))
            for name in ("input", "output", "log", "scores")}


def _check_changed_volume_dirs(body: FassConfig) -> None:
    """A volume folder the user just POINTED TO must exist on the host.

    Only paths that changed are checked: a config already saved with a
    folder that later vanished is not re-blocked on every Save (the UI's
    boot check surfaces that). Missing folder -> 400, the config file is
    not touched, and the UI reverts the form to the saved values. A
    docker engine that cannot verify the path -> 502 (fail-closed: an
    unverified save is not a safe save)."""
    old = load_config()
    for name in ("input", "output", "log", "scores"):
        new_p = getattr(body.volumes, name)
        if not _volume_path_ok(new_p) or new_p == getattr(old.volumes, name):
            continue
        exists = _volume_host_exists(new_p)
        if exists is None:
            raise HTTPException(
                502, f"cannot verify the {name} folder on the host "
                     f"({new_p}) — is the docker engine reachable?")
        if not exists:
            raise HTTPException(
                400, f"the {name} folder does not exist on the host: "
                     f"{new_p} — create it or keep the previous folder")


# ------------------------------------------------- vmaf jobs (M20: staged progress)
# A VMAF score takes minutes on a long file, so the endpoint returns a job
# (202) and a worker thread drives it: queued -> scoring (per chain) ->
# done / error / cancelled. The store is module-level (it outlives one
# create_app()); underscore keys are thread/proc handles, never served.

_vmaf_jobs: dict[str, dict] = {}
_vmaf_jobs_lock = threading.RLock()
_VMAF_JOBS_KEEP = 50

_VMAF_TIME_RX = re.compile(r"(\d+):(\d+):(\d+(?:\.\d+)?)")


def _vmaf_time_to_s(t: str) -> float:
    m = _VMAF_TIME_RX.fullmatch(t.strip())
    if m is None:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _vmaf_job_public(job: dict) -> dict:
    """The job as the UI sees it — without the underscore keys."""
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _vmaf_jobs_clear() -> None:
    """Test helper: forget every job."""
    with _vmaf_jobs_lock:
        _vmaf_jobs.clear()


# -------------------------------------------------- vca jobs (task #74)
# Same lifecycle as the vmaf jobs (202 + poll + cancel): a VCA pass
# decodes the whole file, so on a long one it runs for minutes in a
# worker thread while the UI polls the progress bar. The vmaf helpers
# (_vmaf_time_to_s, the public()/LRU pattern) are reused verbatim.

_vca_jobs: dict[str, dict] = {}
_vca_jobs_lock = threading.RLock()
_VCA_JOBS_KEEP = 50


def _vca_job_public(job: dict) -> dict:
    """The job as the UI sees it — without the underscore keys."""
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _vca_jobs_clear() -> None:
    """Test helper: forget every job."""
    with _vca_jobs_lock:
        _vca_jobs.clear()


def _vca_touch(job: dict) -> None:
    """Stamp the job's 'updated' clock (LRU order + the UI's freshness)."""
    job["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------- bitrate jobs (Bitrate tab)
# Same lifecycle as the vmaf/vca jobs (202 + poll + cancel), with one
# addition: the sample series grows WHILE the job runs, because the whole
# point is a graph that draws itself in real time. The poll therefore takes
# ?since=<n> and returns only the newer samples (a 10-minute run is 600
# points; re-serving them every second would be absurd).

_bitrate_jobs: dict[str, dict] = {}
_bitrate_jobs_lock = threading.RLock()
_BITRATE_JOBS_KEEP = 20


def _bitrate_job_public(job: dict, since: int = 0) -> dict:
    """The job as the UI sees it — underscore keys dropped, samples sliced
    from ``since`` (the poll cursor)."""
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    samples = job["samples"]
    out["samples"] = samples[since:] if since else list(samples)
    out["sent_from"] = min(max(int(since), 0), len(samples))
    out["sample_count"] = len(samples)
    return out


def _bitrate_jobs_clear() -> None:
    """Test helper: forget every job."""
    with _bitrate_jobs_lock:
        _bitrate_jobs.clear()


def _bitrate_touch(job: dict) -> None:
    job["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# What the UI shows when a bitrate run fails. Raw ffprobe/ffmpeg/tsp
# output belongs in the log — Dede, 2026-12-03, after the .avi muxer
# vomit landed in the pane: the user gets this ONE sentence and the
# pointer; the log gets everything (the error text, the EXACT commands
# that ran, and the tools' stderr tails).
_BITRATE_GENERIC_ERROR = "processing error, check log tab"


def _bitrate_log_write(lines: list[str]) -> None:
    """Append to the Bitrate log — ``{output}/log/bitrate.log``, one of
    the ``*.log`` files the Info/Log tab lists (kind ``verbose``).
    Best-effort on purpose: a logging fault must never swallow the job
    nor the error it is there to explain."""
    try:
        d = execute.verbose_log_dir()
        if d is None:
            return
        d.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with (d / "bitrate.log").open("a", encoding="utf-8") as fh:
            for ln in lines:
                fh.write(f"{stamp} {ln}\n")
    except OSError:
        pass


# ------------------------------------------- multicast (host network mode)

# The container's multicast capability, checked ONCE per process — at
# docker startup (the app lifespan calls multicast_status() and logs the
# result). For every interface listed in /sys/class/net it runs
# ``ip link show <name>`` and looks for MULTICAST in the flag list;
# ``ok`` = at least one interface has it. ``ok=None`` = could not be
# determined (no ip(8), no interfaces) — the UI renders that as a
# neutral note, not red.
_MULTICAST_CACHE: dict[str, Any] | None = None


def _probe_multicast() -> dict[str, Any]:
    if shutil.which("ip") is None:
        return {"ok": None, "interfaces": {}, "note": "ip(8) not on PATH"}
    try:
        names = sorted(p.name for p in Path("/sys/class/net").iterdir())
    except OSError:
        names = []
    interfaces: dict[str, bool] = {}
    for name in names:
        try:
            out = subprocess.run(["ip", "link", "show", name],
                                 capture_output=True, text=True, timeout=5)
        except Exception:  # noqa: BLE001 — one unreadable interface must
            continue       # not sink the whole check
        m = re.search(r"<([^>]*)>", out.stdout)
        if m:
            flags = [f.strip() for f in m.group(1).split(",")]
            interfaces[name] = "MULTICAST" in flags
    if not interfaces:
        return {"ok": None, "interfaces": {}, "note": "no interfaces"}
    return {"ok": any(interfaces.values()), "interfaces": interfaces,
            "note": None}


def multicast_status() -> dict[str, Any]:
    global _MULTICAST_CACHE
    if _MULTICAST_CACHE is None:
        _MULTICAST_CACHE = _probe_multicast()
    return _MULTICAST_CACHE


def multicast_status_clear() -> None:
    """Test helper: force the next multicast_status() to re-probe."""
    global _MULTICAST_CACHE
    _MULTICAST_CACHE = None


# ------------------------------------------------- database (2026-11-17, Dede)

# The postgres storage layer behind the Runs tab and the Config tab's
# db section (settings + runs + logs + the worker registry). fass.db
# imports psycopg2 only when the driver is present (2026-11-29: native
# sqlite installs ship without it and import fine — engine=postgres then
# fails fail-open with an honest detail), so an import failure here means
# a genuinely broken module: _dbmod() returns None and the /v1/db routes
# report that instead of 500'ing every 20 s health poll.

def _dbmod():
    """Lazy fass.db resolver; None = file-only deployment."""
    try:
        from fass import db
        return db
    except Exception:  # noqa: BLE001
        return None


def _major_version() -> str:
    """The MAJOR fass version (the part of fass.version.__version__
    before the commit-sha minor) for the file-only fallback — fass.db
    is unavailable there, but fass.version has no dependencies."""
    from fass import version
    return version.__version__.lstrip("v").rsplit(".", 1)[0]


# The score-file name the vmaf ledger stores: the job uuid plus the
# _vmaf suffix so a scores folder entry reads as a VMAF score at a
# glance (2026-12-03, Dede: "vmaf outpt file name, which will be
# uuid_vmaf.json"). The strict regex is the path-traversal gate wherever
# a stored name comes back off disk and meets the filesystem.
_VMAF_SCORE_RE = re.compile(r"[0-9a-fA-F-]{36}_vmaf\.json")
# …and the vca mirror (2026-12-03, Dede: "add vca there"): every stored
# vca score is a UUID-named CSV in the scores volume; the strict regex is
# the same traversal gate before a stored name meets the filesystem.
_VCA_SCORE_RE = re.compile(r"[0-9a-fA-F-]{36}_vca\.csv")


def _scores_dir_path() -> Path:
    """The scores volume — FASS_SCORES_DIR > the /scores mount > a
    `scores/` folder under the output volume (dev fallback). Module-level
    so the startup reconcile reaches it too; called after the output
    volume is verified, so the last resort always has a base."""
    env = os.environ.get("FASS_SCORES_DIR")
    if env:
        p = Path(env)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if Path("/scores").is_dir():
        return Path("/scores")
    p = Path(execute._output_dir()) / "scores"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _scores_reconcile() -> None:
    """Startup hygiene of the scores ledger (2026-12-03, Dede): "for each
    record if output file disappeared, remove record and if vmaf file
    exists, remove it also. if output file exists but vmaf file
    disappeared but flagged as existing, change flag from vmaf computed
    to vmaf is not done yet" — and the SAME workflow for the vca kind
    (round 7: "add button vca to Bitrate tab. same workflow. checking
    existance of files, purging orphans"). A missing output is judged at
    the ledger's recorded position under the output volume (fallback: the
    bare name there); a vanished output deletes the row AND every score
    file it names (vmaf and vca). Fail-open whole and per row — the
    reconcile is bookkeeping; boot must not care whether it ran."""
    mod = _dbmod()
    if mod is None:
        return
    try:
        rows = mod.list_score_rows()
    except Exception:  # noqa: BLE001
        return
    if not rows:
        return
    base = None
    try:
        base = execute._output_dir()
    except Exception:  # noqa: BLE001
        pass
    scores = None
    try:
        scores = _scores_dir_path()
    except Exception:  # noqa: BLE001
        pass
    kinds = (("vmaf", "vmaf_file", mod.clear_vmaf_computed, _VMAF_SCORE_RE),
             ("vca", "vca_file", mod.clear_vca_computed, _VCA_SCORE_RE))
    for row in rows:
        try:
            name = row.get("output_name") or ""
            if not name:
                continue
            rel = row.get("output_path") or name
            exists = False
            if base:
                b = Path(base)
                for cand in (b / rel, b / name):
                    try:
                        if cand.is_file():
                            exists = True
                            break
                    except OSError:
                        continue
            if not exists:
                mod.delete_score_row(name)
                for _flag, col, _clear, rx in kinds:
                    sf = row.get(col)
                    if sf and rx.fullmatch(sf) and scores is not None:
                        try:
                            (scores / sf).unlink()
                        except OSError:
                            pass
            else:
                for flag, col, clear, rx in kinds:
                    if not row.get(flag):
                        continue
                    sf = row.get(col)
                    have = bool(sf and rx.fullmatch(sf)
                                and scores is not None
                                and (scores / sf).is_file())
                    if not have:
                        clear(name)
        except Exception:  # noqa: BLE001 — one bad row never stops the pass
            continue


def _db_status() -> dict:
    """The db reachability readout shared by GET /v1/config (boot
    check) and GET /v1/db/ping (the 20 s UI poll): a cheap connect +
    SELECT 1, plus the applied schema version when up. ok=false is a
    finding, not a server error — always 200."""
    mod = _dbmod()
    if mod is None:
        return {"ok": False,
                "detail": "psycopg2 not installed (file-only mode)",
                "schema_version": None}
    try:
        ok, detail = mod.ping()
    except Exception as e:  # noqa: BLE001 — fail-open, never 500
        return {"ok": False, "detail": str(e), "schema_version": None}
    ver = None
    if ok:
        try:
            ver = mod.schema_version()
        except Exception:  # noqa: BLE001
            ver = None
        if ver is None:
            # A live but schema-less database converges HERE: the boot
            # bootstrap is a one-shot and races the database coming up
            # (compose starts the app and the db in the same call, and
            # the db is not ready on the first dial) — this 20 s poll
            # is the retry. bootstrap() is idempotent (IF NOT EXISTS
            # DDL, empty-table-only seeding), so once the schema lands
            # the version stops being None and this stops running.
            try:
                mod.bootstrap()
                ver = mod.schema_version()
            except Exception:  # noqa: BLE001 — fail-open, never 500
                ver = None
    return {"ok": ok, "detail": detail, "schema_version": ver}


def create_app() -> FastAPI:
    app = FastAPI(
        title="fass",
        version="1.0",
        description="Natural language -> validated FFmpeg commands "
                    "(argv first; execution is an explicit per-deployment opt-in).",
        lifespan=_app_lifespan,
    )

    # Master switch (Config tab -> "API/MCP" ticker, left of the API key
    # field): when the saved config has api_mcp_enabled=false, every
    # /v1/* route answers 404 — the API looks UNMAPPED, not locked, for
    # anything scanning it (404 beats 401 even with a valid key). This
    # check runs before the key gate below. The UI itself cannot re-enable
    # it: the API is the only writer and it is what is going away.
    #
    # API-key enforcement (Config tab -> API key): when the saved config
    # has api.enabled, every /v1/* route must carry
    # `Authorization: Bearer <api.key>` — anything else gets 401. The
    # config is re-read per request (the app's standing design), so
    # enabling/disabling takes effect immediately, no Apply. UI routes
    # (/, /static, /media, /keys) stay open: they serve the page and
    # player content, they are not the control API. The comparison is
    # constant-time (hmac.compare_digest) — a key is a credential.
    # Belt-and-braces: enabled with a blank stored key can only come
    # from a code path bypassing the model (load_config() falls back to
    # defaults for an invalid file, and the model rejects it on save) —
    # deny loudly anyway instead of an empty key matching an empty
    # Authorization value and silently opening the door.
    @app.middleware("http")
    async def _api_key(request, call_next):
        if request.url.path.startswith("/v1/"):
            # cybedefend fix (check-fails-open, PROVEN): this used to fall
            # back to cfg=None on a broken read, and load_config itself
            # answers DEFAULTS for unreadable/invalid files — either way
            # BOTH checks below were silently skipped and every /v1 route
            # opened unauthenticated. An unusable config is an ERROR state,
            # not "no config": the gate DENIES (401) until the operator
            # repairs the file — hand-editing config.json is the documented
            # path to change these very settings anyway.
            try:
                cfg = load_config_strict()
            except ConfigUnavailable as e:
                return JSONResponse(
                    {"detail": f"the api key gate cannot trust the config: {e}"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not cfg.api_mcp_enabled:
                return JSONResponse(
                    {"detail": "the fass api is disabled "
                               "(api_mcp_enabled=false in the config)"},
                    status_code=404,
                )
            if cfg.api.enabled:
                auth = request.headers.get("authorization", "")
                prefix = "bearer "
                provided = (auth[len(prefix):].strip()
                            if auth[:len(prefix)].lower() == prefix
                            else "")
                if not (cfg.api.key
                        and hmac.compare_digest(provided.encode("utf-8"),
                                                cfg.api.key.encode("utf-8"))):
                    return JSONResponse(
                        {"detail": "invalid or missing api key"},
                        status_code=401,
                        headers={"WWW-Authenticate": "Bearer"},
                    )
        return await call_next(request)

    # Prompt log (Info/Log tab): the last 1000 instructions the model
    # ACCEPTED (status 'ready') — newest appended last, served
    # newest-first. Persisted to {runs dir}/prompts.json (the mapped /log
    # volume in the container) so the list SURVIVES a container restart —
    # a fresh app loads what is on disk.
    def _prompts_file() -> Path:
        return execute.run_dir() / "prompts.json"

    def _load_prompt_log() -> deque:
        dq: deque = deque(maxlen=1000)
        try:
            data = json.loads(_prompts_file().read_text())
        except (OSError, ValueError):
            return dq
        if isinstance(data, list):
            dq.extend(x for x in data[-1000:]
                      if isinstance(x, dict) and "instruction" in x)
        return dq

    def _save_prompt_log() -> None:
        try:
            _prompts_file().write_text(
                json.dumps(list(app.state.prompt_log["items"])))
        except OSError:
            pass

    app.state.prompt_log = {"lock": threading.Lock(),
                            "items": _load_prompt_log()}

    def _set_stage(entry: dict, name: str) -> None:
        # The stage-report callback generate() takes (wired per request as
        # partial(_set_stage, entry) — no per-request closure): the
        # pipeline tells us which phase it is in, the UI's stage badge
        # reads it through GET /v1/commands/progress.
        entry["stage"] = name

    # In-flight generation records (the UI's Generate→Cancel swap + the
    # live stage badge): generation_id -> {"cancel": threading.Event,
    # "stage": str}. Registered for the duration of the POST
    # /v1/commands handler and popped on completion, so a stale id can
    # never cancel or report on a later generation.
    app.state.generation_cancels = {"lock": threading.Lock(), "items": {}}

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.post("/v1/commands")
    def create_command(body: CommandRequest):
        # An EMPTY INPUT is allowed when an OUTPUT is set (2026-11-28,
        # Dede): the instruction may describe media generated from nothing
        # ('generate video using lavfi…', 'generate a test pattern').
        # generate() appends the ', input file is not set' fact, the
        # ruleset then declines honestly and the LLM is invited to pick
        # the right generator. Without an output there is nothing to
        # generate INTO, so 'main' stays required.
        has_output = bool((body.output_filename or "").strip())
        if "main" not in body.assets and not has_output:
            raise HTTPException(422, "assets must include 'main' (the input video)")
        try:
            assets = {}
            for aid, ref in body.assets.items():
                path = _strip_i_prefix(ref.path if isinstance(ref, AssetRef) else ref)
                if not path.strip():
                    # an empty asset field is NO asset (a form field left
                    # blank); the empty-main case then lands in the gate
                    # below instead of a pydantic min_length 422
                    continue
                kind = (ref.kind if isinstance(ref, AssetRef) else None) or guess_kind(path)
                assets[aid] = Asset(path=path, kind=kind)
        except ValueError as e:  # pydantic ValidationError is a ValueError
            raise HTTPException(422, f"invalid asset reference: {e}")
        if "main" not in assets and not has_output:
            raise HTTPException(422, "assets must include 'main' (the input video)")
        # The watermark must be an image (2026-11-19, Dede: the UI field
        # refuses non-images; this is the same gate for /v1/* clients).
        # guess_kind classified it above: video/audio/subtitle/lavfi names
        # never land on IMAGE, so anything but an image extension
        # (schema/plan.py IMAGE_EXTENSIONS) is refused. An explicit
        # kind=image is the trusted escape hatch (the CLI's --watermark
        # uses it; the fass MCP server never passes through this route).
        wm = assets.get("watermark")
        if wm is not None and wm.kind is not AssetKind.IMAGE:
            raise HTTPException(
                422,
                "assets.watermark must name an image file "
                f"(.png .jpg .jpeg .webp .gif .bmp) — got: {wm.path}")

        media = parse_ffprobe_json(body.media) if body.media else None
        cancel = None
        progress = None
        if body.generation_id:
            entry = {"cancel": threading.Event(), "stage": "started"}
            with app.state.generation_cancels["lock"]:
                app.state.generation_cancels["items"][body.generation_id] = entry
            cancel = entry["cancel"]
            progress = partial(_set_stage, entry)
        try:
            resp = generate(
                body.instruction,
                assets,
                output_filename=body.output_filename,
                previous_plan=body.previous_plan,
                media=media,
                adapter_name=body.adapter,
                preflight_check=body.preflight,
                verbose=body.verbose,
                cancel=cancel,
                progress=progress,
            )
            if resp.status == "ready":
                # only prompts the model accepted as correct are remembered —
                # needs_clarification / unsupported / error / cancelled are not
                with app.state.prompt_log["lock"]:
                    app.state.prompt_log["items"].append(
                        {"instruction": body.instruction, "ts": time.time()})
                    _save_prompt_log()
            # Every domain outcome (ready / needs_clarification /
            # unsupported / error / cancelled) is a structured 200; 4xx is
            # reserved for malformed requests.
            return resp.to_dict()
        finally:
            if body.generation_id:
                with app.state.generation_cancels["lock"]:
                    app.state.generation_cancels["items"].pop(
                        body.generation_id, None)

    @app.post("/v1/commands/cancel")
    def cancel_generation(body: CancelRequest):
        # Sets the in-flight generation's event. The blocking part (an LLM
        # round-trip) may already be running to its own timeout — its reply
        # is discarded; generate() returns status 'cancelled'.
        with app.state.generation_cancels["lock"]:
            entry = app.state.generation_cancels["items"].get(
                body.generation_id)
        if entry is None:
            raise HTTPException(404, "no in-flight generation with this id")
        entry["cancel"].set()
        return {"ok": True, "generation_id": body.generation_id}

    @app.get("/v1/commands/progress")
    def generation_progress(generation_id: str):
        # The UI's live stage badge: which phase the in-flight generation
        # is in right now ('started', 'probing input', 'planning',
        # 'building command', 'validating command', 'preflight check').
        # 404 once the generation has finished — the POST response is the
        # final word.
        with app.state.generation_cancels["lock"]:
            entry = app.state.generation_cancels["items"].get(generation_id)
        if entry is None:
            raise HTTPException(404, "no in-flight generation with this id")
        return {"stage": entry["stage"]}

    @app.get("/v1/support")
    def support():
        # The full M7 capability surface (registry-driven): output modes,
        # the container/codec matrix, subtitle dump formats, the filter
        # allowlist, per-container format options, stream schemes, pixel
        # formats, profiles, presets, sample rates and speed limits.
        matrix = REGISTRY["matrix"]
        speed_min, speed_max = speed_limits()
        return {
            "summary": SUPPORTED_SUMMARY,
            "registry_version": REGISTRY["registry_version"],
            "modes": ["video", "audio", "subtitles"],
            "video_codecs": list(REGISTRY["video_codecs"]),
            "audio_codecs": list(REGISTRY["audio_codecs"]),
            "matrix": {
                container: {
                    "video": list(row["video"]),
                    "audio": list(row["audio"]),
                    "default_video": row["default_video"],
                    "audio_codec": row["audio_codec"],
                }
                for container, row in matrix.items()
            },
            "subtitle_dumps": dict(REGISTRY["subtitles"]["dump_codecs"]),
            "filters": {
                "video": sorted(filter_names("video")),
                "audio": sorted(filter_names("audio")),
                "filtergraph": True,
                # M10: the full filter table — per-option kinds/ranges/choices
                # plus the category flags — the same table the loader and the
                # argv validator enforce (mirrors the bitstream_filters block)
                "table": {
                    name: {
                        "domain": domain,
                        "diagnostic": bool(spec.get("diagnostic")),
                        "multi_input": spec.get("multi_input"),
                        "needs_reference": bool(spec.get("needs_reference")),
                        "gpu": bool(spec.get("gpu")),
                        "min_version": spec.get("min_version"),
                        "options": {
                            key: {
                                "kind": opt.get("kind"),
                                "values": opt.get("values"),
                                "range": opt.get("range"),
                            }
                            for key, opt in spec.get("options", {}).items()
                        },
                        "description": spec.get("description"),
                    }
                    for domain in ("video", "audio")
                    for name, spec in REGISTRY["filters"][domain].items()
                },
            },
            "format_options": {
                container: sorted(format_option_specs(container))
                for container in matrix
            },
            "input_schemes": input_schemes(),
            "output_schemes": output_schemes(),
            "pixel_formats": {
                k: list(v) for k, v in REGISTRY["pixel_formats"].items()
                if k != "description"
            },
            "video_profiles": {
                k: list(v) for k, v in REGISTRY["video_profiles"].items()
                if k != "description"
            },
            "video_presets": {
                k: list(v) for k, v in REGISTRY["video_presets"].items()
                if k != "description"
            },
            # encoder-profile x pixel-format acceptance table (the
            # deterministic gate's source of truth) — served so a
            # client-side check can mirror it
            "profile_pix_fmt": {
                k: {prof: list(fmts) for prof, fmts in v.items()}
                for k, v in REGISTRY["profile_pix_fmt"].items()
                if k != "description"
            },
            "sample_rates": sample_rates(),
            "speed": {"min": speed_min, "max": speed_max},
            "gpu": {"enabled": load_config().gpu.enabled,
                    "coders": {k: v["encoder"] for k, v in REGISTRY["gpu"]["coders"].items()}},
            "qsv": {"coders": {k: v["encoder"] for k, v in REGISTRY["qsv"]["coders"].items()}},
            # M8: the private codec options each encoder accepts
            # (-crf, -preset, -dialnorm, …) — the same table the NLU and
            # the argv validator enforce
            "codec_options": {
                enc: sorted(opts)
                for enc, opts in REGISTRY["codec_options"].items()
                if enc != "description" and isinstance(opts, dict)
            },
            # bitstream filters addressable by name (-bsf:v/-bsf:a), with
            # their options, codec constraints and min_version — the same
            # table the NLU and the argv validator enforce
            "bitstream_filters": {
                name: {
                    "kind": spec.get("kind"),
                    "codecs": spec.get("codecs"),
                    "min_version": spec.get("min_version"),
                    "diagnostic": bool(spec.get("diagnostic")),
                    "copy_cut": bool(spec.get("copy_cut")),
                    "options": sorted(spec["options"]) if spec.get("options") else [],
                    "description": spec.get("description"),
                }
                for name, spec in REGISTRY["bitstream_filters"]["specs"].items()
                if name != "description"
            },
        }

    @app.get("/v1/rag")
    def rag_status():
        """M11.2: read-only RAG state for the config tab — the resolved
        client config plus the service's corpus list. The service probe
        is best-effort with a short timeout: a dead fass-rag must render
        as a status line, never break the endpoint (RAG is fail-open)."""
        cfg = resolved_rag()
        service: dict | None = None
        if cfg.enabled:
            import urllib.request

            req = urllib.request.Request(cfg.url.rstrip("/") + "/v1/corpora")
            if cfg.auth_token:
                req.add_header("Authorization", f"Bearer {cfg.auth_token}")
            try:
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    service = {"ok": True, **json.loads(r.read().decode())}
            except Exception as e:  # noqa: BLE001 — informational only
                reason = getattr(e, "reason", None)
                if isinstance(reason, BaseException):
                    reason = (getattr(reason, "strerror", None)
                              or type(reason).__name__)
                service = {"ok": False,
                           "error": str(reason or e) or type(e).__name__}
        return {"enabled": cfg.enabled, "config": cfg.model_dump(),
                "service": service}

    @app.post("/v1/rag/query")
    def rag_query(body: RagQueryRequest):
        """M11.2: direct evidence lookup for the RAG tab — one search
        against the fass-rag service, the raw chunks passed through, and
        (2026-11-13) the configured LLM's answer to the same question
        appended at the bottom (``llm_answer`` / ``llm_warning``) — only
        when the tab's 'llm' ticker is on (``llm`` in the body; the tab
        sends False while its ticker is disabled).

        The tab searches BOTH evidence kinds (the manuals and this
        build's own help output — the encoder/filter option dumps live
        in the latter) with a human-scale evidence budget: the 4000-char
        pipeline budget is sized for LLM context, not for a person
        reading the tab.

        Fail-open like the whole RAG layer (PRD §4.4/§9): disabled RAG,
        a dead service and any client error all answer 200 with
        ``ok=false`` and a human-readable ``error`` — this endpoint
        never 5xx's, and the tab renders the degraded state as a line."""
        cfg = resolved_rag()
        if not cfg.enabled:
            return {"ok": False,
                    "error": "RAG disabled — enable with FASS_RAG_ENABLED=1 "
                             "+ FASS_RAG_URL",
                    "chunks": []}
        if body.top_k is not None:
            cfg = cfg.model_copy(update={"top_k": body.top_k})
        kinds = body.source_kinds or ["manual", "build_help"]
        try:
            res = rag_search(cfg, body.query, source_kinds=kinds,
                             max_evidence_chars=RAG_TAB_EVIDENCE_CHARS)
        except Exception as e:  # noqa: BLE001 — belt-and-braces: the client
            # is fail-open itself, this only guards against a broken import
            return {"ok": False, "error": str(e) or type(e).__name__,
                    "chunks": []}
        if not res.ok:
            return {"ok": False,
                    "error": "; ".join(res.warnings) or "RAG search failed",
                    "chunks": []}
        out = {"ok": True,
               "corpus_id": res.corpus_id,
               "corpus_match": res.corpus_match,
               "evidence_status": res.evidence_status,
               "retrieval_ms": res.retrieval_ms,
               "warnings": res.warnings,
               "chunks": res.chunks}
        if body.llm:
            out.update(_rag_llm_appendix(body.query))
        return out

    @app.get("/v1/env")
    def env():
        if not ffmpeg_available():
            # degraded but COMPLETE: the Config tab renders the GPU toggle
            # and the Streaming (multicast) indicator regardless of the
            # build probe, so those keys are present here too
            return {"available": False, "note": "ffmpeg not found on PATH",
                    "execution": execute.execution_enabled(),
                    "nohup": not winproc.IS_WINDOWS,
                    "gpu": load_config().gpu.model_dump(),
                    "multicast": multicast_status()}
        ff = probe_ffmpeg()
        encoders = {}
        for name, spec in REGISTRY["video_codecs"].items():
            encoders[f"video:{name}"] = {
                "encoder": spec["encoder"], "present": spec["encoder"] in ff.encoders,
            }
        for name, coder in REGISTRY["gpu"]["coders"].items():
            encoders[f"video:{name}_gpu"] = {
                "encoder": coder["encoder"], "present": coder["encoder"] in ff.encoders,
            }
        for name, coder in REGISTRY["qsv"]["coders"].items():
            encoders[f"video:{name}_qsv"] = {
                "encoder": coder["encoder"], "present": coder["encoder"] in ff.encoders,
            }
        for name, spec in REGISTRY["audio_codecs"].items():
            encoders[f"audio:{name}"] = {
                "encoder": spec["encoder"], "present": spec["encoder"] in ff.encoders,
            }
        bsfs = {}
        for name, spec in REGISTRY["bitstream_filters"]["specs"].items():
            if name == "description":
                continue
            bsfs[name] = {"present": name in ff.bsfs}
        return {
            "available": True,
            "version": __version__,
            "build": ff.build_info,
            "registry_version": REGISTRY["registry_version"],
            "encoders": encoders,
            # every registry filter, probed against THIS build (like bsfs)
            "filters": {n: {"present": n in ff.filters}
                        for n in sorted(all_filter_names())},
            "bsfs": bsfs,
            "execution": execute.execution_enabled(),
            # nohup is POSIX-only — the command card hides the button on
            # native Windows (Dede 2026-12-05)
            "nohup": not winproc.IS_WINDOWS,
            "gpu": load_config().gpu.model_dump(),
            # the multicast startup check (host network mode) — the
            # Config tab's Streaming section renders it green/red
            "multicast": multicast_status(),
        }

    # --------------------------------------------- keys (encrypted VOD)
    # The app serves its own encryption key over http — no separate web
    # server. The EXT-X-KEY URI ffmpeg writes into encrypted VOD HLS
    # manifests points here (line 1 of /keys/keyinfo.txt).

    @app.get("/keys/{name}")
    def keys_file(name: str):
        # Only the two known files; the resolve check is a belt-and-braces
        # path-traversal guard (the path param can't contain a slash, but
        # the cost of the check is one comparison).
        if name not in ("encryption.key", "keyinfo.txt"):
            raise HTTPException(status_code=404, detail="not found")
        d = _keys_dir().resolve()
        p = (d / name).resolve()
        if p.parent != d or not p.is_file():
            # 404 (not 500): no key configured, or file wiped on a key
            # change — "not found" is the honest answer either way.
            raise HTTPException(status_code=404, detail="not found")
        media = ("application/octet-stream" if name.endswith(".key")
                 else "text/plain; charset=utf-8")
        return FileResponse(p, media_type=media)

    # ------------------------------------------------------- config (M6)

    @app.get("/v1/config")
    def get_config():
        cfg = load_config()
        # The card this process encodes on (CVD-aware) plus its free VRAM
        # — the Config tab's "GPU (NVIDIA)" readout ("using: <name>,
        # <n>GB available"); None = no GPU visible.
        card = gpu.gpu_encode_card_detail()
        return {
            "config": cfg.model_dump(),
            "path": str(config_path()),
            "compose": dockerctl.compose_preview(cfg),
            "docker": _llm_status(),
            # M16.6e: the configured volume folders, checked on the host
            # (True/False; None = nothing to check) — the Config tab's
            # missing-folder banner and the UI's boot check read this
            "volumes_status": _volumes_status(cfg),
            "gpu_card": ({"name": card[0], "free_mb": card[1]}
                         if card is not None else None),
            # the database reachability readout (the Config tab's db
            # section + the boot check; the 20 s poll is /v1/db/ping)
            "db_status": _db_status(),
        }

    @app.put("/v1/config")
    def put_config(body: FassConfig):
        # Partial bodies MERGE (2026-11-20, Dede: "fix the config merge,
        # do not replace the whole config"): keys the client omitted keep
        # the STORED value — the old replace-semantics silently defaulted
        # every omitted section (once wiping gpu.enabled + the volume dirs
        # off the live disk). The body still arrives fully validated
        # (unknown keys / bad shapes 422 before anything is touched), the
        # patch is exact (fields_set), and the MERGED whole is re-validated.
        body = merge_patch(load_config(), _patch_of(body))
        _check_changed_volume_dirs(body)
        # The thinking-capability probe: when the LLM block changes
        # (provider / endpoint / model — a new model may or may not
        # think), probe it now and pin the result in the saved config:
        # a non-thinking model gets the Config thinking toggle disabled
        # until the model is switched again.
        try:
            if _llm_block_changed(load_config().llm, body.llm):
                body.llm.thinking_supported = _probe_thinking(body.llm)
        except Exception:  # noqa: BLE001 — a probe hiccup never blocks a save
            pass
        try:
            path = save_config(body)
        except Exception as e:
            # System log: a configuration change could not be saved —
            # a support person needs to know the save was attempted.
            # log_failure never raises; re-raise the original error.
            from fass import systemlog
            systemlog.log_failure("config-change",
                                  f"PUT /v1/config failed to save: {e}")
            raise
        # The keys are derived from the config — regenerate /keys so a
        # changed/cleared key is served without a restart.
        _regen_encryption_keys(body)
        # Dual-write: the file store is primary (saved above); mirror
        # the settings document to the database. The db module keys its
        # connections on the db-block hash, so a changed host / user /
        # password retargets on this very write — no restart. A dead db
        # never fails a config save (fail-open contract).
        dbmod = _dbmod()
        if dbmod is not None:
            try:
                dbmod.save_settings(body)
            except Exception:  # noqa: BLE001
                pass
        return {
            "saved": str(path),
            "config": body.model_dump(),
            "compose": dockerctl.compose_preview(body),
            "note": "LLM and stream-address changes are live immediately; "
                    "volume/port/GPU changes need Apply (container recreate)",
        }

    @app.get("/v1/config/gpu-test")
    def config_gpu_test():
        """Live GPU diagnostics for the Config tab's "Test all" (M16.6e):
        nvidia-smi -L from the fass environment, bypassing the
        FASS_GPU_PROBE install-time override. ok=false is a finding, not
        a server error — always 200."""
        ok, detail = gpu.gpu_probe_detail()
        return {"ok": ok, "detail": detail}

    @app.get("/v1/gpus")
    def gpus_list():
        """The GPU re-select dropdown data (task #57): every GPU this
        container can see (index, name, uuid, memory) plus the current
        encode pin. The pin is CUDA_VISIBLE_DEVICES as THIS process (and
        every ffmpeg it spawns) carries it — nvidia-smi ignores that
        variable, the CUDA runtime honors it. gpu.device is the config
        knob (Save + Apply rewrites the pin); "all" = keep whatever pin
        is already running — an Apply never moves the encode by itself."""
        return {"devices": gpu.gpu_list(),
                "pin": os.environ.get("CUDA_VISIBLE_DEVICES") or "all",
                "gpu_enabled": load_config().gpu.enabled}

    @app.post("/v1/config/apply")
    def apply_config():
        """Ask the fass-worker sidecar to recreate this container from the
        saved config. The worker stops THIS container to run the swap, so
        the UI should expect the connection to drop after the ack and
        poll /v1/config/apply-result until fass is back."""
        cfg = load_config()
        # gate a bad encode pin BEFORE the swap (task #57): pinning a card
        # the container cannot see would bring the replacement up unable to
        # encode. Enumeration that fails (no nvidia-smi / CPU box) must NOT
        # block Apply — only a working enumeration that contradicts the pin
        # refuses (so the CPU-only/hidden-gpu paths stay exactly as before).
        if cfg.gpu.enabled and cfg.gpu.device != "all":
            visible = {g["index"] for g in gpu.gpu_list()}
            if visible:
                bad = [int(x) for x in cfg.gpu.device.split(",")
                       if int(x) not in visible]
                if bad:
                    raise HTTPException(
                        422,
                        f"gpu.device pins {bad} but this container only "
                        f"sees cards {sorted(visible)} — pick one from the "
                        "GPU dropdown (which cards are visible is decided "
                        "by the install-time reservation)",
                    )
        worker = dockerctl.worker_address()
        if not worker:
            raise HTTPException(
                409,
                "Apply needs the fass-worker sidecar (FASS_DOCKER_WORKER) — "
                "add the fass-worker service from docker/compose.yaml, or "
                "apply the compose preview on the host (docker compose up -d)",
            )
        import json
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            f"http://{worker}/swap",
            data=json.dumps({"config": cfg.model_dump()}).encode(),
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode()).get("detail", str(e))
            except Exception:
                detail = str(e)
            raise HTTPException(e.code, f"fass-worker: {detail}")
        except (urllib.error.URLError, OSError) as e:
            raise HTTPException(
                502, f"fass-worker at {worker} is not reachable: {e}"
            )

    @app.get("/v1/config/apply-result")
    def apply_result():
        state = dockerctl.read_apply_state()
        if state is None:
            raise HTTPException(404, "no apply has been recorded yet")
        # 'error' belongs to a FAILED attempt only: the state file merges
        # every apply's keys, so an old failed attempt's error text could
        # otherwise ride a newer applied/recreating status forever (the
        # write-side fix clears it per apply; this view-side drop keeps
        # even a file written by an older version from contradicting
        # itself — the UI shows the error only under status=failed too).
        if state.get("status") != "failed":
            state.pop("error", None)
        return state

    @app.post("/v1/config/llm-test")
    def llm_test(body: LLMTestRequest | None = None):
        from fass.nlu.llm import LLMAdapter

        body = body or LLMTestRequest()
        llm = body.llm if (body.use_unsaved and body.llm) else load_config().llm
        if llm.provider == "openai":
            adapter = LLMAdapter(
                api_key=llm.api_key or None, model=llm.model or None,
                provider="openai", host=llm.host or None, port=llm.port or None,
                scheme=llm.scheme, timeout=llm.timeout,
            )
        else:
            adapter = LLMAdapter(api_key=llm.api_key or None, model=llm.model or None,
                                 timeout=llm.timeout)
        if not adapter.available():
            if llm.provider == "anthropic":
                raise HTTPException(422, "LLM not configured")
            # Name the empty boxes: the Config inputs show their examples
            # as PLACEHOLDERS that look like values (model "qwen3.8-27b",
            # port "8080"), so "it needs host, model and a port" left users
            # staring at a form that looked filled. https forgives a blank
            # port (443), so it only counts as missing under http.
            missing = []
            if not (llm.host or "").strip():
                missing.append("host")
            if not (llm.model or "").strip():
                missing.append("model")
            if llm.scheme != "https" and not llm.port:
                missing.append("port")
            raise HTTPException(
                422,
                "OpenAI-compatible LLM needs host, model and a port "
                "(with https, a blank port means 443)"
                + (" — missing: " + ", ".join(missing) if missing else ""),
            )
        try:
            answer, seconds = adapter.test()
        except RuntimeError as e:
            raise HTTPException(400, str(e))
        # The test doubles as the thinking-capability probe: one extra
        # one-word call with thinking forced on. The Config tab uses the
        # verdict to disable the thinking toggle for a non-thinking
        # model (null = undetected: the toggle stays enabled).
        thinking_supported = adapter.detect_thinking()
        return {"ok": True, "model": adapter.model, "seconds": seconds,
                "answer": answer, "thinking_supported": thinking_supported}

    @app.get("/v1/llm/ping")
    def llm_ping():
        """Light LLM reachability probe for the UI's 20 s health poll:
        a GET /v1/models (no tokens, ~4 s timeout), NOT the heavy
        POST /v1/config/llm-test completion. configured=false means the
        LLM block is empty (rules-only deployment) — the UI must not
        warn about that; only configured+!ok pops the LLM-down warning."""
        from fass.nlu.llm import LLMAdapter

        llm = load_config().llm
        if llm.provider == "openai":
            adapter = LLMAdapter(
                api_key=llm.api_key or None, model=llm.model or None,
                provider="openai", host=llm.host or None, port=llm.port or None,
                scheme=llm.scheme, timeout=llm.timeout,
            )
            port = llm.port or (443 if llm.scheme == "https" else 80)
            endpoint = f"{llm.scheme}://{llm.host}:{port}"
        else:
            adapter = LLMAdapter(api_key=llm.api_key or None,
                                 model=llm.model or None, timeout=llm.timeout)
            endpoint = "https://api.anthropic.com"
        if not adapter.available():
            return {"ok": False, "configured": False, "endpoint": endpoint,
                    "model": adapter.model or "", "error": "LLM not configured",
                    "latency_ms": 0}
        ok, error, ms = adapter.ping()
        return {"ok": ok, "configured": True, "endpoint": endpoint,
                "model": adapter.model, "error": error, "latency_ms": ms}

    @app.get("/v1/db/ping")
    def db_ping():
        """Light database reachability probe for the UI's 20 s health
        poll (the /v1/llm/ping pattern): a cheap connect + SELECT 1.
        ok=false drives the "database down" warning — the UI applies
        the same transition logic as the LLM one (popup on
        first-load-down and every up->down, silent recovery). Always
        200 — a dead database is a finding, not a server error."""
        return _db_status()

    @app.post("/v1/db/check")
    def db_check():
        """The Config tab's "check connection" button: a fresh probe
        plus what is actually in the database — the tables present, the
        applied schema version, the worker count. Always 200;
        ok=false means not connected (detail says why)."""
        mod = _dbmod()
        if mod is None:
            return {"ok": False,
                    "detail": "psycopg2 not installed (file-only mode)",
                    "tables": {}, "schema_version": None,
                    "db_major_version": None, "workers": 0}
        try:
            return mod.check()
        except Exception as e:  # noqa: BLE001 — fail-open, never 500
            return {"ok": False, "detail": str(e), "tables": {},
                    "schema_version": None, "db_major_version": None,
                    "workers": 0}

    @app.post("/v1/db/connect")
    def db_connect():
        """The Config tab's "connect" button: dial the database NOW
        (the SAVED config — a new host / user / password / database)
        and check schema compatibility: the stored MAJOR fass version
        must equal the running build's major number. An empty database
        is initialised (schema + seed from the files); a database with
        data is never re-seeded, and a mismatched version is refused
        with "old db version, do manual migration" (the UI pops it up).
        The response carries a machine-readable status —
        "ok" | "init" | "old" | "newer" | "no-conn" — so the UI can
        fire the version popup. Always 200."""
        mod = _dbmod()
        if mod is None:
            return {"ok": False, "status": "no-conn",
                    "detail": "psycopg2 not installed (file-only mode)",
                    "db_major_version": None,
                    "major_version": _major_version(),
                    "seeded": None}
        try:
            return mod.connect()
        except Exception as e:  # noqa: BLE001 — fail-open, never 500
            return {"ok": False, "status": "no-conn", "detail": str(e),
                    "db_major_version": None,
                    "major_version": _major_version(),
                    "seeded": None}

    @app.get("/v1/volumes/free")
    def volumes_free():
        """Free space on the /output volume (GB) for the UI's 30 s poll.
        The configured value is the HOST path; inside the container that
        volume is mounted at /output (compose), so probe the configured
        path first (local/dev runs) and fall back to the container mount
        point; a fresh install where the dir doesn't exist yet walks up
        to its nearest existing ancestor. The UI compares free_gb against
        the saved min_output_free_gb and warns when it drops below."""
        import os

        cfg = load_config()
        out = cfg.volumes.output.strip()
        if not out:
            return {"output": None, "free_gb": None, "total_gb": None,
                    "error": "no /output volume configured"}
        probe = None
        for cand in (out, "/output"):
            if os.path.isdir(cand):
                probe = cand
                break
        if probe is None:
            p = out.rstrip("/")
            while p and not os.path.isdir(p):
                p = os.path.dirname(p)
            probe = p or "/"
        try:
            usage = shutil.disk_usage(probe)
        except OSError as e:
            return {"output": out, "free_gb": None, "total_gb": None,
                    "error": str(e)}
        return {"output": out, "free_gb": usage.free / 2 ** 30,
                "total_gb": usage.total / 2 ** 30, "error": None}

    @app.post("/v1/config/remote-test")
    def remote_test(body: RemoteTestRequest | None = None):
        """Test one volume's remote mapping (M12) — the llm-test precedent:
        the submitted (unsaved) block is what is tested, so the Config tab
        can verify credentials before saving. A 'none' block tests the
        SAVED mapping of that volume instead (a cleared form block means
        'not touching it'); when there is no mapping at all it reports so
        without touching the network."""
        body = body or RemoteTestRequest()
        rc = body.remote
        if rc.type == "none":
            rc = getattr(load_config().volumes, f"{body.which}_remote")
        if rc.type == "none":
            return {"ok": True, "which": body.which, "type": "none",
                    "message": "no remote mapping — plain local volume"}
        try:
            vol = remote.make_volume(rc)
            msg = vol.test()
        except remote.RemoteError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "which": body.which, "type": rc.type,
                "message": msg}

    # -------------------------------------------------------- runs (M6)

    def _http_run_reason(argv: list[str], serve_http: bool) -> str | None:
        # M22: an http (hls/dash) command is RUN only when it produces a
        # LIVE stream for the player: 'http stream for player' checked
        # AND a live playlist ('-hls_playlist_type event' / a dash
        # '-window_size'). Everything else is VOD http — generated (copy
        # it away) but never executed, because the player plays live
        # streams:
        #   • VOD hls ⇔ '-f hls' without an event playlist;
        #   • VOD dash ⇔ '-f dash' without a sliding window;
        #   • a live-shaped stream with 'http stream for player'
        #     UNCHECKED is VOD http as well (it has no player to serve).
        # EXCEPTION: a live+served http command whose output carries no
        # subfolder is generated but not run either — the main output
        # dir must stay clean of chunks and sub-manifests, so the
        # manifest has to sit in its own folder (clip/clip.m3u8). The
        # planner always writes that folder; this catches hand-edited
        # commands. The Command tab renders the same gate on the Run
        # button (disabled + popup); the server 422 is the backstop.
        fmt = None
        event = False
        window = False
        for i, a in enumerate(argv):
            nxt = argv[i + 1] if i + 1 < len(argv) else None
            if a == "-f" and nxt is not None:
                fmt = nxt
            elif a == "-hls_playlist_type" and nxt == "event":
                event = True
            elif a == "-window_size" and nxt is not None:
                window = True
        if fmt == "hls" and not event:
            return "vod http is not supported"
        if fmt == "dash" and not window:
            return "vod http is not supported"
        if fmt in ("hls", "dash") and not serve_http:
            return "vod http is not supported"
        if fmt in ("hls", "dash"):
            # live + served: the manifest must sit in a subfolder of
            # the output dir — the set (manifest + segments) stays out
            # of the main output dir.
            dest = argv[-1] if len(argv) >= 2 else None
            if (
                dest is not None
                and dest != "-"
                and execute.stream_scheme(dest) is None
                and not os.path.dirname(os.path.normpath(dest))
            ):
                return "http output must have a folder in its path"
        return None

    @app.post("/v1/runs")
    def start_run(body: RunRequest):
        argv = body.arguments or []
        if body.command is not None and body.command.strip():
            # expert override from the Command tab's editable textarea: the
            # edited string is split server-side (no shell involved) and goes
            # through the SAME validate_argv gate as the generated argv
            if body.steps:
                raise HTTPException(
                    422, "a multi-pass run cannot be edited as a single command")
            try:
                argv = shlex.split(body.command, posix=True)
            except ValueError as e:
                raise HTTPException(
                    422, f"edited command has unbalanced quotes: {e}")
        if body.steps:
            # a multi-pass plan runs EVERY step's argv — the gate holds
            # for any step that writes an http output (serve_http is
            # run-level: it applies to every step)
            for step_argv in body.steps:
                reason = _http_run_reason(step_argv, body.serve_http)
                if reason is not None:
                    raise HTTPException(422, reason)
        else:
            reason = _http_run_reason(argv, body.serve_http)
            if reason is not None:
                raise HTTPException(422, reason)
        try:
            if body.steps:
                run = execute.start_run_sequence(
                    body.steps, timeout=body.timeout, verbose=body.verbose,
                    preflight=body.preflight,
                    instruction=body.instruction)
            else:
                run = execute.start_run(
                    argv, timeout=body.timeout, verbose=body.verbose,
                    preflight=body.preflight,
                    serve_http=body.serve_http, instruction=body.instruction)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"run": run.to_dict()}

    @app.post("/v1/runs/nohup")
    def start_nohup_run(body: NohupRequest):
        """Run the command-line text as a detached nohup script (the
        command card's "nohup" button, 2026-12-04, Dede): the text is
        written to <run-id>.sh in the runs dir, the log is opened with
        the script itself ("cat <id>.sh > <id>.log" before the fire, so
        the log states what it is about), and the script runs
        'nohup <id>.sh >> <id>.log 2>&1 &'. The record lands in the Runs
        tab (kind nohup): "running" while the process lives, "ended"
        after; the row's stop and the "Stop processes" button end it.
        The execution gate applies; the text itself is NOT
        ffmpeg-validated — it is the user's own script."""
        try:
            run = execute.start_nohup_run(body.command)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"run": run.to_dict()}

    @app.get("/v1/runs")
    def list_runs(limit: int = 0, offset: int = 0, q: str | None = None):
        """The executed commands, newest first. 'limit' > 0 serves one
        page (the Runs tab's iframe list — its page size is the
        configured log_tail_lines "Run-log lines to show"; 0 = the full
        list); 'total' is the run count overall. 'q' (2026-11-17, Dede):
        a case-insensitive keyword filter on the command column — the
        Runs tab's search field; it filters BEFORE offset/slice so
        'total' is the filtered count and paging pages the matches."""
        runs = execute.list_runs()
        if q is not None and q.strip():
            needle = q.strip().lower()
            runs = [r for r in runs
                    if needle in str(r.get("command") or "").lower()]
        offset = max(0, offset)
        # M20: the machine's current load (the Runs tab's CPU/GPU chip) —
        # None until the background sampler's first sample has landed.
        system = gpu.util_readout()
        if limit > 0:
            return {"runs": runs[offset:offset + limit],
                    "total": len(runs), "system": system}
        return {"runs": runs, "total": len(runs), "system": system}

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: str):
        run = execute.get_run(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return run

    @app.get("/v1/runs/{run_id}/log", response_class=PlainTextResponse)
    def get_run_log(run_id: str):
        # Resolved through the run record's log_path (a verbose run's log
        # lives in {output}/log/), falling back to run_dir(); the fixed
        # display cap applies (serve_log: logs over 10000 lines are
        # served as their last 1000 + banner; the on-disk file always
        # keeps the full output).
        log = execute.read_run_log(run_id)
        if log is None:
            raise HTTPException(404, "run not found")
        return log

    @app.post("/v1/runs/{run_id}/stop")
    def stop_run(run_id: str):
        return {"stopped": execute.stop_run(run_id)}

    @app.post("/v1/ffmpeg/stop-all")
    def stop_all_ffmpeg():
        """Emergency stop (the Config tab's red button): kill EVERY
        ffmpeg process fass owns — the tracked run attempts, the vmaf
        job's current attempt, then a /proc sweep for strays (in a
        container: every ffmpeg there; on a bare host: only fass's own
        descendants, never the user's unrelated ffmpeg)."""
        return execute.kill_all_ffmpeg()

    @app.post("/v1/runs/{run_id}/rerun")
    def rerun_run(run_id: str):
        """Rerun a finished run with its exact recorded argv/steps (M15,
        the Runs tab's rerun button): missing local inputs are re-fetched
        from the mapped input remote, and a successful rerun's output/log
        are uploaded to the mapped remotes by the standard post-run sync.
        Returns the NEW run record. A vmaf attempt record (M21) is
        rejected — its argv is a null-sink scoring command with no output
        to sync; re-score from the VMAF tab instead."""
        run0 = execute.get_run(run_id)
        if run0 is None:
            raise HTTPException(404, "run not found")
        if run0.get("kind") == "vmaf":
            raise HTTPException(
                409, "vmaf attempts are not rerunnable from the Runs tab "
                     "(they write a null sink, no output file) — re-score "
                     "from the VMAF tab")
        try:
            run = execute.rerun_run(run_id)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"run": run.to_dict()}

    # --------------------------------------------- media info & logs (M10.7)

    @app.get("/v1/mediainfo")
    def mediainfo(target: str = "input", file: str = ""):
        """Media info = ffprobe's own JSON report on a file in the input
        volume (target=input) or the output volume (target=output). Named
        'mediainfo' for UI stability: the mediainfo binary is not part of
        the image, ffprobe is — and it is the same data the planner reads.
        File parameters are basenames of the selected volume only."""
        if target not in ("input", "output"):
            raise HTTPException(400, "target must be 'input' or 'output'")
        given = file.strip()
        if not given:
            raise HTTPException(400, "file: give a bare filename")
        name = _strip_i_prefix(given)
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or name.startswith(".."):
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        path = execute.volume_file(target, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {target} folder")
        if not ffprobe_available():
            raise HTTPException(502, "ffprobe is not installed on this build")
        cmd = [ffprobe_bin(), "-v", "quiet", "-print_format", "json",
               "-show_format", "-show_streams", str(path)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(502, f"ffprobe failed: {e}")
        if proc.returncode != 0:
            raise HTTPException(502, f"ffprobe failed: {proc.stderr[-500:]}")
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise HTTPException(
                502, f"ffprobe output was not JSON: {proc.stdout[-500:]}")

    @app.get("/v1/tsanalyze", response_class=PlainTextResponse)
    def tsanalyze(target: str = "input", file: str = ""):
        """TSAnalyze: the tsanalyze tool's (tsduck suite) full report on
        an MPEG-TS file in the input or output volume, as plain text.
        The file must probe as an mpegts container first — tsanalyze is
        a TS-only analyzer and a raw mp4 would just produce an error.
        Shown in the Info/Log tab where the media info is shown."""
        if target not in ("input", "output"):
            raise HTTPException(400, "target must be 'input' or 'output'")
        given = file.strip()
        if not given:
            raise HTTPException(400, "file: give a bare filename")
        name = _strip_i_prefix(given)
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or name.startswith(".."):
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        path = execute.volume_file(target, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {target} folder")
        if not ffprobe_available():
            raise HTTPException(502, "ffprobe is not installed on this build")
        probe = [ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                 "-show_format", str(path)]
        try:
            p = subprocess.run(probe, capture_output=True, text=True,
                               timeout=60, check=False)
            fmt = json.loads(p.stdout).get("format", {}).get("format_name", "")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            fmt = ""
        if not fmt.startswith("mpegts"):
            raise HTTPException(
                400, f"{name} is not an MPEG-TS file "
                     f"(ffprobe format: {fmt or 'unknown'})")
        if not shutil.which("tsanalyze"):
            raise HTTPException(502,
                                "tsanalyze is not installed on this build")
        try:
            proc = subprocess.run(
                ["tsanalyze", str(path)], capture_output=True, text=True,
                timeout=600, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(502, f"tsanalyze failed: {e}")
        out = (proc.stdout or "").strip()
        if not out:
            raise HTTPException(
                502, f"tsanalyze failed: "
                     f"{(proc.stderr or '')[-500:] or f'exit {proc.returncode}'}")
        return out

    @app.post("/v1/vviz")
    def vviz(req: VvizRequest):
        """Bitrate visualisation = vviz_py's interactive frame/GOP/bitrate
        chart on one video file of the input or output volume. vviz_py reads
        mp4 only, and because it shells out and writes its HTML next to the
        file it analyses, it must run on a copy in a writable workdir — so
        the source is always brought into a temp mp4 in /output: an mp4
        source is copied byte-for-byte (no repackage, no wait) and a
        non-mp4 source (.ts/.mov/.mpeg/.ps/...) is remuxed losslessly
        (`-c copy`). The temp must fit in the output volume either way
        (507 when it does not). A remux longer than the warn threshold
        (20 min default, FASS_VVIZ_REMUX_WARN_SECONDS) answers 409 with a
        message; the UI re-POSTs with confirm=true. The video codec must be
        one of h264/hevc/av1/vp9 — vviz's frame/GOP parsing is built around
        those (400 otherwise). On success the self-contained Plotly HTML is
        returned for the UI's iframe to embed."""
        if not vviz_available():
            raise HTTPException(503, "vviz is not available on this build "
                                     "(mp4dump or /opt/vviz_py missing)")
        name = _strip_i_prefix(req.file.strip())
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or name.startswith(".."):
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        path = execute.volume_file(req.target, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {req.target} folder")
        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(503, "the output folder is not mounted "
                                     "(vviz needs a writable workdir)")
        if not ffprobe_available():
            raise HTTPException(502, "ffprobe is not installed on this build")

        # Probe for the codec (the gate) and the duration (the remux warning).
        probe = [ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                 "-show_format", "-show_streams", str(path)]
        try:
            p = subprocess.run(probe, capture_output=True, text=True,
                               timeout=120, check=False)
            data = json.loads(p.stdout)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            raise HTTPException(502, f"ffprobe failed: {e}")
        if p.returncode != 0:
            raise HTTPException(502, f"ffprobe failed: {p.stderr[-500:]}")
        fmt = (data.get("format") or {}).get("format_name", "")
        codec = None
        for s in (data.get("streams") or []):
            if s.get("codec_type") == "video":
                codec = (s.get("codec_name") or "").lower()
                break
        if codec not in VVIZ_VIDEO_CODECS:
            raise HTTPException(
                400, f"{name} has video codec {codec or 'none'}, which vviz "
                     f"cannot visualise (supported: "
                     f"{', '.join(sorted(VVIZ_VIDEO_CODECS))})")
        duration = _vviz_duration(data)

        # An mp4 the probe agrees is a plain mp4 is read directly (a byte
        # copy, no repackage); everything else is remuxed to one.
        is_mp4 = ("mp4" in {f.strip().lower() for f in fmt.split(",")}
                  and path.suffix.lower() in (".mp4", ""))

        workdir = Path(tempfile.mkdtemp(prefix=".vviz-", dir=out_dir))
        try:
            target = workdir / VVIZ_TMP_NAME
            # The temp copy (or remux) must fit in the output volume.
            size = path.stat().st_size
            if shutil.disk_usage(out_dir).free <= size:
                # System log: the output volume ran out of room.
                # log_failure never raises — a logging fault must not
                # mask the 507 it records.
                from fass import systemlog
                systemlog.log_failure(
                    "disk-space",
                    f"vviz working copy for {name}: the output folder has "
                    f"no room for the ~{size // (1024 * 1024)} MiB temp copy")
                raise HTTPException(
                    507, f"the output folder has no room for the "
                         f"~{size // (1024 * 1024)} MiB working copy vviz "
                         f"needs for {name}")
            if is_mp4:
                shutil.copyfile(path, target)
            else:
                if (duration is not None
                        and duration > _vviz_remux_warn_seconds()
                        and not req.confirm):
                    raise HTTPException(
                        409, f"{name} is {duration / 60:.0f} min — vviz reads "
                             f"mp4 only, so it must first be remuxed to a "
                             f"temporary mp4 (lossless, in the output "
                             f"folder, deleted after the chart). Confirm to "
                             f"wait for the conversion.")
                try:
                    r = subprocess.run(
                        [ffmpeg_bin(), "-y", "-v", "error", "-i", str(path),
                         "-c", "copy", "-f", "mp4", str(target)],
                        capture_output=True, text=True,
                        timeout=_vviz_timeout(), check=False)
                except (OSError, subprocess.TimeoutExpired) as e:
                    raise HTTPException(502, f"remux to mp4 failed: {e}")
                if r.returncode != 0 or not target.is_file():
                    raise HTTPException(
                        400, f"could not remux {name} to mp4: "
                             f"{(r.stderr or '').strip()[-500:] or f'exit {r.returncode}'}")
            return HTMLResponse(_vviz_run(target, name))
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    # ------------------------------------------------ vmaf (the "vmaf" pointwise score)

    def _scores_dir() -> Path:
        """The scores volume — the module-level helper (the startup
        reconcile resolves the same folder)."""
        return _scores_dir_path()

    def _vmaf_touch(job: dict) -> None:
        job["updated"] = datetime.now(
            timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _vmaf_result_doc(job: dict, result: vmaf.VmafResult) -> dict:
        """The finished job's result document — the score payload the UI
        renders and downloads: the libvmaf JSON as-is, the exact command,
        the human-readable steps (transparency is a hard requirement).
        The score is kept in the scores volume as ``<uuid4>_vmaf.json``
        and appended to ``master.txt``; the scores remote mapping gets
        both files after every score, best-effort. A kept score also
        stamps the vmaf ledger (2026-12-03, Dede): the distorted file's
        row goes to computed with this file name and the model version
        it scored with — the Bitrate tab's "vmaf" button reads that."""
        sid = job["_sid"]
        ref_name, dist_name = job["reference"], job["distorted"]
        ref_probe, dist_probe = job["_ref_probe"], job["_dist_probe"]
        plan = job["_plan"]
        log_path: Path = job["_log_path"]
        steps = vmaf.describe_steps(plan, result.path, result.gpu_detail)
        if result.errors:
            steps.append("note: " + " | ".join(result.errors))
        # Mid-stream-reconfig transparency (M21): a distorted file that
        # changes its in-band color metadata mid-stream (an nvenc quirk)
        # forces a filter-graph reconfiguration that flushes in-flight
        # frames, so the score covers fewer frames than the file holds.
        try:
            d_fps = (plan.target_fps if plan.dist_fps_needed
                     else dist_probe.fps)
            expected_frames = min(
                ref_probe.duration * (ref_probe.fps or 0),
                dist_probe.duration * (d_fps or 0))
            if (expected_frames > 0 and result.frames > 0
                    and result.frames < 0.97 * expected_frames
                    # the pairing-drop note (run_vmaf's coverage gate) owns
                    # a short score it detected — this attribution (M21) is
                    # a different cause and must not claim the same frames
                    and not any("pairing drop" in e
                                for e in result.errors)):
                steps.append(
                    f"note: scored {result.frames} of ~{round(expected_frames)} "
                    f"expected frames — the distorted file changes its color "
                    f"metadata mid-stream and the reconfiguration flushes "
                    f"in-flight frames (the score covers the remainder)")
        except Exception:  # noqa: BLE001 - a bad fps probe never kills a score
            pass
        score_path = master = None
        try:
            scores_dir = _scores_dir()
            score_name = f"{sid}_vmaf.json"
            score_path = scores_dir / score_name
            shutil.move(str(log_path), score_path)
            master = scores_dir / "master.txt"
            with master.open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} "
                        f"{score_name} {ref_name} {dist_name}\n")
        except OSError as e:
            steps.append(f"warning: the score could not be saved to the "
                         f"scores folder ({e}) — it is in this response only")
        # The scores remote mapping (Config -> Volumes -> /scores) gets
        # the score file + the master list after every score, best-effort
        # (the /log upload precedent).
        if score_path is not None:
            try:
                rc = load_config().volumes.scores_remote
            except Exception:  # noqa: BLE001 - a config read failure never kills a score
                rc = None
            if rc is not None and rc.type != "none":
                try:
                    vol = remote.make_volume(rc)
                    if vol is not None:
                        vol.upload(score_path, score_name)
                        vol.upload(master, "master.txt")
                except Exception as e:  # noqa: BLE001 - best-effort by design
                    steps.append(f"scores remote upload failed: {e}")
        # The vmaf ledger (2026-12-03, Dede): "after vmaf is computed,
        # update record with vmaf outpt file name ... aslo, store vmaf
        # version into that table" — stamped only when the score file is
        # really on disk (a failed save must not claim a kept score; the
        # startup reconcile would undo the lie anyway).
        if score_path is not None and score_path.is_file():
            try:
                vmod = _dbmod()
                if vmod is not None:
                    vmod.set_vmaf_computed(dist_name, input_name=ref_name,
                                           vmaf_file=score_name,
                                           vmaf_version=plan.model_name)
            except Exception:  # noqa: BLE001 — a ledger fault never kills a score
                pass
        if result.path.startswith("gpu"):
            mode_out = "gpu"
            gpu_path = {"gpu:score": "score", "gpu:full": "full"}.get(
                result.path, "decode_accel")
        else:
            mode_out, gpu_path = "cpu", "none"
        return {
            "status": "ok",
            "id": str(sid),
            "score_file": score_name if score_path is not None else f"{sid}_vmaf.json",
            "reference": ref_name,
            "distorted": dist_name,
            "mode": mode_out,
            "gpu_path": gpu_path,
            "branch": plan.branch,
            "branch_label": plan.branch_label,
            "model": plan.model_name,
            "steps": steps,
            "command": result.command,
            "durations": {"reference": round(ref_probe.duration, 2),
                          "distorted": round(dist_probe.duration, 2)},
            "frames": result.frames,
            "pooled": {k: result.pooled.get(k)
                       for k in ("mean", "min", "max", "harmonic_mean")},
            "elapsed": round(result.elapsed, 1),
            "json": result.doc,
        }

    def _vmaf_worker(job: dict) -> None:
        """The job's driver thread: queued -> scoring (one chain at a
        time, GPU-first with the CPU fallback) -> done / error /
        cancelled. Every state change is written back to the shared job
        record, which the UI polls. Cancellation: the flag is checked
        between chains and inside each attempt's monitor (run_vmaf's
        stop_check); the endpoint also kills the live process group."""
        job_id = job["id"]
        cancel: threading.Event = job["_cancel"]
        try:
            # The bar's denominator: the scoring pass runs over the
            # SHORTEST file (eof_action=pass), so that duration is the
            # ceiling of the ffmpeg 'time=' clock.
            total_s = min(job["_ref_duration"], job["_dist_duration"])
            if not total_s or total_s <= 0:
                total_s = None

            def on_attempt(label: str, proc: subprocess.Popen) -> None:
                job["_proc"] = proc
                execute.track_external(f"vmaf-{job_id}", proc)
                job["status"] = "scoring"
                job["stage"] = f"scoring — {label}"
                _vmaf_touch(job)

            def on_progress(frame: int, t: str) -> None:
                job["progress"] = f"{frame} frames, {t}"
                if total_s:
                    pct = _vmaf_time_to_s(t) / total_s * 100.0
                    job["progress_pct"] = round(
                        max(0.0, min(100.0, pct)), 1)
                _vmaf_touch(job)

            # Per-attempt wall cap: the FASS_VMAF_TIMEOUT env override,
            # else the config's ffmpeg max time (0 = no cap). The
            # no-output stall detector applies either way.
            cap = vmaf.vmaf_timeout()
            if cap is None:
                try:
                    cap = load_config().ffmpeg.max_seconds or None
                except Exception:  # noqa: BLE001
                    cap = None
            try:
                result = vmaf.run_vmaf(
                    job["_plan"], job["_dist_path"], job["_ref_path"],
                    job["_log_path"], mode=job["mode"],
                    job_id=job_id,
                    expected_frames=vmaf.expected_score_frames(job["_plan"]),
                    on_attempt=on_attempt, on_progress=on_progress,
                    timeout=cap, stop_check=cancel.is_set)
            except vmaf.VmafCancelled:
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                _vmaf_touch(job)
                return
            except vmaf.VmafError as e:
                job["status"] = "error"
                job["error"] = str(e)
                _vmaf_touch(job)
                return
            try:
                job["result"] = _vmaf_result_doc(job, result)
            except Exception as e:  # noqa: BLE001 — scoring succeeded; packaging is best-effort
                job["status"] = "error"
                job["error"] = (f"the score was computed but could not be "
                                f"packaged: {e!r}")
                _vmaf_touch(job)
                return
            job["status"] = "done"
            _vmaf_touch(job)
        except Exception as e:  # noqa: BLE001 — the worker must never die silently
            job["status"] = "error"
            job["error"] = f"vmaf job crashed: {e!r}"
            _vmaf_touch(job)
        finally:
            job["_proc"] = None
            execute.release_external(f"vmaf-{job_id}")
            try:
                shutil.rmtree(job["_workdir"], ignore_errors=True)
            except OSError:
                pass

    @app.post("/v1/vmaf", status_code=202)
    def vmaf_score(req: VmafRequest):
        """Pointwise VMAF of ``distorted`` against ``reference`` — the
        8-branch matrix (interlace × size) of drafts/vmaf-pointwise.md,
        GPU-first routing with a CPU fallback, scored over the shortest
        file (eof_action=pass). The names must be scoreable single
        files: a stream URL (rtp/rtmp/rist/srt/…) or an http segmented
        output (.m3u8/.mpd) is a 400 — vmaf scores a file, not a
        stream or a playlist.

        ASYNC: returns 202 with a ``job_id`` immediately; the score runs
        in a worker thread and the client polls ``GET /v1/vmaf/{job_id}``
        (status: queued -> scoring, with the live 'N frames, HH:MM:SS'
        progress and a percent while the chain runs -> done / error /
        cancelled; the finished ``result`` is the score payload: the
        libvmaf JSON as-is, the exact command, the human-readable
        steps). ``POST /v1/vmaf/{job_id}/cancel`` stops a running job
        (kills the attempt's process group, no further chain is
        started). The score is kept in the scores volume as
        ``<uuid4>_vmaf.json`` and appended to ``master.txt``; the scores
        remote mapping gets both files after every score, best-effort.
        A kept score also stamps the vmaf ledger for ``distorted``:
        computed, this file name, the model version (the Bitrate tab's
        "vmaf" button reads that row)."""
        ref_name = _strip_i_prefix(req.reference.strip())
        dist_name = _strip_i_prefix(req.distorted.strip())
        for nm in (ref_name, dist_name):
            if not nm:
                raise HTTPException(400, "reference/distorted: give a bare filename")
            if "://" in nm:
                raise HTTPException(
                    400, f"{nm} is a stream URL (rtp/rtmp/rist/srt/…) — "
                         "vmaf scores a single file, not a stream")
            if nm.lower().endswith((".m3u8", ".mpd")):
                raise HTTPException(
                    400, f"{nm} is an http (.m3u8/.mpd) segmented output — "
                         "vmaf scores a single file, not a playlist")
            if "/" in nm or nm.startswith(".."):
                raise HTTPException(
                    400, "reference/distorted must be a bare name in the "
                         "input or output folder")
            if "\n" in nm or "\r" in nm:
                raise HTTPException(
                    400, "reference/distorted: filenames cannot contain newlines")

        ref_path = execute.volume_file("input", ref_name)
        if ref_path is None:
            ref_path = execute.volume_file("output", ref_name)
        if ref_path is None:
            raise HTTPException(404, f"{ref_name} not found in the input or output folder")
        dist_path = execute.volume_file("output", dist_name)
        if dist_path is None:
            dist_path = execute.volume_file("input", dist_name)
        if dist_path is None:
            raise HTTPException(404, f"{dist_name} not found in the input or output folder")

        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(503, "the output folder is not mounted "
                                     "(vmaf needs a writable workdir)")

        try:
            ref_probe = vmaf.probe(ref_path)
            dist_probe = vmaf.probe(dist_path)
        except vmaf.VmafError as e:
            raise HTTPException(502, f"probe failed: {e}")

        # Config's vmaf section (model generation v0/v1 + category, NEG,
        # 10-bit, the optional libvmaf features/pool/threading). A broken
        # config file must never 500 a score: fall open to the built-in
        # v0 defaults (vcfg=None in the vmaf layer means exactly that).
        try:
            vcfg = load_config().vmaf
        except Exception:  # noqa: BLE001 - config read must not 500 a score
            vcfg = None

        # >4K reference: without a loadable 4K-calibrated model there is
        # nothing to confirm (plain 400 — no confirm loop); with one, 409
        # + confirm scores at the reference's 4K-fit dimensions (the
        # model is the one the Config's vmaf section selects).
        fourk = False
        adv4k = vmaf.fourk_advisory(ref_probe, vcfg)
        if adv4k:
            fit_h = vmaf.fit_4k(ref_probe.width, ref_probe.height)[1]
            try:
                vmaf.select_model(fit_h, vcfg)
            except vmaf.VmafError as e:
                raise HTTPException(
                    400, f"{ref_name} is {ref_probe.width}×{ref_probe.height} "
                         f"— above 4K, and this build cannot load the model "
                         f"it needs: {e}")
            if not req.confirm:
                raise HTTPException(409, adv4k)
            fourk = True

        try:
            plan = vmaf.make_plan(ref_probe, dist_probe, fourk=fourk,
                                  vcfg=vcfg)
        except vmaf.VmafError as e:
            raise HTTPException(400, str(e))

        # Duration advisory (shorter-file scoring) — the vviz 409 pattern.
        if plan.advisories and not req.confirm:
            raise HTTPException(409, " ".join(plan.advisories))

        # The score runs in a worker thread (it takes MINUTES on a long
        # file — the UI polls the job): the sync part above is only
        # validation, probing and the 8-branch plan, all sub-second.
        # The persistent "vmaf on gpu" (Config tab, GPU section): an
        # "auto" job routes to the GPU-scoring chain only when BOTH GPU
        # switches are on — gpu.enabled AND gpu.vmaf_gpu (user
        # 2026-11-26: the GPU may be busy with the LLM or an encode; a
        # visible card is not permission). Explicit "cpu"/"gpu" from the
        # API pass through here untouched — run_vmaf gates the pinned
        # "gpu" against the same switches and refuses with the reason.
        mode = req.mode
        if mode == "auto":
            try:
                g = load_config().gpu
                if g.enabled and g.vmaf_gpu:
                    mode = "gpu"
            except Exception:  # noqa: BLE001 - config read must not 500 a score
                pass
        sid = uuid.uuid4()
        workdir = Path(tempfile.mkdtemp(prefix=".vmaf-", dir=out_dir))
        job_id = uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job = {
            "id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": None,
            "progress_pct": None,
            "reference": ref_name,
            "distorted": dist_name,
            "branch": plan.branch,
            "branch_label": plan.branch_label,
            "model": plan.model_name,
            "mode": mode,
            "started": now,
            "updated": now,
            "result": None,
            "error": None,
            # underscore keys: thread/proc handles + the worker's inputs
            "_cancel": threading.Event(),
            "_proc": None,
            "_plan": plan,
            "_ref_path": str(ref_path),
            "_dist_path": str(dist_path),
            "_ref_probe": ref_probe,
            "_dist_probe": dist_probe,
            "_ref_duration": ref_probe.duration,
            "_dist_duration": dist_probe.duration,
            "_log_path": workdir / "vmaf.json",
            "_workdir": workdir,
            "_sid": sid,
        }
        with _vmaf_jobs_lock:
            _vmaf_jobs[job_id] = job
            if len(_vmaf_jobs) > _VMAF_JOBS_KEEP:
                for jid, _ in sorted(
                        _vmaf_jobs.items(),
                        key=lambda kv: kv[1].get("updated", ""))[:len(
                            _vmaf_jobs) - _VMAF_JOBS_KEEP]:
                    del _vmaf_jobs[jid]
        threading.Thread(
            target=_vmaf_worker, args=(job,), daemon=True,
            name=f"vmaf-{job_id}",
        ).start()
        return {
            "job_id": job_id,
            "reference": ref_name,
            "distorted": dist_name,
            "branch": plan.branch,
            "branch_label": plan.branch_label,
            "model": plan.model_name,
        }

    # The ledger lookups MUST be registered before the /{job_id} route —
    # Starlette matches in registration order and would otherwise read
    # "record"/"data" as job ids (2026-12-03).

    @app.get("/v1/vmaf/record")
    def vmaf_record(file: str):
        """The scores-ledger row for one output file (the Bitrate tab's
        "vmaf" button check, Dede 2026-12-03): ``found`` + the vmaf flag
        + the score file name + the model version (the row carries the
        vca trio too — round 7 renamed the table; both buttons read the
        same row). A database that cannot
        be read answers ``db: false`` — never dressed up as "run vmaf
        first" (the UI says the database is unavailable instead). The
        check is the SAME probe the UI's health poll uses (a down db —
        e.g. the refused sqlite engine in a container — answers
        found:false exactly like a missing row, so module presence is
        NOT the question; reachability is)."""
        name = (file or "").strip()
        if not _db_status().get("ok"):
            return {"found": False, "db": False}
        mod = _dbmod()
        if mod is None:
            return {"found": False, "db": False}
        try:
            row = mod.get_score_row(name) if name else None
        except Exception:  # noqa: BLE001 — fail-open like every ledger read
            return {"found": False, "db": False}
        if row is None:
            return {"found": False, "db": True}
        return {"found": True, "db": True, **row}

    @app.get("/v1/vmaf/data")
    def vmaf_data(file: str):
        """The stored score for one output file, shaped for the Bitrate
        tab's second axis: per-frame VMAF with time stamps derived from
        the file's fps (the same x axis as the bitrate trace), pooled
        mean, model version. Not computed (or the score file vanished —
        then the ledger is downgraded to not-done, the same hygiene as
        the startup reconcile) answers ``found: false``. Long scores are
        stride-downsampled to keep the response and the plot sane; the
        stride is reported. ``db: false`` follows the same reachability
        probe as /v1/vmaf/record (never pretend to know)."""
        name = (file or "").strip()
        if not _db_status().get("ok"):
            return {"found": False, "db": False}
        mod = _dbmod()
        if mod is None:
            return {"found": False, "db": False}
        try:
            row = mod.get_score_row(name) if name else None
        except Exception:  # noqa: BLE001
            return {"found": False, "db": False}
        if row is None:
            return {"found": False, "db": True}
        if not row.get("vmaf") or not row.get("vmaf_file"):
            return {"found": False, "db": True, "vmaf": False}
        vf = row["vmaf_file"]
        path = None
        if _VMAF_SCORE_RE.fullmatch(vf):
            try:
                path = _scores_dir() / vf
            except Exception:  # noqa: BLE001 — no scores folder, no score
                path = None
        if path is None or not path.is_file():
            try:
                mod.clear_vmaf_computed(row.get("output_name") or name)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False, "db": True, "vmaf": False}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            try:
                mod.clear_vmaf_computed(row.get("output_name") or name)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False, "db": True, "vmaf": False}
        scores = []
        for fr in (doc.get("frames") or []):
            try:
                scores.append(float(fr["metrics"]["vmaf"]))
            except (KeyError, TypeError, ValueError):
                continue
        n = len(scores)
        stride = (n + 3999) // 4000 if n > 4000 else 1
        fps = None
        try:
            base = execute._output_dir()
            for cand in (Path(base) / (row.get("output_path") or name),
                         Path(base) / name):
                if cand.is_file():
                    fps = bitrate.probe_fps(cand)
                    break
        except Exception:  # noqa: BLE001 — no fps just means a frames axis
            fps = None
        pts = []
        for i in range(0, n, stride):
            pts.append({"t": round(i / fps, 3) if fps else i,
                        "v": round(scores[i], 3)})
        if n and (n - 1) % stride and pts:
            i = n - 1
            pts.append({"t": round(i / fps, 3) if fps else i,
                        "v": round(scores[i], 3)})
        pooled = {}
        try:
            pooled = {k: doc["pooled_metrics"]["vmaf"].get(k)
                      for k in ("mean", "min", "max", "harmonic_mean")}
        except (KeyError, TypeError, AttributeError):
            pass
        return {"found": True, "db": True, "score_file": vf,
                "vmaf_version": row.get("vmaf_version"),
                "time_axis": "seconds" if fps else "frames",
                "fps": fps, "frames_total": n, "stride": stride,
                "pooled": pooled, "frames": pts}

    @app.get("/v1/vmaf/{job_id}")
    def vmaf_job(job_id: str):
        """Poll one vmaf job: status/stage/progress while it runs, the
        full score payload in ``result`` when done, ``error`` on failure."""
        with _vmaf_jobs_lock:
            job = _vmaf_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown vmaf job id")
            return _vmaf_job_public(job)

    @app.post("/v1/vmaf/{job_id}/cancel")
    def vmaf_cancel(job_id: str):
        """Stop a running vmaf job (the UI's red Cancel): the worker's
        flag is set (no further chain is started), and the live attempt's
        process group is killed now. A finished job is a no-op."""
        with _vmaf_jobs_lock:
            job = _vmaf_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown vmaf job id")
            if job["status"] in ("done", "error", "cancelled"):
                return {"cancelled": False, "status": job["status"]}
            job["_cancel"].set()
            proc = job.get("_proc")
        if proc is not None:
            try:
                vmaf._kill_proc(proc)
            except Exception:  # noqa: BLE001 — the flag is already set
                pass
        return {"cancelled": True}

    # ------------------------------------------------ vca (Files-tab item)

    def _vca_worker(job: dict) -> None:
        """The job's driver thread (task #74): queued -> analyzing (the
        whole decode runs inside ONE ffmpeg — the filter's CSV is the
        progress source's sibling: ffmpeg's stderr 'frame=/time=' lines
        drive the bar) -> done / error / cancelled. Every state change
        lands on the shared record the UI polls; cancel kills the
        process group through the handle on_start registers. On success
        the CSV is parsed, downsampled to chart points and the
        self-contained SVG page is stored in result["chart"]."""
        job_id = job["id"]
        cancel: threading.Event = job["_cancel"]
        total_s = job.get("duration") or None

        def on_start(argv, proc) -> None:
            job["_proc"] = proc
            execute.track_external(f"vca-{job_id}", proc)
            if job["status"] in ("queued", "analyzing"):
                job["status"] = "analyzing"
            job["stage"] = f"analyzing — {job['filter']}"
            _vca_touch(job)

        def on_progress(frame: int, t: str) -> None:
            job["progress"] = f"{frame} frames, {t}"
            if total_s:
                pct = _vmaf_time_to_s(t) / total_s * 100.0
                job["progress_pct"] = round(max(0.0, min(100.0, pct)), 1)
            _vca_touch(job)

        try:
            # Wall cap: the config's ffmpeg max time (0 = no cap), like
            # the vmaf attempts; the silent-stall detector is the
            # engine's own.
            cap = None
            try:
                cap = load_config().ffmpeg.max_seconds or None
            except Exception:  # noqa: BLE001 - a config read never stops an analysis
                pass
            try:
                elapsed = vca.run_vca(
                    job["_path"], job["_csv"], use_gpu=job["_use_gpu"],
                    options=job["_options"], on_progress=on_progress,
                    on_start=on_start, timeout=cap,
                    stop_check=cancel.is_set)
            except vca.VcaCancelled:
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                _vca_touch(job)
                return
            except vca.VcaError as e:
                job["status"] = "error"
                job["error"] = str(e)
                _vca_touch(job)
                return
            e_list, h_list = vca.parse_vca_csv(job["_csv"])
            st = vca.stats(e_list, h_list)
            idxs, em, hm = vca.downsample(e_list, h_list)
            fps = job.get("fps")
            samples: list[tuple[float, float, float]] = []
            for k, ev, hv in zip(idxs, em, hm):
                x = float(k)
                if fps:
                    x = k / fps
                samples.append((x, ev, hv))
            # Keep the score (2026-12-03, Dede: "add vca there … same
            # workflow. checking existance of files, purging orphans"):
            # the CSV gets a UUID name in the scores volume (the vmaf
            # JSON's pattern), a master.txt line, the best-effort scores
            # remote upload, and — for output files — the scores-ledger
            # stamp the Bitrate tab's "vca" button reads. The temp
            # workdir (and with it the CSV) is wiped any moment now;
            # a failed save is a warning, not a failure — the analysis
            # is in this response either way.
            score_name = warning = None
            try:
                scores_dir = _scores_dir()
                score_name = f"{uuid.uuid4()}_vca.csv"
                score_path = scores_dir / score_name
                shutil.copyfile(job["_csv"], score_path)
                master = scores_dir / "master.txt"
                with master.open("a", encoding="utf-8") as f:
                    f.write(
                        f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} "
                        f"{score_name} {job['file']} {job['filter']}\n")
                try:
                    rc = load_config().volumes.scores_remote
                except Exception:  # noqa: BLE001 — a config read never kills an analysis
                    rc = None
                if rc is not None and rc.type != "none":
                    try:
                        vol = remote.make_volume(rc)
                        if vol is not None:
                            vol.upload(score_path, score_name)
                            vol.upload(master, "master.txt")
                    except Exception as e:  # noqa: BLE001 — best-effort by design
                        warning = f"scores remote upload failed: {e}"
            except OSError as e:
                score_name = None
                warning = (f"the vca CSV could not be saved to the scores "
                           f"folder ({e}) — the analysis is in this response "
                           f"only")
            if score_name is not None and job["target"] == "output":
                # the ledger stamp ONLY when the CSV is really on disk
                # (a failed save must not claim a kept score — the
                # startup reconcile would undo the lie anyway), and only
                # for OUTPUT files (the ledger is keyed by produced
                # files; an input analysis is a one-off)
                try:
                    vmod = _dbmod()
                    if vmod is not None:
                        vmod.set_vca_computed(job["file"],
                                              vca_file=score_name,
                                              vca_version=job["filter"])
                except Exception:  # noqa: BLE001 — a ledger fault never kills an analysis
                    pass
            job["result"] = {
                "target": job["target"],
                "file": job["file"],
                "filter": job["filter"],
                "mode": job["mode"],
                "notes": job["notes"],
                "duration": job.get("duration"),
                "fps": fps,
                "elapsed": round(elapsed, 1),
                "frames": st["frames"],
                "stats": st,
                "score_file": score_name,
                "warning": warning,
                "chart": vca.chart_html(
                    samples, st, name=job["file"], target=job["target"],
                    used_filter=job["filter"], mode=job["mode"],
                    notes=job["notes"], duration_s=job.get("duration"),
                    fps=fps, elapsed=elapsed, options=job["_options"]),
            }
            job["status"] = "done"
            _vca_touch(job)
        except Exception as e:  # noqa: BLE001 — the worker must never die silently
            job["status"] = "error"
            job["error"] = f"vca job crashed: {e!r}"
            _vca_touch(job)
        finally:
            job["_proc"] = None
            execute.release_external(f"vca-{job_id}")
            try:
                shutil.rmtree(job["_workdir"], ignore_errors=True)
            except OSError:
                pass

    @app.post("/v1/vca", status_code=202)
    def vca_analyze(req: VcaRequest):
        """Video Complexity Analysis of one file — the Files-tab
        right-click "vca" job (task #74). The filter and options come
        from the config ``vca`` section; ``mode`` ("config" default =
        follow the config) overrides only auto/cpu/gpu. ffmpeg reads the
        source in place (no remux, no copy — any container it decodes),
        and the CSV lands in a temp workdir in the output folder,
        deleted with the job. The backend rule (Dede): over
        vca.cpu_max_s seconds an sm_75+ GPU earns vca_cuda, at or under
        it the CPU filter ALWAYS runs (even mode gpu — the note says
        so); "gpu" beyond that is strict (502 without an eligible GPU).
        Answers 202 + job id; the UI polls /v1/vca/{job_id}."""
        name = _strip_i_prefix(req.file.strip())
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or name.startswith(".."):
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        path = execute.volume_file(req.target, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {req.target} folder")
        if shutil.which("ffmpeg") is None:
            raise HTTPException(503, "ffmpeg is not in the fass environment "
                                     "(vca runs the vca filter)")
        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(503, "the output folder is not mounted "
                                     "(vca needs a writable workdir for its CSV)")
        try:
            cfg = load_config().vca
        except Exception:  # noqa: BLE001 - config unreadable: filter defaults
            cfg = VCAConfig()
        mode = cfg.mode if req.mode == "config" else req.mode
        try:
            duration, fps = vca.probe_video(path)
        except vca.VcaError as e:
            raise HTTPException(400, str(e))
        try:
            choice = vca.resolve_backend(mode, duration,
                                         cpu_max_s=float(cfg.cpu_max_s))
        except vca.VcaError as e:
            raise HTTPException(502 if mode == "gpu" else 400, str(e))
        use_gpu = choice.filter == vca.FILTER_GPU
        if use_gpu and not vca.vca_cuda_available():
            if mode == "gpu":
                raise HTTPException(
                    400, f"{name}: mode gpu was requested but this ffmpeg "
                         "build has no vca_cuda filter (the ffmpeg-sm_75_120:latest "
                         "base provides it) — run the analysis on that "
                         "image, or in mode cpu")
            use_gpu = False
            choice.filter = vca.FILTER_CPU
            choice.notes.append("this ffmpeg build has no vca_cuda filter "
                                "— the CPU vca filter ran")
        job_id = uuid.uuid4().hex[:12]
        workdir = Path(tempfile.mkdtemp(prefix=".vca-", dir=out_dir))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        job = {
            "id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress": None,
            "progress_pct": None,
            "target": req.target,
            "file": name,
            "mode": mode,
            "filter": choice.filter,
            "notes": choice.notes,
            "duration": duration,
            "fps": fps,
            "started": now,
            "updated": now,
            "result": None,
            "error": None,
            # underscore keys: never served
            "_cancel": threading.Event(),
            "_proc": None,
            "_path": str(path),
            "_csv": workdir / "vca.csv",
            "_workdir": workdir,
            "_use_gpu": use_gpu,
            "_options": {
                "blocksize": cfg.blocksize, "n": cfg.n,
                "lowpass": cfg.lowpass, "simd": cfg.simd,
                "brightness": cfg.brightness, "chroma": cfg.chroma,
            },
        }
        with _vca_jobs_lock:
            _vca_jobs[job_id] = job
            if len(_vca_jobs) > _VCA_JOBS_KEEP:
                for jid, _ in sorted(
                        _vca_jobs.items(),
                        key=lambda kv: kv[1].get("updated", ""))[:len(
                            _vca_jobs) - _VCA_JOBS_KEEP]:
                    del _vca_jobs[jid]
        threading.Thread(
            target=_vca_worker, args=(job,), daemon=True,
            name=f"vca-{job_id}",
        ).start()
        return {
            "job_id": job_id,
            "target": req.target,
            "file": name,
            "filter": choice.filter,
            "mode": mode,
            "notes": choice.notes,
            "duration": duration,
        }

    # The ledger lookups MUST be registered before the /{job_id} route —
    # Starlette matches in registration order and would otherwise read
    # "record"/"data" as job ids (the vmaf routes learned this
    # 2026-12-03; same trap, same fix).

    @app.get("/v1/vca/record")
    def vca_record(file: str):
        """The scores-ledger row for one output file (the Bitrate tab's
        "vca" button check, Dede 2026-12-03 round 7): ``found`` + the
        vca flag + the CSV name + the filter that computed it. The SAME
        contract as /v1/vmaf/record: a database that cannot be read
        answers ``db: false`` — never dressed up as "run vca first"."""
        name = (file or "").strip()
        if not _db_status().get("ok"):
            return {"found": False, "db": False}
        mod = _dbmod()
        if mod is None:
            return {"found": False, "db": False}
        try:
            row = mod.get_score_row(name) if name else None
        except Exception:  # noqa: BLE001 — fail-open like every ledger read
            return {"found": False, "db": False}
        if row is None:
            return {"found": False, "db": True}
        return {"found": True, "db": True, **row}

    @app.get("/v1/vca/data")
    def vca_data(file: str):
        """The stored VCA analysis for one output file, shaped for the
        Bitrate tab: per-frame ``{t, e, h}`` — E is the mean normalized
        low-pass DCT energy (THE complexity curve: bitrate vs complexity
        is the pairing this overlay draws), h the mean |dE| against the
        previous frame (shipped so the chart may add it later without a
        new round trip). ``t`` comes from the file's fps — the same
        seconds axis as the bitrate trace, honest frames axis without
        one. A vanished CSV answers ``found: false`` and downgrades the
        ledger on the spot (the same orphan hygiene as the startup
        reconcile). Long series stride downsample at >4000 points; the
        stride is reported. ``db: false`` follows the reachability probe
        like every ledger read."""
        name = (file or "").strip()
        if not _db_status().get("ok"):
            return {"found": False, "db": False}
        mod = _dbmod()
        if mod is None:
            return {"found": False, "db": False}
        try:
            row = mod.get_score_row(name) if name else None
        except Exception:  # noqa: BLE001
            return {"found": False, "db": False}
        if row is None:
            return {"found": False, "db": True}
        if not row.get("vca") or not row.get("vca_file"):
            return {"found": False, "db": True, "vca": False}
        cf = row["vca_file"]
        path = None
        if _VCA_SCORE_RE.fullmatch(cf):
            try:
                path = _scores_dir() / cf
            except Exception:  # noqa: BLE001 — no scores folder, no score
                path = None
        if path is None or not path.is_file():
            try:
                mod.clear_vca_computed(row.get("output_name") or name)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False, "db": True, "vca": False}
        try:
            e_list, h_list = vca.parse_vca_csv(path)
        except vca.VcaError:
            # unreadable CSV (truncated copy, hand-mangled file): the
            # ledger promised a score that is not there — downgrade it
            try:
                mod.clear_vca_computed(row.get("output_name") or name)
            except Exception:  # noqa: BLE001
                pass
            return {"found": False, "db": True, "vca": False}
        n = min(len(e_list), len(h_list))
        stride = (n + 3999) // 4000 if n > 4000 else 1
        fps = None
        try:
            base = execute._output_dir()
            for cand in (Path(base) / (row.get("output_path") or name),
                         Path(base) / name):
                if cand.is_file():
                    fps = bitrate.probe_fps(cand)
                    break
        except Exception:  # noqa: BLE001 — no fps just means a frames axis
            fps = None
        pts = []
        for i in range(0, n, stride):
            pts.append({"t": round(i / fps, 3) if fps else i,
                        "e": round(e_list[i], 4), "h": round(h_list[i], 4)})
        if n and (n - 1) % stride and pts:
            i = n - 1
            pts.append({"t": round(i / fps, 3) if fps else i,
                        "e": round(e_list[i], 4), "h": round(h_list[i], 4)})
        stats = {}
        try:
            stats = vca.stats(e_list, h_list)
        except Exception:  # noqa: BLE001 — stats are a bonus, never a gate
            pass
        return {"found": True, "db": True, "score_file": cf,
                "vca_version": row.get("vca_version"),
                "time_axis": "seconds" if fps else "frames",
                "fps": fps, "frames_total": n, "stride": stride,
                "stats": stats, "frames": pts}

    @app.get("/v1/vca/{job_id}")
    def vca_job(job_id: str):
        """Poll one vca job: status/stage/progress while it runs; when
        done, ``result`` carries the stats AND the self-contained chart
        HTML the Info tab loads into its iframe."""
        with _vca_jobs_lock:
            job = _vca_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown vca job id")
            return _vca_job_public(job)

    @app.post("/v1/vca/{job_id}/cancel")
    def vca_cancel(job_id: str):
        """Stop a running vca job (the pane's red Cancel): the worker's
        flag is set and the ffmpeg process group is killed now. A
        finished job is a no-op."""
        with _vca_jobs_lock:
            job = _vca_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown vca job id")
            if job["status"] in ("done", "error", "cancelled"):
                return {"cancelled": False, "status": job["status"]}
            job["_cancel"].set()
            proc = job.get("_proc")
        if proc is not None:
            try:
                vca.kill_proc(proc)
            except Exception:  # noqa: BLE001 — the flag is already set
                pass
        return {"cancelled": True}

    # ------------------------------------------- bitrate (the Bitrate tab)

    def _bitrate_worker(job: dict) -> None:
        """The job's driver thread: measuring -> done / error / cancelled.
        Samples are published the moment a window closes (the graph draws
        itself while the file is read), and the live procs are handed to
        the job so Cancel kills the reader immediately. Every run writes
        a line to the Log tab's ``bitrate.log``; a failure writes the
        error text, the EXACT command lines and the tool's stderr tail
        there — and the job itself only ever carries the one generic
        sentence for the UI."""
        job["status"] = "measuring"
        _bitrate_touch(job)

        def emit(sample: dict) -> None:
            with _bitrate_jobs_lock:
                job["samples"].append(sample)
                job["current_bps"] = sample["bps"]
                _bitrate_touch(job)

        cmds: list[list[str]] = []
        label = f"{job['target']}/{job['file']}"
        try:
            stats = bitrate.monitor_file(
                Path(job["_source"]["path"]), emit,
                should_stop=job["_cancel"].is_set,
                interval_s=job["interval_s"],
                limit_s=job["limit_s"],
                start_s=job.get("start_s") or 0.0,
                procs=job["_procs"], cmds=cmds)
            with _bitrate_jobs_lock:
                job["stats"] = stats
                job["status"] = ("cancelled" if job["_cancel"].is_set()
                                 else "done")
                _bitrate_touch(job)
            _bitrate_log_write([
                f"OK {label}: {stats['samples']} sample(s), mean "
                f"{stats['mean_bps']} b/s, ended by {stats['ended_by']} "
                f"({stats['elapsed_s']} s wall) — commands: "
                + " ; ".join(bitrate.fmt_cmd(c) for c in cmds)])
        except bitrate.BitrateError as e:
            tail = str(getattr(e, "detail", "") or "").strip()
            _bitrate_log_write([
                f"ERROR {label}: {e}",
                "  commands: " + (" ; ".join(bitrate.fmt_cmd(c)
                                             for c in cmds) or "(none ran)"),
                "  output tail: " + (tail.replace("\n", " | ")[:1500]
                                     or "(none)")])
            try:
                from fass import systemlog
                systemlog.log_failure("bitrate", f"{label}: {e}")
            except Exception:  # noqa: BLE001 - never a double fault
                pass
            with _bitrate_jobs_lock:
                job["error"] = _BITRATE_GENERIC_ERROR
                job["status"] = ("cancelled" if job["_cancel"].is_set()
                                 else "error")
                _bitrate_touch(job)
        except Exception as e:  # noqa: BLE001 - a crash must surface, not hang the poll
            _bitrate_log_write([
                f"CRASH {label}: {e!r}",
                "  commands: " + (" ; ".join(bitrate.fmt_cmd(c)
                                             for c in cmds) or "(none)")])
            with _bitrate_jobs_lock:
                job["error"] = _BITRATE_GENERIC_ERROR
                job["status"] = "error"
                _bitrate_touch(job)
        finally:
            with _bitrate_jobs_lock:
                job["_procs"] = []

    @app.post("/v1/bitrate", status_code=202)
    def bitrate_start(req: BitrateRequest):
        """Measure the bitrate profile of ONE FILE (the Bitrate tab).

        ffprobe reads EVERY PACKET of the file's FIRST VIDEO TRACK
        (presentation time + size); the rate for each ``interval_s``
        window is the bytes of the packets that PTS into it ×8 over the
        window — the elementary-stream rate of that track, the number
        every bitrate graph elsewhere shows. No rewrap, no pacing: the
        pipe design this replaced (ffmpeg→tsduck ``bitrate_monitor``)
        could only measure ``-P regulate``'s smoothed average, i.e. one
        flat line per file (measured 2026-12-03: tsp answered 2.2325
        Mb/s for every interval of a file whose packets run 15 kb/s to
        3.6 Mb/s). The cost is one sequential read of the file —
        seconds, not real time. A window reports when it closes, and
        the newest one closes at EOF: it reports over its true span,
        flagged ``partial: true`` when shorter than the interval — so
        the curve ends where the content ends (dropping it left the
        trace a window short of a VMAF overlay measured on the same
        file). Samples carry ``t`` (window start) and ``t_end`` (true
        window end); the UI step-draws across that span, which is what
        makes the line's last x the file's end rather than the newest
        window's start.

        ASYNC: 202 with a ``job_id``; the client polls
        ``GET /v1/bitrate/{job_id}?since=<cursor>`` (status: queued ->
        measuring -> done / error / cancelled; each poll carries the NEW
        samples only, plus ``current_bps`` and the running ``stats``),
        and ``POST /v1/bitrate/{job_id}/cancel`` ends it early (Stop —
        the reader is killed now and the samples already measured are
        kept). A file with no video track answers 400 honestly. Any
        failure the tool itself reports answers with ONE generic
        sentence for the UI and the full detail (error text + the exact
        command lines + the stderr tail) in the Log tab's
        ``bitrate.log``.

        ``start_s`` starts the window grid this many seconds INTO the
        file — exact, because the packet timestamps are read directly
        (nothing "lands" on a keyframe). ``start_effective_s`` echoes
        it. A start with nothing after it answers 400 first."""
        name = _strip_i_prefix(req.file.strip())
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or name.startswith(".."):
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        if "\n" in name or "\r" in name:
            raise HTTPException(400, "file: filenames cannot contain newlines")

        path = execute.volume_file(req.target, name)
        if path is None:
            raise HTTPException(404,
                                f"{name} not found in the {req.target} folder")
        try:
            info = bitrate.probe_video(path)
        except bitrate.BitrateError as e:
            tail = str(getattr(e, "detail", "") or "").strip()
            _bitrate_log_write([
                f"ERROR {req.target}/{name}: probe failed: {e}",
                "  command: " + bitrate.fmt_cmd(
                    bitrate.probe_video_argv(path)),
                "  output tail: " + (tail.replace("\n", " | ")[:1500]
                                     or "(none)")])
            raise HTTPException(500, _BITRATE_GENERIC_ERROR)
        if not info["has_video"]:
            raise HTTPException(
                400, f"{name} has no video track — the Bitrate tab measures "
                     "the first video track of a file")

        # The config bitrate section bounds the run; a broken config file
        # must never 500 a measurement (fail open to the built-in defaults,
        # the vmaf route's stance).
        try:
            bcfg = load_config().bitrate
        except Exception:  # noqa: BLE001 - config read must not 500 a job
            bcfg = BitrateConfig()
        interval_s = req.interval_s if req.interval_s is not None else bcfg.interval_s
        limit_cfg = req.limit_s if req.limit_s is not None else bcfg.limit_s
        start_cfg = float(req.start_s if req.start_s is not None
                          else bcfg.start_s)
        # The packet timeline reads every timestamp, so the window grid
        # starts EXACTLY where asked — the only truth test left is the
        # past-EOF one, which the file's own duration answers honestly
        # (the reader itself cannot tell "past the end" from "silent").
        start_real = start_cfg
        if start_cfg > 0:
            dur = info["duration_s"]
            if dur and start_cfg >= dur:
                raise HTTPException(
                    400, f"nothing to measure from {start_cfg:g} s in {name}"
                         f" — it is {dur:g} s long")

        job_id = uuid.uuid4().hex[:12]
        job: dict = {
            "job_id": job_id,
            "status": "queued",
            "target": req.target,
            "file": name,
            "interval_s": float(interval_s),
            "limit_s": int(limit_cfg) or None,
            "start_s": start_cfg,
            # echoes start_s EXACTLY (packet times are known — see
            # bitrate.monitor_file); the field stays for API parity, the
            # x axis is based on THIS
            "start_effective_s": start_real,
            "duration_s": info["duration_s"],
            "codec": info["codec"],
            "container": info["format_name"],
            "samples": [],
            "sample_count": 0,
            "current_bps": None,
            "stats": None,
            "error": None,
            "_cancel": threading.Event(),
            "_procs": [],
            "_source": {"kind": "file", "path": str(path)},
        }
        _bitrate_touch(job)
        with _bitrate_jobs_lock:
            _bitrate_jobs[job_id] = job
            if len(_bitrate_jobs) > _BITRATE_JOBS_KEEP:
                for jid, _ in sorted(
                        _bitrate_jobs.items(),
                        key=lambda kv: kv[1].get("updated", ""))[:len(
                            _bitrate_jobs) - _BITRATE_JOBS_KEEP]:
                    del _bitrate_jobs[jid]
        threading.Thread(
            target=_bitrate_worker, args=(job,), daemon=True,
            name=f"bitrate-{job_id}",
        ).start()
        return {"job_id": job_id, "status": "queued",
                "file": name, "target": req.target,
                "duration_s": info["duration_s"],
                "interval_s": job["interval_s"], "limit_s": job["limit_s"],
                "start_s": job["start_s"],
                "start_effective_s": job["start_effective_s"]}

    @app.get("/v1/bitrate/{job_id}")
    def bitrate_job(job_id: str, since: int = 0):
        """Poll one bitrate job: the new samples since the cursor while it
        monitors, then the final ``stats`` (min/max/mean/last, elapsed, how
        it ended) or ``error``. ``since`` is the number of samples the
        client already has — it comes back as ``sent_from``."""
        with _bitrate_jobs_lock:
            job = _bitrate_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown bitrate job id")
            return _bitrate_job_public(job, since)

    @app.post("/v1/bitrate/{job_id}/cancel")
    def bitrate_cancel(job_id: str):
        """Stop a running bitrate job (the tab's Stop): the worker's flag is
        set AND the live tsp/ffmpeg pair is killed now, so a stalled source
        cannot hold the run open. A finished job is a no-op."""
        with _bitrate_jobs_lock:
            job = _bitrate_jobs.get(job_id)
            if job is None:
                raise HTTPException(404, "unknown bitrate job id")
            if job["status"] in ("done", "error", "cancelled"):
                return {"cancelled": False, "status": job["status"]}
            job["_cancel"].set()
            procs = list(job.get("_procs") or [])
        for p in procs:
            try:
                if p.poll() is None:
                    p.kill()
            except (OSError, AttributeError):
                pass
        return {"cancelled": True}

    # ------------------------------------------------------ presets (Save button, Info/Log tab)

    def _presets_dir() -> Path:
        """The presets folder: $FASS_PRESETS_DIR when set (tests), else
        <config dir>/presets — in the container that is /config/presets,
        persisted by the existing /config volume (no compose change)."""
        env = os.environ.get("FASS_PRESETS_DIR", "").strip()
        if env:
            return Path(env)
        return config_path().parent / "presets"

    def _preset_name(instruction: str, assets: dict, command: str) -> str:
        """The preset filename: md5 over instruction + inputs + command, so
        re-saving the same generation lands on the same file while a
        changed instruction, input, or command creates a new one."""
        basis = instruction + "\n" + json.dumps(
            assets, sort_keys=True, separators=(",", ":")) + "\n" + command
        return hashlib.md5(basis.encode("utf-8")).hexdigest() + ".json"

    @app.get("/v1/presets")
    def presets_list():
        """Every preset in the presets dir, newest first — the rows of the
        Info/Log tab's PRESETS selector. A corrupt or non-preset file is
        skipped, never a 500."""
        d = _presets_dir()
        presets = []
        if d.is_dir():
            for p in d.iterdir():
                if not p.is_file() or not p.name.endswith(".json"):
                    continue
                try:
                    doc = json.loads(p.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict):
                        continue
                except (OSError, ValueError):
                    continue
                presets.append({
                    "name": p.name,
                    "instruction": str(doc.get("instruction", "")),
                    "command": str(doc.get("command", ""))[:120],
                    "saved_at": str(doc.get("saved_at", "")),
                    "size": p.stat().st_size,
                })
        presets.sort(key=lambda r: (r["saved_at"], r["name"]), reverse=True)
        return {"presets": presets, "dir": str(d)}

    @app.post("/v1/presets")
    def presets_save(body: PresetSaveRequest):
        """Freeze one successful generation into <md5>.json in the presets
        dir. Same instruction + inputs + command overwrites the same file
        (idempotent); a changed command writes a new one."""
        name = _preset_name(body.instruction, body.assets, body.command)
        doc = {
            "schema": 1,
            "name": name,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "instruction": body.instruction,
            "assets": body.assets,
            "output_filename": body.output_filename,
            "adapter": body.adapter,
            "preflight": body.preflight,
            "verbose": body.verbose,
            "servehttp": body.servehttp,
            "command": body.command,
            "arguments": body.arguments,
            "summary": body.summary,
            "defaults": body.defaults,
            "warnings": body.warnings,
            "validation_level": body.validation_level,
            "checks": body.checks,
            "evidence": body.evidence,
        }
        d = _presets_dir()
        d.mkdir(parents=True, exist_ok=True)
        # no sort_keys: the assets' insertion order is the order the -i
        # flags take in a regenerated command — the preview shows it as-is
        # (the md5 in _preset_name still canonicalizes key order)
        (d / name).write_text(
            json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        return {"name": name, "saved_at": doc["saved_at"], "dir": str(d)}

    @app.get("/v1/presets/{name}")
    def presets_get(name: str):
        """One preset's raw JSON text — the Info/Log tab renders it
        line-by-line in its preview pane before the user confirms the load.
        Only a 32-hex-digit .json name is a preset; anything else is a 404
        (the filename itself is the path-traversal guard)."""
        if not re.fullmatch(r"[0-9a-f]{32}\.json", name):
            raise HTTPException(404, "preset not found")
        p = _presets_dir() / name
        if not p.is_file():
            raise HTTPException(404, "preset not found")
        text = p.read_text(encoding="utf-8")
        try:
            json.loads(text)
        except ValueError:
            raise HTTPException(500, f"preset {name} is corrupt")
        return Response(content=text, media_type="application/json")

    # ------------------------------------------------------ files (Files tab)

    def _volume_dir(which: str) -> str:
        """The deployment directory behind the Files tab's two columns —
        the same resolution the runner uses ($FASS_INPUT_DIR / /input,
        $FASS_OUTPUT_DIR / /output, '' when the volume is not mounted)."""
        return execute._input_dir() if which == "input" else execute._output_dir()

    def _bare_name(file: str) -> str:
        """The Files tab's basename guard: a bare name inside the selected
        volume, never a path (the stance of /v1/mediainfo and /media)."""
        name = file.strip()
        if not name:
            raise HTTPException(400, "file: give a bare filename")
        if "/" in name or ".." in name:
            raise HTTPException(
                400, "file must be a bare name in the input or output folder")
        return name

    def _volume_name(file: str) -> str:
        """The Files tab's name guard with M22's safe subpath: a bare name
        OR a manifest row's path ('clip/clip.m3u8' — the http output set
        folder the planner writes) inside the selected volume. No
        absolute paths, no '..' or empty components — the resolved file
        must stay in the volume (volume_file re-checks)."""
        name = file.strip()
        if not name:
            raise HTTPException(400, "file: give a filename")
        if name.startswith("/") or name.startswith("\\"):
            raise HTTPException(
                400, "file must be a name in the input or output folder")
        if any(part in ("", "..") for part in name.split("/")):
            raise HTTPException(
                400, "file must be a name in the input or output folder")
        return name

    def _merge_remote_files(which: str, files: list[dict]) -> list[dict]:
        """M12: when a volume is mapped to a remote, fold in the
        top-level entries that exist ONLY there (marked remote: true), so
        the Files tab shows both the local folder and the remote store.
        On a name collision the local file wins (it shadows the remote
        one — that is the effective source). Fail-open: a broken remote
        never breaks the local listing."""
        try:
            vol = remote.remote_for(which)
        except remote.RemoteError:
            return files
        if vol is None:
            return files
        local = {f["name"] for f in files}
        try:
            for entry in vol.list():
                name = entry.get("name", "")
                if not name or name in local or name.endswith("/"):
                    continue
                files.append({
                    "name": name,
                    "size": entry.get("size", 0) or 0,
                    "mtime": entry.get("mtime") or 0.0,
                    "remote": True,
                })
        except remote.RemoteError:
            pass
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files

    def _http_manifest_rows(d: Path) -> list[dict]:
        """M22: the manifest rows for one top-level volume dir. An http
        output is a SET the planner writes to its own subfolder
        (clip/clip.m3u8 + the media segments beside it), and the browser
        presents the set as its MANIFEST(S) only — never the chunks:
        the .m3u8 carrying #EXT-X-STREAM-INF is the ABR master, the lone
        .m3u8 a single-bitrate playlist, every .mpd its manifest; ABR
        sub-playlists and segments stay hidden. A dir without a manifest
        at its top level is not an http set — no rows."""
        rows: list[dict] = []
        m3u8: list[dict] = []
        try:
            entries = sorted(d.iterdir())
        except OSError:
            return rows
        for p in entries:
            if not p.is_file():
                continue
            suf = p.suffix.lower()
            if suf not in (".m3u8", ".mpd"):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            row = {"name": f"{d.name}/{p.name}", "size": st.st_size,
                   "mtime": st.st_mtime}
            if suf == ".mpd":
                rows.append(row)
            else:
                m3u8.append(row)
                try:
                    with open(p, "rb") as f:
                        head = f.read(8192).decode("utf-8", "replace")
                except OSError:
                    head = ""
                if "#EXT-X-STREAM-INF" in head:
                    rows.append(row)
        if m3u8 and not any(r["name"].endswith(".m3u8") for r in rows):
            # no master .m3u8 found: the playlists are single-bitrate —
            # present them all (usually exactly one)
            rows.extend(m3u8)
        rows.sort(key=lambda r: r["mtime"], reverse=True)
        return rows

    @app.get("/v1/files")
    def files_list(dir: str = "input", limit: int = 0, offset: int = 0,
                   pattern: str = "", sort: str = "date"):
        """Top-level regular files of one volume — the Files tab's two
        columns. Ordered by the sort param: 'name' (a→z, case-insensitive),
        'size' (largest first) or 'date' (newest first — the previous and
        still default order); anything else is a 400. An unmounted volume
        (no $FASS_*_DIR and no /input|/output) answers exists=false with an
        empty list; a directory is never a row, and a directory name that is
        not one of the two volumes is a 400.

        M22: a top-level directory of the volume that is an http set
        (the planner writes an http output to its own subfolder,
        clip/clip.m3u8 + the media segments beside it) is presented by its
        manifest(s) only — 'clip/clip.m3u8' — the ABR master .m3u8 (the one
        carrying #EXT-X-STREAM-INF), the lone .m3u8 when there is no
        master, or every .mpd; ABR sub-playlists and segments are hidden.

        M16.4: the volume may hold thousands of files, so the list is
        paginated server-side like /v1/runs (limit=0 answers the whole
        list, like /v1/runs) and optionally filtered by a regexp over file
        names (re.search, applied after the remote merge — a bad pattern is
        a 400). total = every file in the volume, matched = the ones the
        pattern kept, files = the requested window of the matched set."""
        if dir not in ("input", "output"):
            raise HTTPException(400, "dir must be 'input' or 'output'")
        if sort not in ("name", "size", "date"):
            raise HTTPException(400, "sort must be 'name', 'size', or 'date'")
        rx = None
        if pattern:
            try:
                rx = _safe_file_pattern(pattern)  # static ReDoS bound, cybedefend fix
            except re.error as e:
                raise HTTPException(400, f"bad pattern: {e}")
        empty = lambda: {"dir": dir, "exists": False, "total": 0,
                         "matched": 0, "files": []}
        vol = _volume_dir(dir)
        if not vol:
            return empty()
        root = Path(vol)
        files: list[dict] = []
        try:
            if not root.is_dir():
                return empty()
            for p in root.iterdir():
                if p.is_dir():
                    # M22: a top-level folder of the output volume is an
                    # http set (clip/clip.m3u8 + its segments) — present
                    # its manifest(s) only, never the chunks. The http/
                    # sidecar tree holds only dirs at its top level, so it
                    # yields no rows and stays out of the browser.
                    files.extend(_http_manifest_rows(p))
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                if not p.is_file():
                    continue
                files.append({"name": p.name, "size": st.st_size,
                              "mtime": st.st_mtime})
        except OSError:  # unreadable volume: render it as empty
            return empty()
        files.sort(key=lambda f: f["mtime"], reverse=True)
        files = _merge_remote_files(dir, files)
        total = len(files)
        if rx is not None:
            files = [f for f in files if rx.search(f["name"])]
        matched = len(files)
        if sort == "name":
            files.sort(key=lambda f: f["name"].lower())
        elif sort == "size":
            files.sort(key=lambda f: f["size"], reverse=True)
        # 'date' keeps the newest-first order the local walk + remote merge
        # already produce.
        offset = max(0, offset)
        if limit > 0:
            files = files[offset:offset + limit]
        return {"dir": dir, "exists": True, "total": total, "matched": matched,
                "files": files}

    @app.get("/v1/files/glob")
    def files_glob(pattern: str):
        """M16.5 batch mode: the matched INPUT files for a glob pattern
        (the FFmpeg tab's Input field carries a '*' → batch). fnmatch
        semantics over bare names ('*' matches any run, so '*.ts' is every
        .ts file), sorted alphabetically — the first entry is the file the
        command is generated for, the rest are run from the same string.
        The pattern must be a bare filename: a pattern with '/' or '\\' is
        a 400 (batch inputs are flat files of the input folder), as is a
        pattern without any '*'. Remote-only input files count (the runner
        fetches them on demand); local shadows remote, as in /v1/files."""
        if not pattern:
            raise HTTPException(400, "pattern must not be empty")
        if "*" not in pattern:
            raise HTTPException(400, "pattern must contain '*'")
        if "/" in pattern or "\\" in pattern:
            raise HTTPException(
                400, "pattern must be a bare filename (no '/'): "
                     "batch inputs are files of the input folder")
        files: list[dict] = []
        vol = _volume_dir("input")
        if vol:
            root = Path(vol)
            try:
                if root.is_dir():
                    for p in root.iterdir():
                        try:
                            st = p.stat()
                        except OSError:
                            continue
                        if p.is_file():
                            files.append({"name": p.name,
                                          "size": st.st_size,
                                          "mtime": st.st_mtime})
            except OSError:  # unreadable volume: remote-only (or empty)
                files = []
        files = _merge_remote_files("input", files)
        names = sorted(f["name"] for f in files
                       if fnmatch.fnmatchcase(f["name"], pattern))
        return {"pattern": pattern, "dir": "input",
                "total": len(names), "matches": names}

    @app.get("/v1/files/disk")
    def files_disk():
        """Free space of the two deployment volumes — the Files tab prints
        one line under each pane. shutil.disk_usage on the volume root (it
        reports the filesystem the volume lives on); an unmounted volume
        answers exists=false, like /v1/files."""
        out: dict = {}
        for which in ("input", "output"):
            vol = _volume_dir(which)
            root = Path(vol) if vol else None
            if root is None or not root.is_dir():
                out[which] = {"exists": False}
                continue
            du = shutil.disk_usage(root)
            out[which] = {"exists": True, "total": du.total,
                          "used": du.used, "free": du.free}
        return out

    @app.post("/v1/files/copy-to-input")
    def files_copy_to_input(body: CopyToInputRequest):
        """'to input' on the Files tab's output pane: copy a file from the
        output volume into the input volume, so a processed result can be
        fed straight back as the next run's input. Bare names only (the
        volume-jail stance of /v1/files/inspect); a name that already
        exists in the input folder is a 409 — this never silently
        overwrites an input. The output original survives (copy, not move).
        """
        name = _bare_name(body.name)
        src = execute.volume_file("output", name)
        if src is None:
            raise HTTPException(404, f"{name} not found in the output folder")
        in_dir = _volume_dir("input")
        if not in_dir:
            raise HTTPException(
                503, "the input volume is not mounted on this deployment")
        dest = Path(in_dir) / name
        if dest.exists():
            raise HTTPException(409, f"{name} already exists in the input folder")
        try:
            shutil.copy2(src, dest)
        except OSError as e:
            raise HTTPException(500, f"copy failed: {e}")
        # M12: a mapped input remote stays the source of truth for
        # inputs — mirror the copied file there, best-effort (a dead
        # remote never fails a local copy).
        try:
            vol = remote.remote_for("input")
        except remote.RemoteError:
            vol = None
        if vol is not None:
            try:
                vol.upload(dest, name)
            except remote.RemoteError:
                pass
        return {"ok": True, "name": name}

    @app.get("/v1/streams")
    def streams_list(request: Request):
        """The http-served stream tree (M13.6): every .m3u8 (kind 'hls')
        and .mpd (kind 'dash') playlist under the output volume's http/
        subdir, recursive, newest first — the per-run dirs the http-
        destined runs write into (execute.http_serve_dir). path is
        relative to the output volume (http/<run-id>/x.m3u8) and url is
        the configured streaming.http_base_url prefixed to it — the
        fass-http sidecar mounts the WHOLE output volume at its htdocs
        root, so the URL is served as-is. An EMPTY base (no sidecar —
        the python-served native deployment, Phase 2) builds the URLs
        against THIS request's origin instead, which the /http/ route
        below answers; the response then carries http_base_derived=true. An unmounted output volume
        answers an empty list (like /v1/files). M13.7: each entry also
        carries size/mtime (the Player tab's table) and 'live' — the run
        that owns the http/<run-id>/ dir is still running, so the
        playlist is still growing (event-HLS mid-run) — or, for the
        hls-play per-source dirs (M17, not <run-id>-shaped), a running
        run's stream_path is this playlist. M19: total_size / file_count
        are the whole tree's disk usage (every file under http/ is a
        manifest or a segment) — the Player tab's bottom line, refreshed
        with the list (5 s poll) and right after a purge."""
        out_dir = execute._output_dir()
        base = load_config().streaming.http_base_url
        # Phase 2 (docs/PLAN-db-and-streams.md): empty base = no sidecar,
        # fass serves the tree itself — point at THIS origin (the host:port
        # the browser actually used, straight from its Host header), so the
        # same-origin /http/ route answers every URL built here.
        derived = not base
        if derived:
            base = str(request.base_url).rstrip("/")
        entries: list[tuple[float, Path]] = []
        root = Path(out_dir) / "http" if out_dir else None
        total_size = 0
        file_count = 0
        if root is not None and root.is_dir():
            for p in root.rglob("*"):
                if not p.is_file():
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                # M19: the Player tab's bottom line — the whole tree
                # (every file under http/ is a manifest or a segment)
                total_size += st.st_size
                file_count += 1
                if p.suffix.lower() not in (".m3u8", ".mpd"):
                    continue
                entries.append((st.st_mtime, st.st_size, p))
        entries.sort(key=lambda e: e[0], reverse=True)
        running = [r for r in execute.list_runs()
                   if r.get("status") == "running"]
        live_ids = {r["id"] for r in running}
        live_paths = {r["stream_path"] for r in running
                      if r.get("stream_path")}
        streams: list[dict] = []
        for mtime, size, p in entries:
            rel = p.relative_to(Path(out_dir)).as_posix()
            parts = rel.split("/")
            run_id = parts[1] if len(parts) >= 2 and parts[0] == "http" else None
            by_run_id = run_id in live_ids if run_id else False
            # the run still producing this playlist (per-run dir named
            # after the run, or an hls-play run whose stream_path is this
            # playlist) — the row's stop button targets it
            owner = run_id if by_run_id else None
            if owner is None and rel in live_paths:
                for r in running:
                    if r.get("stream_path") == rel:
                        owner = r["id"]
                        break
            streams.append({
                "name": p.name,
                "kind": "hls" if p.suffix.lower() == ".m3u8" else "dash",
                "path": rel,
                "url": f"{base.rstrip('/')}/{rel}" if base else None,
                "size": size,
                "mtime": mtime,
                "live": by_run_id or rel in live_paths,
                "run_id": owner,
            })
        return {"streams": streams, "http_base_url": base,
                "http_base_derived": derived,
                "total_size": total_size, "file_count": file_count}

    # Phase 2 (docs/PLAN-db-and-streams.md): the output volume's http/
    # tree served by FastAPI itself — the native (no-Docker, no-sidecar)
    # answer to the fass-http Apache sidecar. Deliberately NOT under /v1:
    # player content is open like /media and /static (the api-key gate
    # covers /v1/* only), and the path is additive — with the sidecar
    # configured (docker) its :8080 URLs stay primary, nothing here
    # changes them.
    _STREAM_MEDIA = {
        ".m3u8": "application/vnd.apple.mpegurl",
        ".mpd": "application/dash+xml",
        ".ts": "video/mp2t",
        ".m4s": "video/iso.segment",
        ".vtt": "text/vtt",
    }

    @app.get("/http/{path:path}")
    def http_stream(path: str):
        """One file of the stream tree: {output}/http/<path> — HLS
        playlists + segments, DASH manifests + byte-addressed init/media
        chunks (FileResponse answers Range, so DASH seeking works).
        Headers mirror docker/fass-http/httpd-fass.conf: CORS on the
        playlists and the segments fetched beside them, no-cache on the
        growing live playlists. Traversal-guarded like streams_purge:
        the path must resolve inside the http/ tree, else plain 404."""
        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(
                503, "the output volume is not configured on this deployment")
        # the {path} param is what follows /http/ — it is already inside
        # the tree, so it maps straight onto {output}/http/
        root = Path(out_dir) / "http"
        segs = [s for s in path.split("/") if s not in ("", ".")]
        if not segs or ".." in segs:
            raise HTTPException(404, "not found")
        target = root.joinpath(*segs).resolve()
        try:
            target.relative_to(root.resolve())
        except ValueError:
            raise HTTPException(404, "not found")
        if not target.is_file():
            raise HTTPException(404, "not found")
        ext = target.suffix.lower()
        media = (_STREAM_MEDIA.get(ext)
                 or mimetypes.guess_type(target.name)[0]
                 or "application/octet-stream")
        headers = {}
        if ext in (".m3u8", ".mpd", ".ts", ".m4s"):
            headers["Access-Control-Allow-Origin"] = "*"
        if ext in (".m3u8", ".mpd"):
            headers["Cache-Control"] = "no-cache"
        return FileResponse(target, media_type=media, headers=headers)

    @app.post("/v1/streams/purge")
    def streams_purge(body: "StreamPurgeRequest | None" = None):
        """M13.7: wipe the http-served tree ({output}/http/, recursive) —
        the Player tab's Purge button. Refuses with 409 while any run is
        still running (deleting a running run's per-run dir would leave
        its playlist unlinked while ffmpeg keeps writing it). With a
        `path` (the playlist's output-relative path, e.g.
        'http/<BASE>/<BASE>.m3u8') it purges just that stream's dir — the
        row's Purge button — and refuses with 409 only while the run
        producing THAT stream runs (the row's stop button clears it).
        M22: with `dry_run` nothing is deleted — the target's file count
        and on-disk size come back so the confirmation modal can show
        what is about to be lost (an hour of generated VOD is a lot of
        work to delete without looking). Returns the number of files
        removed (0 when the tree/dir does not exist) and their size."""
        def _tree_files(d: Path) -> tuple[int, int]:
            count = 0
            size = 0
            for p in d.rglob("*"):
                if p.is_file():
                    count += 1
                    try:
                        size += p.stat().st_size
                    except OSError:
                        pass
            return count, size

        out_dir = execute._output_dir()
        root = Path(out_dir) / "http" if out_dir else None
        dry = body is not None and body.dry_run
        if body is not None and body.path:
            rel = body.path.strip().lstrip("/")
            segs = [s for s in rel.split("/") if s not in ("", ".")]
            if len(segs) < 3 or segs[0] != "http" or ".." in segs:
                raise HTTPException(
                    422, "path must be a stream's playlist under the "
                         "http/ tree (http/<stream>/[<subfolders>/]"
                         "<playlist>)")
            target = (root / "/".join(segs[1:])).parent if root else None
            if target is None:
                return {"purged": dry, "files": 0, "size": 0}
            # M22: the manifest's dir sits one or more levels under the
            # per-run/stream dir (http/<rid>/clip/clip.m3u8) — purge the
            # MANIFEST's dir; only the whole-tree wipe (no path) touches
            # root itself.
            if target == root:
                raise HTTPException(
                    422, "path must be a stream's playlist under its "
                         "dir, not the http/ tree itself")
            try:
                target.relative_to(root)
            except ValueError:
                raise HTTPException(
                    422, "path must be a stream's playlist under the "
                         "http/ tree")
            if not target.exists():
                return {"purged": dry, "files": 0, "size": 0}
            # the per-stream purge is a STOP (Dede: the Player's purge
            # stops the stream and the FFmpeg-tab play2 toggle flips
            # back through its run poll). The dry run never blocks — it
            # counts and reports `live` so the modal can warn that the
            # stream is live and will be stopped; the real purge stops
            # the producer first (stop_run blocks until the process
            # group is dead, so the rmtree below races nothing — no
            # playlist unlinked while ffmpeg still writes it) and then
            # deletes. The whole-tree purge (no path) keeps its 409
            # guard — it is not the per-stream stop.
            owners = execute.stream_dir_running_runs(target, root)
            count, size = _tree_files(target)
            if dry:
                return {"purged": False, "files": count, "size": size,
                        "live": bool(owners), "run_ids": owners}
            stopped = [rid for rid in owners
                       if execute.stop_run(rid)]
            shutil.rmtree(target, ignore_errors=True)
            return {"purged": True, "files": count, "size": size,
                    "stopped": stopped}
        if any(r.get("status") == "running" for r in execute.list_runs()):
            raise HTTPException(
                409, "a run is still in progress — stop it before purging "
                     "the stream tree")
        if root is None or not root.exists():
            return {"purged": dry, "files": 0, "size": 0}
        count, size = _tree_files(root)
        if dry:
            return {"purged": False, "files": count, "size": size}
        shutil.rmtree(root, ignore_errors=True)
        return {"purged": True, "files": count, "size": size}

    @app.post("/v1/streams/hls-play")
    def streams_hls_play(body: HlsPlayRequest, request: Request):
        """Files-tab 'hls play' (M17): transcode a video file to a
        single-bitrate HLS stream — H.264 1080p50 at the configured video
        bitrate (Config tab, default 3000 kbps) + AAC-LC 128 k / 48 kHz,
        2 s segments in a rolling 5-segment window — into the per-source
        player-tree dir {output}/http/{BASE}/. The Player tab lists it
        like any other playlist, live while the transcode runs (the run's
        stream_path). A GPU-enabled deployment encodes with h264_nvenc,
        falling back to libx264 with a run note when nvenc is not
        available on the box (a stale gpu.enabled never 500s)."""
        src = execute.volume_file(body.dir, body.name)
        if src is None:
            raise HTTPException(
                404, f"{body.name} not found in the {body.dir} folder")
        if not hls.PLAYABLE_RX.search(body.name):
            raise HTTPException(
                422, f"'{body.name}' is not a playable video — hls play "
                     "needs a video container (ts, mp4, mkv, …)")
        base = src.stem
        playlist = f"http/{base}/{base}.m3u8"
        for rec in execute.list_runs():
            if rec.get("status") == "running" \
                    and rec.get("stream_path") == playlist:
                raise HTTPException(
                    409, "already playing — stop it in the Runs tab first")
        cfg = load_config()
        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(
                503, "the output volume is not configured on this "
                     "deployment")
        bitrate = cfg.hls.video_bitrate_kbps
        notes = [
            f"hls play: video {bitrate} kbps H.264 1080p50, audio "
            "AAC-LC 128k/48kHz, 2 s segments (rolling window 5)"
        ]
        use_gpu = False
        if cfg.gpu.enabled:
            ff = probe_ffmpeg() if ffmpeg_available() else None
            if gpu.gpu_present() and ff is not None \
                    and "h264_nvenc" in ff.encoders:
                use_gpu = True
            else:
                notes.append(
                    "GPU is enabled in the config but h264_nvenc is not "
                    "available on this box — encoded with libx264 instead")
        # wipe the per-source dir (fresh transcode each time; no orphan
        # segments from a stopped run confusing the rolling playlist)
        d = hls.hls_play_dir(out_dir, base)
        shutil.rmtree(d, ignore_errors=True)
        d = hls.hls_play_dir(out_dir, base)
        argv = hls.hls_play_argv(str(src), out_dir, bitrate, use_gpu)
        try:
            run = execute.start_run(
                argv,
                serve_http=True,
                instruction=f"hls play: {body.name}",
                notes=notes,
                stream_path=playlist,
            )
        except PermissionError as e:
            raise HTTPException(503, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        # empty base = python-served (Phase 2): same-origin /http/ URL
        base_url = (cfg.streaming.http_base_url
                    or str(request.base_url).rstrip("/"))
        url = f"{base_url.rstrip('/')}/{playlist}"
        return {
            "run_id": run.id,
            "playlist": playlist,
            "url": url,
            "encoder": "h264_nvenc" if use_gpu else "libx264",
        }

    @app.post("/v1/streams/play2")
    def streams_play2(body: Play2Request, request: Request):
        """FFmpeg-tab 'play2' (M25): a live side-by-side (SOURCE | DERIVED)
        HLS stream — the Input file on the LEFT, the Output file on the
        RIGHT — played in the Player tab. The video pipeline AND the
        encoding are owned by the baked-in bash script
        (/opt/play2/sbs_hls_cpu.sh | sbs_hls_nvidia.sh — the scripts are
        the source of truth: H.264 CBR (the VBIT env — the 'bitrate
        play2 (kbps)' Config-tab field, default 5M) + AAC 128k, an
        event mpegts playlist at $OUT/stream.m3u8 (seg_NNNNN.ts — no
        init segment, the form the Player's shaka plays); tweaking
        titles/overlays/encoding means editing ffmpeg IN THE SCRIPT,
        then rebuilding the image);
        fass only launches it with absolute paths + env (LOOP=1 — the
        script's opt-in that loops both inputs forever, so the demo
        stream keeps running until it is stopped; VBIT/VBUF = the
        play2 bitrate + 2x buffer; GPU=0 for the nvidia variant). Stop = the normal run stop; the FFmpeg-tab toggle
        flips back on its own whenever the run goes terminal.
        GPU variant iff gpu.enabled AND h264_nvenc exists in
        the box's ffmpeg encoders (a stale gpu.enabled never 500s —
        the CPU script runs with a run note). The stream lands in the
        fixed player-tree dir {output}/http/play2/ (wiped + recreated on
        every start), listed by /v1/streams and live while the run
        runs (the run's stream_path). Stop = the normal run stop (the
        bash script's child ffmpeg dies with it — one process group)."""
        src = execute.volume_file("input", body.input)
        if src is None:
            raise HTTPException(
                404, f"{body.input} not found in the input folder")
        der = execute.volume_file("output", body.output)
        if der is None:
            raise HTTPException(
                404, f"{body.output} not found in the output folder")
        if not hls.PLAYABLE_RX.search(body.input):
            raise HTTPException(
                422, f"'{body.input}' is not a playable video — play2 "
                     "needs a video container (ts, mp4, mkv, …)")
        if not hls.PLAYABLE_RX.search(body.output):
            raise HTTPException(
                422, f"'{body.output}' is not a playable video — play2 "
                     "needs a video container (ts, mp4, mkv, …)")
        playlist = "http/play2/stream.m3u8"
        for rec in execute.list_runs():
            if rec.get("status") == "running" \
                    and rec.get("stream_path") == playlist:
                raise HTTPException(
                    409, "already playing — stop it in the Player tab "
                         "first")
        cfg = load_config()
        out_dir = execute._output_dir()
        if not out_dir:
            raise HTTPException(
                503, "the output volume is not configured on this "
                     "deployment")
        # the scripts own the pipeline; fass sets the video bitrate
        # (VBIT — 'bitrate play2 (kbps)' in the Config tab) and the
        # 2x buffer (VBUF) — 5000 = the scripts' 5M reference
        vbit_k = cfg.hls.play2_video_bitrate_kbps
        notes = [
            f"play2: side-by-side ({body.input} | {body.output}) live "
            f"HLS per the play2 script (H.264 {vbit_k}k CBR, AAC-LC "
            f"128k) — the inputs loop forever (LOOP=1); stop it in "
            f"the Player tab"
        ]
        use_gpu = False
        if cfg.gpu.enabled:
            ff = probe_ffmpeg() if ffmpeg_available() else None
            # the nvidia script's pipeline is yadif_cuda+scale_cuda+
            # overlay_cuda+h264_nvenc — a build with the encoder but
            # without the CUDA filters (the Windows fdk build) must NOT
            # pick the nvidia script, it would die on the filtergraph
            _CUDA_F = {"scale_cuda", "overlay_cuda", "yadif_cuda"}
            if gpu.gpu_present() and ff is not None \
                    and "h264_nvenc" in ff.encoders \
                    and _CUDA_F <= ff.filters:
                use_gpu = True
            else:
                notes.append(
                    "GPU is enabled in the config but the nvidia play2 "
                    "pipeline (h264_nvenc + scale_cuda/overlay_cuda/"
                    "yadif_cuda) is not fully available on this box — "
                    "encoded with libx264 (CPU) instead")
        picked = _play2_script(use_gpu)
        if picked is None:
            raise HTTPException(
                503, "the play2 script is not installed on this "
                     "deployment (checked FASS_PLAY2_DIR, /opt/play2, "
                     "fass/play2, tests/double_view)")
        launcher, script = picked
        if use_gpu and launcher == "powershell" and \
                Path(script).name == "sbs_hls_cpu.ps1":
            # native Windows whose tree predates the nvidia .ps1 twin:
            # the GPU pipeline is picked but only the CPU twin is
            # installed — run it, honestly reported
            use_gpu = False
            notes.append(
                "GPU is enabled but this installation has no native GPU "
                "play2 twin (sbs_hls_nvidia.ps1) — the Windows CPU twin "
                "(sbs_hls_cpu.ps1) encoded with libx264 instead")
        # wipe the fixed dir (fresh playlist each start; no orphan
        # segments from a stopped run left in the event list)
        d = Path(out_dir) / "http" / "play2"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
        # LOOP=1 = the script's opt-in: both inputs loop forever (the
        # demo stream must keep running until stopped — a one-pass
        # stream dies mid-demo, 2026-11-15)
        env = {"LOOP": "1",
               "VBIT": f"{vbit_k}k",
               "VBUF": f"{2 * vbit_k}k"} \
            | ({"GPU": "0"} if use_gpu else {})
        if os.name == "nt":
            # drawtext needs a fontfile; the scripts' Linux default
            # (/usr/share/fonts/.../DejaVuSansMono.ttf) does not exist
            # on Windows. The scripts quote the value
            # (fontfile='${FONT}') and fass escapes the drive-letter
            # colon — quoted + escaped is the form the filtergraph
            # parser accepts (C\:/Windows/Fonts/...).
            for _f in ("C:/Windows/Fonts/DejaVuSansMono.ttf",
                       "C:/Windows/Fonts/arial.ttf"):
                if Path(_f).is_file():
                    # the drive-letter colon is escaped (C\:/...) — the
                    # scripts quote the value (fontfile='${FONT}'); the
                    # quoted+escaped form is what ffmpeg's filtergraph
                    # parser accepts on Windows (verified 2026-11-25)
                    env["FONT"] = _f.replace(":", "\\:")
                    break
        if launcher == "powershell":
            argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", script, str(src), str(der), str(d)]
        else:
            argv = ["bash", script, str(src), str(der), str(d)]
        try:
            run = execute.start_script_run(
                argv, env=env,
                instruction=f"play2: {body.input} | {body.output}",
                notes=notes,
                stream_path=playlist,
            )
        except PermissionError as e:
            raise HTTPException(503, str(e))
        # empty base = python-served (Phase 2): same-origin /http/ URL
        base_url = (cfg.streaming.http_base_url
                    or str(request.base_url).rstrip("/"))
        url = f"{base_url.rstrip('/')}/{playlist}"
        return {
            "run_id": run.id,
            "playlist": playlist,
            "url": url,
            "encoder": "h264_nvenc" if use_gpu else "libx264",
        }

    @app.get("/v1/files/inspect")
    def files_inspect(dir: str = "input", file: str = "", tool: str = "ffprobe"):
        """Media info for one file of a volume, through the tool the Files
        tab's menu names: ffprobe (the image ships it, the same JSON the
        planner reads) or the mediainfo binary (JSON output; a deployment
        without it answers 503, like the ffprobe case)."""
        if dir not in ("input", "output"):
            raise HTTPException(400, "dir must be 'input' or 'output'")
        if tool not in ("ffprobe", "mediainfo"):
            raise HTTPException(400, "tool must be 'ffprobe' or 'mediainfo'")
        # M22: an http set's manifest row is a subpath (clip/clip.m3u8) —
        # the safe-subpath guard, not the bare-name one.
        name = _volume_name(file)
        path = execute.volume_file(dir, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {dir} folder")
        if tool == "mediainfo":
            if shutil.which("mediainfo") is None:
                raise HTTPException(
                    503, "mediainfo is not installed on this deployment")
            cmd, timeout = ["mediainfo", "--Output=JSON", str(path)], 30
        else:
            if not ffprobe_available():
                raise HTTPException(
                    503, "ffprobe is not installed on this deployment")
            cmd, timeout = (
                [ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                 "-show_format", "-show_streams", str(path)],
                120)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True,
                                  timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise HTTPException(502, f"{tool} failed: {e}")
        if proc.returncode != 0:
            raise HTTPException(502, f"{tool} failed: {proc.stderr[-500:]}")
        try:
            return {"tool": tool, "json": json.loads(proc.stdout)}
        except json.JSONDecodeError:
            raise HTTPException(
                502, f"{tool} output was not JSON: {proc.stdout[-500:]}")

    def _jpeg_dims(data: bytes) -> tuple[int, int] | None:
        """Width/height straight out of the JPEG's own SOF marker — the
        fallback when ffprobe cannot read the frame."""
        if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
            return None
        n, i = len(data), 2
        while i < n - 1:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0x01, 0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            if i + 4 > n:
                return None
            seg = int.from_bytes(data[i + 2:i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if i + 9 > n:
                    return None
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return (w, h) if w and h else None
            i += 2 + max(seg, 2)
        return None

    def _frame_size(data: bytes, path: Path) -> tuple[int, int] | None:
        """The written frame's real dimensions: ffprobe on the JPEG, falling
        back to its SOF marker (scale=-2:360 guarantees an even width)."""
        if ffprobe_available():
            try:
                proc = subprocess.run(
                    [ffprobe_bin(), "-v", "quiet", "-print_format", "json",
                     "-show_streams", str(path)],
                    capture_output=True, text=True, timeout=30, check=False)
                if proc.returncode == 0:
                    for s in json.loads(proc.stdout).get("streams", []):
                        if (s.get("codec_type") == "video"
                                and s.get("width") and s.get("height")):
                            return int(s["width"]), int(s["height"])
            except (OSError, subprocess.TimeoutExpired, ValueError):
                pass
        return _jpeg_dims(data)

    @app.post("/v1/files/frame")
    def files_frame(body: FrameRequest):
        """The file's first frame as a JPEG 360 px high (even width from the
        aspect: scale=-2:360), base64-encoded for the popup.

        Fail-open like the rest of the info layer: a file with no video
        stream, a failing ffmpeg and a timeout all answer 200 with
        ``ok=false`` and ffmpeg's own message tail — the popup shows it as a
        line, the tab never breaks. M22: an http set's manifest row is a
        subpath (clip/clip.m3u8) — the safe-subpath guard."""
        name = _volume_name(body.file)
        path = execute.volume_file(body.dir, name)
        if path is None:
            raise HTTPException(404, f"{name} not found in the {body.dir} folder")
        if not ffmpeg_available():
            return {"ok": False,
                    "error": "ffmpeg is not installed on this deployment"}
        with tempfile.TemporaryDirectory(prefix="fass-frame-") as td:
            out = Path(td) / "frame.jpg"
            cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y",
                   "-i", str(path), "-frames:v", "1",
                   "-vf", "scale=-2:360", str(out)]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=60, check=False)
            except (OSError, subprocess.TimeoutExpired) as e:
                return {"ok": False, "error": f"ffmpeg failed: {e}"}
            if proc.returncode != 0 or not out.is_file():
                tail = (proc.stderr or "").strip()[-500:]
                return {"ok": False,
                        "error": tail
                        or f"ffmpeg produced no frame (exit {proc.returncode})"}
            data = out.read_bytes()
            size = _frame_size(data, out)
        if size is None:
            return {"ok": False,
                    "error": "could not read the frame's dimensions"}
        return {"ok": True, "width": size[0], "height": size[1],
                "jpeg_b64": base64.b64encode(data).decode()}

    @app.get("/v1/logs")
    def list_logs():
        """The run logs on this deployment: the runs dir (kind 'run') and
        the verbose logs in {output}/log (kind 'verbose'), newest first.
        The Info/Log tab's <select> lists them all (no pagination — the
        paginated, iframe list is the Runs tab's run list)."""
        return {"logs": execute.list_logs()}

    @app.get("/v1/logs/orphaned")
    def orphaned_logs():
        """Logs whose source files are gone — the purge candidates the
        Info/Log tab's confirm modal lists. 'total' is the log count on
        this deployment (the UI does nothing when there are no logs)."""
        return {"orphaned": execute.find_orphaned_logs(),
                "total": len(execute.list_logs())}

    @app.post("/v1/logs/purge")
    def purge_logs():
        """Delete every orphaned log (its run's source files are gone).
        Returns the deleted names; the run records are kept."""
        return execute.purge_orphaned_logs()

    @app.get("/v1/logs/{name}", response_class=PlainTextResponse)
    def get_log(name: str):
        """One log file by basename (runs dir or {output}/log). Serving
        applies the fixed display cap (serve_log): a log over 10000 lines
        is served as its last 1000 with a banner; the on-disk file always
        keeps the full output."""
        path = execute.log_path_for(name)
        if path is None:
            raise HTTPException(404, "log not found")
        return execute.serve_log(path)

    @app.get("/v1/prompts")
    def list_prompts():
        """The last 1000 instructions the model accepted (status 'ready'),
        newest first — the 'prompts' view of the Info/Log tab. Clicking one
        in the UI fills the FFmpeg tab's Instruction field."""
        log = app.state.prompt_log
        with log["lock"]:
            items = list(reversed(log["items"]))
        return {"prompts": items}

    @app.get("/media/output/{filename}")
    def media_output(filename: str):
        path = execute.output_file(filename)
        if path is None:
            raise HTTPException(404, "file not found in the /output volume")
        return FileResponse(path, filename=path.name)

    @app.get("/media/run/{run_id}/output")
    def run_output(run_id: str):
        """The run's output file, whichever volume it landed in — /output,
        or the input folder for a chained processing ('/input/<name>')."""
        path = execute.run_output_file(run_id)
        if path is None:
            raise HTTPException(404, "output file not found for this run")
        return FileResponse(path, filename=path.name)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return UI_HTML

    # M13.7: the Player tab's vendored player library. A FIXED allowlist
    # — the deployment stays a self-contained page (no CDN, no directory
    # browsing); any other name, or one with a path separator, is a 404.
    # The file itself lives in fass/static/ (pinned release; see
    # fass/static/VENDORED.md + SHA256SUMS).
    _STATIC_ALLOWLIST = {
        "shaka-player.compiled.js": "shaka-player@5.3.2 (global shaka; HLS + DASH)",
        "plotly.min.js": "plotly.js 3.0.1 (global Plotly; the VMAF chart iframe)",
    }

    @app.get("/ffmpeg_full.html")
    def ffmpeg_full_doc():
        """The full `ffmpeg -h full` of the build this container runs —
        the RAG tab's "ffmpeg options" link. Served from the package's
        static dir (generated per base image by scripts/gen_ffmpeg_doc.sh
        and bundled in the wheel — Dede's rule: regenerated on every new
        ffmpeg docker). Public like /static: page content, not the
        control API."""
        p = Path(__file__).resolve().parent / "static" / "ffmpeg_full.html"
        if not p.is_file():
            raise HTTPException(
                404, "this build carries no ffmpeg option reference "
                     "(regenerate it with scripts/gen_ffmpeg_doc.sh)")
        return FileResponse(p, media_type="text/html",
                            headers={"Cache-Control": "public, max-age=300"})

    @app.get("/static/{name}")
    def static(name: str):
        if name not in _STATIC_ALLOWLIST or "/" in name:
            raise HTTPException(404, "unknown static asset")
        p = Path(__file__).resolve().parent / "static" / name
        return FileResponse(
            p, media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    return app


app = create_app()
