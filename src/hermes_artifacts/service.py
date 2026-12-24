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
    """Every path except /healthz needs a known agent's bearer token."""

    def __init__(self, app, tokens: Tokens):
        self.app, self.tokens = app, tokens

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan" or (scope["type"] == "http" and scope["path"] == "/healthz"):
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return None
        value = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = value.partition(" ")
        agent = None
        if scheme.lower() == "bearer" and token:
            agent = await run_in_threadpool(self.tokens.agent, token.strip())
        if not agent:
            headers = {"WWW-Authenticate": "Bearer"}
            return await JSONResponse({"error": "missing or unknown token"}, 401, headers)(
                scope, receive, send
            )
        log.info("%s %s %s", agent, scope["method"], scope["path"])
        return await self.app(scope, receive, send)


def _mcp(pub: Publisher) -> MCPServer:
    server = MCPServer(
        "artifacts",
        instructions="Publish documents, pages and data as links. New artifacts are always private. "
        "Only make one public when the user asks for that.",
    )

    async def call(fn: Callable, *args) -> Any:
        try:
            return await run_in_threadpool(fn, *args)
        except NotFound:
            raise ValueError("no artifact with that id") from None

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
        return await call(pub.publish_text, title, content, kind, note)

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
        return await call(pub.update_text, id, content, kind, title, note)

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
    server = _mcp(pub)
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
            return await run_in_threadpool(pub.publish_file, src, title, note)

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
            return await run_in_threadpool(pub.update_file, artifact_id, src, title, note)

    @api.patch("/api/artifacts/{artifact_id}")
    async def rename(artifact_id: str, body: Rename):
        return await run_in_threadpool(pub.rename, artifact_id, body.title, body.note)

    @api.put("/api/artifacts/{artifact_id}/visibility")
    async def visibility(artifact_id: str, body: Visibility):
        return await run_in_threadpool(pub.set_visibility, artifact_id, body.public, body.expires)

    @api.post("/api/artifacts/{artifact_id}/rebuild")
    async def rebuild(artifact_id: str):
        return {"id": artifact_id, "rebuilt": await run_in_threadpool(pub.lib.rebuild, artifact_id)}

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
    return RequireToken(api, Tokens(s.data_dir / "secret" / "agents.json"))
