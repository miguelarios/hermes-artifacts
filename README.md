# hermes-artifacts

Self-hosted artifact pages for AI agents: publish a file, get a link that is private
until you choose to share it.

> **Status:** early development. Not usable on its own yet; the first release will be
> v0.1.0.

## Planned for v0.1

- Pages for Markdown, images, PDFs, video, audio, data, code and plain HTML
- Private by default, with public links that can expire
- An MCP endpoint and an HTTP API for publishing, each protected by a token
- Artifact content served from a separate domain than the app itself

## Development

Needs [uv](https://docs.astral.sh/uv/), Python 3.12 or newer, and the render tools: pandoc, ImageMagick,
ffmpeg, poppler-utils and the Lato font.

```bash
uv sync
uv run pytest
```

## License

MIT
