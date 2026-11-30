r"""Build the searchable /ffmpeg_full.html page from a captured
`ffmpeg -h full` dump.

Shared core behind both generators (Dede's rule 2026-11-28: the page
must describe the ffmpeg build the deployment ACTUALLY carries):

  scripts/gen_ffmpeg_doc.sh          — the docker/Linux flow: captures
                                       `-h full` from the base image and
                                       runs this with the image as source.
  windows\gen-ffmpeg-doc.ps1         — the native Windows flow: resolves
                                       the bundled ffmpeg the server will
                                       run (the serve.ps1 PATH rule) and
                                       runs this with the exe as source.

Reads:  RAW_FILE (the `-h full` capture), VER_FILE (the `-version` first
line). Writes: OUT_FILE. Label/context envs (optional): IMG_TAG (source
id shown in the header), IMG_LABEL ("image" by default, "build" for a
native exe), SCOPE (the sentence fragment describing where the build
runs), GEN_DATE.
"""
import html
import os
import re

# utf-8-sig: the native ps1 writer (Out-File -Encoding utf8 on PS 5.1)
# prefixes a BOM — it must never leak into the page.
raw = open(os.environ["RAW_FILE"], encoding="utf-8-sig", errors="replace").read().splitlines()
ver = open(os.environ["VER_FILE"], encoding="utf-8-sig", errors="replace").read().strip()
image = os.environ.get("IMG_TAG", "") or "unknown ffmpeg build"
label = os.environ.get("IMG_LABEL", "image")
scope = os.environ.get("SCOPE", "inside its container")
out = os.environ["OUT_FILE"]
date = os.environ.get("GEN_DATE", "")

# Sections: a section starts at a column-0 line ending in ':' ("vca AVOptions:",
# "Global options ...:", ...); everything before the first one is the preamble.
sections = []           # (title, [lines]) — title None = preamble
raw = [l for l in raw if l.strip() != "Exiting with exit code 0"]
for line in raw:
    if line and not line[0].isspace() and line.endswith(":"):
        sections.append((line[:-1], []))
    elif sections:
        sections[-1][1].append(line)
    else:
        if sections and sections[0][0] is None:
            sections[0][1].append(line)
        else:
            sections.insert(0, (None, [line]))

opts_rx = re.compile(r"^\s+-{1,2}[A-Za-z0-9_\-.:]+")   # option line for the count
n_opts = sum(1 for _, body in sections for l in body if opts_rx.match(l))

parts = []
anchors, i = [], 0
for title, body in sections:
    if title is None:
        continue
    i += 1
    sid = f"s{i}"
    anchors.append((sid, title))
    parts.append(
        f'<section id="{sid}" data-t="{html.escape(title.lower())}">'
        f'<h2>{html.escape(title)}</h2><pre>{html.escape(chr(10).join(body).rstrip())}</pre></section>\n')
pre_body = html.escape(chr(10).join(sections[0][1]).rstrip())

opts = "\n".join(
    f'<option value="#{sid}">{html.escape(t)}</option>' for sid, t in anchors)

page = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ffmpeg options — full help (__DATE__)</title>
<style>
:root { --bg:#f9f9f9; --surface:#ffffff; --ink:#191919; --ink2:#666666;
        --border:rgba(11,11,11,.10); --head:#1b64be; --headink:#ffffff;
        --accent:#257de0; --code:#eef4fc; }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { --bg:#0b0b0b; --surface:#191919;
    --ink:#efefef; --ink2:#9c9c9c; --border:rgba(255,255,255,.10);
    --head:#2370cd; --headink:#ffffff; --accent:#338ced; --code:#17232f; } }
:root[data-theme="dark"] { --bg:#0b0b0b; --surface:#191919; --ink:#efefef;
  --ink2:#9c9c9c; --border:rgba(255,255,255,.10); --head:#2370cd;
  --headink:#ffffff; --accent:#338ced; --code:#17232f; }
body { margin:0; background:var(--bg); color:var(--ink);
  font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; }
header { position:sticky; top:0; z-index:2; background:var(--head);
  color:var(--headink); padding:10px 16px; display:flex; gap:12px;
  align-items:center; flex-wrap:wrap; }
header strong { font-size:16px; }
header .meta { font-size:12px; opacity:.85; }
header input, header select { font:inherit; padding:5px 8px; border-radius:6px;
  border:1px solid var(--border); background:var(--surface); color:var(--ink);
  min-width:180px; }
header .count { font-size:12px; opacity:.9; margin-left:auto; }
main { max-width:1080px; margin:0 auto; padding:16px; }
.intro { background:var(--surface); border:1px solid var(--border);
  border-radius:8px; padding:12px 16px; font-size:13px; color:var(--ink2); }
.intro code { background:var(--code); border-radius:4px; padding:1px 4px; }
section { background:var(--surface); border:1px solid var(--border);
  border-radius:8px; margin:10px 0; overflow:hidden; }
section h2 { margin:0; padding:8px 16px; font-size:14px; background:var(--code);
  border-bottom:1px solid var(--border); }
section pre { margin:0; padding:10px 16px; overflow-x:auto;
  font:12.5px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  white-space:pre; }
section:target { outline:2px solid var(--accent); }
.nomatch { display:none; padding:24px; color:var(--ink2); text-align:center; }
</style></head><body>
<header>
  <strong>ffmpeg options</strong>
  <span class="meta">__VER__ — __LABEL__ <span class="mono">__IMG__</span> — generated __DATE__</span>
  <select id="jump" title="jump to a section"><option value="">jump to section…</option>
__OPTS__
  </select>
  <input id="q" type="search" placeholder="search options — e.g. lowpass" autocomplete="off">
  <span class="count" id="count"></span>
</header>
<main>
<div class="intro">This is <code>ffmpeg -h full</code> from the build fass runs
__SCOPE__ — __NSECT__ sections, about __NOPT__ documented options:
global, per-file and per-stream CLI options, and every option of every encoder,
decoder, muxer, demuxer, filter, bitstream filter and protocol the build ships
(including the fork's <code>vca</code> / <code>vca_cuda</code> complexity
filters). Regenerated per deployment with <code>scripts/gen_ffmpeg_doc.sh
&lt;image&gt;</code> (docker) or <code>windows\\gen-ffmpeg-doc.ps1</code>
(native).</div>
<div id="sections">
__SECTIONS__
</div>
<pre class="intro" id="preamble" style="white-space:pre-wrap">__PRE__</pre>
<div class="nomatch" id="nomatch">no section matches the search</div>
</main>
<script>
var secs = Array.prototype.slice.call(document.querySelectorAll("#sections > section"));
var q = document.getElementById("q"), count = document.getElementById("count");
var nomatch = document.getElementById("nomatch");
function apply() {
  var v = q.value.trim().toLowerCase(), n = 0;
  secs.forEach(function (s) {
    var hit = !v || s.getAttribute("data-t").indexOf(v) >= 0 ||
              (s.textContent.toLowerCase().indexOf(v) >= 0);
    s.style.display = hit ? "" : "none";
    if (hit) n++;
  });
  count.textContent = v ? n + " of " + secs.length + " sections" : "";
  nomatch.style.display = (v && n === 0) ? "block" : "none";
}
q.addEventListener("input", apply);
document.getElementById("jump").addEventListener("change", function () {
  if (this.value) window.location.hash = this.value.slice(1);
});
count.textContent = secs.length + " sections";
</script>
</body></html>
"""
page = (page.replace("__VER__", html.escape(ver) if ver else "ffmpeg (version line unavailable)")
            .replace("__IMG__", html.escape(image))
            .replace("__LABEL__", html.escape(label))
            .replace("__SCOPE__", html.escape(scope))
            .replace("__DATE__", date)
            .replace("__OPTS__", opts)
            .replace("__SECTIONS__", "".join(parts))
            .replace("__NSECT__", str(len(anchors)))
            .replace("__NOPT__", str(n_opts))
            .replace("__PRE__", pre_body))
open(out, "w", encoding="utf-8").write(page)
print(f"{out}: {len(anchors)} sections, ~{n_opts} option lines, {len(page)//1024} KiB")
