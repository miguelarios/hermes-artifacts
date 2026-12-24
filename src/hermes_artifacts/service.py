"""The publishing service: MCP at /mcp and HTTP under /api, both behind a token.

It is never routed through the public web server, and nothing here is needed to view
an artifact.
"""

import logging
import tempfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from . import stats
from .config import Settings, load
from .library import Library, NotFound
from .publishing import BadRequest, Publisher, safe_path
from .tokens import Tokens
from .viewer import RenderError

log = logging.getLogger(__name__)
Kind = Literal["markdown", "html", "mermaid", "csv", "json", "text", "svg"]
ArtifactId = Annotated[str, Field(description="The ten-character id from the artifact link")]
MAX_FILES = 500


class RequireToken:
    """Every path except /healthz needs a known agent's bearer token. Also refuses
    oversized uploads before any of the body is read."""

    def __init__(self, app, tokens: Tokens, max_body: int):
        self.app, self.tokens, self.max_body = app, tokens, max_body

    def _too_big(self, headers: dict) -> str | None:
        if b"transfer-encoding" in headers:
            return "send a Content-Length"
        length = headers.get(b"content-length", b"0")
        return "upload too large" if not length.isdigit() or int(length) > self.max_body else None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or (scope["type"] == "http" and scope["path"] == "/healthz"):
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return None
        incoming = dict(scope["headers"])
        scheme, _, token = incoming.get(b"authorization", b"").decode("latin-1").partition(" ")
        agent = None
        if scheme.lower() == "bearer" and token:
            agent = self.tokens.agent(token.strip())  # one tiny file; never waits for a thread
        if not agent:
            headers = {"WWW-Authenticate": "Bearer"}
            return await JSONResponse({"error": "missing or unknown token"}, 401, headers)(
                scope, receive, send
            )
        log.info("%s %s %r", agent, scope["method"], scope["path"][:200])
        if problem := self._too_big(incoming):
            return await JSONResponse({"error": problem}, 413)(scope, receive, send)
        return await self.app(scope, receive, send)


class Busy(RuntimeError):
    """Too many builds are already waiting."""


class Builds:
    """Page builds get a few threads of their own, so a slow one never holds up
    listing, sharing or taking something private."""

    def __init__(self, at_once: int = 3, waiting: int = 30):
        self.limiter, self.room = anyio.CapacityLimiter(at_once), at_once + waiting

    async def run(self, fn: Callable, *args) -> Any:
        if self.room <= 0:
            raise Busy("too many pages are being built; try again in a minute")
        self.room -= 1  # no await since the check, so a burst cannot slip past it
        try:
            return await anyio.to_thread.run_sync(fn, *args, limiter=self.limiter)
        finally:
            self.room += 1


def _mcp(pub: Publisher, builds: Builds) -> MCPServer:
    server = MCPServer(
        "artifacts",
        instructions="Publish documents, pages and data as links. New artifacts are always private. "
        "Only make one public when the user asks for that.",
    )

    async def call(fn: Callable, *args, run: Callable = run_in_threadpool) -> Any:
        try:
            return await run(fn, *args)
        except NotFound:
            raise ValueError("no artifact with that id") from None
        except Busy as e:
            raise ValueError(str(e)) from None

    def tool(read_only=False, destructive=False, idempotent=True):
        hints = {"readOnlyHint": read_only, "destructiveHint": destructive}
        return server.tool(annotations=hints | {"idempotentHint": idempotent, "openWorldHint": False})

    @tool()
    async def publish(
        title: Annotated[str, Field(description="Shown on the page and in link previews")],
        content: Annotated[str, Field(description="The full text of the artifact")],
        kind: Annotated[Kind, Field(description="What the content is")] = "markdown",
        note: Annotated[str, Field(description="Optional one-line summary shown under the title")] = "",
    ) -> dict[str, Any]:
        """Create a new private artifact from text and return its link. To revise an
        existing one, use update so the link stays the same. Files such as images and
        PDFs are uploaded over HTTP instead."""
        return await call(pub.publish_text, title, content, kind, note, run=builds.run)

    @tool(idempotent=False)
    async def update(
        id: ArtifactId,
        content: Annotated[str, Field(description="The full new text, not a diff")],
        kind: Kind = "markdown",
        title: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new version of an artifact at the same link. Its visibility does
        not change, so an update to a public artifact is public at once."""
        return await call(pub.update_text, id, content, kind, title, note, run=builds.run)

    @tool()
    async def set_visibility(
        id: ArtifactId,
        public: Annotated[bool, Field(description="true: anyone with the link can open it")],
        expires: Annotated[str | None, Field(description="Optional end: 12h, 7d, 2w or 2030-12-31")] = None,
    ) -> dict[str, Any]:
        """Make an artifact public or private. Only make one public when the user asked
        for it, and never when it holds personal information or secrets."""
        return await call(pub.set_visibility, id, public, expires)

    @tool(read_only=True)
    async def search(
        query: Annotated[str, Field(description="Words in the title, note, kind or id")] = "", limit: int = 50
    ) -> dict[str, Any]:
        """List artifacts, newest first."""
        return {"artifacts": await call(pub.search, query, limit)}

    @tool(read_only=True)
    async def get(id: ArtifactId) -> dict[str, Any]:
        """One artifact's details, and the text it was made from when it is text."""
        return await call(pub.view, id) | {"content": await call(pub.source, id)}

    @tool(destructive=True)
    async def delete(id: ArtifactId) -> dict[str, Any]:
        """Take an artifact down. Its link stops working; the files go to the trash."""
        await call(pub.delete, id)
        return {"id": id, "deleted": True}

    return server


class Visibility(BaseModel):
    public: bool
    expires: str | None = None


class Rename(BaseModel):
    title: str
    note: str | None = None


def create_app(settings: Settings | None = None) -> RequireToken:
    s = settings or load()
    pub = Publisher(Library(s))
    builds = Builds()
    server = _mcp(pub, builds)
    hosts = [*s.api_hosts, "127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*"]
    mcp_app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=16 * 1024 * 1024,
        transport_security=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[]),
    )

    @asynccontextmanager
    async def lifespan(_):
        async with server.session_manager.run():
            yield

    api = FastAPI(
        title="hermes-artifacts", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )

    @api.exception_handler(NotFound)
    async def missing(_, __):
        return JSONResponse({"error": "no artifact with that id"}, 404)

    @api.exception_handler(BadRequest)
    async def refused(_, e):
        return JSONResponse({"error": str(e)}, 400)

    @api.exception_handler(Busy)
    async def busy(_, e):
        return JSONResponse({"error": str(e)}, 503, {"Retry-After": "60"})

    @api.exception_handler(RenderError)
    async def unrendered(_, e):
        log.error("render failed: %s", e)
        return JSONResponse({"error": "the page could not be rendered"}, 422)

    async def receive(files: list[UploadFile], tmp: str, main: str | None, folder: bool) -> Path:
        """Save an upload. One file is that file; several are a folder, unless main
        names the document the others belong to."""
        root = Path(tmp) / "upload"
        root.mkdir()
        if len(files) > MAX_FILES:
            raise BadRequest(f"too many files ({MAX_FILES} at most)")
        total, seen = 0, set()
        for f in files:
            rel = safe_path(f.filename or "")
            if rel in seen:
                raise BadRequest(f"duplicate file name: {str(rel)[:80]!r}")
            seen.add(rel)
            out = root / rel
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                with open(out, "xb") as w:
                    while chunk := await f.read(1024 * 1024):
                        total += len(chunk)
                        if total > s.max_upload:
                            raise HTTPException(413, "upload too large")
                        await run_in_threadpool(w.write, chunk)
            except (FileExistsError, NotADirectoryError, IsADirectoryError):
                raise BadRequest(f"conflicting file name: {str(rel)[:80]!r}") from None
        if main:
            if safe_path(main) not in seen:
                raise BadRequest("main must name one of the files")
            return root / safe_path(main)
        return root / next(iter(seen)) if len(seen) == 1 and not folder else root

    @api.get("/healthz")
    async def healthz():
        return {"ok": True}

    @api.get("/api/artifacts")
    async def list_artifacts(q: str = "", limit: int = 200):
        return {"artifacts": await run_in_threadpool(pub.search, q, limit)}

    @api.post("/api/artifacts", status_code=201)
    async def publish(
        files: list[UploadFile],
        title: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
        main: Annotated[str | None, Form()] = None,
        folder: Annotated[bool, Form()] = False,
    ):
        with tempfile.TemporaryDirectory() as d:
            src = await receive(files, d, main, folder)
            return await builds.run(pub.publish_file, src, title, note, Path(d) / "upload" if main else None)

    @api.get("/api/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str):
        return await run_in_threadpool(pub.view, artifact_id)

    @api.put("/api/artifacts/{artifact_id}")
    async def update(
        artifact_id: str,
        files: list[UploadFile],
        title: Annotated[str | None, Form()] = None,
        note: Annotated[str | None, Form()] = None,
        main: Annotated[str | None, Form()] = None,
        folder: Annotated[bool, Form()] = False,
    ):
        await run_in_threadpool(pub.view, artifact_id)
        with tempfile.TemporaryDirectory() as d:
            src = await receive(files, d, main, folder)
            return await builds.run(pub.update_file, artifact_id, src, title, note)

    @api.patch("/api/artifacts/{artifact_id}")
    async def rename(artifact_id: str, body: Rename):
        return await builds.run(pub.rename, artifact_id, body.title, body.note)

    @api.put("/api/artifacts/{artifact_id}/visibility")
    async def visibility(artifact_id: str, body: Visibility):
        return await run_in_threadpool(pub.set_visibility, artifact_id, body.public, body.expires)

    @api.post("/api/artifacts/{artifact_id}/rebuild")
    async def rebuild(artifact_id: str):
        return {"id": artifact_id, "rebuilt": await builds.run(pub.lib.rebuild, artifact_id)}

    @api.delete("/api/artifacts/{artifact_id}")
    async def delete(artifact_id: str):
        await run_in_threadpool(pub.delete, artifact_id)
        return {"id": artifact_id, "deleted": True}

    @api.post("/api/stats")
    async def collect(request: Request):
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 32 * 1024 * 1024:
                raise HTTPException(413, "log too large")
        return await run_in_threadpool(stats.collect, pub.lib, body.decode("utf-8", "replace"))

    api.mount("/", mcp_app)
    return RequireToken(api, Tokens(s.agents), s.max_upload + 1024 * 1024)
