import re
from urllib.parse import unquote

import pytest

from hermes_artifacts import viewer

META = {"title": "Sample", "note": "", "version": 1, "when": "Jan 1, 2026"}


def render(src, tmp_path):
    out = tmp_path / "out"
    return viewer.render(src, out, META), (out / "index.html").read_text(), out


def body(page):
    return page.split('<main class="body">')[1].split("</main>")[0]


TEXT_KINDS = {
    "a.md": ("# T\n\nHello **there**", "markdown"),
    "a.mmd": ("flowchart LR\n A-->B", "markdown"),
    "a.csv": ("name,qty\npear,3\n", "data"),
    "a.tsv": ("name\tqty\npear\t3\n", "data"),
    "a.json": ('{"a": 1}', "code"),
    "a.py": ("print(1)\n", "code"),
    "a.txt": ("plain", "text"),
    "a.html": ("<h1>raw</h1>", "html"),
}


@pytest.mark.parametrize("name", TEXT_KINDS)
def test_text_kinds(name, src, tmp_path):
    text, kind = TEXT_KINDS[name]
    (src / name).write_text(text)
    assert render(src / name, tmp_path)[0] == kind


def test_media_kinds(src, tmp_path, make):
    make("convert", "-size", "40x30", "xc:red", src / "a.png")
    make("convert", "-size", "40x30", "xc:red", src / "a.tiff")
    make("convert", "-size", "40x30", "xc:red", src / "a.pdf")
    make("ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=64x48:r=5", src / "a.mp4")
    make("ffmpeg", "-y", "-f", "lavfi", "-i", "sine=d=1", src / "a.mp3")
    want = {"a.png": "image", "a.tiff": "image", "a.pdf": "pdf", "a.mp4": "video", "a.mp3": "audio"}
    extra = {"a.tiff": "view.jpg", "a.pdf": "page1.png", "a.mp4": "poster.jpg", "a.mp3": "wave.png"}
    for name, kind in want.items():
        got, page, out = render(src / name, tmp_path / name)
        assert got == kind
        assert (out / name).is_file()
        if name in extra:
            assert (out / extra[name]).is_file() and extra[name] in page


def test_folder_becomes_a_gallery_without_symlinks_or_dotfiles(src, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    (src / "ok.txt").write_text("ok")
    (src / ".env").write_text("secret")
    (src / "link.txt").symlink_to(tmp_path / "secret.txt")
    kind, _, out = render(src, tmp_path)
    assert kind == "gallery"
    assert sorted(p.name for p in out.iterdir()) == ["index.html", "ok.txt"]


def test_site_never_follows_symlinks(src, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    (src / "index.html").write_text("<h1>site</h1>")
    (src / "link.txt").symlink_to(tmp_path / "secret.txt")
    kind, _, out = render(src, tmp_path)
    assert kind == "site"
    assert not (out / "link.txt").exists()


@pytest.mark.parametrize(
    "text",
    [
        "<script>alert(1)</script>",
        "a <script>alert(1)</script> b",
        "<img src=x onerror=alert(1)>",
        "<b onclick=alert(1)>x</b>",
        "<svg/onload=alert(1)>",
        "<iframe src=javascript:alert(1)></iframe>",
        "[x](javascript:alert(1))",
        "[x](JaVaScRiPt:alert(1))",
        "[x](&#106;avascript:alert(1))",
        "[x](java&#9;script:alert(1))",
        "[x](vbscript:alert(1))",
        "[x](data:text/html,<script>alert(1)</script>)",
        "![x](javascript:alert(1))",
        "| a |\n|---|\n| <img src=x onerror=alert(1)> |",
        "<details open ontoggle=alert(1)>x</details>",
    ],
)
def test_hostile_markdown_is_inert(text, src, tmp_path):
    (src / "a.md").write_text(text)
    out = body(render(src / "a.md", tmp_path)[1])
    tags = re.findall(r"<[a-zA-Z][^>]*>", out)
    assert not [t for t in tags if re.match(r"<(script|iframe|svg|object|embed)\b", t, re.I)]
    assert not [t for t in tags if re.search(r"\son\w+\s*=", t, re.I)]
    assert not [t for t in tags if re.search(r"(href|src)=\"\s*(javascript|vbscript|data:text)", t, re.I)]


def test_page_scripts_match_the_csp(src, tmp_path):
    """Every inline script on the page is one the CSP allows by hash."""
    (src / "a.md").write_text("```mermaid\nflowchart LR\n A-->B\n```")
    page = render(src / "a.md", tmp_path)[1]
    csp = re.search(r'Content-Security-Policy" content="([^"]+)"', page)[1]
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert len(scripts) == 2
    assert all(viewer._sha(s) in csp for s in scripts)
    assert "unsafe-inline" not in csp


def test_code_cannot_break_out_of_its_fence(src, tmp_path):
    (src / "a.py").write_text("~" * 40 + "\n<script>alert(1)</script>\n")
    assert "<script>alert" not in body(render(src / "a.py", tmp_path)[1])


@pytest.mark.parametrize(
    "name", ["a#b.txt", "a?b.txt", "a%20b.txt", "a\"b'<c>.txt", "og.jpg", ".hidden", "index.html.txt"]
)
def test_every_link_points_at_a_stored_file(name, src, tmp_path):
    (src / name).write_text("x")
    _, page, out = render(src / name, tmp_path)
    import html

    links = [unquote(html.unescape(h)) for h in re.findall(r'(?:href|src)="([^"#]+)"', body(page) + page)]
    local = {h for h in links if not h.startswith(("http", "/"))}
    assert local
    assert all((out / h).is_file() for h in local)


def test_markdown_only_brings_files_from_its_own_folder(src, tmp_path):
    (tmp_path / "secret.txt").write_text("secret")
    (src / "pic one.png").write_bytes(b"x")
    (src / "a.md").write_text("![a](pic%20one.png) ![b](../secret.txt) ![c](/etc/hostname)")
    _, _, out = render(src / "a.md", tmp_path)
    assert (out / "pic one.png").is_file()
    assert not (out / "secret.txt").exists() and not (out / "hostname").exists()


def test_word_export_never_embeds_outside_images(src, tmp_path, make):
    import zipfile

    make("convert", "-size", "8x8", "xc:red", tmp_path / "outside.png")
    make("convert", "-size", "8x8", "xc:blue", src / "inside.png")
    (src / "a.md").write_text(f"![a](inside.png)\n\n![b]({tmp_path}/outside.png)\n\n![c](../outside.png)")
    _, _, out = render(src / "a.md", tmp_path)
    media = [n for n in zipfile.ZipFile(out / "hermes-export.docx").namelist() if n.startswith("word/media/")]
    assert len(media) == 1


def test_a_missing_tool_only_costs_the_extra(src, tmp_path, make, monkeypatch):
    make("ffmpeg", "-y", "-f", "lavfi", "-i", "sine=d=1", src / "a.mp3")
    monkeypatch.setenv("PATH", "")
    kind, page, _ = render(src / "a.mp3", tmp_path)
    assert kind == "audio" and "wave.png" not in page


def test_a_missing_pandoc_is_an_error_not_an_empty_page(src, tmp_path, monkeypatch):
    (src / "a.md").write_text("hello")
    monkeypatch.setenv("PATH", "")
    with pytest.raises(viewer.RenderError):
        render(src / "a.md", tmp_path)


# ---------------------------------------------------------------- folder thumbnails


def noisy(make, out, *args, size="1200x900"):
    """A picture with enough detail to be worth a thumbnail."""
    make("convert", "-size", size, "plasma:fractal", "-attenuate", "0.5", "+noise", "Gaussian", *args, out)


def tiles(page):
    """[(link, what the tile shows)] of a gallery page."""
    out = []
    for link, inner in re.findall(r'<a class="tile panel" href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        shown = re.search(r'srcset="([^"]+)"', inner) or re.search(r'src="([^"]+)"', inner)
        out.append((unquote(link), unquote(shown[1]) if shown else None))
    return out


def shape(f):
    r = viewer.run(["identify", "-format", "%m %w %h %[opaque]", f"{f}[0]"])
    return r.stdout.split()


def test_a_folder_shows_small_thumbnails_and_links_the_originals(src, tmp_path, make):
    (src / "trip").mkdir()
    noisy(make, src / "trip/a b%20.jpg")
    noisy(make, src / "z.png")
    before = {p: p.read_bytes() for p in src.rglob("*") if p.is_file()}
    _, page, out = render(src, tmp_path)
    assert tiles(page) == [
        ("trip/a b%20.jpg", "hermes-thumbs/0.webp"),
        ("z.png", "hermes-thumbs/1.webp"),
    ]
    assert "2 files" in page and "2 images" in page
    for p, raw in before.items():
        assert (out / p.relative_to(src)).read_bytes() == raw
    for n in "01":
        kind, w, h, _ = shape(out / f"hermes-thumbs/{n}.webp")
        assert (kind, w, h) == ("WEBP", "720", "540")
    # Browsers without WebP get the original.
    assert '<img src="z.png" alt="" loading="lazy"></picture>' in page


def test_a_phone_photo_is_turned_the_right_way_up_and_loses_its_metadata(src, tmp_path, make):
    noisy(make, src / "a.jpg", "-set", "comment", "where I live")
    raw = (src / "a.jpg").read_bytes()
    exif = bytes.fromhex("4578696600004d4d002a00000008000101120003000000010006000000000000")
    (src / "a.jpg").write_bytes(raw[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + raw[2:])
    _, _, out = render(src, tmp_path)
    assert shape(out / "hermes-thumbs/0.webp")[1:3] == ["540", "720"]
    thumb = (out / "hermes-thumbs/0.webp").read_bytes()
    assert b"where I live" not in thumb and b"Exif" not in thumb


def test_a_transparent_picture_keeps_its_transparency(src, tmp_path, make):
    noisy(make, src / "a.png", "-alpha", "set", "-channel", "A", "-evaluate", "set", "40%")
    _, _, out = render(src, tmp_path)
    assert shape(out / "hermes-thumbs/0.webp")[3].lower() == "false"


def test_animations_small_files_and_other_formats_stay_as_they_are(src, tmp_path, make):
    noisy(make, src / "one.png", size="1000x800")
    make("convert", src / "one.png", "(", "+clone", "-negate", ")", src / "moving.gif")
    make("convert", src / "one.png", "(", "+clone", "-negate", ")", src / "moving.webp")
    make(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "nullsrc=s=300x300,geq=random(1)*255",
        "-frames:v",
        "3",
        "-f",
        "apng",
        src / "moving.png",
    )
    (src / "one.png").unlink()
    make("convert", "-size", "40x30", "xc:red", src / "small.jpg")
    (src / "drawing.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>' + " " * 200_000)
    assert all(p.stat().st_size > viewer.THUMB_FROM for p in src.iterdir() if p.name != "small.jpg")
    _, page, out = render(src, tmp_path)
    assert all(link == shown for link, shown in tiles(page)) and len(tiles(page)) == 5
    assert not (out / viewer.THUMBS).exists()


def test_thumbnails_stop_when_the_time_is_up(src, tmp_path, make, monkeypatch):
    noisy(make, src / "a.jpg")
    monkeypatch.setattr(viewer, "THUMBS_BUDGET", -1)
    assert tiles(render(src, tmp_path)[1]) == [("a.jpg", "a.jpg")]


def test_a_folder_still_publishes_without_the_image_tool(src, tmp_path, make, monkeypatch):
    noisy(make, src / "a.jpg")
    monkeypatch.setenv("PATH", "")
    assert tiles(render(src, tmp_path)[1]) == [("a.jpg", "a.jpg")]
