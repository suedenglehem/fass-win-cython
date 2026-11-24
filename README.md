# fass — native compiled (Cython) distribution

Built by `python setup_cython.py build_ext --inplace` + `python package_native.py`.
All Python modules are compiled extensions; only the FastAPI/FastMCP/`-m`
dispatchers (api.py, mcp_server.py, __main__.py, server.py, _cli_ingest.py)
ship as source. Run with this folder on PYTHONPATH:

    set PYTHONPATH=%CD%
    python -m fass serve --host 127.0.0.1 --port 8000
    python -m rag.server          # retrieval service (FASS_RAG_DATA=rag/corpus)

Requires the same runtime deps as the source project (pydantic, fastapi,
uvicorn, ... — see pyproject.toml) and a Python build matching the .pyd
ABI (this build: CPython 3.14, Windows amd64).
