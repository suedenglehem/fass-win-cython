#!/usr/bin/env bash
# RAG CORPUS UPDATER — the main script (Dede, 2026-11-26).
#
# Private pipeline, run on this box only, once in a while, whenever a new
# FFmpeg version shows up on ffmpeg.org:
#
#   1. DETECT the version the live site documents (download.html release
#      banner) and parse the page list out of the "Components
#      Documentation" section of https://ffmpeg.org/documentation.html.
#   2. FETCH those pages INCREMENTALLY into the corpus — only pages whose
#      bytes changed are rewritten; a brand-new FFmpeg version gets a new
#      rag/corpus/ffmpeg-<v>/ directory while the previous live corpus
#      STAYS (the serving side selects by the probed build: dropping the
#      old one before the fass image carries the new binary would degrade
#      every answer to the 6.1.1 "nearest" corpus).
#   3. FACTS: refresh the build-help capture from the fass image's ffmpeg
#      through the very same rag/tools/build_facts.sh contract — file by
#      file, so options that ceased to exist are REMOVED and new ones are
#      ADDED to the corpus ("incrementally work on existing corpus, add
#      and remove next and non existent options").
#   4. INGEST only the identities whose documents moved (immutable
#      generations; the previous one stays on disk for rollback).
#   5. REPORT option coverage against rag/options.txt — before vs after,
#      plus the ADDED / REMOVED / still-missing option sets.
#   6. Rebuild the PUBLIC rag artifacts: cythonized wheel via
#      scripts/thon_build_rag.sh (-> dist-rag/) and the fass-rag image
#      from docker/Dockerfile.rag.pub with the NEW corpus baked in, then
#      a throwaway-container smoke test. Local tagging only — this script
#      NEVER pushes to Docker Hub and NEVER touches the running stack.
#   7. PROPAGATE the tool code and corpus manifests to the parent fass
#      project (../fass, override with FASS_PARENT_DIR).
#
#   usage: rag/update_rag.sh [--version V] [--skip-facts] [--no-docker]
#                            [--no-propagate] [--drop-old-live] [--strict]
#     --version V      pretend the site documents V (testing the new-version
#                      path against a local corpus dir you prepared)
#     --skip-facts     docs only (facts stay on their current capture)
#     --no-docker      stop after the report (no wheel, no image)
#     --no-propagate   keep the change inside this repo
#     --drop-old-live  after a version-up, also delete the previous live
#                      corpus (only once the fass image probes the new V!)
#     --strict         fail if options.txt coverage dropped
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

VENV=${VENV:-.venv}
PY="$VENV/bin/python"
RAG_IMAGE=${FASS_RAG_FACTS_IMAGE:-boris271142/fass:latest}
RAG_LOCAL_TAG=${FASS_RAG_LOCAL_TAG:-boris271142/fass-rag:latest}
[[ -x "$PY" ]] || { echo "update_rag: no $PY — run with VENV=..." >&2; exit 1; }

SKIP_FACTS=0 NO_DOCKER=0 NO_PROPAGATE=0 DROP_OLD=0 STRICT="" OVERRIDE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)      OVERRIDE=$2; shift 2 ;;
        --skip-facts)   SKIP_FACTS=1; shift ;;
        --no-docker)    NO_DOCKER=1; shift ;;
        --no-propagate) NO_PROPAGATE=1; shift ;;
        --drop-old-live) DROP_OLD=1; shift ;;
        --strict)       STRICT=--strict; shift ;;
        *) echo "update_rag: unknown flag $1" >&2; exit 2 ;;
    esac
done

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
WORK=rag/corpus/_update/run-$STAMP
mkdir -p "$WORK"
say() { printf '\n=== update_rag: %s\n' "$*"; }

# ---------------------------------------------------------- 1. detect
say "1/7 detect the live site"
"$PY" -m rag.update detect --out "$WORK/detect.json" >/dev/null 2>&1
SITE=${OVERRIDE:-$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/detect.json"))["site_version"])')}
say "site documents FFmpeg $SITE"

# Which corpus is the live-site one today? (largest version if several)
read -r LIVE_DIR LIVE_VER < <("$PY" - <<'PYX'
import pathlib, json, sys
sys.path.insert(0, ".")
from rag.update import version_tuple
best = None
for m in pathlib.Path("rag/corpus").glob("*/manifest.json"):
    d = json.loads(m.read_text())
    if d.get("version_status") != "live-site":
        continue
    v = d["corpus_id"].replace("ffmpeg-", "", 1)
    if best is None or version_tuple(v) > version_tuple(best[1]):
        best = (m.parent.name, v)
print(best[0], best[1]) if best else print("", "")
PYX
)
[[ -n "$LIVE_DIR" ]] || { echo "update_rag: no live-site corpus under rag/corpus" >&2; exit 1; }
say "current live corpus: $LIVE_DIR ($LIVE_VER)"

NEW=0
TARGET=$LIVE_DIR
if [[ "$SITE" != "$LIVE_VER" ]]; then
    NEW=1
    TARGET=ffmpeg-$SITE
    [[ -e rag/corpus/$TARGET ]] && { echo "update_rag: rag/corpus/$TARGET already exists (drop --version?)" >&2; exit 1; }
    say "VERSION-UP: creating rag/corpus/$TARGET (keeping $LIVE_DIR until the fass image probes $SITE)"
else
    say "in-place update of $TARGET (site and corpus agree on $SITE)"
fi

# ---------------------------------------------------------- 2. fetch docs
say "2/7 fetch Components Documentation (+ffmpeg/ffprobe manuals), incremental"
NEWFLAG=()
[[ $NEW == 1 ]] && NEWFLAG=(--new)
"$PY" -m rag.update fetch --corpus-dir "rag/corpus/$TARGET" "${NEWFLAG[@]}" \
    --all-corpora --detect-json "$WORK/detect.json" --out "$WORK/fetch.json" \
    > "$WORK/fetch.out" 2>&1 || { cat "$WORK/fetch.out"; exit 1; }
cat "$WORK/fetch.out"
python_changed=$("$PY" -c 'import json;d=json.load(open("'"$WORK"'/fetch.json"));print(len(d["changed"])+len(d["added_pages"])+(1 if d.get("authored")=="staged" else 0))')
total_docs=$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/fetch.json"))["total_docs"])')
echo "docs moved: $python_changed of $total_docs pages"

# ---------------------------------------------------------- 3. facts
FACTS_MOVED=0
if [[ $SKIP_FACTS == 0 ]]; then
    say "3/7 refresh build-help facts from $RAG_IMAGE, incremental"
    "$PY" -m rag.update facts --corpus-dir "rag/corpus/$TARGET" \
        --image "$RAG_IMAGE" --staging "$WORK/facts-staging" --out "$WORK/facts.json" \
        > "$WORK/facts.out" 2>&1 || { rc=$?; cat "$WORK/facts.out"; exit $rc; }
    "$PY" -c 'import json;d=json.load(open("'"$WORK"'/facts.json"));print("facts:",d["capture_version"],"| added",d["added"],"changed",d["changed"],"removed",len(d["removed"]))'
    CAPT=$("$PY" -c 'import json;print(json.load(open("'"$WORK"'/facts.json"))["capture_version"] or "")')
    if [[ -n "$CAPT" && "$CAPT" != "$SITE" ]]; then
        say "NOTE: the capture is FFmpeg $CAPT but the site documents $SITE —"
        echo "facts stay authoritative for the captured build; re-run this"
        echo "script after the fass image moves to $SITE (docs will skip, facts will move)."
    fi
    FACTS_MOVED=$("$PY" -c 'import json;d=json.load(open("'"$WORK"'/facts.json"));print(1 if (d["added"] or d["changed"] or d["removed"]) else 0)')
else
    say "3/7 facts skipped (--skip-facts)"
fi

# ---------------------------------------------------------- 4. ingest
say "4/7 ingest (only what moved; old generation stays for rollback)"
KINDS=""
[[ $NEW == 1 ]] && KINDS="manual,build_help"
if [[ $NEW == 0 ]]; then
    [[ $python_changed -gt 0 ]] && KINDS="manual"
    if [[ $FACTS_MOVED == 1 ]]; then
        KINDS="${KINDS:+$KINDS,}build_help"
    fi
fi
# The immutable-generation guard rejects active+1 when older experiments
# left gen-N dirs that were never activated. Never delete those dirs —
# number PAST them instead (explicit --generation, single-kind only:
# rag.ingest applies one number to all kinds it is given).
next_gen() {
    "$PY" - "$1" "$2" <<'PYX'
import json, pathlib, re, sys
cd, kind = pathlib.Path(sys.argv[1]), sys.argv[2]
act, mx = 0, 0
gp = cd / "chunks" / kind / "generations.json"
if gp.is_file():
    act = int(json.loads(gp.read_text(encoding="utf-8"))["active"])
    mx = act
for d in (cd / "chunks" / kind).glob("gen-*"):
    m = re.fullmatch(r"gen-(\d+)", d.name)
    if m:
        mx = max(mx, int(m.group(1)))
print(max(act, mx) + 1)
PYX
}
if [[ -n "$KINDS" ]]; then
    GENFLAG=()
    if [[ $KINDS != *,* ]]; then
        kinddir=${KINDS//_/-}
        GENFLAG=(--generation "$(next_gen "rag/corpus/$TARGET" "$kinddir")")
    fi
    # shellcheck disable=SC2178
    "$VENV/bin/python" -m rag.ingest --corpus-dir "rag/corpus/$TARGET" \
        --kinds "$KINDS" "${GENFLAG[@]}" 2>&1 | tee "$WORK/ingest.out"
else
    echo "nothing moved — corpus already current, no new generation burned"
fi
# Catch-up: every OTHER corpus whose manual manifest no longer matches its
# active generation (e.g. the authored companion was just staged, or a
# previous run staged it but died before the ingest). Manual identity only.
for mpath in rag/corpus/*/manifest.json; do
    s=$(basename "$(dirname "$mpath")")
    [[ $s == "$TARGET" ]] && continue
    needs=$("$PY" - "$mpath" <<'PYX'
import json, pathlib, sys
mpath = pathlib.Path(sys.argv[1])
ndocs = len(json.loads(mpath.read_text(encoding="utf-8")).get("documents", []))
gp = mpath.parent / "chunks" / "manual" / "generations.json"
if gp.is_file():
    g = json.loads(gp.read_text(encoding="utf-8"))
    act = int(g["active"])
    h = next((x for x in reversed(g["history"]) if int(x["generation"]) == act), {})
    if int(h.get("documents", -1)) == ndocs:
        sys.exit(1)
sys.exit(0)
PYX
) && {
        say "ingest $s (manual docs drifted from its active generation)"
        cdir=$(dirname "$mpath")
        "$VENV/bin/python" -m rag.ingest --corpus-dir "$cdir" \
            --kinds manual --generation "$(next_gen "$cdir" manual)" \
            2>&1 | tee "$WORK/ingest-$s.out"
    }
done

# ---------------------------------------------------------- 5. report
say "5/7 option-coverage report vs rag/options.txt"
BASE=()
if [[ $NEW == 1 ]]; then
    [[ -d rag/corpus/$LIVE_DIR ]] && BASE=(--baseline-corpus "$LIVE_DIR")
fi
"$PY" -m rag.update report --corpus-dir "rag/corpus/$TARGET" "${BASE[@]}" \
    --out "$WORK" ${STRICT:-} | tee "$WORK/report.txt"

# ------------------------------------------- 6. public artifacts (image)
if [[ $DROP_OLD == 1 && $NEW == 1 ]]; then
    say "dropping previous live corpus $LIVE_DIR (--drop-old-live)"
    rm -rf "rag/corpus/$LIVE_DIR"
    LIVE_DIR=
fi

say "6/7 regenerate docker/Dockerfile.rag.pub corpus block"
CORPORA=$("$PY" - <<'PYX'
import pathlib, sys
sys.path.insert(0, ".")
from rag.update import version_tuple
ids = [m.parent.name for m in pathlib.Path("rag/corpus").glob("*/manifest.json")]
print(" ".join(sorted(ids, key=lambda c: version_tuple(c.replace("ffmpeg-", "", 1)), reverse=True)))
PYX
)
# Which corpus does the server LOAD by default? The one the build that
# answers probes exactly — i.e. the version the facts were just captured
# from (a brand-new live corpus is baked for the future, but loading it
# while the fass binary still probes the old release would make every
# fass query a CorpusMismatch). With --skip-facts the truth is what the
# freshest corpus's build-facts manifest RECORDS as its build_identity —
# never merely "the corpus this run touched".
LOAD_DIR=""
if [[ -z "${CAPT:-}" ]]; then
    CAPT=$("$PY" - "$TARGET" <<'PYX'
import json, pathlib, sys
mpath = pathlib.Path("rag/corpus") / sys.argv[1] / "build-facts" / "manifest.json"
try:
    bi = json.loads(mpath.read_text(encoding="utf-8"))["source"]["build_identity"]
    print(bi.replace("ffmpeg version", "").strip().split()[0].split("-")[0])
except Exception:
    pass
PYX
)
fi
if [[ -n "${CAPT:-}" ]]; then
    LOAD_DIR=ffmpeg-$CAPT
    [[ -f rag/corpus/$LOAD_DIR/manifest.json ]] || LOAD_DIR=
fi
[[ -n "$LOAD_DIR" ]] || LOAD_DIR=$TARGET
say "server will load $LOAD_DIR by default (capture $CAPT, new corpus $TARGET)"
# shellcheck disable=SC2086
"$PY" -m rag.update dockerfile --corpora $CORPORA --live "$LOAD_DIR" \
    --file docker/Dockerfile.rag.pub --write > "$WORK/dockerfile.out"
tail -n 3 "$WORK/dockerfile.out"

if [[ $NO_DOCKER == 0 ]]; then
    say "wheel: scripts/thon_build_rag.sh -> dist-rag/"
    VENV="$VENV" scripts/thon_build_rag.sh

    if docker image inspect "$RAG_LOCAL_TAG" >/dev/null 2>&1; then
        RB=boris271142/fass-rag:rollback-$STAMP
        docker tag "$RAG_LOCAL_TAG" "$RB"
        echo "local rollback tag: $RB (previous image keeps serving until you recreate)"
    fi
    say "image: build fass-rag (corpus baked in) — LOCAL only, never pushed here"
    docker buildx build --provenance=false --sbom=false --load \
        -f docker/Dockerfile.rag.pub -t "$RAG_LOCAL_TAG" . > "$WORK/docker-build.log" 2>&1 \
        || { tail -30 "$WORK/docker-build.log"; exit 1; }
    tail -2 "$WORK/docker-build.log"

    say "smoke: throwaway container"
    SMOKE=rag-smoke-$STAMP
    docker run -d --rm --name "$SMOKE" -p 127.0.0.1:18101:8100 "$RAG_LOCAL_TAG" >/dev/null
    ok=0
    for _ in $(seq 1 60); do
        curl -fsS "http://127.0.0.1:18101/readyz" > "$WORK/readyz.json" 2>/dev/null && { ok=1; break; }
        sleep 2
    done
    [[ $ok == 1 ]] || { docker logs "$SMOKE" 2>&1 | tail -20; docker stop "$SMOKE" >/dev/null; exit 1; }
    "$PY" -c 'import json;d=json.load(open("'"$WORK"'/readyz.json"));print("readyz:",d["corpus_id"],"|",json.dumps(d["kinds"]))'
    curl -fsS "http://127.0.0.1:18101/v1/corpora" > "$WORK/corpora.json"
    "$PY" -c 'import json;print("corpora baked:",[c["corpus_id"] for c in json.load(open("'"$WORK"'/corpora.json"))["corpora"]])'
    docker stop "$SMOKE" >/dev/null
else
    say "6/7 docker stage skipped (--no-docker)"
fi

# ---------------------------------------------------------- 7. propagate
if [[ $NO_PROPAGATE == 0 ]]; then
    REPO=$(pwd -P)
    PARENT=$(cd "$REPO/.." && pwd -P)/fass
    [[ -n "${FASS_PARENT_DIR:-}" ]] && PARENT=$(cd "${FASS_PARENT_DIR}" && pwd -P)
    if [[ "$PARENT" == "$REPO" || ! -d "$PARENT/rag" ]]; then
        say "7/7 parent propagation skipped (parent fass tree not found)"
    else
        say "7/7 propagate the updater + corpus manifests to $PARENT"
        mkdir -p "$PARENT/rag/update"
        cp -a rag/update/__init__.py rag/update/__main__.py rag/update/detect.py \
              rag/update/fetch.py rag/update/report.py rag/update/dockerfile.py \
              "$PARENT/rag/update/"
        cp -a rag/update_rag.sh "$PARENT/rag/"
        for mf in rag/corpus/*/manifest.json rag/corpus/*/build-facts/manifest.json; do
            [[ -f $mf ]] || continue
            mkdir -p "$PARENT/$(dirname "$mf")"
            if cmp -s "$mf" "$PARENT/$mf"; then :; else cp -a "$mf" "$PARENT/$mf"; echo "  synced $mf"; fi
        done
    fi
else
    say "7/7 propagation skipped (--no-propagate)"
fi

say "DONE — corpus $TARGET (site $SITE); reports under $WORK"
echo "not pushed to Docker Hub by design (private pipeline); push manually if the new image should go public"
echo "remember: rag/corpus/BUILD-RECIPE.md documents the per-corpus provenance — update its prose, then commit thorn+parent"
