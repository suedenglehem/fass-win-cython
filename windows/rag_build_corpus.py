"""Native-Windows RAG corpus builder — the live-site corpus (9.1 since 2026-12-04).

This is the no-Docker, no-bash counterpart of rag/tools/build_corpus.sh
(the Linux tool stays byte-identical; this port is Windows-only and lives
under windows/). It reproduces the same corpus contract:

  docs/                the eleven ffmpeg.org manuals (urllib fetch)
  build-facts/         build-help captures from a LOCAL ffmpeg — the
                       build that actually answers on this machine, per
                       the recipe's own principle ("capture from the build
                       that answers for that version")
  _build/source.json   the live-site source block
  manifest.json        + build-facts/manifest.json — same fields as
                       build_corpus.sh emits (parser_version/total_chunks
                       are filled by the ingestion CLI, not here)

The capture logic is a 1:1 port of rag/tools/build_facts.sh: same
commands, same list-parsing rules (the awk discriminators), same file
names, stderr merged into every capture (quirks included).

Run (from the repo root):
    .venv\\Scripts\\python.exe windows\\rag_build_corpus.py [--ff path\\to\\ffmpeg.exe]
then:
    .venv\\Scripts\\python.exe -m rag.ingest --corpus-dir rag\\corpus\\ffmpeg-9.1
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.request

# The eleven individual manuals (PRD 5.1) — ffmpeg-all.html is excluded on
# purpose (its overlapping content would duplicate the individual manuals).
MANUALS = ["ffmpeg", "ffprobe", "ffmpeg-filters", "ffmpeg-codecs",
           "ffmpeg-formats", "ffmpeg-utils", "ffmpeg-scaler", "ffmpeg-resampler",
           "ffmpeg-bitstream-filters", "ffmpeg-protocols", "ffmpeg-devices"]

IDENT = re.compile(r"[A-Za-z0-9_.-]+\Z")
# The awk discriminators of build_facts.sh, as python fullmatches:
FLAGS_CODEC = re.compile(r"[DE.][DE.][VASDT.][I.][L.][S.]\Z")
FLAGS_ENCDEC = re.compile(r"[VAS][VASFPDB.]+\Z")
FLAGS_DEMUX = re.compile(r"[Dd.]+\Z")
FLAGS_MUX = re.compile(r"[E.d]+\Z")
PROTO = re.compile(r"[a-z0-9_.-]+\Z")


def now_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def fetch_docs(docs_dir: pathlib.Path) -> None:
    docs_dir.mkdir(parents=True, exist_ok=True)
    for m in MANUALS:
        url = f"https://ffmpeg.org/{m}.html"
        print(f"  docs: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "fass-rag-corpus"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
        except Exception:
            # Windows venv pythons can miss the machine root store (urllib
            # fails cert-verify where Schannel succeeds) - curl.exe is the
            # native fallback
            proc = subprocess.run(
                ["curl.exe", "-fsSL", "--max-time", "180", url],
                capture_output=True)
            if proc.returncode != 0 or not proc.stdout:
                raise SystemExit(f"fetch failed: {url}")
            body = proc.stdout
        if not body:
            raise SystemExit(f"missing or empty manual: {url}")
        (docs_dir / f"{m}.html").write_bytes(body)
    got = len(list(docs_dir.glob("*.html")))
    print(f"docs: {got}/11 manuals in place")


def capture(ff: str, outdir: pathlib.Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)

    def run(args: list[str], name: str, check: bool = False) -> None:
        with open(outdir / name, "wb") as fh:
            rc = subprocess.run([ff, *args], stdout=fh,
                                stderr=subprocess.STDOUT).returncode
        if check and rc != 0:
            raise SystemExit(f"{ff} {' '.join(args)} failed (rc={rc})")

    def names(src: str, keep) -> list[str]:
        out = []
        for line in (outdir / src).read_text("utf-8", "replace").splitlines():
            f = line.split()
            if len(f) >= 2 and keep(f):
                out.append(f[1])
        return out

    # ---- the six list captures + the two bare name lists (sh order) ----
    run(["-version"], "version.txt", check=True)
    run(["-h", "full"], "h-full.txt")
    run(["-filters"], "filters.txt")
    run(["-encoders"], "encoders.txt")
    run(["-muxers"], "muxers.txt")
    run(["-bsfs"], "bsfs.txt")

    # per-filter help: the args column always contains "->" (V->V, A|V->...)
    def filt(f):
        return len(f) >= 3 and "->" in f[2] and IDENT.match(f[1])
    filters = names("filters.txt", filt)
    (outdir / "filter-names.txt").write_text("\n".join(filters) + "\n", "utf-8")
    for x in filters:
        run(["-h", f"filter={x}"], f"filter-{x}.txt")

    # per-encoder / per-decoder help: the V/A/S flags column is the
    # discriminator; name==codec names carry no "(codec X)" suffix (2026-11-15)
    def encdec(f):
        return FLAGS_ENCDEC.match(f[0]) and IDENT.match(f[1])
    for src, kind in (("encoders.txt", "encoder"), ("decoders.txt", "decoder")):
        if kind == "decoder":
            run(["-decoders"], "decoders.txt")
        got = names(src, encdec)
        (outdir / f"{kind}-names.txt").write_text("\n".join(got) + "\n", "utf-8")
        for x in got:
            run(["-h", f"{kind}={x}"], f"{kind}-{x}.txt")

    # codec-name table: -codecs is the only build-help output where a CODEC
    # name appears (distinct from the encoder/decoder names) — one one-line
    # file per codec, chunked as a build_help_codec component.
    run(["-codecs"], "codecs.txt")
    codecs = names("codecs.txt", lambda f: FLAGS_CODEC.match(f[0]) and IDENT.match(f[1]))
    (outdir / "codec-names.txt").write_text("\n".join(codecs) + "\n", "utf-8")
    codec_lines = (outdir / "codecs.txt").read_text("utf-8", "replace").splitlines()
    for c in codecs:
        line = ""
        for ln in codec_lines:
            f = ln.split()
            if len(f) >= 2 and f[1] == c:
                line = ln.rstrip(" \t")
                break
        (outdir / f"codec-{c}.txt").write_text(line + "\n", "utf-8")

    # demuxer/muxer help: the 3-char D/E/d flags column (NOT the V/A/S one)
    run(["-demuxers"], "demuxers.txt")
    demux = names("demuxers.txt", lambda f: FLAGS_DEMUX.match(f[0]) and "D" in f[0]
                  and IDENT.match(f[1]))
    (outdir / "demuxer-names.txt").write_text("\n".join(demux) + "\n", "utf-8")
    for x in demux:
        run(["-h", f"demuxer={x}"], f"demuxer-{x}.txt")

    mux = names("muxers.txt", lambda f: FLAGS_MUX.match(f[0]) and "E" in f[0]
                and IDENT.match(f[1]))
    (outdir / "muxer-names.txt").write_text("\n".join(mux) + "\n", "utf-8")
    for x in mux:
        run(["-h", f"muxer={x}"], f"muxer-{x}.txt")

    # protocols: bare 2-space-indented names under Input:/Output: headers
    run(["-protocols"], "protocols.txt")
    proto = []
    for line in (outdir / "protocols.txt").read_text("utf-8", "replace").splitlines():
        f = line.split()
        if len(f) == 1 and PROTO.match(f[0]):
            proto.append(f[0])
    (outdir / "protocol-names.txt").write_text("\n".join(proto) + "\n", "utf-8")

    n = len(list(outdir.glob("*")))
    print(f"build-facts: {n} files ({len(filters)} filters, "
          f"{len(names('encoders.txt', encdec))} encoders, "
          f"{len(names('decoders.txt', encdec))} decoders, {len(demux)} demuxers, "
          f"{len(mux)} muxers, {len(proto)} protocols, {len(codecs)} codecs)")


def write_manifests(corpus: pathlib.Path, version: str) -> None:
    def sha(p: pathlib.Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    built = now_utc()
    docs = sorted((corpus / "docs").glob("*.html"))
    manuals = [d for d in docs if d.name != "ffmpeg-nl-guide.html"]
    assert len(manuals) == 11, f"expected 11 manuals, found {len(manuals)}"
    assert any(d.name == "ffmpeg-nl-guide.html" for d in docs), "authored guide missing from docs/"
    source = json.loads((corpus / "_build" / "source.json").read_text("utf-8"))

    manifest = {
        "corpus_id": f"ffmpeg-{version}",
        "version_status": "live-site",
        "source_kind": "manual",
        "source": source,
        "built_at": built,
        "parser_version": None,
        "documents": [{"name": p.name, "sha256": sha(p), "bytes": p.stat().st_size}
                      for p in docs],
        "total_chunks": None,
        "index_generation": 1,
    }
    (corpus / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", "utf-8")

    bf = sorted((corpus / "build-facts").glob("*.txt"))
    build_identity = (corpus / "build-facts" / "version.txt").read_text(
        "utf-8", "replace").splitlines()[0].strip()
    bf_manifest = {
        "corpus_id": f"ffmpeg-{version}-build-help",
        "version_status": "live-site",
        "source_kind": "build_help",
        "source": {**source, "build_identity": build_identity},
        "built_at": built,
        "parser_version": None,
        "documents": [{"name": p.name, "sha256": sha(p), "bytes": p.stat().st_size}
                      for p in bf],
        "total_chunks": None,
        "index_generation": 1,
    }
    (corpus / "build-facts" / "manifest.json").write_text(
        json.dumps(bf_manifest, indent=2) + "\n", "utf-8")
    print(f"manifests: ffmpeg-{version} ({len(docs)} docs: 11 manuals + authored guide) + "
          f"ffmpeg-{version}-build-help ({len(bf)} files) [{build_identity}]")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ff", default="ffmpeg",
                    help="ffmpeg executable to capture build-facts from "
                         "(default: ffmpeg on PATH)")
    ap.add_argument("--corpus-dir",
                    default=str(pathlib.Path(__file__).resolve().parent.parent
                                / "rag" / "corpus" / "ffmpeg-9.1"))
    ap.add_argument("--skip-docs", action="store_true",
                    help="keep docs/ (and source.json), re-capture build-facts only")
    args = ap.parse_args()

    corpus = pathlib.Path(args.corpus_dir)
    docs, bf, build = corpus / "docs", corpus / "build-facts", corpus / "_build"

    if not args.skip_docs:
        for d in (docs, bf, build):   # the sh tool's rm -rf: rebuild from scratch
            if d.is_dir():
                for p in sorted(d.rglob("*"), reverse=True):
                    p.unlink() if p.is_file() else p.rmdir()
                d.rmdir()
        print("docs: fetching ffmpeg.org manuals")
        fetch_docs(docs)
    # authored companion (committed in rag/corpus/authored/, sha256 in
    # BUILD-RECIPE.md) — part of the corpus on every rebuild, --skip-docs too
    guide = (pathlib.Path(__file__).resolve().parents[1]
             / "rag" / "corpus" / "authored" / "ffmpeg-nl-guide.html")
    shutil.copyfile(guide, docs / guide.name)
    if not (build / "source.json").is_file():
        # also on --skip-docs: the manifest step needs the source block
        build.mkdir(parents=True, exist_ok=True)
        (build / "source.json").write_text(json.dumps({
            "type": "live-site",
            "base_url": "https://ffmpeg.org",
            "documentation_page": "https://ffmpeg.org/documentation.html",
            "note": "live HTML from ffmpeg.org (user directive) — not a pinned "
                    "release artifact",
            "fetched_at": now_utc(),
        }, indent=2) + "\n", "utf-8")

    print(f"build-facts: capturing from {args.ff}")
    capture(args.ff, bf)
    # The corpus version derives from the directory name (ffmpeg-9.1 ->
    # "9.1"): one builder, every corpus — the live corpus is 9.1 (2026-12-04,
    # 9.0.2 dropped).
    version = corpus.name.split("ffmpeg-", 1)[1]
    write_manifests(corpus, version)
    print(f"DONE: {corpus}")
    print(f"next: python -m rag.ingest --corpus-dir {corpus}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
