"""What agents can do, shared by the MCP tools and the HTTP API."""

import hashlib
import json
import logging
import re
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from . import viewer
from .library import Library, _write

log = logging.getLogger(__name__)
RETRY_WINDOW = 15 * 60  # the same publish again within this many seconds is a retry
MAX_TEXT = 4_000_000
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
KINDS = {
    "markdown": "document.md",
    "html": "page.html",
    "mermaid": "diagram.mmd",
    "csv": "table.csv",
    "json": "data.json",
    "text": "text.txt",
    "svg": "image.svg",
}


# Text can't be one of these, whatever the file is called.
NOT_TEXT = (viewer.IMAGE - {".svg"}) | viewer.IMAGE_CONVERT | viewer.VIDEO | viewer.AUDIO | {".pdf"}
NOT_TEXT |= {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub", ".zip", ".gz", ".7z"}
DOWNLOAD_TTL = 15 * 60
MAX_DOWNLOADS = 100


class BadRequest(ValueError):
    """The caller can fix this; the message is safe to show."""


def clean_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title).strip()
    if CONTROL.search(title):
        raise BadRequest("title has control characters")
    if not title:
        raise BadRequest("title is required")
    if len(title) > 200:
        raise BadRequest("title is too long (200 characters at most)")
    return title


def clean_note(note: str | None) -> str | None:
    if note is not None and len(note) > 1000:
        raise BadRequest("note is too long (1000 characters at most)")
    if note and CONTROL.search(note):
        raise BadRequest("note has control characters")
    return note


def safe_path(name: str) -> PurePosixPath:
    """A relative upload path with no way out of its folder."""
    p = PurePosixPath(name)
    bad = not name or len(name) > 400 or "\\" in name or re.search(r"[\x00-\x1f\x7f]", name)
    if (
        bad
        or p.is_absolute()
        or not p.parts
        or any(x in ("..", ".") or len(x.encode()) > 200 for x in p.parts)
    ):
        raise BadRequest(f"unusable file name: {name[:80]!r}")
    return p


def parse_expiry(text: str) -> int:
    """12h, 7d, 2w, or an ISO date or time. A date means the end of that day."""
    text = text.strip()
    if m := re.fullmatch(r"([0-9]{1,5})\s*([hdw])", text.lower()):
        until = int(time.time()) + int(m[1]) * {"h": 3600, "d": 86400, "w": 604800}[m[2]]
    else:
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            raise BadRequest("expires: use 12h, 7d, 2w or a date like 2030-12-31") from None
        if len(text) == 10:
            when = when.replace(hour=23, minute=59)
        until = int(when.timestamp())
    if until <= time.time():
        raise BadRequest("expires: that time has already passed")
    if until > 9_999_999_999:
        raise BadRequest("expires: too far in the future")
    return until


class Publisher:
    def __init__(self, library: Library):
        self.lib = library
        self._recent = library.s.data_dir / "recent.json"
        self._guard = threading.Lock()
        self._busy: dict[str, tuple[threading.Lock, int]] = {}  # publishes under way, by content

    def view(self, artifact_id: str) -> dict:
        m = self.lib.get(artifact_id)
        until = self.lib.public_until(artifact_id)
        keep = {k: m.get(k) for k in ("id", "title", "kind", "note", "version", "created", "updated")}
        return keep | {"url": self.lib.url(m["id"]), "public": until != 0, "expires": until or None}

    def publish_file(self, src: Path, title: str, note: str = "", root: Path | None = None) -> dict:
        """Create a private artifact from src. root holds everything that was sent,
        when that is more than src. Sending the same thing again shortly after returns
        the first artifact, so a client that timed out can safely retry."""
        title, note = clean_title(title), clean_note(note) or ""
        root = root or src
        digest = hashlib.sha256(json.dumps([src.name, str(src.relative_to(root)), title, note]).encode())
        files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file())
        for p in files:
            digest.update(str(p.relative_to(root)).encode() + b"\0")
            with open(p, "rb") as f:
                digest.update(hashlib.file_digest(f, "sha256").digest())
        key = digest.hexdigest()
        with self._guard:
            lock, waiting = self._busy.get(key, (threading.Lock(), 0))
            self._busy[key] = (lock, waiting + 1)
        try:
            with lock:  # only a retry of the same thing waits here
                hit = self._load_recent().get(key)
                if hit and self._untouched(hit):
                    return self.view(hit["id"])
                meta = self.lib.create(src, title, note)
                with self._guard:
                    recent = self._load_recent()
                    recent[key] = {"id": meta["id"], "meta": meta, "at": time.time()}
                    _write(self._recent, json.dumps(recent), 0o600)
        finally:
            with self._guard:
                lock, waiting = self._busy.pop(key)
                if waiting > 1:
                    self._busy[key] = (lock, waiting - 1)
        return self.view(meta["id"])

    def _untouched(self, hit: dict) -> bool:
        """Still exactly what that publish made: private, and not revised or renamed."""
        try:
            same = self.lib.get(hit["id"]) == hit.get("meta")
        except LookupError:
            return False
        return same and not self.lib.is_public(hit["id"])

    def _load_recent(self) -> dict:
        try:
            data = json.loads(self._recent.read_text())
            return {k: v for k, v in data.items() if v["at"] > time.time() - RETRY_WINDOW}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def update_file(self, artifact_id: str, src: Path, title: str | None, note: str | None) -> dict:
        self.lib.update(artifact_id, src, clean_title(title) if title else None, clean_note(note))
        return self.view(artifact_id)

    def rename(self, artifact_id: str, title: str, note: str | None) -> dict:
        self.lib.rename(artifact_id, clean_title(title), clean_note(note))
        return self.view(artifact_id)

    def _text_file(self, folder: str, content: str, kind: str, filename: str | None) -> Path:
        if filename is not None:
            name = safe_path(filename)
            if len(name.parts) != 1 or filename.startswith("."):
                raise BadRequest("filename must be a plain file name like script.py")
            if name.suffix.lower() in NOT_TEXT:
                raise BadRequest("that is not a text file; use request_upload to send it")
        elif kind not in KINDS:
            raise BadRequest(f"kind must be one of: {', '.join(KINDS)}")
        if not content.strip():
            raise BadRequest("content is empty")
        if len(content) > MAX_TEXT:
            raise BadRequest("content is too large; upload it as a file instead")
        f = Path(folder) / (filename or KINDS[kind])
        f.write_text(content, encoding="utf-8", errors="replace")
        return f

    def publish_text(self, title: str, content: str, kind: str, note: str = "", filename=None) -> dict:
        with tempfile.TemporaryDirectory() as d:
            return self.publish_file(self._text_file(d, content, kind, filename), title, note)

    def update_text(
        self, artifact_id: str, content: str, kind: str | None, title=None, note=None, filename=None
    ) -> dict:
        """Without a kind or a file name, the artifact stays what it is. Pictures the
        new text still shows are kept."""
        if kind is None and filename is None:
            if self.source(artifact_id) is None:
                raise BadRequest(
                    "this artifact isn't text, so new text would replace its files. To send new files, use "
                    "request_upload with this id. To really turn it into text, set kind"
                )
            filename = viewer.safe_name(Path(self.lib.get(artifact_id).get("source") or "document.md").name)
        with tempfile.TemporaryDirectory() as d:
            f = self._text_file(d, content, kind or "markdown", filename)
            self.lib.update(artifact_id, f, clean_title(title) if title else None, clean_note(note), True)
            return self.view(artifact_id)

    def downloads(self, artifact_id: str) -> dict:
        """Links to an artifact's files that stop working after a few minutes."""
        m, d = self.lib.get(artifact_id), self.lib.path(artifact_id)
        files = [(x["name"], x["file"]) for x in m.get("exports") or []]
        if m["kind"] in ("gallery", "site", "markdown"):
            inside = sorted(p.relative_to(d) for p in d.rglob("*") if p.is_file())
            keep = viewer.RESERVED - ({"index.html"} if m["kind"] == "site" else set())
            inside = [p for p in inside if p.parts[0] not in keep and not p.name.startswith(".")]
            listed = {f for _, f in files}
            files += [(p.as_posix(), p.as_posix()) for p in inside if p.as_posix() not in listed]
        try:
            base = self.lib.signed_url(artifact_id, DOWNLOAD_TTL, self.lib.s.content_origin)
        except (OSError, ValueError) as e:  # the details are still worth returning
            log.warning("no download links: %s", e)
            return {"downloads": []}
        links = [
            {"name": n, "url": f"{base}{quote(f)}?dl=1&name={quote(PurePosixPath(n).name, safe='')}"}
            for n, f in files[:MAX_DOWNLOADS]
        ]
        left = len(files) - len(links)
        return {"downloads": links} | ({"downloads_left_out": left} if left else {})

    def set_visibility(self, artifact_id: str, public: bool, expires: str | None = None) -> dict:
        # An empty expires is a mistake (an unset variable, say), never "no expiry".
        if expires is not None and not public:
            raise BadRequest("expires only applies when making an artifact public")
        self.lib.set_visibility(artifact_id, public, None if expires is None else parse_expiry(expires))
        return self.view(artifact_id)

    def search(self, query: str = "", limit: int = 50) -> list[dict]:
        words = query.lower().split()
        out = []
        for m in self.lib.reindex():
            text = " ".join(str(m.get(k) or "") for k in ("id", "title", "note", "kind")).lower()
            if all(w in text for w in words):
                out.append(m)
        return out[: max(1, limit)]

    def source(self, artifact_id: str) -> str | None:
        """The text an artifact was made from, or None when it is not text."""
        m = self.lib.get(artifact_id)
        exports = {x["label"].split(" ")[0]: x["file"] for x in m.get("exports") or []}
        name = exports.get("Original") or (exports.get("HTML") if m["kind"] == "html" else None)
        f = self.lib.path(artifact_id) / name if name else None
        if not f or not f.is_file() or f.stat().st_size > MAX_TEXT:
            return None
        try:
            return f.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return None

    def delete(self, artifact_id: str) -> None:
        self.lib.delete(artifact_id)
