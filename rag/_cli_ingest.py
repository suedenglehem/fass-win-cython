"""Pure-Python runner for the COMPILED rag.ingest.

`python -m rag.ingest` needs a code object to re-execute; a Cython
extension has none. This thin dispatcher (kept as source by
setup_cython.py's KEEP_PY list) calls the compiled main():

    python -m rag._cli_ingest --corpus-dir /data/ffmpeg-9.0.2
"""
from rag.ingest import main

if __name__ == "__main__":
    raise SystemExit(main())
