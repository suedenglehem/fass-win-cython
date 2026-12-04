# fass Web UI — every tab, field, button and popup

Part of the fass docs: [README.md](../README.md) (install, deployment, CLI) ·
[API.md](API.md) (every REST endpoint the tabs call).

`fass serve` (or the docker image) puts a single-page web UI at the
service's root — seven tabs, plus a footer (ffmpeg build, fass version,
[GitHub issues](https://github.com/suedenglehem/fass/issues), and an
"if you're still clueless" video). The page is one self-contained HTML
file with no CDN dependencies (shaka-player is bundled locally for the
Player tab), so it works on a networked box as well as an isolated one.

## FFmpeg tab — generate

The workhorse: a natural-language request in, a validated command out.

- **Instruction** — the free-text request. When it reads like a quality
  comparison ("compare … with psnr/ssim/vmaf", "how much quality loss
  against …"), the other fields switch meaning: **Input** becomes the
  *reference*, **Output** the *distorted* clip — nothing is written, the
  score lands in the run log ([Quality comparison](../README.md#quality-comparison-vmaf--psnr--ssim)).
- **Input video** — a file from the input folder, or a stream URL. The
  field accepts several `-i file` tokens typed straight in: the first is
  the main input, the rest become extra inputs (auto-typed from their
  probes).
  - **`/input` and `/output` conventions** — how a name finds its file:
    a *bare* name (no `/`) resolves to the **input volume**
    (`$FASS_INPUT_DIR`, `/input` inside the container); when it is not
    there but exists in the **output volume**, it resolves there — the
    [comparison](../README.md#quality-comparison-vmaf--psnr--ssim) convention, a
    previous run's result (the distorted clip lives in `/output`). A
    relative name containing `/` is a *subfolder of the field's own
    volume* — `output/filename` typed here means
    `/input/output/filename` — tried against the input volume first,
    then the output volume (chained transcodes). An *absolute*
    `/input/<name>` or `/output/<name>` names a previous run's result
    by full path: accepted when the file exists, and remapped to the
    real volume when `FASS_INPUT_DIR` / `FASS_OUTPUT_DIR` point
    elsewhere than the literal `/input` / `/output`. Stream URLs and
    source specs pass through untouched, and the run log records every
    resolution as a note.
- **Output** — optional; a filename, or a stream URL to send to
  (`rtmp://`, `rtsp://`, `srt://`, `udp://`, …). The filename's
  **extension picks the output container** (`.mp4`, `.mkv`, `.ts`, …)
  when the instruction names none — an explicit container word in the
  instruction still wins, and a name that contradicts it (a `.mp4` name
  with "make it mkv") is an error. An **elementary-stream** name writes
  a raw dump: `.yuv` / `.rawvideo` / `.raw` → `-f rawvideo` (decoded
  frames, `yuv420p` on CPU; on a GPU deployment the decode runs on the
  card — `-hwaccel cuda -hwaccel_output_format cuda` +
  `hwdownload,format=nv12`), `.h264` / `.264` → `-f h264` (Annex-B),
  `.h265` / `.265` / `.hevc` → `-f hevc` (Annex-B — ffmpeg's raw HEVC
  muxer is named "hevc"). `.av1` is refused: no AV1 elementary-stream
  muxer exists in the build (its "av1" format is demux-only) — name a
  `.mkv`, `.mp4` or `.webm` and pick the av1 codec instead. The `?`
  tip — **`/input` and `/output` conventions** (mirroring the Input
  field): a bare name lands in the **output volume** (`$FASS_OUTPUT_DIR`,
  `/output` inside the container); a relative name containing `/` is a
  *subfolder of the output volume* — `input/filename` means
  `/output/input/filename`, created at run time (no existence check);
  the absolute `/input/<file>` is the one cross-volume destination — it
  writes into the **input** folder for chained processings, and the
  next command picks the file up by bare name (inside the container the
  path is literal; elsewhere it is remapped to `$FASS_INPUT_DIR`).
  Stream URLs (`rtmp://`, …) are never resolved, and `-` is the
  null-muxer diagnostic output (the run log notes it).
- **Watermark image** — a logo file; further logos go in as extra image
  inputs. The field **refuses anything that is not an image** (`.png`
  `.jpg` `.jpeg` `.webp` `.gif` `.bmp`): a video/audio name typed or
  pasted in is cleared out with the refusal shown under the field, and
  the server answers the same way for API clients.
- **Adapter** — `auto` (the LLM only when a provider is configured and
  reachable — a configured-but-unreachable LLM falls back to the rules
  with a warning, never a dead end; an explicit `llm` with the LLM down
  is an error), `rules`, or `llm`.
- **Additional inputs** — one row per extra input: a file (or stream
  URL), a kind selector (`auto` / `video` / `audio` / `image` /
  `source`), and a remove button; **"+ add input"** appends the next
  `in1`, `in2`, … row.
- **Options** — *preflight* (validate the generated command against the
  **local FFmpeg build**, with an optional 1-second test run — see
  [Preflight](#preflight)), *verbose log* (`-loglevel verbose`;
  the log lands in the output folder's `log/`), and *serve over http*
  (write the output into the http sidecar tree so the **Player** tab can
  play it — HLS / DASH, m3u8 / mpd). *preflight* and *verbose log* are
  **checked by default** — a fresh install's first run goes out with
  both on — and are **recorded in the run record** when the run starts
  and **restored from the newest run at page boot**: from the second run
  on, the pane shows the state the last run went out with (server-side,
  so the state is the same on every client). **Clear** does not touch
  them.
- **Generate** — runs the pipeline; the result pane renders per status:
  - **ready** (green) — an editable **Command** textarea with a copy
    button, the **argument array** (shell-safe JSON), **What it does**,
    **RAG evidence** (evidence-status and corpus badges, chunk links,
    warnings), **Defaults applied**, **Warnings**, and **Validation**
    (level + each check ok/FAIL). When execution is enabled on this
    deployment (`FASS_ALLOW_EXECUTE`), a **▶ Run now** button starts the
    command server-side — the textarea's *current* text is shlex-split
    and re-validated, so a hand edit is checked, not trusted — and jumps
    to the **Runs** tab. Otherwise the button is replaced by a note:
    copy the command and run it yourself.
  - **needs_clarification** (amber) — a "Please clarify" list; adjust
    the instruction and generate again.
  - **unsupported** (red) — "Not supported in the MVP", an optional
    **Second try (direct LLM)** section, and a "Supported instead" hint.
  - **error** (red) — the error list.
- **Save** — freezes the last *ready* generation as a preset (re-openable
  from Info / Log → Presets).
- **play2** — a live side-by-side comparison: the **Input** file on the
  left, the **Output** file on the right, encoded in real time and
  played in the **Player** tab
  ([play2](#play2--live-side-by-side-sbs-hls)). Enabled with bare
  filenames in both fields (the vmaf gate); while the stream runs
  the button is **Stop** (danger) and stops the run.
- **Enter** — expert path, skips the NLU: prefills an editable
  `ffmpeg -i … -o …` skeleton from the input/output fields; **Generate**
  then validates it as a raw command.
- **Mediainfo** — ffprobe + mediainfo for the input (needs an input and
  an *empty* instruction); the result opens in Info / Log.
- **Batch mode** — a `*` in **Input video** turns Generate into a batch
  over every input file matching the pattern. The CLI equivalent is
  `--batch` ([CLI](../README.md#cli)).
  - **Input pattern** — fnmatch over bare filenames, case-sensitive
    (`*` is any run, so `*.ts` is every `.ts`). Local and remote input
    volumes both match; the pattern must be a bare name — no `/` (the
    input folder is flat, matched top level only).
  - **Output template** — `prefix*postfix`: exactly **one** `*`, and
    neither part may contain `/` (`.` is allowed, so
    `trancoded*.mov` is a valid template).
    - `*` → the input name **with its last extension cut**
      (`trancoded*.mov` over `clip.mkv` → `trancodedclip.mov`; a file
      with no extension is used as-is)
    - `@` (optional, in the prefix, the postfix, or both) → the
      input's **own extension, no dot** — so a pattern that spans
      extensions gets distinct outputs: `*_ttf_@.ts` over `titan*`
      (`titan.mp4` + `titan.ts`) → `titan_ttf_mp4.ts` and
      `titan_ttf_ts.ts`. Both tokens are inserted *verbatim*, so an
      `@` or `*` in a real filename is never mistaken for a token
      (a file with no extension makes `@` expand to nothing)
  - **Rejections** — `*` alone (prefix+postfix empty: the output would
    equal the input), and any template that expands to a matched
    input's own name (e.g. `*@`) — that would overwrite the input in
    place.
  - **Flow** — **Generate** builds the command for the *first* matched
    file first; only if it comes back ready does the confirmation modal
    appear — that generated command and the match *count* (the file
    list is never shown; it can be huge). Confirming runs the batch
    **directly**, with no second click; cancelling leaves the first
    file's command in the pane as a plain single file. The batch then
    runs every matched file **one by one** as a full fass run — each
    gets its own Runs-tab row and log, and, with a remote output volume
    mapped (Config tab), its upload there. The batch **stops at the
    first file that does not end `success`** (the stop is shown in the
    Runs tab). While the batch is armed, **Run now** re-runs it in
    order. **Clear**, the ✕ on the batch banner, or a fresh
    single-file generation disarms the batch; *Enter* and *Mediainfo*
    are disabled while a pattern stands in the Input field.
- **Clear** — clears only the **generated** part: the command card with
  all its messages (WHAT IT DOES, defaults, warnings, validation), the
  batch banner, and the preset-save state. The Instruction, Input /
  Output, watermark, adapter, extra inputs and option checkboxes keep
  their values — a second try of generation runs with the same files.

## Preflight

The **Validation** section of a ready result shows a *level* plus one
row per check (ok / FAIL):

- **`static`** — the default. The plan is validated against fass's own
  registry: every codec, container, operation, and filter in the
  command exists in the supported set. The gate also refuses plans that
  would **never stop**: an endlessly looped input (`-stream_loop -1`, or
  an image-style `-loop` with any nonzero value) that nothing bounds —
  no output `-t` / `-frames:v`, no `-t` in the looped input's own
  region, no `-shortest` or in-graph bound (`overlay …:shortest=1`,
  `amix …:duration=first`) with an input that can actually reach EOF —
  since such a run would encode forever and fill the output volume.
- **`preflight`** — the plan was additionally checked against the
  **FFmpeg binary that is actually installed** on this deployment.
  Availability is build-specific — the same `-c libx264` or `-f webm`
  works in one build and not in another — so it is probed, never
  assumed. The build check runs automatically whenever the input file
  was probed (and a local ffmpeg exists), and always when the
  *preflight* option is checked. It reports:
  - **the build** — ffmpeg present, and its version;
  - **every encoder** the command will use — the video encoder (the
    NVENC coder for a GPU plan, the Quick Sync coder for a QSV plan;
    `-c copy` and raw dumps have no encoder to check), the audio
    encoder (no-audio containers like GIF have none — the plan
    emitted `-an`), and a soft-subtitle encoder when the container
    carries one;
  - **every filter** the command uses;
  - **the output muxer** — probed from the build's `-muxers` list;
  - **subtitle dumps** — that the input actually has a subtitle stream
    to dump.

With the *preflight* option checked, fass goes one step further and
executes a **1-second test run**: the generated command against the
local build with its output replaced by `-t 1 -f null -` (multi-pass
plans test the first pass; timeout 120 s). The test run is
**informative, never blocking** — a rejected command still comes back
*ready*; the verdict appears as a check row plus a warning ("preflight
test run (informative): …"), and the user who runs the command gets
the full error log. The CLI equivalent is `--preflight`
([CLI](../README.md#cli)); the API field is `preflight: true`
([API.md](API.md)), and `GET /v1/env` lists exactly what the check
inspects.

## Files tab — the volumes

Input and output panes side by side (name / size / date, newest first),
each with the file count, the host folder the volume is mapped from, and
free / total disk. **Right-click a row**
for the context menu:

- **as input** (input pane) — copies the filename into the FFmpeg tab's
  Input field;
- **to input** (output pane) — copies the file into the input volume
  (the output original is kept) so it can become an input;
- **clipboard** (both panes) — copies the bare filename to the
  clipboard — paste it into the Info / Log tab's *File* field or
  anywhere else;
- **ffprobe** / **mediainfo** — opens the metadata in Info / Log;
- **tsanalyze** — TS containers only (`.ts` / `.mpg` / `.mpeg` / `.ps`);
  jumps to Info / Log and runs;
- **1st frame** — decodes the first frame to a JPEG (with dimensions) in
  a modal (Escape closes);
- **hls play** (both panes; video containers only — `.ts`, `.mp4`,
  `.mkv`, …) — starts an encode run straight into the **Player** tab:
  one video + one audio bitrate HLS (H.264 1080p50 CBR, AAC-LC
  128 k/48 kHz, 2 s segments, rolling window 5), written to
  `http/<name>/` with the playlist named after the source; `h264_nvenc`
  when the GPU is enabled, `libx264` otherwise. The video bitrate
  (default 3 000 kbps, 50–50 000) is the **hls** field in the Config
  tab. While the run is in flight the stream shows **live**; re-playing
  the finished stream from the Player tab re-encodes it;
- **vca** (both panes; video containers only) — Video Complexity
  Analysis: jumps to Info / Log and runs the fork's per-frame
  complexity filter there, charting the result like **Bitrate** does
  (see the Info / Log tab and **VCA** in the Config tab).

## Runs tab — executed commands

The executed-command table (id, started, status, exit, command, output,
actions). On the header line, at the right margin: a **search field**
(filters the *command* column by keyword — case-insensitive, server-side
— mostly by input or output file name, but anything in the command
works; 250 ms debounce, and the 2.5 s auto-refresh keeps the filter in
place), a small **clear** button (removes the filter and shows the whole
list), and **↻ refresh**:

- status badges — **success** (green — with the total run time,
  `finished − started` wall clock, right under the word), **running**
  (amber; the table polls every 2.5 s while a run is in flight),
  **failed** (red); one exception: a **stopped** play2 live job (the
  Player-tab side-by-side stream) is not an error — it renders in
  **blue** (light violet in the kitty theme); every other stopped run
  stays red;
- **output** — a link: http-served runs go to the **Player** tab,
  ordinary runs to the raw file;
- **log** — the run's log inline; **stop** — kills a running command.

## Player tab — play http-served output

Runs with *serve over http* land here as HLS / DASH playlists:

- **streams** table — playlist, kind, state (**live** / **vod**
  badges), size, modified, and a **play** row action; **↻ refresh**
  re-lists, and the list auto-polls while the tab is open, so a live
  stream keeps appearing as it is written;
- **play2** — the FFmpeg tab's play2 stream appears here at the fixed
  playlist `http/play2/stream.m3u8`, **live** while its run runs;
  stopping it here flips the FFmpeg tab's toggle back to play2
  ([play2](#play2--live-side-by-side-sbs-hls));
- playback uses the bundled **shaka-player** (v5.3.2, served from the
  app's own `/static/` — the page has no CDN dependencies): it plays
  both HLS and DASH from the `http/` tree, with a status line
  ("playing HLS (shaka-player) — …", or the fatal error). The play
  button doubles as stop (the player is destroyed before a re-load), and
  a browser without the media APIs shaka needs (MSE) gets a note
  instead of a dead player. A live playlist appears in the table the
  moment the muxer opens it — the UI waits for the first segment line
  before loading (a segment-less playlist fails with Shaka error
  1002), so the play2 stream auto-plays as soon as its first segment
  lands;
- **Purge stream tree** (danger, confirmed) — deletes everything under
  the output volume's `http/` tree.

## play2 — live side-by-side (SBS) HLS

The FFmpeg tab's **play2** button (next to **vmaf**) is a live
visual comparison: the current **Input** file on the **left** (the
source) and the current **Output** file on the **right** (the derived /
transcoded clip), encoded in real time and played in the **Player**
tab. Use it to eyeball a transcode against the original — desyncs,
banding, deinterlace artifacts — while it is still happening.

- **What you see** — two equal tiles (the bigger input's aspect),
  each inside a 1 px frame (**input** = green, **output** = blue), a
  20 px gap between the frames, an `input` / `output` label under each
  tile, and the play position in seconds in the bottom bar (`12.34
  s`) — all on a black 1920x1080 @ 60 canvas. Each clip is normalized
  first: deinterlace (interlaced frames only), constant 60 fps, scaled
  to the tile size, yuv420p — a drift between the two halves is
  visible immediately.
- **Encoding** — H.264 1920x1080 at 60 fps, GOP 20, CBR at the
  **bitrate play2 (kbps)** Config-tab field (default 5 000 = the 5M
  reference; the buffer is auto 2×) + AAC-LC 128 k/48 kHz, 2 s
  MPEG-TS segments in an **event** playlist (every segment is kept, so
  the Player can rewind through the whole comparison). A GPU
  deployment takes the GPU path only when the FULL nvidia pipeline is
  available (`gpu.enabled` + `h264_nvenc` + the CUDA filters
  `yadif_cuda`/`scale_cuda`/`overlay_cuda` — an encoder alone is not
  enough); anything else takes the CPU path — `bwdif` + `libx264` —
  and the run notes it. Native Windows takes the GPU path when its
  bundled ffmpeg carries the CUDA filters (the `fdk-cuda75-ptx` build
  does, since 2026-11-26 — the endpoint probes the very ffmpeg on PATH
  the .ps1 twins invoke, so pick and run can never diverge); an older
  or foreign build falls back to the CPU twin with an honest note.
  Audio is the source clip's (the
  left one).
- **The scripts own the presentation** — the pipeline and the encoding
  are scripts, not code: two bash scripts baked into the image
  (`/opt/play2/sbs_hls_cpu.sh`, `/opt/play2/sbs_hls_nvidia.sh`) plus
  **PowerShell twins for native Windows** (`sbs_hls_cpu.ps1`,
  `sbs_hls_nvidia.ps1` — the GPU one is a full CUDA filtergraph:
  `hwupload_cuda` + `yadif_cuda` + `scale_cuda` + two `overlay_cuda` +
  `h264_nvenc`), because bash cannot be assumed there (a user's box may
  have no Git,
  and the WSL `bash` in System32 runs scripts in a Linux that never
  sees `H:\`). fass picks launcher + script per platform and only
  hands them absolute paths and env (`LOOP=1`, plus `VBIT` / `VBUF`
  from the bitrate field). Tweak titles, overlays or the encode by
  editing the scripts in `tests/double_view/` (the .ps1 must keep the
  .sh's pixel math and env contract) and rebuilding the image — fass
  never rewrites the pipeline.
- **It runs until stopped** — fass passes `LOOP=1` (`-stream_loop -1`
  on both inputs), so the comparison loops forever instead of dying
  after one pass; it is a live stream, not a file to finish.
- **The button tracks the real run** — play2 ↔ **Stop** (danger): a
  1.5 s poll of the run record flips the label back on its own
  whenever the run goes terminal, no matter where the stop came from —
  the button, the Player tab's stop, the Runs tab, a crash, or the run
  record vanishing. Re-entering the FFmpeg tab re-syncs it.
- **Where it lands** — a fixed stream tree `{output}/http/play2/`
  (wiped and recreated on every start), playlist
  `http/play2/stream.m3u8`, listed by `GET /v1/streams` and **live**
  in the Player tab's streams table while the run runs. On start the
  UI jumps to the Player tab and auto-plays once the first playlist
  lands.
- **Stop** — the ordinary run stop: the script and its child ffmpeg
  share one process group (POSIX) / process tree (Windows), so
  stopping the run kills both.
- **Gates** — bare filenames in BOTH fields (the vmaf gate); 404 a
  file missing from its volume, 422 a non-video name, 409 a second
  play2 while one already plays, 503 with execution disabled or the
  script missing from the deployment.

The API is `POST /v1/streams/play2` (bare names, like `/v1/vmaf`):

```bash
curl -s http://127.0.0.1:8000/v1/streams/play2 \
  -H 'content-type: application/json' -d '{
    "input": "10_input1.ts",
    "output": "trans_720p.ts"
  }'
# → {"run_id": "…", "playlist": "http/play2/stream.m3u8",
#    "url": "http://127.0.0.1:3011/http/play2/stream.m3u8",
#    "encoder": "h264_nvenc"}
```

Stop it with the ordinary `POST /v1/runs/{run_id}/stop`.

## Bitrate tab — the true rate profile of one file

This tab has outgrown a chapter: its full explanation — the settings line,
linear/log scaling and the typed axis window, **From (s)**, what exactly is
measured, and the **vmaf** / **vca** overlays with their ledger rules —
lives on its own page → **[BITRATE.md](BITRATE.md)**.

## Info / Log tab — four views

A radio switch picks the view:

- **Media info** — Look in (input / output) + a bare filename:
  **Show media info** (ffprobe JSON), **TSAnalyze** (TS containers),
  **Bitrate** (the vviz bitrate chart in a sandboxed iframe; non-mp4
  inputs are remuxed to mp4 first) and **VCA** (per-frame complexity —
  E/h charts of the file in a sandboxed iframe, fed by a job with a
  live progress bar and **Cancel**; also reached by the Files tab's
  right-click **vca**).
- **Run log** — pick a log from the server's list and **Show log**;
  logs longer than 10 000 lines show their last 1 000.
  **purge orphaned logs** (right of the row) deletes the logs whose
  source files are gone — every local `-i` input of the run missing, or
  the run record itself gone (lavfi/URL sources never count as
  orphaned); a confirm modal lists each candidate and its missing
  sources before anything is deleted, and the run records survive.
  Does nothing when the deployment has no logs.
- **Prompts** — the last 1 000 accepted instructions, latest first;
  click one to load it back into the FFmpeg tab's Instruction field.
- **Presets** — saved generations: one JSON file each, named by the md5
  of instruction + inputs + ffmpeg command (re-saving the same
  generation overwrites its file). Pick one, preview it, and **Load into
  the FFmpeg tab** restores the whole form plus the stored command.

## RAG tab — ask the documentation service

A direct query box for the retrieval service that backs the **RAG
evidence** on ready results. **Query** returns the matched chunks:
corpus, corpus-match and evidence-status badges, retrieval time,
warnings, and one card per chunk — title (linking into the pinned
manual), component type·name, option-name badges, score, and the chunk
text. The Config tab shows the service's status; a down service degrades
generation (fail-open), it never breaks it. Under the **llm** toggle:
**rag help** — opens the full `ffmpeg -h full` of the build this fass
runs on **in a new browser tab**: one searchable page with every
option of every encoder, decoder, filter, muxer and demuxer it
supports. It ships inside the image (`GET /ffmpeg_full.html`,
generated by `scripts/gen_ffmpeg_doc.sh` — re-run and committed
whenever fass moves to a new ffmpeg docker).

## Config tab — deployment settings

Sections, top to bottom:

- **Volumes — host folders ↔ container** — the host folders behind
  `/input`, `/output`, `/log`, `/scores`, each with an optional
  **remote mapping** (FTP / SFTP / SCP / S3 bucket —
  `ftplib`, paramiko, boto3; install the `[storage]` extra). At the
  right end of this header line is the **show more** ticker
  (persists per browser): while it is off, the tab's **advanced
  options** stay hidden — tick it on and they appear. The advanced
  options it gates are: the **remote mappings** below, the **min free
  disk space** and **output overwrite (`-y`)** rows, the LLM provider's
  **thinking modes**, and the whole **Streaming — port mappings**,
  **Shaka player**, **GPU (NVIDIA)**, **VCA**, **API key** and **DB,
  settings and runs** sections. The
  mapping's role per volume:
  - **input** — a file missing locally is *downloaded from the remote
    before use*;
  - **output** — the result file, the verbose log and the run's `http/`
    subtree are *uploaded after a successful run*;
  - **log** — the run log + run record are *uploaded after every run*.

  Per mapping: type, host (S3: blank = real AWS), port (blank = default
  21/22/443), user (S3: access key id), password / secret, private key
  (SCP: paste the SSH *private* key — the server holds the public one;
  a password works as fallback), path or prefix, bucket, region, an
  *https* checkbox (http for an on-host MinIO / LocalStack), a *uuid
  naming* checkbox (S3 objects keyed by UUID, the real basename in
  object metadata), and a **test (unsaved values)** button. Under
  docker, on-host services are reached as `host.docker.internal`;
  sftp/scp host keys are not pinned (dev-tool convention). Below the
  volume rows: **min free disk space for output (GB)** (default 2,
  0 = no warning) — the UI polls the /output volume's free space every
  30 s; when it drops below the value a warning pops up and a banner
  stays in the tab ("⚠ /output low: X.XX GB free (min Y GB)"). The same
  banner also reports the LLM being down (it pings the endpoint every
  20 s). Below that: **output file already exists → overwrite it**
  (default off) — ticked, fass adds `-y` to a command that is missing
  it; off, an existing output file keeps the standard "output file
  already exists" warning.
- **LLM provider** — `anthropic` or any OpenAI-compatible endpoint
  (strata, vLLM, …): scheme (http for local servers, https for TLS
  end-user APIs — OpenAI, DeepSeek, …), host, port (https: blank = 443),
  api key (optional for the openai provider), model, timeout (1–300 s,
  default 90), and **thinking mode** — two independent tickers
  (an advanced option — visible with **show more** on;
  openai provider — Qwen3 / strata / vLLM): **ffmpeg cmd** (command
  generation + validation) and **rag** (the LLM answer on the RAG tab).
  Both **off by default** — for the structured output the reasoning
  trace is pure overhead (and can exhaust max_tokens); endpoints that
  reject the chat-template kwarg fall back to a plain request
  automatically. Setting or switching the model runs a capability
  probe: a model without thinking gets both tickers permanently
  disabled (until the model is switched again); undetected leaves them
  enabled. **Test LLM (unsaved values)** reports "ok — model X answered
  in Ns: '…" and re-runs the probe; an empty LLM block answers
  with a blue popup (host, model and a port are needed) and leaves nothing
  written next to the button.
- **Streaming — port mappings (host port ↔ container port)** (a
  **docker-only** section — an advanced option, visible with **show
  more** on, and **absent entirely on standalone deployments**: there is
  no container to forward through and the host rewrite is a no-op; user
  2026-11-26: "standalone doesn't use it") — the
  host-address rewrite for stream URLs: *the host in a URL → the docker
  host* (udp/rtp inputs bind 0.0.0.0 inside the container), the host
  address (docker bridge gateway, default 172.17.0.1), and per-port
  rows (label, container port, host port, proto) with
  **"+ add port mapping"**. Right of the section title: a **multicast**
  indicator — green **multicast enabled** / red **multicast disabled**
  — the startup check (once per process, cached; also in `GET /v1/env`
  and the container log) of whether any container interface carries
  the MULTICAST flag (`ip link show` over every interface). It tells
  you the *kernel side* is multicast-capable — the prerequisite for
  receiving a multicast group source (`udp://239.x.x.x:port`) at all.
  Linux sets the flag by default, so it stays green in bridge mode too;
  what makes the host's groups actually reachable is host network mode
  + the host firewall — see [Multicast input/output](Deployment.md#docker-deployment).
- **Shaka player** (an advanced option — visible with **show more**
  on) — the settings of the Player tab's player
  (shaka-player, bundled locally — the page has no CDN dependencies).
  One row: **bitrate play file** (50–50 000 kbps, default 3 000 = the
  3M reference) — the video bitrate of the Files tab's **hls play**
  single-bitrate stream (H.264 1080p50 + AAC-LC 128 k; the segment
  bufsize is auto 2×); **bitrate play2 (kbps)** (default 5 000 = the
  5M reference) — the video bitrate of the FFmpeg tab's **play2**
  side-by-side live HLS encoding (CBR, the buffer is auto 2×);
  **stream retention — days to keep** (default 1) — the hourly sweep
  deletes Player-tab stream dirs whose newest file is older than this
  many days, 0 = keep forever. Second row — **Encryption** (VOD only):
  **aes-128 key** (32 hex chars, empty = off) — VOD HLS encodes come
  out AES-128 encrypted (mpegts segments; players and ffmpeg fetch the
  key via the EXT-X-KEY URI the app serves at `/keys/encryption.key`,
  so encrypted HLS plays in the Player tab); **dash key** + **dash kid
  (key id)** (32 hex each, both needed) — VOD DASH encodes come out
  CENC AES-CTR encrypted (decrypting an encrypted DASH input:
  reassemble the fragmented mp4 from the init + chunk segments and read
  it with `-decryption_key` + this key before -i — this build's dash
  format is mux-only; the MPD carries no pssh, so encrypted DASH is not
  playable in the browser).
- **GPU (NVIDIA)** (an advanced option — visible with **show more**
  on) — enable nvenc (H.265, and AV1 when the GPU can
  encode it — H.264 stays on libx264). An **encode on** dropdown in the
  same block re-picks *which* GPU ffmpeg encodes on, any time after
  setup: it lists every card the container sees with index, name, UUID
  and free VRAM (`GET /v1/gpus`), and Save + **Apply** rewrite the
  container's `CUDA_VISIBLE_DEVICES` (the **all (keep current pin)**
  option rewrites nothing: it carries the already-running pin — e.g. the
  install-time `FASS_GPU_CVD` — through, so an Apply never moves the
  encode off its card) — the knob for when NVENC runs out of VRAM on a
  card your desktop has saturated. Which cards are
  *visible* at all stays a deployment concern — the install exposes an
  **ordered device list** (never "all"): the card granted at install is
  listed FIRST, every other card follows it, and `CUDA_VISIBLE_DEVICES`
  carries the same order, so the granted card is the container's GPU 0
  and the rest are 1..N (user rule 2026-11-27; verified live 2026-11-27
  with a non-zero grant — `device_ids ["1","0"]` + CVD `1,0` answered
  CUDA 0 = the granted card). A single-GPU presentation is what breaks
  NVENC (`OpenEncodeSessionEx failed: unsupported device (2)`) — that is
  why the other cards stay in the list.
  Card support:
  NVIDIA **Turing (sm_75) through Blackwell (sm_120)** — the full
  generation list is in [Docker deployment](Deployment.md#docker-deployment).
- **VCA — video complexity analysis** (an advanced option — visible
  with **show more** on) — the options of the Files tab's right-click
  **vca** job: **compute** (`auto` = the CUDA filter on an sm_75+ GPU,
  else CPU / `cpu` / `gpu` pinned — refuses when no eligible GPU),
  **block size** (8 / 16 / 32, default 32), **batch n** (frames per
  analysis batch, -1 = all) and the filter switches **lowpass DCT**,
  **SIMD**, **brightness**, **chroma** columns. **cpu max s** (default
  60) is the hard rule: a file at or under that duration is always
  analysed with the CPU filter, whatever **compute** says — GPU money
  is spent on long files only. The small **defaults** button in the
  card heading restores the shipped settings (**auto · block 32 ·
  batch -1 · cpu max 60 s · lowpass · SIMD** on, brightness/chroma
  off) and saves them immediately — only this card changes.
- **VMAF — scoring model** (an advanced option — visible with
  **show more** on) — what the FFmpeg tab's **vmaf** button scores
  with: **model** **v1** (VMAF v1.0.16, Netflix's 2025 models — the
  shipped default) or **v0** (the classic v0.6.1 family); **category** **auto** (hd ≤1440p, 4k above) / **hd**
  (1080p eval, 3H) / **phone** (1080p eval, 5H) / **4k** (4K eval,
  1.5H — the Netflix default) / **4k_tv** (3H consumer-TV, the scale
  runs 0–110) — each v1 model scores at its fixed 16:9 evaluation
  grid, non-16:9 media is never stretched; **pool** is the pooling
  method of ffmpeg's `VMAF score:` run-log line (the filter accepts
  exactly **min** / **mean** / **harmonic_mean** — it never changes
  the result card, which always shows the full pooled set from the
  score JSON); **neg** (v0 only) loads the No-Enhancement-Gain models
  (v1.0.16 is already NEG-native); **10-bit** evaluates both sides at
  `format=yuv420p10le` (the CUDA scoring chain stays 8-bit — the steps
  say so when it scored); **psnr** / **ssim** features ride along in
  the score JSON; **threads** / **subsample** map to libvmaf's
  `n_threads` / `n_subsample`. v1 is always scored by the CPU libvmaf
  filter — the CUDA scorer cannot load the v1 models (their bundled
  cambi feature has no CUDA extractor), so a GPU-routed v1 job skips
  the CUDA scoring chain (honestly recorded in the job). A missing
  model file **refuses**; it never silently scores on v0. The small
  **defaults** button in the card heading restores the shipped settings
  (**v1 · auto · pool mean · +ssim** on, neg/10-bit/psnr off,
  threads/subsample unset) and saves them immediately — only this card
  changes, the rest of the config is untouched.
- **RAG — documentation retrieval** — the service status: url, timeout,
  top_k, max evidence chars, the configured corpus, whether the
  instruction is sent into the query, and which corpora are loaded — or
  "RAG disabled" / "service unreachable (fail-open)". (The LLM answer
  appended to a RAG-tab search has its own **rag** thinking ticker —
  see LLM provider.)
- **API key** (an advanced option — visible with **show more** on) —
  the control API's two switches (see
  [API.md](API.md)): the **API/MCP** ticker (to the left of the key
  field) is the **master switch** for the whole control API *and* the
  `fass mcp` server — off, every `/v1/*` call answers **404** (the API
  looks unmapped, not locked, for anything scanning it), `fass mcp`
  refuses to start, and since the web UI itself runs on the API it stops
  working too; the page, `/static`, `/media`, `/keys` and `/healthz`
  routes stay open, and a banner explains how to get back: set
  `"api_mcp_enabled": true` in the config file on the server — the API
  is the only writer, so with it off even `PUT /v1/config` is 404 and
  the switch cannot re-enable itself. On by default (a config file
  without the field behaves as on). With the switch on, the
  **enable api key** ticker + **fass api key** field (at least 16
  characters when enabled) additionally require
  `Authorization: Bearer <key>` on every `/v1/*` call — anything else
  gets 401. The web page itself stays open (it is content serving for
  the player, not the control API): it keeps the key in the browser,
  sends it automatically with every API call, and pops a key-entry
  banner at the top when a 401 comes back. The key follows the LLM API
  key precedent — returned clear by `GET /v1/config`, masked by the UI —
  and the config is re-read per request, so toggling takes effect
  immediately, no Apply. Key ticker off (or a blank key) = the API
  stays open, exactly as before.

  ![Config tab (full-tab shot) — the API key section carries the API/MCP master ticker and the fass api key field](../screenshots/13-tab-config.png)
- **DB, settings and runs** (an advanced option — visible with **show
  more** on) — the database mirror of the settings
  and the whole Runs-tab history. Two engines (2026-11-22): **db engine**
  **`postgres`** — the docker deployment of record — or **`sqlite`**
  (**the rule: a standalone / native deployment always uses sqlite3**,
  `db.engine=sqlite` + a single file, `data/fass.db`; stdlib sqlite3 in
  WAL mode, no server to run, the host/port/user/password fields are
  unused — user 2026-11-26: "standalone must use sqlite3", `win-setup.ps1`
  seeds exactly this). On **postgres** the section shows **db ip / host**
  (default
  `fass-db` — the compose database service), **port** (5432),
  **user name** / **password** (both default `ffmpeg`), and
  **database name** (default `ffmpeg_assisstant`). **check
  connection** pings the server and reports the tables found, the
  schema version, the database's major fass version, and the
  registered workers; **connect** is for after a db configuration
  change (new host / user / password / database): it reconnects
  without a restart and checks that the database's **major fass
  version** (the one it was initialised with — in `v1.618033.6638fa2`
  the `1.618033` part, the commit-sha part is the minor) matches this
  build's: an **empty** database is initialised (the schema is
  created and stamped, seeded from the files, this worker
  registered), a **compatible** one connects as-is and is **never
  re-seeded**, and a **different** version is refused with the popup
  "**old db version, do manual migration**" — a populated database is
  never migrated or touched automatically. The status line under the
  buttons is updated by the UI's 20 s poll.
  Storage semantics: the files stay the **primary** store — every
  setting change and every run record (its log included) is
  **dual-written** to the database; a lost database never blocks or
  loses anything, it only raises the health warning (the popup and the
  strip under the tabs, like a lost LLM). At startup the one-shot
  bootstrap connects, creates the schema (versioned in a
  `schema_version` table, for future migrations), stamps the running
  major fass version into the database, seeds an empty database from
  the existing files, and registers this fass as a
  worker: each fass docker instance has a stable random **worker id**
  (a UUID persisted beside the config file, surviving container
  recreates), every job records the worker that submitted it and the
  **fass version** that submitted it, and the default role is
  `master+worker` — a fass docker may behave as master (the UI/API),
  as worker (executing jobs), or both.
- **Appearance** — theme (auto / light / dark "night" / kitty "pink" /
  autodesk "gray") and content width (default 1260 px / narrower
  860 px); remembered per browser.
- **Deploy** (docker deployments) — the docker-control + fass-worker
  sidecar status; **Save** (LLM, stream addresses and the compose
  preview are live immediately; volumes / ports / GPU take effect after
  Apply) — a changed input/output/log folder that does not exist on the
  host is rejected (the config file stays untouched and the form is
  reverted to the saved values), and a successful save pops a
  confirmation naming what is live vs what still waits for Apply;
  **Test all** — runs the same checks against the *current form
  values* (what a Save would store), one line per check: the LLM
  (against the unsaved block — "ok — model X answered in Ns", or
  "not configured — skipped"), each remote mapping of input / output /
  log (a `none` block reports "none configured — skipped"), and the
  GPU (only when the form checkbox is enabled — else
  "disabled — skipped"); unconfigured / disabled items are reported as
  *skipped*, not failed;
  **Apply to container** (danger — asks the sidecar to recreate
  the container from the saved config; the connection drop is expected,
  the UI polls the apply result, and a swap that fails partway
  re-creates the old container); and the **generated compose** (what
  Apply will create). At startup, a configured folder that is missing
  on the host raises an error banner and switches the user to this tab.
- **Process control** (the tab's very bottom, every deployment) —
  **⏻ Stop ffmpeg processes** (danger, no confirmation,
  `POST /v1/ffmpeg/stop-all`) — the emergency stop: kills every ffmpeg
  fass launched (FFmpeg-tab runs + vmaf scoring) and every stray
  ffmpeg process. The per-run stop is narrower: the Runs tab / a stream
  row stops ONE run — SIGTERM its exact process group, SIGKILL after
  ~5 s if it survives. Beside the button: **ffmpeg process max time
  (seconds)** (default 21 600 = 6 h, 0 = unlimited) — the hard wall
  time for ONE fass-launched ffmpeg process (a run attempt or one VMAF
  chain attempt); a process still printing output is never killed
  early — only a 3-minute silence (VMAF) counts as a stall.
  `FASS_VMAF_TIMEOUT` overrides this for VMAF only.

