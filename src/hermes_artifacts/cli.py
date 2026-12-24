"""artifact: publish files from the command line.

  artifact new <file|dir> [--title T] [--note N] [--public]     prints the link
  artifact update <id> <file|dir> [--title T]                   new version, same link
  artifact public <id> [--expires 7d|12h|2030-12-31] | private <id>
  artifact retitle <id> "New title" [--note N]
  artifact ls [--public|--private] [--json] | url <id> | rebuild [id...] | rm <id>
  artifact stats-collect [--container NAME]                     count page views

Talks to the publishing service at ARTIFACTS_URL (default http://127.0.0.1:8092) with
the token in ARTIFACTS_TOKEN, or in the file ARTIFACTS_TOKEN_FILE points to (default
~/.config/hermes-artifacts/token). Uses only the standard library.
"""

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote


def die(message: str):
    print(f"artifact: {message}", file=sys.stderr)
    sys.exit(1)


def token() -> str:
    if t := os.environ.get("ARTIFACTS_TOKEN", "").strip():
        return t
    f = Path(os.environ.get("ARTIFACTS_TOKEN_FILE") or Path.home() / ".config/hermes-artifacts/token")
    try:
        return f.read_text().strip()
    except OSError:
        die(f"no token: set ARTIFACTS_TOKEN or create {f}")


def call(method: str, path: str, body=None, content_type: str = "application/json", length=None) -> dict:
    base = os.environ.get("ARTIFACTS_URL", "http://127.0.0.1:8092").rstrip("/")
    if not base.startswith(("http://", "https://")):
        die("ARTIFACTS_URL must start with http:// or https://")
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token()}")
    if body is not None:
        req.add_header("Content-Type", content_type)
        if length is not None:
            req.add_header("Content-Length", str(length))
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e)
            detail = detail.get("error") or detail.get("detail")
        except ValueError:
            detail = e.reason
        die(f"{detail} (HTTP {e.code})")
    except (urllib.error.URLError, TimeoutError) as e:
        die(f"can't reach the service at {base}: {getattr(e, 'reason', e)}. Safe to run again.")


def companions(doc: Path) -> list[Path]:
    """Media a Markdown document shows, from its own folder only, never hidden files.
    The service picks from these with the same rule (viewer.image_refs)."""
    base, out = doc.parent.resolve(), []
    for ref in re.findall(r"!\[[^\]\n]{0,500}\]\(<?([^)\"'\s#?>]{1,500})", doc.read_text(errors="replace")):
        path = Path(unquote(ref))
        if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:|/", ref) or any(x.startswith(".") for x in path.parts):
            continue
        media = (mimetypes.guess_type(path.name)[0] or "").startswith(("image/", "video/", "audio/"))
        p = (doc.parent / path).resolve()
        if media and p.is_file() and base in p.parents and p not in out:
            out.append(p)
    return out


def upload(method: str, path: str, src: Path, fields: dict) -> dict:
    src = src.expanduser().resolve()
    if src.is_dir():
        root = src
        files = [p for p in sorted(src.rglob("*")) if p.is_file() and not p.is_symlink()]
        files = [p for p in files if not any(x.startswith(".") for x in p.relative_to(src).parts)]
        if len(files) == 1:  # keep a one-file folder a folder
            fields |= {"folder": "1"}
    elif src.is_file():
        root, files = src.parent, [src]
        if src.suffix.lower() in (".md", ".markdown") and (extra := companions(src)):
            files += extra
            fields |= {"main": src.name}
    else:
        die(f"{src} not found")
    if not files:
        die(f"{src} has no files to publish")
    mark = uuid.uuid4().hex
    with tempfile.TemporaryFile() as body:
        for k, v in fields.items():
            if v is not None:
                body.write(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for f in files:
            name = f.relative_to(root).as_posix().replace("\\", "\\\\").replace('"', '\\"')
            if re.search(r"[\r\n]", name):
                die(f"unusable file name: {f.name!r}")
            kind = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            head = f'--{mark}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
            body.write(f"{head}Content-Type: {kind}\r\n\r\n".encode())
            with open(f, "rb") as r:
                while chunk := r.read(1024 * 1024):
                    body.write(chunk)
            body.write(b"\r\n")
        body.write(f"--{mark}--\r\n".encode())
        size = body.tell()
        body.seek(0)
        return call(method, path, body, f"multipart/form-data; boundary={mark}", size)


def show_visibility(m: dict) -> None:
    print(m["url"])
    if m.get("expires"):
        end = datetime.fromtimestamp(m["expires"]).strftime("%b %-d %H:%M")
        print(f"public until {end}, then private again on its own", file=sys.stderr)


def collect(container: str) -> None:
    """Send the content server's recent log; the service skips what it already counted."""
    since = call("POST", "/api/stats", b"", "text/plain")["since"]
    cmd = ["docker", "logs", "--timestamps", *(["--since", since] if since else []), container]
    r = subprocess.run(cmd, capture_output=True, timeout=120)
    if r.returncode:
        die(f"docker logs failed: {r.stderr.decode(errors='replace').strip()[-300:]}")
    call("POST", "/api/stats", r.stdout[-30_000_000:], "text/plain")


def main() -> None:
    p = argparse.ArgumentParser(prog="artifact")
    s = p.add_subparsers(dest="cmd", required=True)
    n = s.add_parser("new")
    n.add_argument("path", type=Path)
    n.add_argument("--title")
    n.add_argument("--note", default="")
    n.add_argument("--public", action="store_true")
    u = s.add_parser("update")
    u.add_argument("id")
    u.add_argument("path", type=Path)
    u.add_argument("--title")
    u.add_argument("--note")
    v = s.add_parser("public")
    v.add_argument("id")
    v.add_argument("--expires", help="12h, 7d, 2w or a date")
    for name in ("private", "url", "rm"):
        s.add_parser(name).add_argument("id")
    t = s.add_parser("retitle")
    t.add_argument("id")
    t.add_argument("title")
    t.add_argument("--note")
    s.add_parser("rebuild").add_argument("ids", nargs="*")
    ls = s.add_parser("ls")
    ls.add_argument("--public", action="store_true")
    ls.add_argument("--private", action="store_true")
    ls.add_argument("--json", action="store_true")
    s.add_parser("stats-collect").add_argument("--container", default="artifacts-content")
    a = p.parse_args()
    one = f"/api/artifacts/{quote(a.id, safe='')}" if getattr(a, "id", None) else ""

    if a.cmd == "new":
        title = a.title or a.path.expanduser().resolve().stem.replace("-", " ").replace("_", " ")
        m = upload("POST", "/api/artifacts", a.path, {"title": title, "note": a.note})
        if a.public:
            m = call("PUT", f"/api/artifacts/{m['id']}/visibility", {"public": True})
        print(m["url"])
    elif a.cmd == "update":
        print(upload("PUT", one, a.path, {"title": a.title, "note": a.note})["url"])
    elif a.cmd in ("public", "private"):
        body = {"public": a.cmd == "public", "expires": getattr(a, "expires", None)}
        show_visibility(call("PUT", f"{one}/visibility", body))
    elif a.cmd == "retitle":
        print(call("PATCH", one, {"title": a.title, "note": a.note})["url"])
    elif a.cmd == "url":
        print(call("GET", one)["url"])
    elif a.cmd == "rm":
        call("DELETE", one)
        print(f"trashed {a.id}")
    elif a.cmd == "stats-collect":
        collect(a.container)
    elif a.cmd == "rebuild":
        for i in a.ids or [m["id"] for m in call("GET", "/api/artifacts?limit=100000")["artifacts"]]:
            done = call("POST", f"/api/artifacts/{quote(i, safe='')}/rebuild")["rebuilt"]
            print(f"{'rebuilt' if done else 'skipped (served as it is)'} {i}")
    elif a.cmd == "ls":
        items = call("GET", "/api/artifacts?limit=100000")["artifacts"]
        items = [m for m in items if not (a.public and not m["public"]) and not (a.private and m["public"])]
        if a.json:
            print(json.dumps(items, indent=1))
            return
        for m in items:
            st = m.get("stats") or {}
            views = st.get("views") or {}
            seen = (
                f"  [{views.get('p', 0) + views.get('t', 0)} views, {st.get('visitors', 0)} people]"
                if st
                else ""
            )
            state = "PUB " if m["public"] else "priv"
            print(f"{m['id']}  {state}  {m['updated'][:16]}  {m['kind']:<8} {m['title']}{seen}")


if __name__ == "__main__":
    main()
