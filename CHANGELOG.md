# Changelog

## 0.2.0

- Agents can publish any file over MCP: `request_upload` returns a one-time link to send photos, PDFs,
  video, audio, folders, or a document with its pictures to
- `publish` and `update` take a `filename`, so code is shown in its own language
- `update` keeps what an artifact is when no kind is given. It used to turn everything into Markdown.
  Pictures the new text still shows are kept, and an artifact that isn't text is no longer replaced by accident
- Renaming a photo folder now changes the title on its page too
- New `rename` tool, and `get` returns short-lived links to download an artifact's files
- Fixed: over MCP, a refused call never said why
- New setting `API_ORIGIN`: where agents reach the API

## 0.1.1

- Fixed: PDF exports left browser processes behind, which stopped Markdown publishing after about 200 documents
- Fixed: reopening an artifact downloaded everything again, even when nothing had changed

## 0.1.0

First release.

- Pages for Markdown, images, PDFs, video, audio, data, code, folders and plain HTML
- Private by default, with public links that can expire
- Publishing over MCP and HTTP, with one token per agent
- The `artifact` command, for files and folders
- View counts that never store a visitor's address
- Two images: `hermes-artifacts-web` for visitors, `hermes-artifacts-api` for agents (amd64)
