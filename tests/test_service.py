"""The service over real HTTP, with a real MCP client and the real command line."""

import asyncio
import dataclasses
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hermes_artifacts import publishing, stats, uploads, viewer
from hermes_artifacts.library import Library
from hermes_artifacts.service import create_app
from hermes_artifacts.tokens import Tokens


class Service:
    def __init__(self, library):
        self.lib = library
        self.tokens = Tokens(library.s.agents)
        self.token = self.tokens.add("tester")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        conf = uvicorn.Config(create_app(library.s), port=self.port, log_level="warning")
        self.server = uvicorn.Server(conf)
        self.thread = threading.Thread(target=self.server.run)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.02)

    def http(self, method, path, body=None, token=None, headers=None):
        h = {"Authorization": f"Bearer {self.token if token is None else token}"} | (headers or {})
        if isinstance(body, dict):
            body, h["Content-Type"] = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            return e.code, json.loads(text) if text[:1] in ("{", "[") else text

    def upload(self, method, path, files, **fields):
        r = httpx2.request(
            method,
            self.url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            data=fields,
            files=[("files", f) for f in files],
            timeout=60,
        )
        return r.status_code, r.json()

    def mcp(self, *calls):
        """Run tool calls through a real client; returns their results."""

        async def go():
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=60) as c:
                async with streamable_http_client(self.url + "/mcp", http_client=c) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        self.tools = {t.name: t for t in (await session.list_tools()).tools}
                        return [await session.call_tool(n, a) for n, a in calls]

        return asyncio.run(go())

    def tool(self, name, **args):
        r = self.mcp((name, args))[0]
        text = "".join(getattr(c, "text", "") for c in r.content)
        return ("error", text) if r.is_error else json.loads(text)

    def cli(self, *args):
        env = {"PATH": os.environ["PATH"], "ARTIFACTS_URL": self.url, "ARTIFACTS_TOKEN": self.token}
        cmd = [sys.executable, "-m", "hermes_artifacts.cli", *map(str, args)]
        return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=90)


@pytest.fixture
def svc(library):
    library.s.token_key.parent.mkdir(parents=True, exist_ok=True)
    library.s.token_key.write_text("k" * 43)
    s = Service(library)
    yield s
    s.server.should_exit = True
    s.thread.join(10)


# ---------------------------------------------------------------- tokens


def test_nothing_works_without_a_known_token(svc):
    i = svc.tool("publish", title="T", content="x")["id"]
    for token in ("", "nope", "ha_" + "a" * 43, svc.token + "x", svc.token[:-1]):
        for method, path in [
            ("GET", "/api/artifacts"),
            ("GET", f"/api/artifacts/{i}"),
            ("DELETE", f"/api/artifacts/{i}"),
            ("PUT", f"/api/artifacts/{i}/visibility"),
            ("POST", "/api/artifacts"),
            ("POST", "/api/stats"),
            ("POST", "/mcp"),
            ("GET", "/mcp"),
            ("GET", "/openapi.json"),
            ("GET", "/healthz/"),
            ("GET", "//healthz"),
        ]:
            assert svc.http(method, path, b"{}" if method != "GET" else None, token=token)[0] == 401, path
    assert svc.http("GET", "/healthz", token="")[0] == 200
    assert svc.lib.get(i) and not svc.lib.is_public(i)


def test_a_removed_token_stops_at_once_and_is_never_stored(svc):
    other = svc.tokens.add("other")
    assert svc.http("GET", "/api/artifacts", token=other)[0] == 200
    text = svc.tokens.path.read_text()
    assert other not in text and svc.token not in text
    assert svc.tokens.path.stat().st_mode & 0o777 == 0o600
    svc.tokens.remove("other")
    assert svc.http("GET", "/api/artifacts", token=other)[0] == 401
    assert svc.http("GET", "/api/artifacts")[0] == 200


def test_other_sites_cannot_reach_mcp_through_a_browser(svc):
    init = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    accept = {"Accept": "application/json, text/event-stream"}
    for h in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}):
        assert svc.http("POST", "/mcp", init, headers=accept | h)[0] in (403, 421)


# ---------------------------------------------------------------- MCP


def test_a_real_client_can_do_the_whole_job(svc):
    a = svc.tool("publish", title="Plan", content="# Plan\n\nfirst", note="n")
    assert a["public"] is False and a["version"] == 1
    assert a["url"] == f"https://artifacts.example.com/a/{a['id']}/"
    b = svc.tool("update", id=a["id"], content="second")
    assert (b["url"], b["version"], b["title"]) == (a["url"], 2, "Plan")
    assert svc.tool("get", id=a["id"])["content"] == "second"
    assert [m["id"] for m in svc.tool("search", query="PLAN")["artifacts"]] == [a["id"]]
    assert svc.tool("search", query="absent")["artifacts"] == []
    c = svc.tool("set_visibility", id=a["id"], public=True, expires="7d")
    assert c["public"] and abs(c["expires"] - time.time() - 7 * 86400) < 10
    assert svc.tool("set_visibility", id=a["id"], public=False)["public"] is False
    assert svc.tool("delete", id=a["id"])["deleted"]
    assert svc.tool("get", id=a["id"])[0] == "error"
    assert set(svc.tools) == {"publish", "update", "rename", "request_upload"} | {
        "set_visibility",
        "search",
        "get",
        "delete",
    }


def test_publish_has_no_way_to_go_public(svc):
    svc.mcp(("search", {}))
    assert "public" not in json.dumps(svc.tools["publish"].input_schema["properties"])
    assert svc.tools["delete"].annotations.destructive_hint is True


@pytest.mark.parametrize(
    "name,args",
    [
        ("publish", {"title": " ", "content": "x"}),
        ("publish", {"title": "T", "content": "  "}),
        ("publish", {"title": "T", "content": "x", "kind": "exe"}),
        ("update", {"id": "../../etc", "content": "x"}),
        ("get", {"id": "zzzzzzzzzz"}),
        ("set_visibility", {"id": "zzzzzzzzzz", "public": True}),
    ],
)
def test_bad_calls_are_errors_and_leave_nothing_behind(svc, name, args):
    kind, text = svc.tool(name, **args)
    assert kind == "error" and str(svc.lib.s.data_dir) not in text
    assert svc.lib.reindex() == []


def test_a_refused_call_says_why(svc):
    i = svc.tool("publish", title="T", content="x")["id"]
    assert "no artifact" in svc.tool("get", id="zzzzzzzzzz")[1]
    assert "already passed" in svc.tool("set_visibility", id=i, public=True, expires="2001-01-01")[1]
    assert "title is required" in svc.tool("request_upload")[1]
    assert "unusable file name" in svc.tool("request_upload", title="T", main="../x")[1]


@pytest.mark.parametrize("expires", ["yesterday", "2001-01-01", "0h", "99999w", "-1d"])
def test_a_bad_expiry_never_publishes(svc, expires):
    i = svc.tool("publish", title="T", content="x")["id"]
    assert svc.tool("set_visibility", id=i, public=True, expires=expires)[0] == "error"
    assert not svc.lib.is_public(i)


# ---------------------------------------------------------------- retries and races


@pytest.mark.parametrize("expires", ["", " "])
def test_an_empty_expiry_is_refused(svc, expires):
    i = svc.upload("POST", "/api/artifacts", [("a.txt", b"x")], title="T")[1]["id"]
    assert svc.http("PUT", f"/api/artifacts/{i}/visibility", {"public": True, "expires": expires})[0] == 400
    assert not svc.lib.is_public(i)


def test_a_retry_only_returns_the_very_same_publish(svc):
    def send(image=b"one"):
        files = [("d.md", b"![p](p.png)"), ("p.png", image)]
        return svc.upload("POST", "/api/artifacts", files, title="T", main="d.md")[1]["id"]

    first = send()
    assert send() == first
    assert send(image=b"two") != first
    svc.http("PUT", f"/api/artifacts/{first}/visibility", {"public": True})
    second = send()
    assert second != first and not svc.lib.is_public(second)
    svc.lib.rename(second, "Renamed")
    assert send() not in (first, second)


def test_a_slow_build_holds_up_nothing_else(svc, src, monkeypatch):
    (src / "a.txt").write_text("x")
    other = svc.lib.create(src / "a.txt", "Other")["id"]
    svc.lib.set_visibility(other, True)
    release, real = threading.Event(), viewer.render

    def slow(*a, **kw):
        release.wait(60)
        return real(*a, **kw)

    def send(n):
        return svc.upload("POST", "/api/artifacts", [("a.txt", b"x")], title=f"T{n}")[0]

    monkeypatch.setattr(viewer, "render", slow)
    with ThreadPoolExecutor(50) as pool:
        jobs = [pool.submit(send, n) for n in range(45)]
        try:
            time.sleep(2)
            start = time.monotonic()
            assert svc.http("PUT", f"/api/artifacts/{other}/visibility", {"public": False})[0] == 200
            assert svc.http("GET", "/api/artifacts")[0] == 200
            assert time.monotonic() - start < 3
        finally:
            release.set()
        codes = [j.result() for j in jobs]
    assert set(codes) == {201, 503}


def test_oversized_uploads_are_refused_unread(library):
    small = Service(Library(dataclasses.replace(library.s, max_upload=1000)))
    head = f"POST /api/artifacts HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {small.token}\r\n"
    try:
        for length in ("Content-Length: 99999999", "Transfer-Encoding: chunked"):
            with socket.create_connection(("127.0.0.1", small.port), timeout=10) as c:
                c.sendall(f"{head}{length}\r\n\r\n".encode())
                assert b" 413 " in c.recv(200), length
    finally:
        small.server.should_exit = True
        small.thread.join()


def test_the_log_cannot_be_forged(svc, caplog):
    with caplog.at_level("INFO"):
        svc.http("GET", "/api/artifacts/x%0aINFO%20other-agent%20DELETE")
    lines = [r.getMessage() for r in caplog.records if "other-agent" in r.getMessage()]
    assert lines and not any("\n" in x for x in lines)


def test_control_characters_are_refused(svc):
    file = [("a.txt", b"x")]
    assert svc.upload("POST", "/api/artifacts", file, title="a\0b")[0] == 400
    assert svc.upload("POST", "/api/artifacts", file, title="a", note="b\x1b")[0] == 400


def test_a_retried_publish_is_one_artifact(svc):
    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(lambda _: svc.tool("publish", title="Same", content="same"), range(4)))
    assert len({m["id"] for m in got}) == 1 and len(svc.lib.reindex()) == 1
    assert svc.tool("publish", title="Same", content="different")["id"] != got[0]["id"]


def test_a_retry_never_returns_something_changed_or_deleted_since(svc):
    a = svc.tool("publish", title="T", content="x")
    svc.tool("update", id=a["id"], content="y")
    b = svc.tool("publish", title="T", content="x")
    assert b["id"] != a["id"]
    svc.tool("delete", id=b["id"])
    assert svc.tool("publish", title="T", content="x")["id"] not in (a["id"], b["id"])


def test_going_private_during_updates_sticks(svc):
    i = svc.tool("publish", title="T", content="0")["id"]
    svc.lib.set_visibility(i, True)
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(svc.tool, "update", id=i, content=str(n)) for n in range(1, 4)]
        (svc.lib.s.flags / i).unlink()  # what the web page's switch does
        assert all(j.result()["public"] is False for j in jobs)
    assert svc.lib.get(i)["version"] == 4 and not svc.lib.is_public(i)


def test_delete_during_updates_leaves_no_half_artifact(svc):
    i = svc.tool("publish", title="T", content="0")["id"]
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(svc.tool, "update", id=i, content=str(n)) for n in range(3)]
        jobs.append(pool.submit(svc.tool, "delete", id=i))
        [j.result() for j in jobs]
    assert [p.name for p in svc.lib.s.store.iterdir()] == ["index.json"]


# ---------------------------------------------------------------- uploads


def test_uploads(svc):
    code, m = svc.upload("POST", "/api/artifacts", [("a.csv", b"a,b\n1,2\n")], title="Data")
    assert (code, m["kind"], m["public"]) == (201, "data", False)
    files = [("index.html", b"<h1>x</h1>"), ("css/a.css", b"body{}")]
    m = svc.upload("POST", "/api/artifacts", files, title="Site")[1]
    assert m["kind"] == "site" and (svc.lib.path(m["id"]) / "css/a.css").is_file()


@pytest.mark.parametrize("name", ["../x.txt", "/etc/x.txt", "a/../../x.txt", "..", "a\\..\\x.txt", "x" * 300])
def test_an_upload_cannot_leave_its_folder(svc, name):
    code, _ = svc.upload("POST", "/api/artifacts", [(name, b"x"), ("ok.txt", b"x")], title="T")
    assert code == 400 and svc.lib.reindex() == []


def test_conflicting_or_missing_files_are_refused(svc):
    for files, extra in [
        ([("a", b"x"), ("a", b"y")], {}),
        ([("a", b"x"), ("a/b", b"y")], {}),
        ([("a.md", b"x"), ("b.md", b"y")], {"main": "c.md"}),
    ]:
        assert svc.upload("POST", "/api/artifacts", files, title="T", **extra)[0] == 400


# ---------------------------------------------------------------- command line


def test_command_line(svc, src, make):
    make("convert", "-size", "8x8", "xc:red", src / "pic one.png")
    doc = src / "my-notes.md"
    doc.write_text("# x\n\n![p](pic%20one.png)")
    r = svc.cli("new", doc)
    assert r.returncode == 0, r.stderr
    i = r.stdout.strip().split("/")[-2]
    assert svc.lib.get(i)["title"] == "my notes" and svc.lib.get(i)["kind"] == "markdown"
    assert (svc.lib.path(i) / "pic one.png").is_file()
    assert svc.cli("url", i).stdout == r.stdout
    assert "until" in svc.cli("public", i, "--expires", "7d").stderr
    assert svc.lib.is_public(i) and "PUB" in svc.cli("ls", "--public").stdout
    svc.cli("private", i)
    assert not svc.lib.is_public(i)
    svc.cli("retitle", i, "Better name")
    assert "Better name</h1>" in (svc.lib.path(i) / "index.html").read_text()
    assert "rebuilt" in svc.cli("rebuild").stdout
    assert svc.cli("rm", i).returncode == 0 and svc.cli("url", i).returncode == 1


def test_command_line_folders_stay_folders(svc, src):
    (src / "a.txt").write_text("x")
    (src / ".env").write_text("secret")
    i = svc.cli("new", src).stdout.strip().split("/")[-2]
    assert svc.lib.get(i)["kind"] == "gallery" and not (svc.lib.path(i) / ".env").exists()


# ---------------------------------------------------------------- view counts


def test_view_counts(svc):
    i = svc.tool("publish", title="T", content="x")["id"]

    def line(
        sec, who="p", vid="aaaaaaaaaaaa", ua="Mozilla/5.0 (iPhone) Safari", file="", stamp="2026-01-01T00:00"
    ):
        head = f'{stamp}:{sec:02}.5Z {stamp}:{sec:02}+00:00 200 "GET /t/1798000000/p/-/{i}/{file}?v={who}"'
        return f'{head} v={who} vid={vid} 10 "{ua}"'

    log = [line(1), line(3), line(20), line(21, vid="b" * 12), line(22, who="o"), line(23, file="og.jpg")]
    log += [line(24, ua="Slackbot 1.0"), line(25, ua="curl/8"), "garbage", ""]
    assert svc.http("POST", "/api/stats", "\n".join(log).encode())[1]["counted"] == 4
    assert svc.http("POST", "/api/stats", "\n".join(log).encode())[1]["counted"] == 0
    st = svc.tool("search")["artifacts"][0]["stats"]
    assert (st["views"], st["visitors"]) == ({"o": 1, "t": 0, "p": 3}, 2)


def test_stats_tidy_only_expired_flags(library, src):
    (src / "a.txt").write_text("x")
    ids = [library.create(src / "a.txt", str(n))["id"] for n in range(3)]
    for i, text in zip(ids, ("1", "1000000000", "garbage"), strict=True):
        (library.s.flags / i).write_text(text)
    stats.collect(library, "")
    assert sorted(p.name for p in library.s.flags.iterdir()) == sorted([ids[0], ids[2]])


# ---------------------------------------------------------------- files over MCP


def send(url, *files):
    """What an agent does with an upload link: one request, no token."""
    r = httpx2.post(url, files=[("files", f) for f in files], timeout=60)
    return r.status_code, r.json()


def link(svc, **args):
    got = svc.tool("request_upload", **args)
    assert got["url"].startswith("http://127.0.0.1:8092/upload/")
    return got["url"].replace("http://127.0.0.1:8092", svc.url)


@pytest.mark.parametrize(
    "name,cmd,kind",
    [
        ("a.jpg", ["convert", "-size", "40x30", "xc:red"], "image"),
        ("a.tiff", ["convert", "-size", "40x30", "xc:red"], "image"),
        ("a.pdf", ["convert", "-size", "40x30", "xc:red"], "pdf"),
        ("a.mp4", ["ffmpeg", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=5"], "video"),
        ("a.mp3", ["ffmpeg", "-f", "lavfi", "-i", "sine=d=1"], "audio"),
        ("a.py", None, "code"),
        ("a.zip", None, "file"),
    ],
)
def test_every_kind_of_file_can_be_sent(svc, src, make, name, cmd, kind):
    make(*cmd, src / name) if cmd else (src / name).write_bytes(b"print(1)" if name == "a.py" else b"PK\0\1")
    status, m = send(link(svc, title="F", note="n"), (name, (src / name).read_bytes()))
    assert status == 200 and (m["kind"], m["title"], m["note"], m["public"]) == (kind, "F", "n", False)
    [file] = [x for x in svc.tool("get", id=m["id"])["downloads"] if x["name"] == name]
    assert file["url"].startswith("https://content.example.net/t/") and file["url"].endswith(
        f"/{name}?dl=1&name={name}"
    )


def test_folders_sites_and_documents_with_pictures(svc, src, make):
    make("convert", "-size", "40x30", "xc:red", src / "p.png")
    png = (src / "p.png").read_bytes()
    m = send(link(svc, title="Trip"), ("day 1/a.png", png), ("b.png", png))[1]
    assert m["kind"] == "gallery"
    names = [x["name"] for x in svc.tool("get", id=m["id"])["downloads"]]
    assert names == ["b.png", "day 1/a.png"]
    assert "/day%201/a.png?dl=1&name=a.png" in svc.tool("get", id=m["id"])["downloads"][1]["url"]
    assert send(link(svc, title="One", folder=True), ("a.png", png))[1]["kind"] == "gallery"
    assert send(link(svc, title="Site"), ("index.html", b"<p>x"), ("s.css", b"p{}"))[1]["kind"] == "site"
    url = link(svc, title="Doc", main="d.md")
    m = send(url, ("d.md", b"![x](img/p.png)"), ("img/p.png", png))[1]
    stored = svc.lib.path(m["id"]) / "img/p.png"
    assert m["kind"] == "markdown" and stored.read_bytes() == png
    assert "img/p.png" in [x["name"] for x in svc.tool("get", id=m["id"])["downloads"]]
    svc.tool("update", id=m["id"], content="fixed ![x](img/p.png) ![y](../../secret/token.key.png)")
    assert stored.read_bytes() == png
    svc.tool("update", id=m["id"], content="no picture now")
    assert not stored.exists()


def test_an_upload_link_can_replace_files_and_keeps_visibility(svc):
    i = svc.tool("publish", title="T", content="x")["id"]
    svc.tool("set_visibility", id=i, public=True)
    m = send(link(svc, id=i), ("b.csv", b"a,b\n1,2"))[1]
    assert (m["id"], m["version"], m["title"], m["kind"], m["public"]) == (i, 2, "T", "data", True)


def test_an_upload_link_works_once(svc):
    url = link(svc, title="T")
    first = send(url, ("a.txt", b"one"))
    again = send(url, ("a.txt", b"two"))  # a lost reply can be asked for again
    assert again == (200, first[1] | {"already_used": True}) and "already_used" not in first[1]
    assert len(svc.lib.reindex()) == 1 and svc.tool("get", id=first[1]["id"])["content"] == "one"


def test_two_uploads_at_once_make_one_artifact(svc):
    url = link(svc, title="T")
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(lambda n: send(url, ("a.txt", f"{n}".encode())), range(6)))
    assert {s for s, _ in got} <= {200, 409} and len(svc.lib.reindex()) == 1


def test_a_failed_upload_can_be_tried_again(svc):
    url = link(svc, title="T", main="d.md")
    assert send(url, ("other.txt", b"x"))[0] == 400
    assert send(url, ("../d.md", b"x"))[0] == 400
    assert svc.lib.reindex() == []
    assert send(url, ("d.md", b"x"))[0] == 200


def test_upload_links_open_nothing_else(svc, monkeypatch, caplog):
    i = svc.tool("publish", title="T", content="x")["id"]
    with caplog.at_level("INFO"):
        url = link(svc, title="New")
        secret = url.rsplit("/", 1)[1]
        for path in (
            "/api/artifacts",
            f"/api/artifacts/{i}",
            "/mcp",
            f"/upload/{secret}/x",
            f"//upload/{secret}",
        ):
            assert svc.http("GET", path, token=secret)[0] == 401, path
        for path in (f"/upload/{secret[:-1]}", f"/upload/{secret}A", "/upload/", "/upload"):
            assert svc.http("POST", path, b"", token="")[0] == 401, path
        assert svc.http("POST", "/upload/" + "A" * 43, b"", token="")[0] == 404
        assert svc.http("GET", f"/upload/{secret}", token="")[0] == 404
        for path in (f"/upload/{secret}/", f"//upload/{secret}", "/upload/x"):  # with a good token
            r = httpx2.post(
                svc.url + path, headers={"Authorization": f"Bearer {svc.token}"}, files={"files": b"x"}
            )
            assert r.status_code in (307, 404), path
        assert send(url, ("a.txt", b"x"))[0] == 200
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith("httpx")]  # the test's client
    assert not any(secret in x for x in ours) and "tester upload link" in ours


def test_upload_links_end(svc, monkeypatch):
    orphan = link(svc, title="T")
    svc.tokens.remove("tester")
    assert send(orphan, ("a.txt", b"x"))[0] == 404  # its agent is gone
    svc.token = svc.tokens.add("tester")
    assert send(orphan, ("a.txt", b"x"))[0] == 404  # a new token does not bring it back
    late = link(svc, title="T")
    now = time.time()
    monkeypatch.setattr(uploads.time, "time", lambda: now + uploads.LIFETIME + 1)
    assert send(late, ("a.txt", b"x"))[0] == 404
    assert svc.lib.reindex() == []


def test_a_slow_upload_that_started_in_time_still_counts(svc, monkeypatch):
    path = link(svc, title="T").removeprefix(svc.url)
    body = b'--b\r\nContent-Disposition: form-data; name="files"; filename="a.txt"\r\n\r\nslow\r\n--b--\r\n'
    head = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: multipart/form-data; boundary=b\r\n"
    with socket.create_connection(("127.0.0.1", svc.port), timeout=30) as c:
        c.sendall(f"{head}Content-Length: {len(body)}\r\n\r\n".encode() + body[:20])
        time.sleep(0.3)
        now = time.time()
        monkeypatch.setattr(uploads.time, "time", lambda: now + uploads.LIFETIME + 1)
        c.sendall(body[20:])
        assert b" 200 " in c.recv(200)
    assert len(svc.lib.reindex()) == 1


def test_an_agent_cannot_pile_up_upload_links(svc, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_OPEN", 2)
    link(svc, title="T")
    link(svc, title="T")
    assert svc.tool("request_upload", title="T")[0] == "error"


def test_an_oversized_upload_to_a_link_is_refused_unread(library):
    small = Service(Library(dataclasses.replace(library.s, max_upload=1000)))
    try:
        path = link(small, title="T").removeprefix(small.url)
        with socket.create_connection(("127.0.0.1", small.port), timeout=10) as c:
            c.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: 99999999\r\n\r\n".encode())
            assert b" 413 " in c.recv(200)
        assert send(small.url + path, ("a.txt", b"x"))[0] == 200
    finally:
        small.server.should_exit = True
        small.thread.join()


@pytest.mark.parametrize(
    "args", [{}, {"title": " "}, {"id": "zzzzzzzzzz"}, {"title": "T", "main": "../x"}, {"title": "a\0"}]
)
def test_a_bad_upload_request_gives_no_link(svc, args):
    assert svc.tool("request_upload", **args)[0] == "error"


def test_code_is_named_and_updates_keep_what_an_artifact_is(svc):
    a = svc.tool("publish", title="S", content="print(1)", filename="s.py")
    assert a["kind"] == "code"
    b = svc.tool("update", id=a["id"], content="print(2)")
    assert (b["kind"], b["version"]) == ("code", 2)
    assert svc.tool("get", id=a["id"])["downloads"][0]["name"] == "s.py"
    assert svc.tool("update", id=a["id"], content="# x", kind="markdown")["kind"] == "markdown"
    h = svc.tool("publish", title="H", content="<p>1", kind="html")["id"]
    assert svc.tool("update", id=h, content="<p>2")["kind"] == "html"


@pytest.mark.parametrize(
    "name", ["../a.py", "a/b.py", ".env", "", "a.pdf", "a.docx", "a.PNG", "a.mp4", "a\n.py"]
)
def test_unusable_file_names_are_refused(svc, name):
    assert svc.tool("publish", title="T", content="x", filename=name)[0] == "error"
    assert svc.lib.reindex() == []


def test_rename_changes_only_the_words(svc):
    a = svc.tool("publish", title="Old", content="# x", note="n")
    b = svc.tool("rename", id=a["id"], title="New")
    assert (b["title"], b["note"], b["url"], b["version"]) == ("New", "n", a["url"], 1)
    assert svc.tool("get", id=a["id"])["content"] == "# x"


def test_details_still_come_without_download_links(svc):
    i = svc.tool("publish", title="T", content="x")["id"]
    svc.lib.s.token_key.unlink()
    got = svc.tool("get", id=i)
    assert got["content"] == "x" and got["downloads"] == []


def test_new_text_never_replaces_files_by_accident(svc, src, make):
    make("convert", "-size", "40x30", "xc:red", src / "p.png")
    png = ("p.png", (src / "p.png").read_bytes())
    for files in (
        [("index.html", b"<p>x"), ("s.css", b"p{}")],
        [png, ("q.png", png[1])],
        [png],
        [("latin.csv", "a,b\n\u00e9,1".encode("latin-1"))],
    ):
        m = send(link(svc, title="T"), *files)[1]
        kind, text = svc.tool("update", id=m["id"], content="new")
        assert kind == "error" and "request_upload" in text, m["kind"]
        assert svc.tool("get", id=m["id"])["version"] == 1
        assert svc.tool("update", id=m["id"], content="new", kind="markdown")["kind"] == "markdown"


def test_a_file_with_a_hidden_name_can_be_updated(svc):
    m = send(link(svc, title="T"), (".gitignore", b"one"))[1]
    assert svc.tool("update", id=m["id"], content="two")["version"] == 2


def test_renaming_a_folder_changes_its_page_and_keeps_its_files(svc, src, make):
    make("convert", "-size", "40x30", "xc:red", src / "p.png")
    png = (src / "p.png").read_bytes()
    m = send(link(svc, title="Before"), ("a.png", png), ("in/og.jpg", png))[1]
    svc.tool("rename", id=m["id"], title="After")
    d = svc.lib.path(m["id"])
    assert "Before" not in (d / "index.html").read_text() and "After" in (d / "index.html").read_text()
    assert (d / "a.png").read_bytes() == png and (d / "in/og.jpg").read_bytes() == png


def test_a_long_download_list_says_what_is_missing(svc, src, make, monkeypatch):
    monkeypatch.setattr(publishing, "MAX_DOWNLOADS", 2)
    m = send(link(svc, title="T"), *[(f"{n}.txt", b"x") for n in range(5)])[1]
    got = svc.tool("get", id=m["id"])
    assert len(got["downloads"]) == 2 and got["downloads_left_out"] == 3
