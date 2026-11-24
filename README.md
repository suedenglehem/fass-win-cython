# fass — compiled Windows distribution

AI FFmpeg command assistant: natural-language editing requests become
validated ffmpeg commands. This is the **Cython-compiled** distribution —
the Python logic ships as native `.pyd` extensions (obfuscated: no `.py`
sources, no generated `.c`), built for **CPython 3.14, Windows amd64**.

## Layout

```
fass\        compiled extensions (.pyd) + registry + static UI assets
rag\         compiled retrieval service (.pyd) + baked ffmpeg-docs corpus
windows\     install + launch scripts (win-setup / serve / rag-local)
requirements.txt
```

Five modules ship as source by necessity — FastAPI/FastMCP inspect handler
signatures at import time, and `python -m` needs a code object, neither of
which a compiled extension provides: `fass/api.py`, `fass/mcp_server.py`,
`fass/__main__.py`, `rag/server.py`, `rag/_cli_ingest.py`. They are thin
adapters; all product logic (pipeline, planner, builder, probe, registry,
schema, config, db, NLU, RAG retrieval…) is compiled.

## Install (one-time)

Requires **Python 3.14 x64** (the `.pyd` ABI is cp314 — other Pythons
cannot import them). No admin rights needed.

```powershell
powershell -ExecutionPolicy Bypass -File windows\win-setup.ps1
```

Creates the venv, installs `requirements.txt`, makes the volume dirs,
writes a sqlite+rag default config, and fetches the runtime binaries
(custom FFmpeg fdk+NVENC build, gyan release-full fallback, TSDuck,
MediaInfo, VMAF models). Override the interpreter with
`-Python "python"` if `py -3.14` is not your launcher.

## Run

```powershell
powershell -File windows\serve.ps1              # fass server on :8000 (UI + API)
powershell -File windows\rag-local.ps1          # RAG service on :8100 (corpus baked in)
```

`serve.ps1` is idempotent (pidfile-tracked, exact-PID stops, refuses to
touch foreign ports). Point fass at the LLM via the Config tab or
`FASS_LLM_*` env / `.fass-config.json` — no API key ships with this repo.

CLI: `.venv\Scripts\python.exe -m fass env` (and `serve`, `cli` modes);
RAG index rebuild: `.venv\Scripts\python.exe -m rag._cli_ingest --corpus-dir rag\corpus\ffmpeg-9.0.2`.

## Notes

- Corpus data (`rag\corpus\`) is public ffmpeg documentation + ingested
  FTS5 indexes, baked in — the RAG service starts ready.
- The GPU path (NVENC) activates when nvidia-smi + a CUDA ffmpeg are
  present; otherwise CPU builds are used.
- Built with `setup_cython.py` (Cython 3.3, MSVC); suite: 633 passed,
  14 skipped.
