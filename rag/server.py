"""fass-rag HTTP service (joint PRD 5.5 API contract; ops per 5.6, deploy 6.7).

FastAPI app exposing the five PRD 5.5 endpoints over the lexical Retriever
(rag/retrieval.py). CPU-only, localhost-bound, no network calls, no docker
socket. Configuration via environment (PRD 5.6 surface, lexical subset):

    FASS_RAG_DATA              corpus root dir (default: rag/corpus)
    FASS_RAG_DATA_DIR          legacy alias for FASS_RAG_DATA; used only when
                               FASS_RAG_DATA is unset (backward compatible)
    FASS_RAG_CORPUS            corpus to load (default: ffmpeg-9.0.2)
    FASS_RAG_BIND              listen address as "host:port" (default:
                               127.0.0.1:8100); malformed specs raise ValueError
    FASS_RAG_PORT              overrides ONLY the port part of FASS_RAG_BIND
                               (default: 8100) — kept for backward compatibility
    FASS_RAG_MAX_EVIDENCE_CHARS default evidence budget (default: 4000)
    FASS_RAG_LOG_LEVEL          uvicorn log level (default: info)

Run: ``python -m rag.server`` (binds 127.0.0.1:8100 unless FASS_RAG_BIND says
otherwise; the compose service sets FASS_RAG_BIND=0.0.0.0:8100 for the
container network — PRD 6.7).

Corpus-mismatch decision (PRD 5.5 leaves it open): a request naming a
corpus_id other than the loaded one returns HTTP 404 with a structured JSON
error carrying ``corpus_match: "missing"`` — the service loads exactly one
corpus per process, and refusing is safer than silently answering from the
wrong pinned version.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from rag.retrieval import (
    DEFAULT_MAX_EVIDENCE_CHARS,
    KINDS,
    MAX_TOP_K,
    CorpusMismatch,
    Retriever,
)

DEFAULT_DATA_DIR = "rag/corpus"
DEFAULT_BIND = "127.0.0.1:8100"

DATA_DIR = Path(os.environ.get("FASS_RAG_DATA")
                or os.environ.get("FASS_RAG_DATA_DIR")
                or DEFAULT_DATA_DIR)
CORPUS = os.environ.get("FASS_RAG_CORPUS", "ffmpeg-9.0.2")
PORT = int(os.environ.get("FASS_RAG_PORT", "8100"))
MAX_EVIDENCE_CHARS = int(os.environ.get("FASS_RAG_MAX_EVIDENCE_CHARS",
                                        str(DEFAULT_MAX_EVIDENCE_CHARS)))
LOG_LEVEL = os.environ.get("FASS_RAG_LOG_LEVEL", "info")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logging.basicConfig(level=LOG_LEVEL.upper())
    app.state.retriever = Retriever(DATA_DIR / CORPUS)
    yield
    app.state.retriever = None


app = FastAPI(title="fass-rag", version="0.1.0", lifespan=lifespan)


class SearchRequest(BaseModel):
    query: str
    corpus_id: str | None = None
    component_types: list[str] | None = None
    component_names: list[str] | None = None
    source_kinds: list[str] | None = None
    top_k: int = Field(default=6, ge=1, le=MAX_TOP_K)
    max_evidence_chars: int | None = Field(default=None, ge=1)


def _corpora_index() -> list[dict]:
    """Scan DATA_DIR for corpus dirs with a manifest (PRD 5.5 /v1/corpora)."""
    out = []
    if not DATA_DIR.is_dir():
        return out
    for child in sorted(DATA_DIR.iterdir()):
        manifest = child / "manifest.json"
        if not child.is_dir() or not manifest.is_file():
            continue
        m = json.loads(manifest.read_text(encoding="utf-8"))
        kinds = {}
        for kind in KINDS:
            gpath = child / "chunks" / kind / "generations.json"
            if not gpath.is_file():
                continue
            g = json.loads(gpath.read_text(encoding="utf-8"))
            active = int(g["active"])
            entry = next((h for h in g["history"] if h["generation"] == active), {})
            kinds[kind] = {"active_generation": active,
                           "total_chunks": entry.get("total_chunks"),
                           "source_kind": kind}
        out.append({
            "corpus_id": m["corpus_id"],
            "version_status": m.get("version_status"),
            "loaded": m["corpus_id"] == app.state.retriever.corpus_id
            if getattr(app.state, "retriever", None) else False,
            "kinds": kinds,
        })
    return out


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/readyz")
def readyz(request: Request):
    r = getattr(request.app.state, "retriever", None)
    if r is None:
        return JSONResponse(status_code=503, content={"status": "not-ready"})
    return {
        "status": "ready",
        "corpus_id": r.corpus_id,
        "version_status": r.version_status,
        "kinds": {k: {"chunks": n, "active_generation": r.kind_generations[k]}
                  for k, n in r.kind_counts.items()},
        "index_build_ms": r.index_build_ms,
    }


@app.get("/v1/corpora")
def corpora():
    return {"corpora": _corpora_index(), "loaded_corpus_id": CORPUS}


@app.post("/v1/search")
def search(req: SearchRequest):
    r = app.state.retriever
    try:
        result = r.search(
            req.query,
            corpus_id=req.corpus_id,
            component_types=req.component_types,
            component_names=req.component_names,
            source_kinds=req.source_kinds,
            top_k=req.top_k,
            max_evidence_chars=req.max_evidence_chars or MAX_EVIDENCE_CHARS,
        )
    except CorpusMismatch as e:
        return JSONResponse(status_code=404, content={
            "error": f"corpus {e.requested!r} not loaded",
            "corpus_match": "missing",
            "requested_corpus_id": e.requested,
            "loaded_corpus_id": e.loaded,
        })
    return result.response()


@app.get("/v1/components/{component_type}/{component_name}")
def component(component_type: str, component_name: str):
    r = app.state.retriever
    chunks = r.get_component(component_type, component_name)
    if not chunks:
        return JSONResponse(status_code=404, content={
            "error": f"no chunks for component {component_type}/{component_name}",
            "corpus_id": r.corpus_id,
        })
    return {
        "corpus_id": r.corpus_id,
        "version_status": r.version_status,
        "component_type": component_type,
        "component_name": component_name,
        "chunks": [c.response(1.0) for c in chunks],
    }


def parse_bind(spec: str) -> tuple[str, int]:
    """Parse a "host:port" bind spec (FASS_RAG_BIND) into (host, port).

    Pure and strict: split at the LAST colon (so bracketed IPv6 hosts
    survive), non-empty host, numeric port in 0..65535. Anything else raises
    ValueError — a silently mis-parsed bind spec would open a listener on an
    unintended address.
    """
    host, sep, raw_port = spec.rpartition(":")
    if not sep or not host:
        raise ValueError(f"malformed bind spec {spec!r} (expected host:port)")
    try:
        port = int(raw_port)
    except ValueError:
        raise ValueError(f"malformed bind spec {spec!r} (port not a number)") from None
    if not 0 <= port <= 65535:
        raise ValueError(f"bind port out of range in {spec!r}")
    return host, port


def main() -> None:
    import uvicorn
    host, port = parse_bind(os.environ.get("FASS_RAG_BIND", DEFAULT_BIND))
    # FASS_RAG_PORT keeps overriding the port part only (backward compatible).
    port = int(os.environ.get("FASS_RAG_PORT", str(port)))
    uvicorn.run(app, host=host, port=port, log_level=LOG_LEVEL)


if __name__ == "__main__":
    main()
