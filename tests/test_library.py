import json
import re
import time

import pytest

from hermes_artifacts import viewer
from hermes_artifacts.library import NotFound, caption_text


@pytest.fixture
def doc(src):
    f = src / "notes.md"
    f.write_text("# Notes\n\nFirst version")
    return f


def test_create_is_private_and_complete(library, doc):
    m = library.create(doc, "My notes", "A note")
    d = library.path(m["id"])
    assert re.fullmatch(r"[A-Za-z0-9]{10}", m["id"])
    assert not library.is_public(m["id"])
    assert {"index.html", "meta.json", ".frame.json", ".hermes-viewer", "og.jpg", "notes.md"} <= {
        p.name for p in d.iterdir()
    }
    assert [e["label"] for e in m["exports"]] == ["Word (DOCX)", "Original (MD)"]
    assert library.url(m["id"]) == f"https://artifacts.example.com/a/{m['id']}/"
    index = json.loads((library.s.store / "index.json").read_text())
    assert index[0]["id"] == m["id"] and index[0]["public"] is False
    assert "source" not in index[0]


def test_metadata_does_not_record_where_the_file_came_from(library, doc):
    m = library.create(doc, "T")
    d = library.path(m["id"])
    assert str(doc.parent) not in (d / "meta.json").read_text() + (d / "index.html").read_text()


def test_update_keeps_the_id_and_visibility(library, doc):
    m = library.create(doc, "T")
    library.set_visibility(m["id"], True)
    doc.write_text("Second version")
    n = library.update(m["id"], doc)
    assert (n["id"], n["version"], n["created"]) == (m["id"], 2, m["created"])
    assert "Second version" in (library.path(m["id"]) / "index.html").read_text()
    assert library.is_public(m["id"])


def test_a_failed_update_leaves_the_old_version(library, doc, monkeypatch):
    m = library.create(doc, "T")

    def fail(*a):
        raise viewer.RenderError("no")

    monkeypatch.setattr(viewer, "render", fail)
    with pytest.raises(viewer.RenderError):
        library.update(m["id"], doc)
    assert "First version" in (library.path(m["id"]) / "index.html").read_text()
    assert library.get(m["id"])["version"] == 1
    assert not [p.name for p in library.s.store.iterdir() if p.name.startswith((".build", ".old"))]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "..",
        "../../etc",
        "a/b",
        "short",
        "abcdefghijk",
        "abcdefghi.",
        "abcdefghij\n",
        ".old-abcde",
        None,
        5,
    ],
)
def test_only_real_ids_reach_the_file_system(library, bad):
    for call in (
        library.get,
        library.path,
        library.public_until,
        library.delete,
        library.signed_url,
        library.rebuild,
    ):
        with pytest.raises(NotFound):
            call(bad)
    with pytest.raises(NotFound):
        library.set_visibility(bad, True)


def test_expiry(library, doc):
    i = library.create(doc, "T")["id"]
    soon = int(time.time()) + 60
    library.set_visibility(i, True, soon)
    assert library.public_until(i) == soon
    for bad in (0, int(time.time()) - 1, 10_000_000_000):
        with pytest.raises(ValueError):
            library.set_visibility(i, True, bad)
    assert library.public_until(i) == soon
    library.set_visibility(i, False)
    assert not library.is_public(i)


@pytest.mark.parametrize(
    "text", ["", "yes", "0", "11", "1000000000", "1798000000.5", "9999999999999", "١٧٩٨٠٠٠٠٠٠", "\x00"]
)
def test_a_malformed_or_past_flag_is_private(library, doc, text):
    i = library.create(doc, "T")["id"]
    (library.s.flags / i).write_text(text)
    assert not library.is_public(i)


def test_delete_goes_to_the_trash_and_ends_sharing(library, doc):
    i = library.create(doc, "T")["id"]
    library.set_visibility(i, True)
    library.delete(i)
    assert not (library.s.flags / i).exists()
    assert (next(library.trash.iterdir()) / "notes.md").is_file()
    with pytest.raises(NotFound):
        library.get(i)
    assert json.loads((library.s.store / "index.json").read_text()) == []


def test_raw_pages_never_get_the_sandbox_exemption(library, src):
    (src / "index.html").write_text("<html><head></head><body>hi</body></html>")
    (src / "two.html").write_text("<p>two</p>")
    (src / ".hermes-viewer").write_text("")
    m = library.create(src, "Site")
    d = library.path(m["id"])
    assert m["kind"] == "site"
    assert not (d / ".hermes-viewer").exists()
    assert "hermes-shim" in (d / "two.html").read_text()
    assert "bridge.js" not in (d / "index.html").read_text()


def test_titles_and_notes_are_escaped(library, doc):
    evil = "</title><script>alert(1)</script>"
    m = library.create(doc, evil, evil)
    page = (library.path(m["id"]) / "index.html").read_text()
    assert "<script>alert(1)" not in page


def test_rebuild_keeps_the_version_and_other_files(library, src, doc):
    (src / "pic.png").write_bytes(b"x")
    doc.write_text("![p](pic.png)")
    m = library.create(doc, "T")
    assert library.rebuild(m["id"])
    assert library.get(m["id"])["version"] == 1
    assert (library.path(m["id"]) / "pic.png").is_file()


def test_preview_card_text_is_literal():
    assert caption_text("100% sure %[fx:1]") == "100%% sure %%[fx:1]"
    assert caption_text("a\\nb") == "a\\\\nb"
    assert not caption_text("@/etc/hostname").startswith("@")
    assert "\n" not in caption_text("a\nb")
