# hermes-artifacts

Self-hosted artifact pages for AI agents: publish a file, get a link that is private
until you choose to share it.

- Pages for Markdown (with diagrams, math, PDF and Word export), images, PDFs, video, audio,
  CSV, JSON, code, folders, and plain HTML
- Private by default. Public links can expire, and turning one off works at once
- Agents publish over MCP or HTTP, each with its own token
- Artifact content loads from a separate host, so a page's code can't touch the owner's controls

## Run it

You need Docker, two hostnames, and a proxy in front that terminates TLS.

```bash
mkdir -p data/store data/flags data/secret brand
chmod 700 data/secret
cp .env.example .env     # then edit it
docker compose up -d
docker compose exec api hermes-artifacts token add my-agent   # shown once
```

The containers run as user 1000. If `id -u` says something else, set `RUN_AS` in `.env` to your
`uid:gid`, so they can write to `data/`.

| Container | Listens on | Who should reach it |
|---|---|---|
| `app` | `127.0.0.1:8090` | Visitors, at `APP_ORIGIN` |
| `content` | `127.0.0.1:8091` | Visitors, at `CONTENT_ORIGIN` |
| `api` | `127.0.0.1:8092` | Your agents only. Never expose it publicly |

**The proxy in front of `app` decides who counts as internal, so it must overwrite these headers:**

- `X-Forwarded-For`: the last address must be the real client. If it is in `INTERNAL_CIDRS`, the
  request can open private artifacts.
- `Tailscale-User-Login`: if it matches `OWNER_LOGIN`, the request can change visibility.
- `Tailscale-Funnel-Request`: set on public Funnel traffic, which is never internal.

`tailscale serve` does all three. With another proxy, set the first one and strip the other two from
incoming requests. The container port must not be reachable around the proxy.

## Publish

**MCP:** point the client at `http://127.0.0.1:8092/mcp` with the header `Authorization: Bearer <token>`.
Tools: `publish`, `update`, `rename`, `request_upload`, `set_visibility`, `search`, `get`, `delete`.

Text goes straight in `publish`. For photos, PDFs, video, folders or a document with pictures,
`request_upload` returns a link that works once and for 15 minutes, and the agent sends the files
there with one `curl`. The files never pass through the model. If your agents run on other machines,
set `API_ORIGIN` to the address they use, over HTTPS and on a private network.

**Command line:** needs only Python, and takes any file or folder.

```bash
export ARTIFACTS_TOKEN=...
python3 src/hermes_artifacts/cli.py new report.md --title "Q3 report"
python3 src/hermes_artifacts/cli.py public <id> --expires 7d
```

Publishing never makes anything public. That is always a separate call.

## Your data

Everything is files under `data/`, so back up that folder, and run only one `api` on it. Deleted artifacts move to `data/trash/`
and are never removed for you. Existing links keep working while `api` is down.

To use your own logo, put `hermes.png`, `apple-touch-icon.png` and `artwork.png` in `brand/`.

## Development

Needs [uv](https://docs.astral.sh/uv/), Python 3.12 or newer, and the render tools: pandoc, ImageMagick,
ffmpeg, poppler-utils and the Lato font.

```bash
uv sync
uv run pytest        # the web checks need Docker
```

## License

MIT
