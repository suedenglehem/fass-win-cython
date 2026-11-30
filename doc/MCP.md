# fass MCP — fass as a tool for agents

Part of the fass docs: [README.md](../README.md) (install, deployment, CLI) ·
[API.md](API.md) (the REST API the same four tools mirror).

`fass mcp` speaks the Model Context Protocol, so any MCP client (Claude
Code, an agent, a test harness) can drive fass directly. stdio by
default (the client spawns the process); `--transport streamable-http`
exposes a network endpoint on host:port. Install the extra:
`pip install -e ".[mcp]"` (mcp v1 — 2.x renamed FastMCP).

Four tools, all returning the same JSON the CLI's `--json` prints:

- **generate**(instruction, assets, output?, adapter?) — `assets` maps
  ids to file paths (`main` required; `watermark` for a logo image; free
  ids like `in1` / `in2` for extras); a value may be `kind:path`
  (video / audio / image / source) to pin the kind
- **run_case**(case_path) — a case described entirely by a JSON file
  (the `--case` schema); with `"execute": true` the ready command(s)
  also run and the return code is recorded as `execute_rc`
- **probe**(file) — ffprobe metadata: streams, codecs, duration,
  resolution
- **env_info**() — the local FFmpeg build fass validates against:
  version, registry version, and the presence of every encoder/filter
  the registry references

Bare filenames resolve against `$FASS_INPUT_DIR` / `$FASS_OUTPUT_DIR`
exactly like the rest of fass, so a harness that stages a case's media
into its input dir can reference the files by their original names.

