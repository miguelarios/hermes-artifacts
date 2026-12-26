"""Gate checks against the real web image: who can open what, and what the links allow."""

import base64
import hashlib
import hmac
import http.client
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from hermes_artifacts.config import load
from hermes_artifacts.library import Library
from hermes_artifacts.stats import parse_view

IMAGE = "hermes-artifacts-web:test"
APP, CONTENT = "https://artifacts.example.com:10000", "https://content.example.net"
KEY = "k" * 48
TAILNET = "100.64.0.7"
VISITOR = {"Tailscale-Funnel-Request": "?1", "X-Forwarded-For": "203.0.113.9"}
INTERNAL = {"X-Forwarded-For": TAILNET}
OWNER = INTERNAL | {"Tailscale-User-Login": "owner@example.com"}
OUTSIDERS = {
    "funnel": VISITOR,
    "no headers": {},
    "forged login over funnel": OWNER | {"Tailscale-Funnel-Request": "?1"},
    "forged login from outside": {
        "X-Forwarded-For": "203.0.113.9",
        "Tailscale-User-Login": "owner@example.com",
    },
    "forged first hop": {
        "X-Forwarded-For": f"{TAILNET}, 203.0.113.9",
        "Tailscale-User-Login": "owner@example.com",
    },
    "garbage hop": {"X-Forwarded-For": f"{TAILNET}, nonsense"},
    "loopback": {"X-Forwarded-For": "127.0.0.1"},
}


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300)


class Reply:
    def __init__(self, r):
        self.status, self.headers = r.status, {k.lower(): v for k, v in r.getheaders()}
        self.text = r.read().decode("utf-8", "replace")


class Site:
    def __init__(self, root):
        env = {"APP_ORIGIN": APP, "CONTENT_ORIGIN": CONTENT, "OWNER_LOGIN": "owner@example.com"}
        env |= {"INTERNAL_CIDRS": "100.64.0.0/10, fd7a:115c:a1e0::/48"}
        self.library = Library(load(env | {"DATA_DIR": str(root / "data")}))
        s = self.library.s
        s.token_key.parent.mkdir()
        s.token_key.write_text(KEY)
        src = root / "src"
        src.mkdir()
        (src / "a.md").write_text("# T\n\nhello")
        (src / "a.html").write_text(
            "<html><head></head><body><a href=https://example.org>x</a></body></html>"
        )
        self.public = self.library.create(src / "a.md", "Public doc")["id"]
        self.private = self.library.create(src / "a.md", "Private doc")["id"]
        self.raw = self.library.create(src / "a.html", "Raw page")["id"]
        self.names, self.ports = {}, {}
        for role in ("app", "content"):
            name = f"ha-test-{role}-{uuid.uuid4().hex[:8]}"
            vols = ["-v", f"{s.store}:/srv/store:ro", "-v", f"{s.flags}:/srv/flags"]
            vols += ["-v", f"{s.token_key.parent}:/etc/hermes:ro"]
            envs = [x for k, v in (env | {"ROLE": role}).items() for x in ("-e", f"{k}={v}")]
            user = subprocess.run(["id", "-u"], capture_output=True, text=True).stdout.strip()
            hard = ["--read-only", "--tmpfs", "/tmp", "--user", f"{user}:{user}"]
            r = docker("run", "-d", "--name", name, *hard, *vols, *envs, "-p", "127.0.0.1::8080", IMAGE)
            assert r.returncode == 0, r.stderr
            self.names[role] = name
            self.ports[role] = int(docker("port", name, "8080").stdout.split(":")[-1])
            for _ in range(50):
                try:
                    if self.get("/healthz", role=role).status == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError(docker("logs", name).stderr)

    def get(self, path, headers=None, role="app", method="GET", body=None) -> Reply:
        c = http.client.HTTPConnection("127.0.0.1", self.ports[role], timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = Reply(c.getresponse())
        c.close()
        return r

    def content(self, path, **kw) -> Reply:
        return self.get(path, role="content", **kw)

    def link(self, i, headers) -> str:
        """The signed content path the frame page hands out, without the stats tag."""
        page = self.get(f"/a/{i}/", headers).text
        return re.search(re.escape(CONTENT) + r"(/t/[^\"?]*)", page)[1]

    def flag(self, i, text):
        (self.library.s.flags / i).write_text(text)

    def stop(self):
        for n in self.names.values():
            docker("rm", "-f", n)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    if not shutil.which("docker"):
        pytest.fail("the web checks need docker")
    r = docker("build", "-q", "-t", IMAGE, str(Path(__file__).parent.parent / "web"))
    assert r.returncode == 0, r.stderr
    s = Site(tmp_path_factory.mktemp("web"))
    yield s
    s.stop()


@pytest.fixture(autouse=True)
def one_public(site):
    site.library.set_visibility(site.public, True)
    for i in (site.private, site.raw):
        site.library.set_visibility(i, False)


def token(exp, scope, i, key=KEY):
    mac = hmac.new(key.encode(), f"v1.{exp}.{scope}.{i}".encode(), hashlib.sha256).digest()
    return f"/t/{exp}/{scope}/{base64.urlsafe_b64encode(mac).decode().rstrip('=')}/{i}/"


# ---------------------------------------------------------------- who can open what


@pytest.mark.parametrize("who", OUTSIDERS)
def test_outsiders_only_get_public_artifacts(site, who):
    h = OUTSIDERS[who]
    assert site.get(f"/a/{site.public}/", h).status == 200
    closed = [f"/a/{site.private}/", f"/a/{site.private}/og.jpg", f"/a/{site.public}/meta.json"]
    closed += [f"/a/{site.public}/.frame.json", "/artifacts/", "/artifacts/index.json", "/__hermes/me"]
    closed += ["/__hermes/flags.json", "/__hermes/flags/", f"/__hermes/flags/{site.public}"]
    closed += [f"/a/{site.public}/../../artifacts/", f"/__frame/{site.private}", "/index.json", "/nope"]
    assert {p: site.get(p, h).status for p in closed} == dict.fromkeys(closed, 404)


@pytest.mark.parametrize("who", OUTSIDERS)
def test_outsiders_cannot_change_visibility(site, who):
    for method in ("PUT", "DELETE", "POST"):
        h = OUTSIDERS[who] | {"X-Hermes": "1"}
        site.get(f"/__hermes/flags/{site.private}", h, method=method, body="1")
        site.get(f"/__hermes/flags/{site.public}", h, method=method, body="1")
    assert not site.library.is_public(site.private)
    assert site.library.is_public(site.public)


def test_private_and_missing_look_the_same(site):
    a, b = site.get(f"/a/{site.private}/", VISITOR), site.get("/a/zzzzzzzzzz/", VISITOR)
    assert (a.status, a.text) == (b.status, b.text) == (404, b.text)
    drop = ("date",)
    assert {k: v for k, v in a.headers.items() if k not in drop} == {
        k: v for k, v in b.headers.items() if k not in drop
    }


def test_internal_reads_everything_but_changes_nothing(site):
    for p in (f"/a/{site.private}/", "/artifacts/", "/artifacts/index.json", f"/a/{site.private}/meta.json"):
        assert site.get(p, INTERNAL).status == 200
    assert site.get("/__hermes/me", INTERNAL).status == 404
    h = INTERNAL | {"X-Hermes": "1"}
    assert site.get(f"/__hermes/flags/{site.private}", h, method="PUT", body="1").status == 404
    other = h | {"Tailscale-User-Login": "someone@example.com"}
    assert site.get(f"/__hermes/flags/{site.private}", other, method="PUT", body="1").status == 404
    assert not site.library.is_public(site.private)


def test_ipv6_networks_count_as_internal(site):
    assert site.get("/artifacts/", {"X-Forwarded-For": "fd7a:115c:a1e0::5"}).status == 200
    assert site.get("/artifacts/", {"X-Forwarded-For": "2001:db8::5"}).status == 404


def test_owner_changes_visibility(site):
    path, h = f"/__hermes/flags/{site.private}", OWNER | {"X-Hermes": "1"}
    assert site.get("/__hermes/me", OWNER).status == 200
    assert site.get(path, OWNER, method="PUT", body="1").status == 404  # without X-Hermes
    assert not site.library.is_public(site.private)
    assert site.get(path, h, method="PUT", body="1").status in (201, 204)
    assert site.get(f"/a/{site.private}/", VISITOR).status == 200
    assert site.get(path, h, method="DELETE").status == 204
    assert site.get(f"/a/{site.private}/", VISITOR).status == 404
    assert site.get("/__hermes/flags/zzzzzzzzzz", h, method="PUT", body="1").status == 404
    assert site.get(path, h, method="PUT", body="1" * 50).status == 404
    assert not site.library.is_public(site.private)


# ---------------------------------------------------------------- the frame page


def test_frame_page(site):
    r = site.get(f"/a/{site.public}/", VISITOR)
    assert r.headers["cache-control"] == "no-store"
    assert f"frame-src {CONTENT};" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert f"{CONTENT}/t/" in r.text and f'content="{APP}/a/{site.public}/"' in r.text
    assert re.search(r"/t/\d{10}/p/", r.text)
    assert re.search(r"/t/\d{10}/i/", site.get(f"/a/{site.private}/", OWNER).text)
    assert site.get(f"/a/{site.public}/hermes-export.docx", VISITOR).status == 302
    assert site.get(f"/a/{site.public}/og.jpg", VISITOR).status == 200


def test_only_raw_pages_are_sandboxed_in_the_frame(site):
    assert re.search(r"<iframe[^>]*sandbox=", site.get(f"/a/{site.raw}/", OWNER).text)
    assert not re.search(r"<iframe[^>]*sandbox=", site.get(f"/a/{site.private}/", OWNER).text)


def test_stats_tag(site):
    for who, h in (("o", OWNER), ("t", INTERNAL), ("p", VISITOR)):
        assert f'/?v={who}"' in site.get(f"/a/{site.public}/", h).text


# ---------------------------------------------------------------- signed links


def test_signed_links_serve_the_artifact(site):
    viewer, raw = site.link(site.private, OWNER), site.link(site.raw, OWNER)
    r = site.content(viewer)
    assert r.status == 200 and "sandbox" not in r.headers["content-security-policy"]
    assert r.headers["content-security-policy"] == f"frame-ancestors 'self' {APP}"
    assert r.headers["cache-control"] == "private, no-cache"
    csp = site.content(raw).headers["content-security-policy"]
    assert csp.startswith("sandbox ") and "connect-src 'none'" in csp and "allow-same-origin" not in csp
    for hidden in ("meta.json", ".frame.json", ".hermes-viewer"):
        assert site.content(viewer + hidden).status == 404
    for method in ("POST", "PUT", "DELETE"):
        assert site.content(viewer, method=method, body="x").status == 404


def test_python_and_njs_sign_the_same_way(site):
    path = site.library.signed_url(site.private).removeprefix("None")
    assert site.content(path).status == 200


def test_tampered_links_fail(site):
    exp = int(time.time()) + 600
    good = token(exp, "i", site.private)
    sig = good.split("/")[4]
    bad = {
        "signature": f"/t/{exp}/i/{'B' if sig[0] == 'A' else 'A'}{sig[1:]}/{site.private}/",
        "other id": f"/t/{exp}/i/{sig}/{site.public}/",
        "scope": f"/t/{exp}/p/{sig}/{site.private}/",
        "expiry": f"/t/{exp + 1}/i/{sig}/{site.private}/",
        "other key": token(exp, "i", site.private, "x" * 48),
        "expired": token(int(time.time()) - 5, "i", site.private),
        "too long, private": token(int(time.time()) + 7200, "i", site.private),
        "too long, public": token(int(time.time()) + 90000, "p", site.public),
        "public scope on a private artifact": token(exp, "p", site.private),
        "no token": f"/{site.private}/",
        "traversal": f"{good}../{site.public}/",
        "encoded traversal": f"{good}%2e%2e/{site.public}/",
        "store index": f"{good}../index.json",
    }
    assert site.content(good).status == 200
    assert {k: site.content(p).status for k, p in bad.items()} == dict.fromkeys(bad, 404)


def test_nothing_else_is_on_the_content_origin(site):
    for p in ("/", "/artifacts/index.json", "/__hermes/share.js", "/__hermes/flags/", "/__hermes/me"):
        assert site.content(p, headers=OWNER).status == 404
    assert APP in site.content("/__hermes/bridge.js").text
    assert site.content("/__hermes/pele.js").status == 200


@pytest.mark.parametrize("scope, ttl, step", [("i", 3600, 900), ("p", 86400, 21600)])
def test_views_share_a_link_that_never_lives_longer(site, scope, ttl, step):
    """The same link for a while, so a browser can reuse what it already downloaded."""
    i, who = (site.private, INTERNAL) if scope == "i" else (site.public, VISITOR)
    links = []
    for _ in range(3):
        before = int(time.time())
        links.append(site.link(i, who))
        exp = int(links[-1].split("/")[2])
        assert links[-1].split("/")[3] == scope and exp % step == 0
        assert before + ttl - step < exp <= int(time.time()) + ttl
        time.sleep(1.1)
    assert len(set(links)) <= 2  # one, unless a step ended just now
    assert site.content(links[-1]).status == 200


def test_going_private_ends_existing_links(site):
    link = site.link(site.public, VISITOR)
    assert site.content(link).status == 200
    site.library.set_visibility(site.public, False)
    assert site.content(link).status == 404


def test_going_private_ends_links_a_browser_has_cached(site):
    link = site.link(site.public, VISITOR)
    for path in (link, link + "a.md"):
        cached = {"If-None-Match": site.content(path).headers["etag"]}
        assert site.content(path, headers=cached).status == 304
        site.library.set_visibility(site.public, False)
        gone = site.content(path, headers=cached)
        missing = site.content(token(int(time.time()) + 600, "p", "z" * 10), headers=cached)
        assert (gone.status, gone.text) == (missing.status, missing.text) == (404, gone.text)
        site.library.set_visibility(site.public, True)


def test_expiry_applies_everywhere(site):
    link, now = site.link(site.public, VISITOR), int(time.time())
    site.flag(site.public, str(now + 600))
    assert int(site.link(site.public, VISITOR).split("/")[2]) <= now + 600
    assert f'"{site.public}":{now + 600}' in site.get("/__hermes/flags.json", OWNER).text
    site.flag(site.public, str(now - 60))
    assert site.get(f"/a/{site.public}/", VISITOR).status == 404
    assert site.content(link).status == 404
    assert site.public not in site.get("/__hermes/flags.json", OWNER).text


@pytest.mark.parametrize("text", ["", "yes", "0", "11", "1798000000000", "1798000000.5", "1\n1", "\u0661"])
def test_njs_and_python_agree_on_malformed_flags(site, text):
    site.flag(site.public, text)
    assert site.get(f"/a/{site.public}/", VISITOR).status == 404
    assert not site.library.is_public(site.public)


@pytest.mark.parametrize(
    "raw", [b"\xef\xbb\xbf1", b"1\x1c", b"1\xc2\x85", b"1 ", b" 1", b"1\r\n", b"1\n\n", b"1\0"]
)
def test_njs_and_python_trim_nothing(site, raw):
    (site.library.s.flags / site.public).write_bytes(raw)
    assert site.get(f"/a/{site.public}/", VISITOR).status == 404
    assert not site.library.is_public(site.public)


def test_a_final_newline_is_fine(site):
    site.flag(site.public, "1\n")
    assert site.get(f"/a/{site.public}/", VISITOR).status == 200
    assert site.library.is_public(site.public)


def test_only_the_page_we_generate_escapes_the_sandbox(site):
    """index.htm in a viewer artifact would be uploaded, never ours."""
    page = site.library.path(site.private) / "index.htm"
    page.write_text("<script>1</script>")
    link = site.link(site.private, OWNER)
    ours, theirs = site.content(link), site.content(link + "index.htm")
    page.unlink()
    assert ours.status == theirs.status == 200
    assert "sandbox" not in ours.headers["content-security-policy"]
    assert "sandbox" in theirs.headers["content-security-policy"]
    assert "connect-src 'none'" in theirs.headers["content-security-policy"]


# ---------------------------------------------------------------- caching, downloads, logs


def test_a_304_carries_no_policy(site):
    link = site.link(site.raw, OWNER)
    since = site.content(link).headers["last-modified"]
    r = site.content(link, headers={"If-Modified-Since": since})
    assert r.status == 304 and "content-security-policy" not in r.headers


def test_an_update_shows_at_once_on_the_same_link(site, tmp_path):
    link = site.link(site.public, VISITOR)
    old = site.content(link)
    (tmp_path / "a.md").write_text("# T\n\nsecond version")
    site.library.update(site.public, tmp_path / "a.md")
    new = site.content(link, headers={"If-None-Match": old.headers["etag"]})
    assert new.status == 200 and "second version" in new.text and "second version" not in old.text


def test_download_names(site):
    f = site.link(site.public, VISITOR) + "hermes-export.docx"
    assert "content-disposition" not in site.content(f).headers
    assert (
        site.content(f + "?dl=1&name=My-Doc.docx")
        .headers["content-disposition"]
        .endswith("filename*=UTF-8''My-Doc.docx")
    )
    assert site.content(f + "?dl=1&name=a%22%0d%0aX:1").headers["content-disposition"] == "attachment"


def test_a_view_answered_from_the_browser_cache_still_counts(site):
    link, seen = site.link(site.public, VISITOR), {"X-Forwarded-For": "198.51.100.9"}
    etag = site.content(link).headers["etag"]
    assert site.content(link + "?v=p", headers=seen | {"If-None-Match": etag}).status == 304
    time.sleep(0.3)
    lines = docker("logs", site.names["content"]).stdout.splitlines()
    views = [v for x in lines if '" v=p vid=' in x and (v := parse_view(x))]
    assert views and views[-1][1:3] == (site.public, "p")


def test_logs_never_hold_a_signature_or_visitor_address(site):
    link = site.link(site.public, VISITOR)
    sig = link.split("/")[4]
    seen = {"X-Forwarded-For": "198.51.100.7"}
    site.content(link + "?v=p", headers=seen)
    site.content("/" + link, headers=seen)
    site.content(link.replace(sig, "./" + sig), headers=seen)
    site.content(link + "missing.png", headers=seen)
    time.sleep(0.3)
    r = docker("logs", site.names["content"])
    log = r.stdout + r.stderr
    assert re.search(rf'/t/\d{{10}}/p/-/{site.public}/\?v=p" v=p vid=[0-9a-f]{{12}} ', log)
    assert sig not in log and "198.51.100.7" not in log


@pytest.mark.parametrize(
    "change",
    [
        {"ROLE": ""},
        {"APP_ORIGIN": ""},
        {"APP_ORIGIN": "https://a.example.com; script-src *"},
        {"APP_ORIGIN": "https://a.example.com\nx"},
        {"CONTENT_ORIGIN": "https://artifacts.example.com"},
        {"OWNER_LOGIN": 'a" 1; default 1; "'},
        {"INTERNAL_CIDRS": ""},
        {"INTERNAL_CIDRS": " , "},
        {"INTERNAL_CIDRS": "0.0.0.0/0"},
        {"INTERNAL_CIDRS": "10.0.0.0/8,::/0"},
        {"INTERNAL_CIDRS": "10.0.0.0/8 1; default 1;"},
    ],
)
def test_the_image_refuses_unsafe_settings(site, change):
    env = {"ROLE": "app", "APP_ORIGIN": APP, "CONTENT_ORIGIN": CONTENT, "OWNER_LOGIN": "o@example.com"}
    env |= {"INTERNAL_CIDRS": "100.64.0.0/10"} | change
    r = docker("run", "--rm", *[x for k, v in env.items() for x in ("-e", f"{k}={v}")], IMAGE, "nginx", "-t")
    assert r.returncode != 0 and "hermes-artifacts:" in r.stderr
