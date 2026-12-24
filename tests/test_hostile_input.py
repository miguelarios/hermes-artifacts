"""Regression tests for a security review of the renderer and the store."""

import json
import os
import subprocess
import sys
import time

import pytest

from hermes_artifacts import viewer
from hermes_artifacts.library import Library, NotFound

META = {"title": "T", "note": "", "version": 1, "when": "Jan 1, 2026"}


def names(library, meta):
    d = library.path(meta["id"])
    return {p.relative_to(d).as_posix() for p in d.rglob("*")}


def index(library):
    return [m["id"] for m in json.loads((library.s.store / "index.json").read_text())]


# ---------------------------------------------------------------- disguised media


def test_an_svg_posing_as_a_photo_is_never_decoded(library, src, tmp_path, make):
    make("convert", "-size", "20x20", "xc:red", tmp_path / "private.png")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="20" '
        f'height="20"><image width="20" height="20" xlink:href="{tmp_path}/private.png"/></svg>'
    )
    for name in ("scan.tiff", "scan.heic", "scan.png"):
        (src / name).write_text(svg)
        m = library.create(src / name, "T")
        assert "view.jpg" not in names(library, m)
        assert "20×20" not in (library.path(m["id"]) / "index.html").read_text()


def test_postscript_posing_as_a_photo_is_never_run(library, src, tmp_path):
    out = tmp_path / "written"
    (src / "scan.tiff").write_text(f"%!PS\n({out}) (w) file (1) writestring closefile\nshowpage\n")
    m = library.create(src / "scan.tiff", "T")
    assert "view.jpg" not in names(library, m) and not out.exists()


def test_the_policy_refuses_script_formats_even_when_asked(src):
    (src / "a.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>')
    for coder in ("svg", "msvg", "ps", "pdf", "mvg", "text"):
        r = viewer.run(["convert", f"{coder}:{src / 'a.svg'}", str(src / "out.png")])
        assert r.returncode != 0, coder
    assert not (src / "out.png").exists()


@pytest.mark.parametrize("fmt", ["tiff", "png", "jpg", "gif", "webp", "bmp"])
def test_real_photos_still_work(fmt, library, src, make):
    f = src / f"odd %03d [0] name.{fmt}"
    make("convert", "-size", "20x10", "xc:red", src / f"plain.{fmt}")
    (src / f"plain.{fmt}").rename(f)
    m = library.create(f, "T")
    assert "20×10" in (library.path(m["id"]) / "index.html").read_text()
    assert ("view.jpg" in names(library, m)) == (fmt == "tiff")


def test_a_playlist_posing_as_a_video_opens_nothing(library, src, tmp_path, make):
    make("ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=64x48:r=5", tmp_path / "private.mp4")
    (src / "clip.mp4").write_text(
        '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
        'mediaPresentationDuration="PT2S" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"><Period>'
        '<AdaptationSet mimeType="video/mp4"><Representation id="1" bandwidth="1" codecs="avc1">'
        f"<BaseURL>file://{tmp_path}/private.mp4</BaseURL></Representation></AdaptationSet></Period></MPD>"
    )
    (src / "clip.mp3").write_text(f"ffconcat version 1.0\nfile '{tmp_path}/private.mp4'\n")
    assert "poster.jpg" not in names(library, library.create(src / "clip.mp4", "T"))
    assert "wave.png" not in names(library, library.create(src / "clip.mp3", "T"))


# ---------------------------------------------------------------- what comes along


def test_a_document_cannot_pick_which_files_get_published(library, src):
    for f in (".env", "taxes.csv", "x.js", "pic.png", ".hidden/pic.png", "sub/ok.png"):
        (src / f).parent.mkdir(exist_ok=True)
        (src / f).write_text("x")
    (src / "a.md").write_text(
        "[.](.env) [.](taxes.csv) ![.](.env) ![.](taxes.csv) ![.](x.js) ![.](.hidden/pic.png) "
        "![.](sub/../.env) [.](pic.png)\n\n![ok](sub/ok.png)"
    )
    got = names(library, library.create(src / "a.md", "T"))
    assert "sub/ok.png" in got
    assert not got & {".env", "file-env", "taxes.csv", "x.js", "pic.png", ".hidden/pic.png"}


def test_a_site_leaves_hidden_files_and_our_names_behind(library, src):
    (src / "index.html").write_text("<h1>x</h1>")
    (src / "meta.json").mkdir()
    (src / ".env").write_text("secret")
    (src / ".git").mkdir()
    (src / "og.jpg").mkdir()
    (src / "page.html").write_text("x")
    m = library.create(src, "Site")
    assert m["kind"] == "site"
    assert not {".env", ".git"} & names(library, m) and "page.html" in names(library, m)
    assert index(library) == [m["id"]]


def test_a_gallery_shows_only_what_was_uploaded(library, src):
    (src / "a.txt").write_text("x")
    m = library.create(src, "G")
    page = (library.path(m["id"]) / "index.html").read_text()
    assert "1 files" in page and ".staging" not in page


def photo(make, out):
    make("convert", "-size", "900x700", "plasma:fractal", "-attenuate", "0.5", "+noise", "Gaussian", out)


def shown(library, m):
    return (library.path(m["id"]) / "index.html").read_text()


def test_an_upload_cannot_pose_as_our_thumbnails(library, src, make):
    photo(make, src / "a.jpg")
    for d in ("hermes-thumbs", "sub/hermes-thumbs"):
        (src / d).mkdir(parents=True)
        (src / d / "0.webp").write_text("planted")
    m = library.create(src, "G")
    d = library.path(m["id"])
    assert (d / "hermes-thumbs/0.webp").read_bytes()[8:12] == b"WEBP"  # ours, not theirs
    # Deeper down the name means nothing, so that file is an ordinary one.
    assert (d / "sub/hermes-thumbs/0.webp").read_text() == "planted"
    assert "2 files" in shown(library, m) and 'href="hermes-thumbs/' not in shown(library, m)


def test_a_file_named_like_the_thumbnail_folder_does_not_stop_a_publish(library, src, make):
    photo(make, src / "a.jpg")
    (src / "hermes-thumbs").write_text("x")
    m = library.create(src, "G")
    assert "hermes-thumbs/0.webp" in names(library, m) and "1 files" in shown(library, m)


def test_pictures_that_are_not_what_they_say_get_no_thumbnail(library, src, tmp_path, make):
    photo(make, tmp_path / "private.jpg")
    pad = " " * 200_000
    (src / "a.jpg").write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg"><image href="{tmp_path}/private.jpg"/></svg>{pad}'
    )
    (src / "b.png").write_text(f"%!PS\n({tmp_path}/written) (w) file closefile\nshowpage\n{pad}")
    (src / "c.jpg").write_bytes(b"\xff\xd8\xff" + os.urandom(200_000))  # broken
    (src / "d.webp").write_bytes(b"RIFF\0\0\0\0WEBPVP8X" + b"\0" * 200_000)  # broken
    (src / "e.jpg").symlink_to(tmp_path / "private.jpg")
    m = library.create(src, "G")
    page = shown(library, m)
    assert "4 files" in page and "<source" not in page and 'src="c.jpg"' in page
    assert not any(n.endswith("0.webp") for n in names(library, m))
    assert not (tmp_path / "written").exists()


def test_a_small_file_with_a_huge_picture_is_refused_quickly(library, src, make):
    make("convert", "-size", "12000x12000", "xc:red", "-define", "webp:lossless=true", src / "a.webp")
    make("convert", "-size", "16000x16000", "xc:red", "-interlace", "JPEG", "-quality", "50", src / "b.jpg")
    make("convert", "-size", "12000x12000", "xc:red", "-define", "png:bit-depth=1", src / "c.png")
    for f in src.iterdir():  # past the size below which nothing is decoded
        f.write_bytes(f.read_bytes() + b"\0" * viewer.THUMB_FROM)
    start = time.monotonic()
    m = library.create(src, "G")
    assert time.monotonic() - start < 8
    assert "3 files" in shown(library, m) and "<source" not in shown(library, m)


def test_thumbnails_survive_a_rename_and_follow_an_update(library, src, make):
    photo(make, src / "a.jpg")
    m = library.create(src, "G")
    first = names(library, m)
    assert "hermes-thumbs/0.webp" in first
    library.rename(m["id"], "New title")
    assert names(library, m) == first
    (src / "a.jpg").unlink()
    (src / "b.txt").write_text("x")
    library.update(m["id"], src)
    assert not any("hermes-thumbs" in n for n in names(library, m))


# ---------------------------------------------------------------- code and stalling input


@pytest.mark.parametrize("name", ["app.log.1", "x.a+b", "x.7", "x.é", "x.a b"])
def test_an_odd_extension_is_still_shown_as_code(name, src, tmp_path):
    (src / name).write_text("[x](javascript:alert(1)){onclick=alert(1) style='position:fixed'}\n")
    viewer.render(src / name, tmp_path / "out", META)
    page = (tmp_path / "out/index.html").read_text().split('<main class="body">')[1].split("</main>")[0]
    assert '<a href="javascript' not in page and 'onclick="' not in page and 'style="position' not in page
    assert "[x](javascript:alert(1))" in page


@pytest.mark.parametrize(
    "name,text",
    [
        ("a.csv", "h\n" + "1" * 200_000 + "x\n"),
        ("a.md", "---" + "\n" * 200_000),
        ("a.html", "<head " * 200_000),
        ("a.html", "<html " * 200_000),
        ("a.json", "[" * 800 + "1," * 100_000 + "1" + "]" * 800),
    ],
)
def test_small_files_cannot_stall_the_service(name, text, library, src):
    (src / name).write_text(text)
    start = time.monotonic()
    library.create(src / name, "T")
    assert time.monotonic() - start < 8


@pytest.mark.parametrize(
    "raw",
    [
        '<meta charset="iso-8859-1"><p>caf\u00e9</p>'.encode("latin-1"),
        "<p>caf\u00e9</p>".encode("utf-16"),
        "<p>caf\u00e9</p>".encode("cp1252"),
        "<p>caf\u00e9</p>".encode("utf-8-sig"),
        '<meta charset="nonsense"><p>caf\u00e9</p>'.encode("latin-1"),
    ],
)
def test_pages_in_other_encodings_stay_readable(raw, library, src):
    (src / "a.html").write_bytes(raw)
    d = library.path(library.create(src / "a.html", "T")["id"])
    assert "<p>caf\u00e9</p>" in (d / "index.html").read_text(encoding="utf-8")


# ---------------------------------------------------------------- failures and crashes


@pytest.mark.parametrize("step", ["_card", "_exports", "_stamp"])
def test_a_late_failure_keeps_the_old_version(step, library, src, monkeypatch):
    f = src / "a.md"
    f.write_text("first")
    m = library.create(f, "T")

    def fail(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(library, step, fail)
    f.write_text("second")
    with pytest.raises(OSError):
        library.update(m["id"], f)
    with pytest.raises(OSError):
        library.create(f, "New")
    assert "first" in (library.path(m["id"]) / "index.html").read_text()
    assert library.get(m["id"])["version"] == 1
    assert sorted(p.name for p in library.s.store.iterdir()) == sorted([m["id"], "index.json"])


CRASH = """
import os, sys
from pathlib import Path
from hermes_artifacts.config import load
from hermes_artifacts.library import Library
lib, real, seen = Library(load()), Path.rename, []
def rename(self, target):
    if Path(target).parent == lib.s.store and "." not in self.name:
        seen.append(1)
        if len(seen) == int(sys.argv[3]):
            os._exit(9)
    return real(self, target)
Path.rename = rename
lib.update(sys.argv[1], Path(sys.argv[2]))
"""


@pytest.mark.parametrize("nth", [1, 2])
def test_a_crash_during_the_swap_is_repaired(nth, library, src):
    f = src / "a.md"
    f.write_text("first")
    i = library.create(f, "T")["id"]
    library.set_visibility(i, True)
    s = library.s
    env = os.environ | {"APP_ORIGIN": s.app_origin, "CONTENT_ORIGIN": s.content_origin}
    env |= {"OWNER_LOGIN": "o", "INTERNAL_CIDRS": "100.64.0.0/10", "DATA_DIR": str(s.data_dir)}
    r = subprocess.run([sys.executable, "-c", CRASH, i, str(f), str(nth)], env=env, timeout=60)
    assert r.returncode == 9
    again = Library(s)
    assert "first" in (again.path(i) / "index.html").read_text()
    again.set_visibility(i, False)
    assert not again.is_public(i)
    assert sorted(p.name for p in s.store.iterdir()) == sorted([i, "index.json"])


@pytest.mark.parametrize("text", ["[]", "null", "{", '{"id": "someoneels"}', "{}"])
def test_one_damaged_artifact_does_not_break_the_rest(text, library, src):
    (src / "a.txt").write_text("x")
    bad, good = (library.create(src / "a.txt", t)["id"] for t in "ab")
    library.set_visibility(bad, True)
    (library.path(bad) / "meta.json").write_text(text)
    library.set_visibility(good, True)
    assert index(library) == [good]
    with pytest.raises(NotFound):
        library.set_visibility(bad, False)
    assert not library.is_public(bad)


def test_a_crash_right_after_the_swap_keeps_the_new_version(library, src):
    (src / "a.txt").write_text("x")
    i = library.create(src / "a.txt", "T")["id"]
    (library.path(i) / ".staging").write_text("")
    (library.s.store / f".old-{i}").mkdir()
    again = Library(library.s)
    assert again.get(i) and not (again.path(i) / ".staging").exists()
    assert sorted(p.name for p in library.s.store.iterdir()) == sorted([i, "index.json"])


def test_text_that_is_not_valid_unicode_is_accepted(library, src):
    (src / "a.html").write_text("x")
    assert library.create(src / "a.html", "bad \ud800 title", "\udfff")["title"] == "bad ? title"


# ---------------------------------------------------------------- protections other tests assumed


def test_the_page_policy_is_exactly_this():
    script = next(p for p in viewer.PAGE_CSP.split("; ") if p.startswith("script-src")).split()
    assert script[1] == "'self'" and len(script) == 4  # our page script and the diagram loader
    assert all(x.startswith("'sha256-") for x in script[2:])


def test_attributes_that_run_code_are_removed(src, tmp_path):
    (src / "a.md").write_text("x")
    doc = {"pandoc-api-version": [1, 23, 1], "meta": {}, "blocks": []}
    attr = ["", [], [["onclick", "alert(1)"], ["ONLOAD", "x"], ["title", "kept"]]]
    doc["blocks"] = [{"t": "Div", "c": [attr, [{"t": "Para", "c": [{"t": "Span", "c": [attr, []]}]}]]}]
    lua = tmp_path / "f.lua"
    lua.write_text(viewer.SANITIZE_FILTER)
    r = viewer.run(["pandoc", "-f", "json", "-t", "html5", "--lua-filter", str(lua)], input=json.dumps(doc))
    assert r.returncode == 0, r.stderr
    assert "alert" not in r.stdout and "nload" not in r.stdout.lower() and "kept" in r.stdout


def test_the_preview_card_is_a_real_picture(library, src):
    (src / "a.txt").write_text("x")
    d = library.path(library.create(src / "a.txt", "@/etc/hostname 100% &lt;b&gt;")["id"])
    r = subprocess.run(["identify", "-format", "%m %w %h %k", d / "og.jpg"], capture_output=True, text=True)
    kind, w, h, colors = r.stdout.split()
    assert (kind, w, h) == ("JPEG", "1200", "630") and int(colors) > 100
