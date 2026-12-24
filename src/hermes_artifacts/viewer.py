"""Branded viewer pages for artifacts.

One page shell (same look as the error pages and preview cards: ink #0b0d12,
violet accent, the Hermes mark) plus a body renderer per file kind:

  markdown  pandoc gfm (+alerts, math, task lists), TOC, copy buttons
  image     checkerboard stage, click to zoom; HEIC/TIFF get a JPEG for display
  pdf       inline viewer on desktop, page-1 preview card on phones
  video     native player with poster frame
  audio     native player over a violet waveform
  data      CSV/TSV as a sticky-header table, JSON pretty-printed
  code      highlighted source with line numbers
  text      wrapped plain text
  gallery   a folder without index.html: thumbnails + files
  file      anything else: a download card

render(src, dest, meta) writes dest/index.html (+ assets) and returns the kind.
The original file is always kept next to index.html for Download.
"""

import base64
import csv
import hashlib
import html
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from pathlib import Path
from urllib.parse import quote, unquote

log = logging.getLogger(__name__)
TOOL_TIMEOUT = 120  # seconds, for each external tool


class RenderError(RuntimeError):
    """The page itself could not be produced."""


def _template(name):
    return resources.files(__package__).joinpath("templates", name).read_text(encoding="utf-8")


def E(s):
    return html.escape(str(s), quote=True)


def U(name):
    """href/src for a relative file name: URL-encode, then HTML-escape."""
    return E(quote(str(name)))


RESERVED = {
    "index.html",
    "index.htm",
    "meta.json",
    "og.jpg",
    "apple-touch-icon.png",
    ".frame.json",
    ".hermes-viewer",
    ".staging",
    "view.jpg",
    "page1.png",
    "poster.jpg",
    "wave.png",
    "hermes-export.pdf",
    "hermes-export.docx",
}
SNIFF = 65536
csv.field_size_limit(sys.maxsize)

IMAGE = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".bmp", ".ico"}
IMAGE_CONVERT = {".heic", ".heif", ".tif", ".tiff"}  # not browser-native everywhere
VIDEO = {".mp4", ".m4v", ".webm", ".mov", ".ogv"}
AUDIO = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac", ".weba"}
MD = {".md", ".markdown"}
DATA = {".csv", ".tsv"}
PLAIN = {".txt", ".log", ".text", ""}
MAX_TEXT = 1_500_000  # bytes of text rendered inline
MAX_ROWS = 2000

LABEL = {
    "markdown": "Document",
    "image": "Image",
    "pdf": "PDF",
    "video": "Video",
    "audio": "Audio",
    "data": "Data",
    "code": "Code",
    "text": "Text",
    "gallery": "Folder",
    "file": "File",
    "html": "Page",
    "site": "Site",
}


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def run(cmd, timeout=TOOL_TIMEOUT, **kw):
    """Run a tool. A missing or hung tool is a failed result, not an exception, so
    optional extras (posters, thumbnails, Word export) can never stop a page."""
    try:
        env = os.environ | {"MAGICK_CONFIGURE_PATH": str(resources.files(__package__) / "magick")}
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, **kw)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"{cmd[0]} timed out")
    except OSError as e:
        return subprocess.CompletedProcess(cmd, 127, "", str(e))


# --------------------------------------------------------------------------- shell
CSS = _template("viewer.css")

JS = _template("viewer.js")

ICON = {
    "dl": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0-4-4m4 4 4-4M5 20h14"/></svg>',
    "open": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 4h6v6m0-6-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/></svg>',
    "link": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/></svg>',
}


def btn(href, label, icon, pri=False, download=False, newtab=False):
    a = " download" if download else ""
    a += ' target="_blank" rel="noopener"' if newtab else ""
    return f'<a class="btn{" pri" if pri else ""}" href="{U(href)}"{a}>{ICON[icon]}<span class="t">{E(label)}</span></a>'


def shell(meta, kind, body, *, actions="", facts=(), wide=False):
    """Full branded page. meta: title, note, version, when."""
    w = "1180px" if wide else "820px"
    share = f'<button class="btn" data-share>{ICON["link"]}<span class="t">Copy link</span></button>'
    fs = (
        [f"Updated {meta['when']}"]
        + ([f"v{meta['version']}"] if meta.get("version", 1) > 1 else [])
        + list(facts)
    )
    note = f'<p class="lede">{E(meta["note"])}</p>' if meta.get("note") else ""
    t = E(meta["title"])
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{PAGE_CSP}">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">'
        f'<meta name="robots" content="noindex,nofollow"><meta name="theme-color" content="#0b0d12">'
        f"<title>{t} · Hermes</title><style>:root{{--w:{w}}}{CSS}</style></head><body>"
        f'<header class="bar"><div class="brand"><img src="/__hermes/hermes.png" alt=""><span>Hermes</span></div>'
        f'<div class="sp"></div>{actions}{share}</header>'
        f'<div class="wrap"><section class="hero"><div class="kick">{LABEL.get(kind, kind.title())}</div>'
        f'<h1 class="title">{t}</h1><div class="meta">{"".join(f"<span>{E(x)}</span>" for x in fs)}</div>{note}</section>'
        f'<main class="body">{body}</main></div>'
        f'<footer class="foot"><hr>Shared with <a href="https://hermes-agent.nousresearch.com" rel="noopener">Hermes Agent</a></footer>'
        f"<script>{JS}</script></body></html>"
    )


# --------------------------------------------------------------------------- kinds
def safe_name(name):
    """Stored name for an uploaded file: no dotfiles (nginx hides them), no clash with generated files."""
    if name.startswith(".") or name in RESERVED:
        name = "file-" + name.lstrip(".")[-200:]
    return name


def unwanted(src, reserved):
    """copytree filter: hidden files, our own names, and symlinks (which could point
    outside the folder) never come along."""

    def skip(d, names):
        top = reserved if Path(d) == Path(src) else ()
        return [n for n in names if n.startswith(".") or n in top or (Path(d) / n).is_symlink()]

    return skip


def copy_original(src, dest):
    name = safe_name(src.name)
    shutil.copy2(src, dest / name)
    return name


def read_head(src, n):
    with open(src, "rb") as f:
        return f.read(n)


def is_text(src):
    b = read_head(src, SNIFF)
    if b"\x00" in b:
        return False
    try:
        b.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start >= len(b) - 4  # cut mid-character at the edge


# Mermaid diagrams via pele (served as /__hermes/pele.js).
PELE = _template("diagrams.html")

DOCX_IMAGE_FILTER = _template("docx-images.lua")


def with_diagrams(out):
    return out + PELE if '<pre class="mermaid">' in out else out


# Viewer pages are exempt from nginx's sandbox (the Share popover needs the real
# origin), so they carry their own CSP: only OUR inline scripts run, by hash, plus
# same-origin files (bridge.js, pele.js). Injected inline <script>, on* handlers and
# javascript: URLs are dead even if the sanitizer below ever misses one, and Markdown
# can only bring media files along, never a script this policy would load. Hashes are
# computed from the templates, so editing JS or PELE needs no manual update.
def _sha(s):
    return "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"


_PELE_INLINE = re.findall(r"<script>(.*?)</script>", PELE, re.S)
PAGE_CSP = (
    f"script-src 'self' {_sha(JS)} {' '.join(_sha(x) for x in _PELE_INLINE)}; "
    "object-src 'none'; base-uri 'none'; form-action 'none'; connect-src 'self'; "
    "frame-src 'self'; img-src 'self' data: https:"
)

# Markdown is often agent-summarised web/email text, so treat it as hostile. pandoc's
# readers pass raw HTML through even with -raw_html (3.1.x), so sanitize the AST:
# raw HTML becomes visible code unless it is a bare, attribute-free formatting tag;
# on* attributes go; links/images keep only http(s), mailto, relative and # targets
# (images may also use data:image/...).
SANITIZE_FILTER = _template("sanitize.lua")


def md_html(text):
    """Sanitized GFM -> HTML (see SANITIZE_FILTER)."""
    with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False) as lf:
        lf.write(SANITIZE_FILTER)
    try:
        r = run(
            [
                "pandoc",
                "-f",
                "gfm+tex_math_dollars",
                "-t",
                "html5",
                "--mathml",
                "--wrap=none",
                "--lua-filter",
                lf.name,
            ],
            input=text,
        )
    finally:
        Path(lf.name).unlink(missing_ok=True)
    if r.returncode:
        raise RenderError(f"pandoc failed: {r.stderr.strip()[-300:]}")
    return r.stdout


MAX_DOCUMENT = 10_000_000  # larger Markdown is shown as plain text


def strip_frontmatter(text):
    """Drop a leading YAML block (Obsidian and friends)."""
    lines = text.split("\n", 500)
    if lines[0].rstrip() != "---":
        return text
    for n, line in enumerate(lines[1:500], 1):
        if line.rstrip() in ("---", "..."):
            return "\n".join(lines[n + 1 :])
    return text


def image_refs(text):
    """Relative media files a document shows as images. Only these come along: the
    text may be hostile, so it never gets to pick other files, hidden ones, or
    anything outside its own folder."""
    out = []
    for ref in re.findall(r"!\[[^\]\n]{0,500}\]\(<?([^)\"'\s#?>]{1,500})", text):
        path = Path(unquote(ref))
        if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:|/", ref) or any(x.startswith(".") for x in path.parts):
            continue
        if path.suffix.lower() in IMAGE | VIDEO | AUDIO and ref not in out:
            out.append(ref)
    return out


def r_markdown(src, dest, meta, orig=None):
    text = strip_frontmatter(src.read_text(errors="replace"))
    lines = text.lstrip().splitlines()
    if lines and lines[0].startswith("# "):  # title is already the hero H1
        text = "\n".join(lines[1:])
    # bring along relative images/files the markdown references (keeping subpaths)
    base, droot = src.parent.resolve(), dest.resolve()
    for ref in image_refs(text):
        p = (src.parent / unquote(ref)).resolve()
        if not (p.is_file() and base in p.parents):
            continue
        out = (dest / p.relative_to(base)).resolve()  # write side stays inside dest too
        if droot not in out.parents or out.name in RESERVED:
            continue
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, out)
        rel = quote(out.relative_to(droot).as_posix())
        if rel != ref:  # e.g. ../notes/pic.png -> pic.png
            text = (
                text.replace(f"]({ref}", f"]({rel}")
                .replace(f'src="{ref}"', f'src="{rel}"')
                .replace(f"src='{ref}'", f"src='{rel}'")
            )
    out = md_html(text).replace("<table>", '<div class="tbl"><table>').replace("</table>", "</table></div>")
    out = out.replace('<input type="checkbox"', '<input type="checkbox" disabled')  # snapshot, not a form
    if (
        orig is None
    ):  # real Markdown (not a wrapped .mmd): Word export, title as the H1, images resolved from dest
        # pandoc embeds every image it can read, so only relative paths inside dest
        # (the copies made above) may stay; absolute paths, ../, schemes (http,
        # file) become their alt text. Otherwise ![](/home/...) or ![](http://127.0.0.1:...)
        # would ship a local file or an internal response inside a public .docx.
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False) as lf:
            lf.write(DOCX_IMAGE_FILTER)
        try:
            dx = run(
                [
                    "pandoc",
                    "-f",
                    "gfm+tex_math_dollars",
                    "-t",
                    "docx",
                    "--resource-path",
                    str(dest),
                    "--lua-filter",
                    lf.name,
                    "--metadata",
                    f"title={meta['title']}",
                    "-o",
                    str(dest / "hermes-export.docx"),
                ],
                input=text,
                cwd=dest,
            )
        finally:
            Path(lf.name).unlink(missing_ok=True)
        if dx.returncode:
            log.warning("Word export failed: %s", dx.stderr.strip()[-300:])
    heads = re.findall(r'<h([23]) id="([^"]+)"[^>]*>(.*?)</h\1>', out, re.S)
    toc = ""
    if len(heads) >= 4:
        items, open3 = [], False
        for lvl, hid, inner in heads:
            label = re.sub(r"<[^>]+>", "", inner)
            if lvl == "2":
                if open3:
                    items.append("</ol></li>")
                    open3 = False
                elif items:
                    items.append("</li>")
                items.append(f'<li><a href="#{hid}">{label}</a>')
            else:
                if not open3:
                    items.append("<ol>")
                    open3 = True
                items.append(f'<li><a href="#{hid}">{label}</a></li>')
        items.append("</ol></li>" if open3 else "</li>")
        toc = (
            f'<details class="toc panel" open><summary>Contents</summary><ol>{"".join(items)}</ol></details>'
        )
    name = copy_original(orig or src, dest)
    words = len(re.findall(r"\w+", text))
    return "markdown", shell(
        meta,
        "markdown",
        toc + with_diagrams(f'<article class="prose">{out}</article>'),
        actions=btn(name, "Markdown", "dl", download=True),
        facts=[f"{max(1, round(words / 230))} min read"],
    )


MAGIC = [
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF8", "gif"),
    (b"II*\x00", "tiff"),
    (b"MM\x00*", "tiff"),
    (b"BM", "bmp"),
    (b"\x00\x00\x01\x00", "ico"),
]


def image_coder(src):
    """The one decoder ImageMagick may use, from the file's own bytes, or None.
    Left to itself it would also run SVG, PostScript and other script formats."""
    head = read_head(src, 16)
    for magic, coder in MAGIC:
        if head.startswith(magic):
            return coder
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        if head[8:12] in (b"avif", b"avis"):
            return "avif"
        if head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"):
            return "heic"
    return None


def magick(src, tool, *args, first=(), prefix=(), **kw):
    """Run convert or identify on an untrusted image. first goes before the image
    (settings its decoder reads), prefix before the tool itself."""
    coder = image_coder(src)
    if not coder:
        return subprocess.CompletedProcess([tool], 1, "", "not an image we decode")
    with tempfile.TemporaryDirectory() as d:
        image = Path(d) / "image"  # a fixed name: % and [ ] mean something to ImageMagick
        image.symlink_to(Path(src).resolve())
        source = f"{coder}:{image}[0]"
        cmd = [tool, *first, source, *args] if tool == "convert" else [tool, *args, source]
        return run([*prefix, *cmd], **kw)


def r_image(src, dest, meta):
    name = copy_original(src, dest)
    show = name
    if src.suffix.lower() in IMAGE_CONVERT:
        show = "view.jpg"
        r = magick(src, "convert", "-auto-orient", "-quality", "90", str(dest / show))
        if r.returncode or not (dest / show).exists():
            show = name
    facts = [src.suffix.lstrip(".").upper(), human(src.stat().st_size)]
    r = magick(src, "identify", "-format", "%w×%h")
    if r.returncode == 0 and r.stdout:
        facts.insert(0, r.stdout.strip())
    body = f'<div class="stage" title="Click to zoom"><img src="{U(show)}" alt="{E(meta["title"])}"></div>'
    return "image", shell(
        meta,
        "image",
        body,
        wide=True,
        facts=facts,
        actions=btn(name, "Open", "open", newtab=True) + btn(name, "Download", "dl", download=True),
    )


def r_pdf(src, dest, meta):
    name = copy_original(src, dest)
    facts = [human(src.stat().st_size)]
    info = run(["pdfinfo", str(src)]).stdout
    m = re.search(r"^Pages:\s+(\d+)", info, re.M)
    pages = int(m.group(1)) if m else 0
    if pages:
        facts.insert(0, f"{pages} page{'s' * (pages != 1)}")
    run(
        [
            "pdftoppm",
            "-png",
            "-r",
            "110",
            "-f",
            "1",
            "-l",
            "1",
            "-singlefile",
            "-scale-to",
            "1200",
            str(src),
            str(dest / "page1"),
        ]
    )
    thumb = '<img src="page1.png" alt="First page">' if (dest / "page1.png").exists() else ""
    body = (
        f'<div class="pdf"><iframe src="{U(name)}#view=FitH" title="{E(meta["title"])}"></iframe>'
        f'<div class="mobile"><a class="pdfcard panel" href="{U(name)}">{thumb}'
        f'<span class="go">Open PDF{f" · {pages} pages" if pages > 1 else ""}<span style="color:var(--acc)">{ICON["open"]}</span></span></a></div></div>'
    )
    return "pdf", shell(
        meta,
        "pdf",
        body,
        wide=True,
        facts=facts,
        actions=btn(name, "Open", "open", pri=True, newtab=True) + btn(name, "Download", "dl", download=True),
    )


# Real containers only. Playlist formats can name other files on this machine.
MEDIA = ["-format_whitelist", "mov,matroska,webm,ogg,mp3,wav,flac,aac"]


def probe(src):
    r = run(
        ["ffprobe", "-v", "quiet", *MEDIA, "-print_format", "json", "-show_format", "-show_streams", str(src)]
    )
    try:
        return json.loads(r.stdout)
    except Exception:
        return {}


def dur(sec):
    s = int(float(sec))
    return f"{s // 3600}:{s % 3600 // 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


def r_video(src, dest, meta):
    name = copy_original(src, dest)
    p = probe(src)
    facts = []
    if p.get("format", {}).get("duration"):
        facts.append(dur(p["format"]["duration"]))
    v = next((s for s in p.get("streams", []) if s.get("codec_type") == "video"), None)
    if v:
        facts.append(f"{v.get('width')}×{v.get('height')}")
    facts.append(human(src.stat().st_size))
    run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            "1",
            *MEDIA,
            "-i",
            str(src),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(1600,iw)':-2",
            str(dest / "poster.jpg"),
        ]
    )
    poster = ' poster="poster.jpg"' if (dest / "poster.jpg").exists() else ""
    body = f'<video src="{U(name)}" controls playsinline preload="metadata"{poster}></video>'
    return "video", shell(
        meta, "video", body, wide=True, facts=facts, actions=btn(name, "Download", "dl", download=True)
    )


def r_audio(src, dest, meta):
    name = copy_original(src, dest)
    p = probe(src)
    facts = []
    if p.get("format", {}).get("duration"):
        facts.append(dur(p["format"]["duration"]))
    facts += [src.suffix.lstrip(".").upper(), human(src.stat().st_size)]
    run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            *MEDIA,
            "-i",
            str(src),
            "-filter_complex",
            "aformat=channel_layouts=mono,showwavespic=s=1600x240:colors=#c9b8ff:scale=sqrt",
            "-frames:v",
            "1",
            str(dest / "wave.png"),
        ]
    )
    wave = '<img class="wave" src="wave.png" alt="">' if (dest / "wave.png").exists() else ""
    body = f'<div class="audio panel">{wave}<audio src="{U(name)}" controls preload="metadata"></audio></div>'
    return "audio", shell(
        meta, "audio", body, facts=facts, actions=btn(name, "Download", "dl", download=True)
    )


def r_data(src, dest, meta):
    name = copy_original(src, dest)
    raw = read_head(src, MAX_TEXT).decode("utf-8", "replace")
    delim = "\t" if src.suffix.lower() == ".tsv" else ","
    if src.suffix.lower() != ".tsv" and raw.strip():
        try:
            delim = csv.Sniffer().sniff(raw[:4096], ",;\t|").delimiter
        except csv.Error:
            pass
    try:
        rows = list(csv.reader(io.StringIO(raw), delimiter=delim))
    except csv.Error:
        os.remove(dest / name)
        return r_code(src, dest, meta, kind="text")
    head, rest = (rows[0], rows[1:]) if rows else ([], [])
    number = re.compile(r"[-+]?[$€£]?[\d,]*\.?\d+%?")
    num = lambda c: len(c) <= 40 and bool(number.fullmatch(c.strip()))  # noqa: E731
    th = "".join(f"<th>{E(h)}</th>" for h in head)
    tb = "".join(
        "<tr>" + "".join(f"<td{' class=n' if num(c) else ''}>{E(c)}</td>" for c in r) + "</tr>"
        for r in rest[:MAX_ROWS]
    )
    more = (
        f'<p class="trunc">Showing the first {MAX_ROWS:,} of {len(rest):,} rows. Download for the rest.</p>'
        if len(rest) > MAX_ROWS
        else ""
    )
    body = f'<div class="tbl data"><table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table></div>{more}'
    return "data", shell(
        meta,
        "data",
        body,
        wide=True,
        facts=[f"{len(rest):,} rows", f"{len(head)} columns", human(src.stat().st_size)],
        actions=btn(name, "Download", "dl", download=True),
    )


def r_code(src, dest, meta, text=None, lang=None, kind="code"):
    name = copy_original(src, dest)
    if text is None:
        raw = read_head(src, MAX_TEXT + 1)
        trunc = len(raw) > MAX_TEXT
        text = raw[:MAX_TEXT].decode("utf-8", "replace")
    else:
        trunc = len(text) > MAX_TEXT
        text = text[:MAX_TEXT]
    nlines = text.count("\n") + 1
    if kind == "text":
        body = f'<pre class="text"><code>{E(text)}</code></pre>'
    else:
        lang = lang or src.suffix.lstrip(".")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,30}", lang):
            lang = "text"  # pandoc would not read it as a fence, and render the file as Markdown
        # fence longer than any tilde run in the text, so content can't close it early;
        # raw HTML off as a second guard against injection
        fence = "~" * max(12, max((len(m) for m in re.findall(r"~+", text)), default=0) + 3)
        r = run(
            ["pandoc", "-f", "markdown-raw_html-raw_attribute", "-t", "html5"],
            input=f"{fence} {{.{lang} .numberLines}}\n{text}\n{fence}\n",
        )
        body = r.stdout if r.returncode == 0 else f"<pre><code>{E(text)}</code></pre>"
    if trunc:
        body += '<p class="trunc">Preview truncated. Download for the full file.</p>'
    return kind, shell(
        meta,
        kind,
        body,
        wide=kind == "code",
        facts=[f"{nlines:,} lines", human(src.stat().st_size)],
        actions=btn(name, "Raw", "open", newtab=True) + btn(name, "Download", "dl", download=True),
    )


def r_file(src, dest, meta):
    name = copy_original(src, dest)
    ext = (src.suffix.lstrip(".") or "FILE").upper()[:5]
    mime = mimetypes.guess_type(src.name)[0] or "binary"
    body = (
        f'<div class="filecard panel"><div class="ic">{E(ext)}</div><div><div class="nm">{E(name)}</div>'
        f'<div class="sub">{E(mime)} · {human(src.stat().st_size)}</div></div><div class="sp"></div>'
        f"{btn(name, 'Download', 'dl', pri=True, download=True)}</div>"
    )
    return "file", shell(meta, "file", body)


THUMBS = "hermes-thumbs"  # reserved at the top of a gallery; thumbnails never go deeper
THUMB_SIZE = 720  # px, the long side: about twice the width of a tile
THUMB_FROM = 100_000  # bytes; a smaller original is its own thumbnail
THUMB_TIMEOUT = 20  # seconds, for one picture
THUMBS_BUDGET = 60  # seconds, for one folder; tiles after that show their original
# One pool for every build, so several folders at once cannot flood a small machine.
_thumb_pool = ThreadPoolExecutor(3, thread_name_prefix="thumb")


def can_shrink(src):
    """Whether a still thumbnail can stand in for this picture. Animations play in
    their tile, so they stay as they are."""
    if src.suffix.lower() not in IMAGE or src.stat().st_size < THUMB_FROM:
        return False
    coder, head = image_coder(src), read_head(src, SNIFF)
    if coder == "png":
        return b"acTL" not in head
    if coder == "webp":
        return not (head[12:16] == b"VP8X" and head[20] & 2)
    return coder == "jpeg"


def thumbnail(src, out, deadline):
    """Write a small WebP of src. False when that fails for any reason: the tile then
    shows the original."""
    if time.monotonic() > deadline:
        return False
    try:
        r = magick(
            src,
            "convert",
            "-auto-orient",
            "-thumbnail",  # also drops metadata such as where a photo was taken
            f"{THUMB_SIZE}x{THUMB_SIZE}>",
            "-quality",
            "70",
            f"webp:{out}",
            # A tiny file can claim a huge picture, and the JPEG and WebP libraries
            # allocate outside ImageMagick's limits, so the whole process is capped.
            prefix=("prlimit", f"--as={640 << 20}"),
            first=(
                *("-limit", "thread", "1", "-limit", "memory", "400MiB"),
                *("-limit", "map", "0", "-limit", "disk", "0"),
                # JPEGs are read at reduced size, which is most of the speed.
                *("-define", f"jpeg:size={2 * THUMB_SIZE}x{2 * THUMB_SIZE}"),
            ),
            timeout=THUMB_TIMEOUT,
        )
        if r.returncode == 0 and 0 < out.stat().st_size < src.stat().st_size:
            return True
        log.warning("thumbnail skipped: %s", r.stderr.strip().split("\n")[0][:200])
        out.unlink(missing_ok=True)
    except OSError as e:
        log.warning("thumbnail skipped: %s", e)
    return False


def thumbnails(files, dest):
    """{original: relative path of its thumbnail}, for the pictures worth one."""
    big = [p for p in files if can_shrink(p)]
    if not big:
        return {}
    (dest / THUMBS).mkdir()
    deadline = time.monotonic() + THUMBS_BUDGET
    names = [f"{THUMBS}/{n}.webp" for n in range(len(big))]
    made = _thumb_pool.map(lambda p, name: thumbnail(p, dest / name, deadline), big, names)
    return {p: name for p, name, ok in zip(big, names, made, strict=True) if ok}


def r_gallery(src, dest, meta):
    shutil.copytree(src, dest, dirs_exist_ok=True, ignore=unwanted(src, RESERVED | {THUMBS}))
    files = sorted(p for p in dest.rglob("*") if p.is_file() and not p.name.startswith("."))
    thumbs, tiles, n_img = thumbnails(files, dest), [], 0
    for p in files:
        rel = p.relative_to(dest).as_posix()
        ext = p.suffix.lower()
        if ext in IMAGE:
            n_img += 1
            th = f'<img src="{U(rel)}" alt="" loading="lazy">'
            if p in thumbs:  # a browser without WebP falls back to the original
                source = f'<source type="image/webp" srcset="{U(thumbs[p])}">'
                th = f"<picture>{source}{th}</picture>"
        else:
            th = f"<b>{E((p.suffix.lstrip('.') or 'FILE').upper()[:5])}</b>"
        tiles.append(
            f'<a class="tile panel" href="{U(rel)}" target="_blank" rel="noopener"><div class="th">{th}</div><div class="nm">{E(rel)}</div></a>'
        )
    body = f'<div class="grid">{"".join(tiles)}</div>'
    return "gallery", shell(
        meta, "gallery", body, wide=True, facts=[f"{len(files)} files", f"{n_img} images"]
    )


CODE_EXT = {
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".sh",
    ".bash",
    ".zsh",
    ".go",
    ".rs",
    ".rb",
    ".java",
    ".kt",
    ".swift",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".php",
    ".sql",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".conf",
    ".xml",
    ".css",
    ".scss",
    ".lua",
    ".pl",
    ".r",
    ".dockerfile",
    ".diff",
    ".patch",
    ".json",
    ".jsonc",
    ".nix",
    ".tf",
}
LANG = {
    ".yml": "yaml",
    ".sh": "bash",
    ".zsh": "bash",
    ".jsonc": "javascript",
    ".conf": "nginx",
    ".h": "c",
    ".hpp": "cpp",
    ".tsx": "typescript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".js": "javascript",
    ".py": "python",
    ".rs": "rust",
    ".rb": "ruby",
    ".kt": "kotlin",
    ".cs": "cs",
    ".diff": "diff",
    ".patch": "diff",
    ".tf": "hcl",
}


def pretty_json(text):
    """Indented JSON, cut off once it is longer than we show anyway."""
    out, size = [], 0
    for chunk in json.JSONEncoder(indent=2, ensure_ascii=False).iterencode(json.loads(text)):
        out.append(chunk)
        size += len(chunk)
        if size > MAX_TEXT:
            break
    return "".join(out)


def render(src: Path, dest: Path, meta: dict) -> str:
    """Write dest/index.html for src. meta: title, note, version, when. Returns kind."""
    dest.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        index = src / "index.html"
        if index.is_file() and not index.is_symlink():
            shutil.copytree(src, dest, dirs_exist_ok=True, ignore=unwanted(src, RESERVED - {"index.html"}))
            return "site"
        kind, page = r_gallery(src, dest, meta)
        (dest / "index.html").write_text(page)
        return kind
    ext = src.suffix.lower()
    if ext in (".html", ".htm"):
        shutil.copy2(src, dest / "index.html")
        return "html"
    if ext in MD and src.stat().st_size > MAX_DOCUMENT:
        kind, page = r_code(src, dest, meta, kind="text")
    elif ext in MD:
        kind, page = r_markdown(src, dest, meta)
    elif ext in (".mmd", ".mermaid"):
        with tempfile.TemporaryDirectory() as td:
            wrapped = Path(td) / "diagram.md"
            text = read_head(src, MAX_TEXT).decode("utf-8", "replace")
            fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
            wrapped.write_text(f"{fence}mermaid\n{text}\n{fence}\n")
            kind, page = r_markdown(wrapped, dest, meta, orig=src)
    elif ext in IMAGE or ext in IMAGE_CONVERT:
        kind, page = r_image(src, dest, meta)
    elif ext == ".pdf":
        kind, page = r_pdf(src, dest, meta)
    elif ext in VIDEO:
        kind, page = r_video(src, dest, meta)
    elif ext in AUDIO:
        kind, page = r_audio(src, dest, meta)
    elif ext in DATA:
        kind, page = r_data(src, dest, meta)
    elif ext == ".json":
        pretty = None
        if src.stat().st_size <= MAX_TEXT:
            try:
                pretty = pretty_json(src.read_text())
            except (ValueError, RecursionError):
                pretty = None  # not valid JSON: show it as it is
        kind, page = r_code(src, dest, meta, text=pretty, lang="json")
    else:
        if not is_text(src):
            kind, page = r_file(src, dest, meta)
        elif ext in PLAIN:
            kind, page = r_code(src, dest, meta, kind="text")
        else:
            kind, page = r_code(src, dest, meta, lang=LANG.get(ext, ext.lstrip(".") or "text"))
    (dest / "index.html").write_text(page)
    return kind
