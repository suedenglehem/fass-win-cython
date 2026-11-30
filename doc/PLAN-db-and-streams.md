# Plan — dual-backend DB (postgres OR sqlite3) + python-served player streams

Goal: fass runs **fully native on Windows with no Docker** — settings/runs/logs
persist in **sqlite3** (stdlib, zero deps), and the UI player streams are
served by the **FastAPI server itself** (no nginx). The PostgreSQL path stays
byte-identical for the Docker/Linux deployment.

## Phase 1 — DB backend abstraction (`fass/db.py`, 762 lines)

> **DONE** (`a5ff54f`): sqlite engine live on the native Windows deployment —
> live server mirrors settings/runs/logs into `data/fass.db`; 11 native tests
> (`test_db_sqlite.py`) + the existing postgres suites green natively too.

1. **Config** (`fass/config.py::DBConfig`): add
   `engine: "postgres" | "sqlite"` (default `"postgres"` — today's behavior
   unchanged). For sqlite, `database` = the sqlite file path (default
   `.fass-db.sqlite3` in the repo/cwd, same convention as `.fass-config.json`).
   Config tab: engine select + sqlite path field (`fass/ui.py` db section).
2. **Backend layer** in `db.py` — keep ONE SQL text, translate at execute time:
   - `_connect()`: postgres → psycopg2 (unchanged); sqlite →
     `sqlite3.connect(path, timeout=2)` + `PRAGMA journal_mode=WAL` +
     `PRAGMA foreign_keys=ON` (run_logs REFERENCES runs).
   - Dialect translation for sqlite: `%s` → `?`; strip `::jsonb` casts;
     DDL type names `JSONB`/`TIMESTAMPTZ` → `TEXT` (apply in `_MIGRATIONS`
     via a `_ddl()` helper); `now()` → `CURRENT_TIMESTAMP` and `EXCLUDED` →
     `excluded` **rewritten in the source SQL** (valid in postgres too —
     postgres folds unquoted identifiers, CURRENT_TIMESTAMP is a postgres
     keyword).
   - Row normalization: psycopg2 returns JSONB as dict, sqlite returns str →
     `_as_json(v)` (json.loads when str) at the `rec`/`value` read sites
     (`get_run`, `list_runs`, `load_settings`).
   - Timestamp params: pass ISO strings (sqlite TEXT column; postgres
     TIMESTAMPTZ accepts ISO).
   - Exceptions: every `except psycopg2.Error` → `except _DB_ERRORS`
     (tuple `(psycopg2.Error, sqlite3.Error)`).
   - Keep `_TLS` per-thread connections + `_STATE` backoff + fail-open
     contract EXACTLY as is (the module's core promise).
   - `ping()` status line for sqlite: `connected to sqlite <path>`.
3. **Tests**:
   - Windows runs the existing `test_db_2026_11_17.py` / `test_db_api_2026_11_17.py`
     against sqlite (fixture: set `db.engine=sqlite`, `database=<tmp>/t.sqlite3`).
     They are docker-postgres-gated today — parameterize: run on postgres when a
     db is configured, on sqlite otherwise (keep Linux CI shape).
   - New `tests/test_db_sqlite.py`: schema/migrations, settings round-trip,
     run mirror + get_run + list_runs, log tail cap, workers registry,
     fail-open (file fallback when file path is a directory → connect fails).
4. **win-setup.ps1**: seed `.fass-config.json` with `db.engine=sqlite` when
   absent (existing config respected). No docker required for the DB.
5. **Docs**: README Windows section (sqlite default, postgres optional via
   Config tab); docker README untouched.

## Phase 2 — python-served player streams (replaces nginx `fass-http`)

> **DONE** (`2d5c53d`): `GET /http/{path}` on the FastAPI app (outside `/v1/`,
> traversal-guarded, nginx-parity headers, Range→206); empty
> `streaming.http_base_url` = same-origin URLs derived from the request;
> docker nginx path untouched. Live E2E: run → playlist + segments served.

FIRST TASK TOMORROW = survey (not yet done):
- `docker/fass-http/` nginx config — which URL paths/ports the player uses;
- `fass/hls.py` — the per-source http tree layout under the output volume;
- `fass/api.py` `/v1/streams` + `fass/ui.py` player tab — how playlist/segment
  URLs are built (base host:port, `FASS_HTTP_*` env?);
- `execute.py` `serve_http` re-root (argv[-1] → per-run stream dir).

Implementation (expected):
- FastAPI route `/http/{path}` serving the output volume's http tree —
  FileResponse with path-traversal guard (same rule as run output: only
  inside the volume). HLS playlists + segments + DASH byte-range requests.
- UI player: point URLs at the FastAPI origin (`:8000`, same origin — no
  CORS, no nginx). Keep the docker nginx path untouched (route is additive).

## Phase 3 — validation

> **DONE** (2026-11-22, HEAD `9f9971a`): Windows suite **2695 passed / 0
> failed** + postgres db suites **30/30** (docker daemon live); sqlite
> persistence checked on the live server (runs mirrored, status success);
> live generate → run → player-streams chain verified over `/http/`. Linux
> container (`python:3.12-slim` + ffmpeg): **2682 passed / 0 failed / 39
> capability skips**; postgres path byte-identical. One cold-run flake seen
> once per platform (`test_titan_copy_trim_through_execution_layer`), passes
> in isolation on both.
- Windows: serve.ps1 + sqlite + generate + real run + player tab plays the
  generated HLS stream; settings/runs visible in sqlite (`sqlite3` CLI check).
- Linux: full suite green, postgres path byte-identical (all existing
  test_db_* pass in docker unchanged).
- Commit to `win` per usual.

## Known constraints / risks
- sqlite ≥3.24 needed for `ON CONFLICT DO UPDATE` — Python 3.14's sqlite is
  far newer; fine.
- `rec`/`value` stored as TEXT in sqlite — queries only use equality/ORDER,
  no JSON operators → safe.
- WAL mode + `busy_timeout` for the FastAPI threadpool's per-thread conns.
- The version gate (`meta.major_version`) logic is backend-agnostic.
- play2 stays disabled on Windows by design (bash scripts) — the player tab
  is the stream feature that must work.
