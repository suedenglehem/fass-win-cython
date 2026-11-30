# Plan — "hls play" from the Files tab (shipped 2026-11-07)

Written 2026-11-07, thorn. User directive (verbatim, abridged): add an
**"hls play"** right-click option in the Files tab, on **both input and
output files**. It runs a transcode to a **single video + single audio
bitrate HLS stream** (no ABR ladder): video **3 Mbps H.264 1080p 50 fps**,
audio **AAC-LC 128 k / 48 kHz**, **2 s segments, max 5 segments**. The
reference command (for `input.ts`) uses the flags below; `output/` must
become the folder where the fass-http sidecar keeps player files, and
`playlist.m3u8` must be renamed to match the source filename. When a GPU
is available the same stream is produced with `h264_nvenc` instead of
`libx264`. This is the **default HLS encoding of a new fass install**; the
**video bitrate (3M) is configurable in the Config tab**.

Status: **SHIPPED (2026-11-07), same day as this plan.** thorn `3efb17f`
→ parent `b49151a`; rebuild #13's live verify caught one defect — the
code emitted `-hls_segment_type mp2t`, which ffmpeg 9's hls muxer
rejects; the plan's `mpegts` was the right value. Fix: thorn `021a815` /
parent `222dc30` (registry segment-type choices + flags names aligned to
ffmpeg 9), version bump `ef73c76` (v1.137036.222dc30). After rebuild #14
all 11 live-verify steps green on this machine (dclo LLM, GPU lane 1).
Product docs: README.md (Files + Config tab), docker/README.md (stream
tree); the suite's `tests/test_hls_play.py` (39 cases) pins the argv.

## 1. Current-state facts (thorn, verified 2026-11-07)

| Thing | Where |
|---|---|
| Files-tab context menu (`#filemenu`) | ui.py:632-638 — items: `as input` (input pane), `to input` (output pane), `ffprobe`, `mediainfo`, `tsanalyze` (TS-only, `TS_EXT_RX` ui.py:2951), `1st frame` |
| Menu open/positioning + pane-dependent visibility | ui.py:3099 `fileMenuAtXY(dir, name, x, y)` (toggles `fm-asinput` / `fm-toinput` / `fm-tsanalyze` by `dir`), ui.py:3116 `fileAction(tool)` dispatcher |
| Frame-doc contextmenu bridge (srcdoc iframes) | ui.py:3069-3095 — frames map in-frame coords to the parent viewport and call `parent.fileMenuAtXY`; new items work automatically (they live in the parent's `#filemenu`) |
| Stream tree + sidecar | fass-http (httpd:2.4-alpine, `FASS_HTTP_PORT` default 8080, live box: 8081) mounts the **whole output volume** at its htdocs root; `streaming.http_base_url` (config.py:115) prefixes the URLs. Live box: `http://192.168.0.33:8081` |
| `GET /v1/streams` | api.py:1706-1749 — rglobs `{output}/http/` for `.m3u8`/`.mpd`, newest first; `path` relative to the output volume, `url = http_base_url + "/" + path`; `live` flag = `parts[1]` (a run-id dir) is a running run |
| `http_serve_dir` | execute.py:619-640 — a `serve_http` run whose destination is **bare, directly in the output volume** is re-homed to `{output}/http/<run_id>/` (cwd set there so the muxer's auto segment names can't collide). A sub-pathed destination keeps its own place (returns None) |
| `servehttp` run flag | RunRequest field (api.py:460) → run record (api.py:1466) → Runs tab "player" link for such runs (ui.py:1698) |
| Run stop | `POST /v1/runs/{id}/stop` (api.py:1190) → `execute.stop_run` (execute.py:1475); Runs tab `stop` button for running runs (ui.py:1647-1649, 1709, 1734). "streams run until stopped" (api.py:335) |
| Purge | `POST /v1/streams/purge` (api.py:1752) — wipes `{output}/http/` recursively, 409 while any run is running |
| Player tab | ui.py:285-298 + 1791+ — shaka player, playlists table (playlist/kind/state/size/modified), 1 s-ish poll while the tab is open (`startPlayerPoll` ui.py:1797) |
| Config | `FassConfig` (config.py:314): `llm`, `gpu`, `streaming`, `volumes`, `rag`, …; `StreamingConfig` (config.py:99-124, `extra="forbid"`); `GPUConfig.enabled` (config.py:130) = "deployment exposes an NVIDIA GPU — nvenc encoders become the GPU path". Config-tab streaming UI: `s-en`, `s-host`, port mappings (ui.py:2520-2523), `readCfg` at 2631-2636. Env-override precedent: block-specific helpers `_env_int` etc. (config.py:353-390, FASS_RAG_*) |
| Install seed | docker/install.sh:260 builds the fresh `streaming` block; :275 re-seeds `http_base_url` on upgrade (machine-specific, so it overrides) |
| Preflight pattern | pipeline.py:1313+ — in-container "encoder X available" checks; the natural place to confirm `h264_nvenc` exists before choosing the GPU variant |

## 2. Design

### A. Encoding (fixed template; only the video bitrate is a parameter)

`{B}` = `video_bitrate_kbps` from config (default 3000); `{IN}` = absolute
source path; `{DIR}` = `{output}/http/{BASE}/` where `BASE` = source
filename without extension; all paths absolute (resolve_paths-safe).

Common:

```
-y -hide_banner -loglevel info -i {IN} \
-map 0:v:0 -map 0:a:0 \
-r 50 -vf scale=1920:1080 -pix_fmt yuv420p \
-b:v {B}k -maxrate {B}k -bufsize {2B}k -g 100 -keyint_min 100 \
-c:a aac -profile:a aac_low -b:a 128k -ar 48000 \
-f hls -hls_time 2 -hls_list_size 5 -hls_delete_threshold 1 \
-hls_flags delete_segments+independent_segments -hls_segment_type mpegts \
-hls_segment_filename {DIR}segment_%05d.ts {DIR}{BASE}.m3u8
```

CPU encoder block (default):

```
-c:v libx264 -profile:v high -preset medium -sc_threshold 0
```

GPU encoder block (`gpu.enabled` = true):

```
-c:v h264_nvenc -profile:v high -preset p4 -tune hq -rc cbr -no-scenecut 1
```

Notes: flag ordering follows the user's reference command; house argv
prefix `-y -hide_banner -loglevel info` matches every generated command.
`-bufsize` is always 2× the bitrate (3M → 6M in the reference). Audio is
fixed at 128 k AAC-LC by the spec (not configurable). `-map 0:a:0` stays
**strict** per the reference: a source without an audio track fails at
start with ffmpeg's clear "map specifies output stream 0:a:0, but the
input has no audio" error in the run log. (One-character fallback
`-map 0:a?` if the user later prefers silent-video streams.)

### B. Where the files live

`{DIR}` = `{output}/http/{BASE}/` (per-source subdir of the player tree):

- the sidecar serves it as `<http_base_url>/http/{BASE}/{BASE}.m3u8` —
  the Player tab lists it like any other playlist;
- **stable identity per source file**: re-"hls play"ing the same file
  overwrites the same playlist (no row pile-up), and `input/clip.ts` vs
  `output/clip.ts` (same name, both panes) do **not** collide;
- segments live next to the playlist (`segment_%05d.ts`) with the
  reference's clean naming — no cross-source clobbering because each
  source has its own dir;
- **wipe `{DIR}` before starting** (fresh transcode each time; no orphan
  segments from a stopped run confusing the rolling playlist);
- the run record carries the new field `stream_path`
  (`http/{BASE}/{BASE}.m3u8`) + `servehttp: true` → the Runs tab's
  existing "player" link (ui.py:1698) points at it; `http_serve_dir`
  stays a no-op (sub-pathed destination, execute.py:631).

Flat `{output}/http/{BASE}.m3u8` (the literal reading) is rejected
because the same-named input/output collision is real (a transcode that
keeps the name is the common case).

### C. New module: `fass/hls.py`

```python
PLAYABLE_RX = r"\.(ts|m2ts|mpg|mpeg|ps|mp4|m4v|mov|mkv|avi|wmv|flv|webm|3gp|mts)$"  # i

def hls_play_dir(out_dir: str, base: str) -> Path        # {out}/http/{BASE}, mkdir'd
def hls_play_argv(src: str, out_dir: str, bitrate_kbps: int, gpu: bool) -> list[str]
```

`hls_play_argv` is pure (no I/O, no env reads beyond the passed
`out_dir`) → trivially unit-testable; it returns the full argv
(`["ffmpeg", …]`) with absolute paths.

### D. New endpoint

`POST /v1/streams/hls-play` body `{"dir": "input"|"output", "name": "…"}`:

1. resolve the source in that volume (same convention as `/v1/files`);
   missing → **404**;
2. extension must match `PLAYABLE_RX`, else **422** (names it);
3. if a running run's `stream_path` == this source's playlist path →
   **409** `"already playing — stop it in the Runs tab first"`;
4. `gpu = load_config().gpu.enabled`; if gpu, run the in-container
   `h264_nvenc` availability check (preflight pattern, pipeline.py:1313+);
   unavailable → **fall back to the CPU variant** + note recorded in the
   run (the feature must never 500 on a box where the GPU config is
   stale);
5. `bitrate = load_config().hls.video_bitrate_kbps`; wipe the per-source
   dir; `execute.start_run(argv, serve_http=True,
   instruction="hls play: <name>", notes=[…variant, bitrate, encoder…])`
   (execute.py:1058 — validation gate included, so a malformed template
   can never reach ffmpeg);
   - `start_run` raises `PermissionError` when execution is disabled →
     **503** with the standard message;
6. response `200 {"run_id", "playlist": "http/{BASE}/{BASE}.m3u8",
   "url": "<base>/<playlist>", "encoder": "h264_nvenc"|"libx264"}`.

### E. `/v1/streams` change (one line of logic)

`live` = existing run-id rule **or** a running run's `stream_path` ==
entry `path`. (Per-source dirs are not `<run-id>`-shaped, so the old rule
can't see them.) Purge semantics unchanged (409 while anything runs — a
hls-play run is a normal run).

### F. UI — Files tab (ui.py)

- `#filemenu` gains `<button id="fm-hlsplay" onclick="fileAction('hls-play')">hls play</button>`
  — **visible in BOTH panes**, shown only when `PLAYABLE_RX.test(name)`
  (toggled in `fileMenuAtXY` next to `fm-tsanalyze`, ui.py:3108);
- `fileAction('hls-play')` (ui.py:3143+): POST the endpoint → on 200:
  `showTab('player')` (the point of the feature: the row appears live in
  the Player table within one poll) + a short note "HLS play started —
  {BASE}.m3u8 (encoder)". On 409/422/404/503: the standard error modal
  with the server message.

### G. Config

- `fass/config.py`: new `HlsConfig(BaseModel)` — `extra="forbid"`,
  `video_bitrate_kbps: int = Field(default=3000, ge=50, le=50000,
  description=…)`; `FassConfig.hls: HlsConfig = Field(default_factory=HlsConfig)`
  (next to `streaming`, config.py:319). The pydantic default **is** the
  new-install default. Optional env override `FASS_HLS_VIDEO_BITRATE_KBPS`
  following the FASS_RAG_* helper pattern (config.py:353-390) — include
  only if the cycle's test surface wants parity; otherwise Config-tab-only.
- **Config tab**: one numeric field in the streaming group —
  "HLS player video bitrate (kbps)" default 3000, hint "3000 = 3M —
  segment bufsize is auto 2×"; wired in `loadCfg` (ui.py:2520+) and
  `readCfg` (ui.py:2631+). Deliberately kbps, not a "3M" string: the
  bufsize math and validation stay numeric.
- **docker/install.sh**: the fresh-config seed (line ~260) gains
  `"hls": {"video_bitrate_kbps": 3000}`; the **upgrade path must NOT
  override** a user-tuned value — insert only when the `hls` key is
  absent (`cfg.setdefault("hls", {})` + `setdefault` the field), unlike
  `http_base_url` which is machine-specific and deliberately re-seeded.

### H. Run lifecycle

- runs forever-ish: ffmpeg exits when the **file** is consumed (the
  rolling 5×2 s window means the player follows the transcode live; after
  EOF the playlist holds the final 5 segments + endlist);
- stop: standard `stop` in the Runs tab (api.py:1190); a second
  "hls play" on the same source while running → the 409 above;
- run log: standard location, footer self-describing (instruction
  "hls play: <name>" + notes with encoder/bitrate variant).

## 3. Test plan (implementation phase)

1. **`hls.py`** (new file): argv = reference flags with `{B}` substituted
   (3000 → `-b:v 3000k -maxrate 3000k -bufsize 6000k`; 5000 →
   `5000k/5000k/10000k`); CPU vs GPU encoder blocks; playlist + segment
   paths `{out}/http/{BASE}/{BASE}.m3u8` / `segment_%05d.ts`; audio
   block; hls flags block; absolute source path untouched.
2. **Config**: `HlsConfig` default 3000; bounds 422-style rejection
   (50/50000); `extra="forbid"`; `FassConfig().hls.video_bitrate_kbps == 3000`;
   config round-trip through PUT /v1/config (existing harness).
3. **API** (TestClient, `execute.start_run` monkeypatched): 200 happy
   path (input pane **and** output pane) — argv captured, `serve_http`
   true, `stream_path` + `servehttp` on the run record, response
   `url` = base + path; gpu on → nvenc argv / gpu off → libx264;
   404 missing file; 422 non-playable extension (`.trf`, `.srt`, `.txt`);
   409 duplicate while a fake running run owns the playlist; 503 when
   execution disabled.
4. **`/v1/streams`**: a running run with `stream_path` marks that entry
   `live` (per-source dir), old run-id rule still works; purge 409
   unchanged.
5. **UI needles**: `fm-hlsplay` present + `fileAction('hls-play')`
   branch; `fileMenuAtXY` visibility rule (video ext only, both panes);
   Config field wired in loadCfg/readCfg.
6. **install.sh**: fresh seed contains `hls.video_bitrate_kbps = 3000`;
   upgrade path leaves an existing user value untouched (bash-level,
   following the existing install.sh test pattern if one exists, else a
   documented manual check).

## 4. Delivery cycle (standard, per house convention)

thorn implement → thorn suite (`-j $(nproc --all)` anywhere it compiles)
→ thorn commit (`thon:`) → pre-verify parent pre-change parity → mirror
→ parent code commit (same body) → parent suite → version.py bump →
**rebuild #13** (`FASS_BROWSER=/bin/true bash docker/launcher.sh rebuild`)
→ **live verify on :8000** → docs close-out both repos (docs commits, no
bump) → parent push (user's standing rule) → mycelium checkpoint.

**Live verify procedure** (live box: GPU enabled, CVD=1 → 3080 Ti, so
the live path exercises the **nvenc** variant):

1. `GET /v1/streams` (baseline list);
2. Files tab, input pane: right-click `57_input1.ts` → **hls play** →
   Player tab auto-opens; within ~2-3 polls the row
   `57_input1.m3u8` appears, `live`;
3. shaka plays it (2 s segments, rolling window); the run appears in
   Runs with encoder note `h264_nvenc`;
4. right-click `57_input1.ts` **again** → 409 message (duplicate guard);
5. `stop` in Runs → playlist stops growing, row goes non-live;
6. re-"hls play" → fresh dir, plays again (wipe-on-start works);
7. output pane: right-click an existing output video → hls play → its
   own `http/<BASE>/` dir;
8. non-playable file (e.g. a `.srt` or `.trf` in the tree) → no menu
   item;
9. Config tab: change the bitrate to 5000, save, hls-play another file →
   `-b:v 5000k` in that run's argv (Runs log).

## 5. Decisions taken (defaults — user may veto any)

1. **Per-source subdir** `http/{BASE}/` (stable identity, no
   same-name collision) — over the literal flat `http/{BASE}.m3u8`.
2. **Strict `-map 0:a:0`** per the reference (no-audio sources fail with
   a clear log error); `0:a?` is a one-character escape hatch.
3. **Fixed `scale=1920:1080` + `-r 50`** for every source, per the
   reference. Known consequence: non-16:9 sources are letterbox-distorted,
   small sources upscaled. Not fixed without the user asking.
4. **Playable-extension allow-list** (menu visibility): ts, m2ts, mpg,
   mpeg, ps, mp4, m4v, mov, mkv, avi, wmv, flv, webm, 3gp, mts —
   conservative superset of what ffprobe/ffmpeg demux as video.
5. **Bitrate field in kbps** (default 3000, 50–50000), not a "3M" string.
6. **nvenc preflight failure → CPU fallback + run note** (never 500).
7. **Duplicate play → 409** (user stops via Runs), not silent restart.
8. Menu item label: **"hls play"** (user's words), both panes.

## 6. Explicitly out of scope

ABR ladders / multiple audio renditions; audio bitrate or 1080p/50fps
configurability (video bitrate only, per the ask); aspect-preserving
scaling; live (RTSP/UDP) sources — the menu item is file-only; changing
the fass-http sidecar (it already serves the whole output volume); DASH
equivalent.

## 7. Files to change (estimates)

| File | Change |
|---|---|
| fass/hls.py | NEW — `PLAYABLE_RX`, `hls_play_dir`, `hls_play_argv` (~80 lines) |
| fass/config.py | `HlsConfig` + `FassConfig.hls` (+ optional env override) |
| fass/api.py | `POST /v1/streams/hls-play`; `/v1/streams` live-rule extension; `HlsPlayRequest` model |
| fass/execute.py | run record `stream_path` field (persist + list_runs passthrough) — the only execute-side change |
| fass/ui.py | `fm-hlsplay` button + visibility rule; `fileAction('hls-play')`; Config-tab field (loadCfg/readCfg) |
| docker/install.sh | fresh seed `hls` block; upgrade no-override setdefault |
| tests/test_hls_play.py (NEW) | items 1-4 of §3 |
| tests/test_config.py / test_api.py / test_webinfo.py (or existing equivalents) | items 2, 3, 5 |
| README.md + docker/README.md | Player-tab "hls play" note + Config field doc |
