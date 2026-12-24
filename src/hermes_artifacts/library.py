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
from urllib.parse import urlsplit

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
GENERATED = (
    "index.html",
    "meta.json",
    "og.jpg",
    "apple-touch-icon.png",
    "hermes-export.*",
    FRAME_JSON,
    VIEWER_MARK,
)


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
    """Literal text for ImageMagick's caption:. It expands % and backslash escapes,
    and reads a file when the text starts with @."""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", s).strip()
    s = s.replace("\\", "\\\\").replace("%", "%%")
    return "\u200b" + s if s.startswith("@") else s


def exports_json(meta: dict) -> str:
    """Exports for the popover, safe inside <script>."""
    keep = [{k: str(x.get(k) or "") for k in ("label", "file", "name")} for x in meta.get("exports") or []]
    out = json.dumps(keep, ensure_ascii=True)
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _write(path: Path, text: str, mode: int = 0o644) -> None:
    """Write through a rename, so nobody ever reads half a file."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, mode)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _insert_head(page: str, block: str) -> str:
    if m := re.search(r"<head(\s[^>]*)?>", page, re.I):
        return page[: m.end()] + block + page[m.end() :]
    if m := re.search(r"<html[^>]*>", page, re.I):
        return page[: m.end()] + "<head>" + block + "</head>" + page[m.end() :]
    return '<!doctype html><head><meta charset="utf-8">' + block + "</head>" + page


def _writes(method):
    """Serialize changes to the store, across threads and processes."""

    @functools.wraps(method)
    def locked(self, *args, **kw):
        with self._lock("write"):
            return method(self, *args, **kw)

    return locked


class Library:
    def __init__(self, settings: Settings):
        self.s = settings
        self.trash = settings.data_dir / "trash"
        for d in (settings.store, settings.flags, self.trash):
            d.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths and metadata

    def path(self, artifact_id: str) -> Path:
        """The artifact's directory. Every id goes through here: anything but ten
        letters and digits never reaches the file system."""
        if not isinstance(artifact_id, str) or not ID_RE.fullmatch(artifact_id):
            raise NotFound("no such artifact")
        return self.s.store / artifact_id

    def get(self, artifact_id: str) -> dict:
        try:
            return json.loads((self.path(artifact_id) / "meta.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise NotFound("no such artifact") from None

    def _save(self, meta: dict) -> None:
        _write(self.path(meta["id"]) / "meta.json", json.dumps(meta, indent=2))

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
            text = (self.s.flags / artifact_id).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            return 0
        if text == "1":
            return None
        if not re.fullmatch(r"[0-9]{10}", text):
            return 0
        until = int(text)
        return until if until > time.time() else 0

    def is_public(self, artifact_id: str) -> bool:
        return self.public_until(artifact_id) != 0

    @_writes
    def set_visibility(self, artifact_id: str, public: bool, until: int | None = None) -> None:
        self.get(artifact_id)
        flag = self.s.flags / artifact_id
        if not public:
            flag.unlink(missing_ok=True)
        else:
            if until is not None and not time.time() < until <= MAX_EXPIRY:
                raise ValueError("the expiry must be in the future")
            _write(flag, "1" if until is None else str(int(until)))
        self.reindex()

    # ------------------------------------------------------------------ create, update, remove

    @_writes
    def create(self, src: Path, title: str, note: str = "") -> dict:
        artifact_id = "".join(secrets.choice(ALPHABET) for _ in range(10))
        now = now_iso()
        meta = {"id": artifact_id, "title": title, "kind": "", "source": src.name, "note": note}
        meta |= {"created": now, "updated": now, "version": 1}
        meta["kind"] = self._build(src, meta)
        self._finish(meta)
        return meta

    @_writes
    def update(self, artifact_id: str, src: Path, title: str | None = None, note: str | None = None) -> dict:
        meta = self.get(artifact_id)
        meta["version"] = meta.get("version", 1) + 1
        meta |= {"title": title or meta["title"], "source": src.name, "updated": now_iso()}
        if note is not None:
            meta["note"] = note
        meta["kind"] = self._build(src, meta)
        self._finish(meta)
        return meta

    @_writes
    def rename(self, artifact_id: str, title: str, note: str | None = None) -> dict:
        meta = self.get(artifact_id) | {"title": title, "updated": now_iso()}
        if note is not None:
            meta["note"] = note
        self._render_again(meta)
        self._finish(meta)
        return meta

    @_writes
    def delete(self, artifact_id: str) -> None:
        """Private first, then moved to the trash, never erased."""
        d = self.path(artifact_id)
        self.get(artifact_id)
        (self.s.flags / artifact_id).unlink(missing_ok=True)
        d.rename(self.trash / f"{artifact_id}-{time.time_ns()}")
        self.reindex()

    @_writes
    def rebuild(self, artifact_id: str) -> bool:
        """Render again with the current templates: same link, same version. False
        when there is nothing to render from."""
        meta = self.get(artifact_id)
        if not self._render_again(meta):
            return False
        self._finish(meta)
        return True

    def _render_again(self, meta: dict) -> bool:
        artifact_id = meta["id"]
        name = Path(meta.get("source", "")).name
        d = self.path(artifact_id)
        stored = viewer.safe_name(name) if name else ""
        if meta["kind"] in RAW_KINDS or not stored or not (d / stored).is_file():
            return False
        # Staged with the artifact's other files, so images a document refers to survive.
        with tempfile.TemporaryDirectory(dir=self.s.store, prefix=".orig-") as tmp:
            stage = Path(tmp) / "src"
            shutil.copytree(d, stage, ignore=shutil.ignore_patterns(*GENERATED))
            if stored != name:
                (stage / stored).rename(stage / name)
            meta["kind"] = self._build(stage / name, meta)
        return True

    def _build(self, src: Path, meta: dict) -> str:
        """Render into a temporary directory, then swap it in. The old version stays
        beside it until the new one is in place, so a crash cannot lose it."""
        live = self.path(meta["id"])
        aside = self.s.store / f".old-{meta['id']}"
        tmp = Path(tempfile.mkdtemp(dir=self.s.store, prefix=".build-"))
        try:
            view = {"title": meta["title"], "note": meta.get("note", ""), "version": meta.get("version", 1)}
            view["when"] = datetime.now().strftime("%b %-d, %Y")
            kind = viewer.render(src, tmp, view)
            if kind in RAW_KINDS:  # an uploaded folder must never bring its own sandbox exemption
                (tmp / VIEWER_MARK).unlink(missing_ok=True)
            for name in ("meta.json", FRAME_JSON):  # keep the page working until _finish() rewrites them
                if (live / name).exists():
                    shutil.copy2(live / name, tmp / name)
            for p in tmp.rglob("*"):
                p.chmod(0o755 if p.is_dir() else 0o644)
            tmp.chmod(0o755)
            if aside.exists():
                shutil.rmtree(aside)
            if live.exists():
                live.rename(aside)
            tmp.rename(live)
        except BaseException:
            if aside.exists() and not live.exists():
                aside.rename(live)
            raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(aside, ignore_errors=True)
        return kind

    def _finish(self, meta: dict) -> None:
        d = self.path(meta["id"])
        if meta["kind"] not in RAW_KINDS:
            _write(d / VIEWER_MARK, "")
        self._card(d, meta)
        self._exports(d, meta)
        self._stamp(d, meta)
        frame = {k: meta.get(k) for k in ("title", "kind", "note", "updated")}
        _write(d / FRAME_JSON, json.dumps(frame | {"exports": json.loads(exports_json(meta))}))
        self._save(meta)
        self.reindex()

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
        page = index.read_text(encoding="utf-8", errors="replace")
        page = re.sub(re.escape(OG_START) + ".*?" + re.escape(OG_END), "", page, flags=re.S)
        _write(index, _insert_head(page, self._og(meta)))
        if meta["kind"] != "site":
            return
        for f in [*d.rglob("*.html"), *d.rglob("*.htm")]:
            if f == index or not f.is_file():
                continue
            try:
                page = f.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            page = re.sub(re.escape(SHIM_START) + ".*?" + re.escape(SHIM_END), "", page, flags=re.S)
            block = SHIM_START + RAW_SHIMS + SHIM_END
            m = re.search(r"<head(\s[^>]*)?>", page, re.I)
            _write(f, page[: m.end()] + block + page[m.end() :] if m else block + page)

    def _exports(self, d: Path, meta: dict) -> None:
        """What the Export tab offers. A failed export is skipped, never fatal."""
        out, slug = [], file_slug(meta["title"])
        if meta["kind"] == "markdown" and (d / "hermes-export.docx").exists():
            if self._print_pdf(d, meta["id"]):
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

    def signed_url(self, artifact_id: str, ttl: int = 300) -> str:
        """A short-lived private link on the content server. Same token as hermes.js."""
        self.path(artifact_id)
        key = self.s.token_key.read_text(encoding="utf-8").strip()
        if len(key) < 32:
            raise ValueError("token key missing or too short")
        exp = str(int(time.time()) + ttl)
        mac = hmac.new(key.encode(), f"v1.{exp}.i.{artifact_id}".encode(), hashlib.sha256).digest()
        sig = base64.urlsafe_b64encode(mac).decode().rstrip("=")
        return f"{self.s.print_origin}/t/{exp}/i/{sig}/{artifact_id}/"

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
                    continue  # .build-* and .old-* during an update
                try:
                    meta = self.get(d.name)
                except (NotFound, ValueError):
                    continue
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
            items.sort(key=lambda m: m["updated"], reverse=True)
            _write(self.s.store / "index.json", json.dumps(items, indent=1))
            return items
