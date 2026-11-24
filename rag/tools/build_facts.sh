#!/bin/sh
# Capture the build-facts corpus (source_kind: build_help) from an ffmpeg
# binary into $OUTDIR. Used by build_corpus.sh for all three corpora:
#   - 6.1.1: host binary (FF=ffmpeg)
#   - 9.0.1: inside the verification docker image (FF=ffmpeg in-container)
#   - 9.0.2: inside the live fass image itself (the corpus must match the
#            current fass build — user directive 2026-11-13)
#
# Env: OUTDIR (required), FF (ffmpeg command prefix, default "ffmpeg").
# Every capture is `cmd 2>&1 > file` so stderr diagnostics are kept too —
# the build-facts corpus is authoritative for THAT build, quirks included.
set -e

OUTDIR="${OUTDIR:?OUTDIR not set}"
FF="${FF:-ffmpeg}"

mkdir -p "$OUTDIR"
"$FF" -version > "$OUTDIR/version.txt" 2>&1
"$FF" -h full > "$OUTDIR/h-full.txt" 2>&1
"$FF" -filters > "$OUTDIR/filters.txt" 2>&1
"$FF" -encoders > "$OUTDIR/encoders.txt" 2>&1
"$FF" -muxers > "$OUTDIR/muxers.txt" 2>&1
"$FF" -bsfs > "$OUTDIR/bsfs.txt" 2>&1

# One help capture per filter the build itself reports. The -filters list
# format is "<flags> <name> <args> <desc>" where <args> always contains "->"
# (e.g. V->V, A->A, V|A->V|A) — that column is the discriminator.
awk 'NF>=3 && $3 ~ /->/ {print $2}' "$OUTDIR/filters.txt" > "$OUTDIR/filter-names.txt"
while IFS= read -r f; do
    [ -n "$f" ] || continue
    "$FF" -h filter="$f" > "$OUTDIR/filter-$f.txt" 2>&1 || true
done < "$OUTDIR/filter-names.txt"

# One help capture per encoder AND per decoder the build itself reports.
# The -encoders / -decoders list line is "<flags> <name> [(codec X)]" where
# <flags> is the V/A/S column with literal dots and optional D/F/S/P/T/B
# capability letters (V....., VFS..D) — the flags column IS the
# discriminator. Do NOT require the "(codec X)" suffix: encoders whose
# name equals the codec name (pcm_*, mpeg2video, eac3, ...) print no
# suffix, and the old /\(codec/ filter dropped them all (2026-11-15: 151
# of 199 encoders were missing from the corpus). The identifier guard on
# $2 rejects the legend lines ("V..... = Video").
ENCDEC_NAME_AWK='NF>=2 && $1 ~ /^[VAS][VASFPDB.]+$/ && $2 ~ /^[A-Za-z0-9_.-]+$/ {print $2}'
awk "$ENCDEC_NAME_AWK" "$OUTDIR/encoders.txt" > "$OUTDIR/encoder-names.txt"
while IFS= read -r e; do
    [ -n "$e" ] || continue
    "$FF" -h encoder="$e" > "$OUTDIR/encoder-$e.txt" 2>&1 || true
done < "$OUTDIR/encoder-names.txt"

"$FF" -decoders > "$OUTDIR/decoders.txt" 2>&1
awk "$ENCDEC_NAME_AWK" "$OUTDIR/decoders.txt" > "$OUTDIR/decoder-names.txt"
while IFS= read -r d; do
    [ -n "$d" ] || continue
    "$FF" -h decoder="$d" > "$OUTDIR/decoder-$d.txt" 2>&1 || true
done < "$OUTDIR/decoder-names.txt"

# Codec-name table: `ffmpeg -codecs` rows are
# "<flags> <name> [description] [(decoders: x y)] [(encoders: z)]" where
# <flags> is a 6-char D/. E/. V/A/S/D/T I L S column. The NAME column is
# the codec name — DISTINCT from the encoder/decoder names that implement
# it (smackvideo vs smackvid) — and -codecs is the ONLY build-help output
# where a codec name appears (2026-11-15: codec words like smackvideo,
# cscd, mp4als came back partial/empty because build-facts never captured
# -codecs). One one-line file per codec: codec-<name>.txt, chunked as a
# build_help_codec component so the codec name gets the exact-component
# boost. Legend lines (" D..... = Decoding supported") fail the $2
# identifier guard; "-------" is NF==1.
"$FF" -codecs > "$OUTDIR/codecs.txt" 2>&1
CODEC_NAME_AWK='NF>=2 && $1 ~ /^[DE.][DE.][VASDT.][I.][L.][S.]$/ && $2 ~ /^[A-Za-z0-9_.-]+$/ {print $2}'
awk "$CODEC_NAME_AWK" "$OUTDIR/codecs.txt" > "$OUTDIR/codec-names.txt"
while IFS= read -r c; do
    [ -n "$c" ] || continue
    awk -v n="$c" 'NF>=2 && $2 == n {sub(/[ \t]+$/, ""); print; exit}' "$OUTDIR/codecs.txt" > "$OUTDIR/codec-$c.txt"
done < "$OUTDIR/codec-names.txt"

# One help capture per DEMUXER and per MUXER the build itself reports.
# FFmpeg 9.0.2 list format ("-formats"/"-demuxers"/"-muxers" share the
# "Formats:" header): "<flags> <name>" where <flags> is a 3-char D/E/d
# column (" D  ", "  E", "..d") — D=demuxing, E=muxing, d=device. This is
# NOT the V/A/S flags column of -encoders/-decoders; an awk keyed on V/A/S
# matches nothing here (2026-11-15: the first demuxer/muxer pass silently
# captured 0 names). The legend lines (" D.. = Demuxing supported") are
# rejected by the identifier guard on $2.
"$FF" -demuxers > "$OUTDIR/demuxers.txt" 2>&1
awk 'NF>=2 && $1 ~ /^[Dd.]+$/ && $1 ~ /D/ && $2 ~ /^[A-Za-z0-9_.-]+$/ {print $2}' "$OUTDIR/demuxers.txt" > "$OUTDIR/demuxer-names.txt"
while IFS= read -r x; do
    [ -n "$x" ] || continue
    "$FF" -h demuxer="$x" > "$OUTDIR/demuxer-$x.txt" 2>&1 || true
done < "$OUTDIR/demuxer-names.txt"

awk 'NF>=2 && $1 ~ /^[E.d]+$/ && $1 ~ /E/ && $2 ~ /^[A-Za-z0-9_.-]+$/ {print $2}' "$OUTDIR/muxers.txt" > "$OUTDIR/muxer-names.txt"
while IFS= read -r x; do
    [ -n "$x" ] || continue
    "$FF" -h muxer="$x" > "$OUTDIR/muxer-$x.txt" 2>&1 || true
done < "$OUTDIR/muxer-names.txt"

# Protocol list: "Input:"/"Output:" sections of bare 2-space-indented names
# (no flags column). NF==1 + lowercase-identifier guard skips the headers.
"$FF" -protocols > "$OUTDIR/protocols.txt" 2>&1
awk 'NF==1 && $1 ~ /^[a-z0-9_.-]+$/ {print $1}' "$OUTDIR/protocols.txt" > "$OUTDIR/protocol-names.txt"

echo "build-facts: $(ls "$OUTDIR" | wc -l) files ($(wc -l < "$OUTDIR/filter-names.txt") filters, $(wc -l < "$OUTDIR/encoder-names.txt") encoders, $(wc -l < "$OUTDIR/decoder-names.txt") decoders, $(wc -l < "$OUTDIR/demuxer-names.txt") demuxers, $(wc -l < "$OUTDIR/muxer-names.txt") muxers, $(wc -l < "$OUTDIR/protocol-names.txt") protocols, $(wc -l < "$OUTDIR/codec-names.txt") codecs)"
