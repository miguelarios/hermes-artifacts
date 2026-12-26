"""The artifact store: build, version, share and remove artifacts.

Layout under DATA_DIR:

    store/<id>/     index.html, assets, meta.json, .frame.json, .hermes-viewer
    store/index.json
    flags/<id>      "1" (public) or a 10-digit unix expiry; anything else is private
    trash/          deleted artifacts, recoverable by hand
    secret/token.key

nginx serves these files directly, so existing links keep working when this
service is down. The flag file, not meta.json, is the source of truth for
visibility; web/njs/hermes.js applies the same rule as public_until().
"""

import base64
import fcntl
import functools
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import string
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import viewer
from .config import Settings

log = logging.getLogger(__name__)

ALPHABET = string.ascii_letters + string.digits
ID_RE = re.compile(r"[A-Za-z0-9]{10}")
MAX_EXPIRY = 9_999_999_999  # flags hold exactly 10 digits
OG_START, OG_END = "<!--hermes-og-->", "<!--/hermes-og-->"
SHIM_START, SHIM_END = "<!--hermes-shim-->", "<!--/hermes-shim-->"
VIEWER_MARK = ".hermes-viewer"  # nginx only exempts index.html from the sandbox when this exists
FRAME_JSON = ".frame.json"  # what the frame page needs; a dotfile, so never served
RAW_KINDS = ("html", "site")  # served as they are: always sandboxed, never marked
STAGING = ".staging"  # marks a directory that is still being built


def _template(name: str) -> str:
    return resources.files(__package__).joinpath("templates", name).read_text(encoding="utf-8")


# Raw HTML runs in an opaque origin where Web Storage throws, so it gets an
# in-memory stand-in. Its links to other sites open in a new tab, because the
# frame only lets the iframe navigate within the content origin.
RAW_SHIMS = _template("storage-shim.html") + _template("link-shim.html")


class NotFound(LookupError):
    """No artifact with that id."""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def file_slug(title: str) -> str:
    return re.sub(r"[^\w\s.-]", "", title).strip().replace(" ", "-")[:80] or "artifact"


def caption_text(s: str) -> str:
    """Literal text for ImageMagick's caption:. It expands %, backslash escapes and
    HTML entities, and reads a file when the text starts with @."""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s).strip()
    s = s.replace("&", "&amp;").replace("\\", "\\\\").replace("%", "%%")
    return "\u200b" + s if s.startswith("@") else s


def exports_json(meta: dict) -> str:
    """Exports for the popover, safe inside <script>."""
    keep = [{k: str(x.get(k) or "") for k in ("label", "file", "name")} for x in meta.get("exports") or []]
    out = json.dumps(keep, ensure_ascii=True)
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    """Write through a rename, so nobody ever reads half a file."""
    tmp = path.with_name(f".{secrets.token_hex(8)}.tmp")
    try:
        # Created with owner-only access, so a secret is never readable, even briefly.
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(text.encode("utf-8"))
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _find_head(page: str) -> re.Match | None:
    """The <head> tag, looked for only where a real one would be."""
    return re.search(r"<head(\s[^>]{0,1000})?>", page[:65536], re.I)


def _insert_head(page: str, block: str) -> str:
    if m := _find_head(page):
        return page[: m.end()] + block + page[m.end() :]
    if m := re.search(r"<html[^>]{0,1000}>", page[:65536], re.I):
        return page[: m.end()] + "<head>" + block + "</head>" + page[m.end() :]
    return '<!doctype html><head><meta charset="utf-8">' + block + "</head>" + page


def _strip(page: str, start: str, end: str) -> str:
    """Remove a block we inserted earlier."""
    a = page.find(start)
    b = page.find(end, a) if a >= 0 else -1
    return page[:a] + page[b + len(end) :] if b >= 0 else page


def _decode(raw: bytes) -> str:
    """Raw pages are always served as UTF-8, so other encodings are converted."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        m = re.search(rb"charset\s{0,9}=\s{0,9}[\"']?([A-Za-z0-9_-]{1,40})", raw[:4096])
    try:
        return raw.decode(m[1].decode() if m else "cp1252", "replace")
    except LookupError:
        return raw.decode("cp1252", "replace")


def _clean(text: str) -> str:
    """Text that can always be written as UTF-8."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _one_at_a_time(method):
    """Serialize changes to the same artifact, across threads and processes. A slow
    build must not hold up other artifacts, so locks are shared by few of them."""

    @functools.wraps(method)
    def locked(self, artifact_id, *args, **kw):
        self.path(artifact_id)
        with self._lock(f"artifact-{artifact_id[0]}"):
            return method(self, artifact_id, *args, **kw)

    return locked


class Library:
    def __init__(self, settings: Settings):
        self.s = settings
        self.trash = settings.data_dir / "trash"
        for d in (settings.store, settings.flags, self.trash):
            d.mkdir(parents=True, exist_ok=True)
        self._recover()

    def _recover(self) -> None:
        """Finish or undo whatever a crash interrupted. Only one service may use a
        data directory, or this would remove builds the other one is working on."""
        for old in self.s.store.glob(".old-*"):
            live = self.s.store / old.name.removeprefix(".old-")
            if live.exists():
                shutil.rmtree(old, ignore_errors=True)
            else:
                old.rename(live)
        for mark in self.s.store.glob(f"*/{STAGING}"):
            try:
                self.get(mark.parent.name)  # swapped in already, only the mark was left
                mark.unlink()
            except NotFound:
                shutil.rmtree(mark.parent, ignore_errors=True)

    # ------------------------------------------------------------------ paths and metadata

    def path(self, artifact_id: str) -> Path:
        """The artifact's directory. Every id goes through here: anything but ten
        letters and digits never reaches the file system."""
        if not isinstance(artifact_id, str) or not ID_RE.fullmatch(artifact_id):
            raise NotFound("no such artifact")
        return self.s.store / artifact_id

    def get(self, artifact_id: str) -> dict:
        try:
            meta = json.loads((self.path(artifact_id) / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise NotFound("no such artifact") from None
        if not isinstance(meta, dict) or meta.get("id") != artifact_id:
            raise NotFound("no such artifact")
        return meta

    def url(self, artifact_id: str) -> str:
        return f"{self.s.app_origin}/a/{artifact_id}/"

    @contextmanager
    def _lock(self, name: str):
        with open(self.s.data_dir / f".{name}.lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    # ------------------------------------------------------------------ visibility

    def public_until(self, artifact_id: str) -> int | None:
        """0 = private, None = public with no expiry, else the unix expiry."""
        self.path(artifact_id)
        try:
            raw = (self.s.flags / artifact_id).read_bytes()
        except OSError:
            return 0
        if not re.fullmatch(rb"(1|[0-9]{10})\n?", raw):  # the exact rule in hermes.js
            return 0
        until = int(raw)
        if until == 1:
            return None
        return until if until > time.time() else 0

    def is_public(self, artifact_id: str) -> bool:
        return self.public_until(artifact_id) != 0

    def set_visibility(self, artifact_id: str, public: bool, until: int | None = None) -> None:
        """Takes no lock: going private must never wait for a build."""
        self.path(artifact_id)
        flag = self.s.flags / artifact_id
        if not public:  # first, so it works even when the artifact itself is damaged
            flag.unlink(missing_ok=True)
            self.get(artifact_id)
        else:
            self.get(artifact_id)
            if until is not None and not time.time() < until <= MAX_EXPIRY:
                raise ValueError("the expiry must be in the future")
            _write(flag, "1" if until is None else str(int(until)))
            if not self.path(artifact_id).exists() and not (self.s.store / f".old-{artifact_id}").exists():
                flag.unlink(missing_ok=True)  # deleted meanwhile
        self.reindex()

    # ------------------------------------------------------------------ create, update, remove

    def create(self, src: Path, title: str, note: str = "") -> dict:
        now = now_iso()
        meta = {"id": self._new_id(), "title": _clean(title), "kind": "", "source": _clean(src.name)}
        meta |= {"note": _clean(note), "created": now, "updated": now, "version": 1}
        return self._publish(meta, src)

    @_one_at_a_time
    def update(
        self,
        artifact_id: str,
        src: Path,
        title: str | None = None,
        note: str | None = None,
        keep_pictures: bool = False,
    ) -> dict:
        """keep_pictures puts the stored pictures a document still shows next to src."""
        meta = self.get(artifact_id)
        if keep_pictures:
            live = self.path(artifact_id).resolve()
            for ref in viewer.image_refs(src.read_text(encoding="utf-8", errors="replace")):
                p = (live / unquote(ref)).resolve()
                if live in p.parents and p.is_file() and p.relative_to(live).parts[0] not in viewer.RESERVED:
                    out = src.parent / p.relative_to(live)
                    if not out.exists():
                        out.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(p, out)
        meta["version"] = meta.get("version", 1) + 1
        meta |= {"title": _clean(title or meta["title"]), "source": _clean(src.name), "updated": now_iso()}
        if note is not None:
            meta["note"] = _clean(note)
        return self._publish(meta, src)

    @_one_at_a_time
    def rename(self, artifact_id: str, title: str, note: str | None = None) -> dict:
        meta = self.get(artifact_id) | {"title": _clean(title), "updated": now_iso()}
        if note is not None:
            meta["note"] = _clean(note)
        return self._render_again(meta) or self._publish(meta, None)

    @_one_at_a_time
    def delete(self, artifact_id: str) -> None:
        """Private first, then moved to the trash, never erased."""
        d = self.path(artifact_id)
        (self.s.flags / artifact_id).unlink(missing_ok=True)
        if not d.is_dir():
            raise NotFound("no such artifact")
        d.rename(self.trash / f"{artifact_id}-{time.time_ns()}")
        self.reindex()

    @_one_at_a_time
    def rebuild(self, artifact_id: str) -> bool:
        """Render again with the current templates: same link, same version. False
        when there is nothing to render from."""
        return self._render_again(self.get(artifact_id)) is not None

    def _render_again(self, meta: dict) -> dict | None:
        name = Path(meta.get("source", "")).name
        d = self.path(meta["id"])
        stored = viewer.safe_name(name) if name else ""
        if meta["kind"] == "gallery":
            with tempfile.TemporaryDirectory() as tmp:
                stage = Path(tmp) / "src"
                shutil.copytree(d, stage, ignore=viewer.unwanted(d, viewer.RESERVED))
                return self._publish(meta, stage)
        if meta["kind"] in RAW_KINDS or not stored or not (d / stored).is_file():
            return None
        # Staged with the artifact's other files, so images a document refers to survive.
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / "src"
            generated = viewer.RESERVED - {stored}
            shutil.copytree(d, stage, ignore=lambda _, names: generated.intersection(names))
            if stored != name:
                (stage / stored).rename(stage / name)
            return self._publish(meta, stage / name)

    def _new_id(self) -> str:
        while True:
            new = "".join(secrets.choice(ALPHABET) for _ in range(10))
            if not (self.s.store / new).exists():
                return new

    def _publish(self, meta: dict, src: Path | None) -> dict:
        """Build the whole artifact to the side, then swap it in, so a failure at any
        point leaves the old version as it was. Without src the current files stay,
        and only what depends on the title and note is redone."""
        meta = dict(meta)
        live, aside = self.path(meta["id"]), self.s.store / f".old-{meta['id']}"
        # Staged under an id of its own, so the content server can serve it to the PDF
        # printer. It has no meta.json until the end, so nothing else sees it.
        stage_id = self._new_id()
        stage = self.path(stage_id)
        stage.mkdir()
        try:
            _write(stage / STAGING, "")
            if src is None:
                shutil.copytree(live, stage, dirs_exist_ok=True, ignore=shutil.ignore_patterns("meta.json"))
            else:
                view = {
                    "title": meta["title"],
                    "note": meta.get("note", ""),
                    "version": meta.get("version", 1),
                }
                view["when"] = datetime.now().strftime("%b %-d, %Y")
                meta["kind"] = viewer.render(src, stage, view)
            for p in stage.rglob("*"):
                p.chmod(0o755 if p.is_dir() else 0o644)
            stage.chmod(0o755)
            if meta["kind"] in RAW_KINDS:  # never exempt from the sandbox
                (stage / VIEWER_MARK).unlink(missing_ok=True)
            else:
                _write(stage / VIEWER_MARK, "")
            self._card(stage, meta)
            self._stamp(stage, meta | {"exports": []})  # the printer needs a finished page
            self._exports(stage, meta, stage_id)
            self._stamp(stage, meta)
            frame = {k: meta.get(k) for k in ("title", "kind", "note", "updated")}
            _write(stage / FRAME_JSON, json.dumps(frame | {"exports": json.loads(exports_json(meta))}))
            _write(stage / "meta.json", json.dumps(meta, indent=2))
            shutil.rmtree(aside, ignore_errors=True)
            if live.exists():
                live.rename(aside)
            stage.rename(live)
            (live / STAGING).unlink()  # last, so _recover() can tell a leftover from the real one
        except BaseException:
            if aside.exists() and not live.exists():
                aside.rename(live)
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            shutil.rmtree(aside, ignore_errors=True)
        self.reindex()
        return meta

    # ------------------------------------------------------------------ preview card, tags, exports

    def _brand(self, name: str) -> Path:
        if self.s.brand_dir and (self.s.brand_dir / name).is_file():
            return self.s.brand_dir / name
        return Path(str(resources.files(__package__).joinpath("brand", name)))

    def _card(self, d: Path, meta: dict) -> None:
        """1200x630 link-preview card."""
        art, title = str(self._brand("artwork.png")), meta["title"]
        title = title if len(title) <= 110 else title[:107].rstrip() + "…"
        size = 66 if len(title) <= 48 else 56 if len(title) <= 75 else 46
        label = "Artifact" if meta["kind"] in RAW_KINDS else viewer.LABEL.get(meta["kind"], "Artifact")
        sub = f"{label} · {datetime.now().strftime('%b %-d, %Y')}"
        # fmt: off
        r = viewer.run([
            "convert", "-size", "1200x630", "radial-gradient:#1d2433-#0b0d12",
            "(", art, "-resize", "x760", ")", "-gravity", "northwest", "-geometry", "+700-40", "-composite",
            "(", "-size", "630x1200", "gradient:#0b0d12-#0b0d1200", "-rotate", "-90", "-resize", "1200x630!", ")", "-composite",
            "(", art, "-resize", "56x56", ")", "-geometry", "+72+64", "-composite",
            "-font", "Lato-Black", "-pointsize", "40", "-fill", "#ffffff", "-annotate", "+144+74", "Hermes",
            "(", "-size", "680x300", "-background", "none", "-fill", "#ffffff", "-font", "Lato-Black",
            "-pointsize", str(size), "-interline-spacing", "-4", f"caption:{caption_text(title)}", ")",
            "-gravity", "northwest", "-geometry", "+72+190", "-composite",
            "-font", "Lato-Regular", "-pointsize", "28", "-fill", "#9aa0a6", "-gravity", "southwest",
            "-annotate", "+72+64", sub, "-strip", "-quality", "86", str(d / "og.jpg"),
        ])
        # fmt: on
        if r.returncode:
            log.warning("preview card failed: %s", r.stderr.strip()[-300:])
        shutil.copyfile(self._brand("apple-touch-icon.png"), d / "apple-touch-icon.png")

    def _og(self, meta: dict) -> str:
        e, u = html.escape, self.url(meta["id"])
        title = e(meta["title"])
        desc = e(meta.get("note") or f"Shared from Hermes · {meta['kind']}")
        image = e(f"{u}og.jpg?v={re.sub(r'[^0-9]', '', meta['updated'])}")
        script = '<script src="/__hermes/bridge.js" defer></script>'
        return (
            f'{OG_START}<meta property="og:type" content="website">'
            f'<meta property="og:site_name" content="Hermes">'
            f'<meta property="og:title" content="{title}">'
            f'<meta property="og:description" content="{desc}">'
            f'<meta property="og:url" content="{e(u)}">'
            f'<meta property="og:image" content="{image}">'
            f'<meta property="og:image:type" content="image/jpeg">'
            f'<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">'
            f'<meta property="og:image:alt" content="Hermes · {title}">'
            f'<meta name="twitter:card" content="summary_large_image">'
            f'<meta name="twitter:title" content="{title}">'
            f'<meta name="twitter:image" content="{image}">'
            f'<link rel="apple-touch-icon" href="apple-touch-icon.png">'
            f'<link rel="icon" type="image/png" href="apple-touch-icon.png">'
            f'<script type="application/json" id="hermes-exports">{exports_json(meta)}</script>'
            f"{RAW_SHIMS if meta['kind'] in RAW_KINDS else script}{OG_END}"
        )

    def _stamp(self, d: Path, meta: dict) -> None:
        """Put the preview tags and scripts in index.html, and the raw-page shims in a
        site's other pages."""
        index = d / "index.html"
        page = _strip(_decode(index.read_bytes()), OG_START, OG_END)
        _write(index, _insert_head(page, self._og(meta)))
        if meta["kind"] != "site":
            return
        for f in [*d.rglob("*.html"), *d.rglob("*.htm")]:
            if f == index or not f.is_file():
                continue
            page = _strip(_decode(f.read_bytes()), SHIM_START, SHIM_END)
            block = SHIM_START + RAW_SHIMS + SHIM_END
            m = _find_head(page)
            _write(f, page[: m.end()] + block + page[m.end() :] if m else block + page)

    def _exports(self, d: Path, meta: dict, served_as: str) -> None:
        """What the Export tab offers. A failed export is skipped, never fatal."""
        out, slug = [], file_slug(meta["title"])
        if meta["kind"] == "markdown" and (d / "hermes-export.docx").exists():
            if self._print_pdf(d, served_as):
                out.append({"label": "PDF", "file": "hermes-export.pdf", "name": f"{slug}.pdf"})
            out.append({"label": "Word (DOCX)", "file": "hermes-export.docx", "name": f"{slug}.docx"})
        source = Path(meta.get("source", "")).name
        source = viewer.safe_name(source) if source else ""
        if meta["kind"] == "html":
            out.append({"label": "HTML", "file": "index.html", "name": f"{slug}.html"})
        elif source and (d / source).is_file():
            kind = Path(source).suffix.lstrip(".").upper() or "file"
            out.append({"label": f"Original ({kind})", "file": source, "name": source})
        meta["exports"] = out

    def _print_pdf(self, d: Path, artifact_id: str) -> bool:
        pdf = d / "hermes-export.pdf"
        pdf.unlink(missing_ok=True)
        if not self.s.print_origin:
            return False
        try:
            target = self.signed_url(artifact_id)
        except (OSError, ValueError) as e:
            log.warning("PDF export skipped: %s", e)
            return False
        # The page may only load from the content server. Everything else, loopback
        # included, goes to a dead proxy.
        with tempfile.TemporaryDirectory(prefix="chrome-") as profile:
            r = viewer.run(
                [
                    self.s.pdf_browser,
                    *([] if self.s.pdf_browser_sandbox else ["--no-sandbox"]),
                    "--disable-gpu",
                    f"--user-data-dir={profile}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--disable-component-update",
                    "--disable-extensions",
                    "--disable-features=MediaRouter,OptimizationHints",
                    "--proxy-server=http://127.0.0.1:9",
                    f"--proxy-bypass-list=<-loopback>;{urlsplit(self.s.print_origin).netloc}",
                    "--no-pdf-header-footer",
                    "--virtual-time-budget=8000",
                    "--run-all-compositor-stages-before-draw",
                    f"--print-to-pdf={pdf}",
                    target,
                ]
            )
        if pdf.is_file() and pdf.stat().st_size:
            pdf.chmod(0o644)
            return True
        log.warning("PDF export skipped: %s", r.stderr.strip()[-300:] or "no output")
        return False

    def signed_url(self, artifact_id: str, ttl: int = 300, origin: str | None = None) -> str:
        """A short-lived private link on the content server. Same token as hermes.js."""
        self.path(artifact_id)
        key = self.s.token_key.read_text(encoding="utf-8").strip()
        if len(key) < 32:
            raise ValueError("token key missing or too short")
        exp = str(int(time.time()) + ttl)
        mac = hmac.new(key.encode(), f"v1.{exp}.i.{artifact_id}".encode(), hashlib.sha256).digest()
        sig = base64.urlsafe_b64encode(mac).decode().rstrip("=")
        return f"{origin or self.s.print_origin}/t/{exp}/i/{sig}/{artifact_id}/"

    # ------------------------------------------------------------------ index

    def _stats(self) -> dict:
        try:
            return json.loads((self.s.data_dir / "stats.json").read_text(encoding="utf-8")).get("ids", {})
        except (OSError, ValueError, AttributeError):
            return {}

    def reindex(self) -> list[dict]:
        """Rewrite store/index.json and return its entries, newest first."""
        with self._lock("index"):
            stats, items = self._stats(), []
            for d in self.s.store.iterdir():
                if not ID_RE.fullmatch(d.name):
                    continue
                try:
                    meta = self.get(d.name)
                except NotFound:
                    continue  # being built, or damaged: it must not break the others
                until = self.public_until(d.name)
                item = {k: v for k, v in meta.items() if k not in ("source", "exports")}
                item |= {"public": until != 0, "expires": until or None, "url": self.url(d.name)}
                if st := stats.get(d.name):
                    item["stats"] = {
                        "views": st.get("views", {}),
                        "visitors": len(st.get("visitors", [])),
                        "last": st.get("last"),
                    }
                items.append(item)
            items.sort(key=lambda m: str(m.get("updated")), reverse=True)
            _write(self.s.store / "index.json", json.dumps(items, indent=1))
            return items
