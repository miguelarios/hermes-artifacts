"""View counts, from the content server's own log lines (web/templates/content.conf)."""

import json
import re
import time
from datetime import datetime

from .library import ID_RE, Library, _write

# Link previews and our own tooling fetch pages too; none of that is a view.
BOTS = re.compile(
    r"bot|crawl|spider|preview|facebookexternalhit|slack|discord|telegram|whatsapp"
    r"|curl|wget|python|httpie|headless|lighthouse",
    re.I,
)
LINE = re.compile(
    r'^(\S+) (?:200|304) "GET /t/[0-9]{10}/[pi]/-/([A-Za-z0-9]{10})/(?:index\.html?)?(?:\?[^"]*)?" '
    r'v=([otp]) vid=(\S+) [0-9]+ "(.*)"$'
)


def parse_view(line: str) -> tuple[int, str, str, str] | None:
    """(time, id, o|t|p, visitor hash) for a counted page load, else None."""
    m = LINE.match(line)
    if not m or BOTS.search(m[5]):
        return None
    try:
        return int(datetime.fromisoformat(m[1]).timestamp()), m[2], m[3], m[4]
    except ValueError:
        return None


def _load(lib: Library) -> dict:
    try:
        data = json.loads((lib.s.data_dir / "stats.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {"since": data.get("since", ""), "ids": data.get("ids", {})}


def collect(lib: Library, log: str) -> dict:
    """Fold `docker logs --timestamps` output into stats.json. Lines up to the last one
    already counted are skipped, so overlapping logs are safe. Returns that position."""
    for f in lib.s.flags.iterdir():  # already private everywhere; this only tidies up
        if ID_RE.fullmatch(f.name) and lib.public_until(f.name) == 0:
            text = f.read_text(errors="replace").strip()
            if re.fullmatch(r"[0-9]{10}", text) and int(text) <= time.time():
                f.unlink(missing_ok=True)
    counted = 0
    with lib._lock("stats"):
        data = _load(lib)
        since, last, recent = data["since"], data["since"], {}
        for raw in log.splitlines():
            stamp, _, line = raw.partition(" ")
            if not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T", stamp) or stamp <= since:
                continue
            last = max(last, stamp)
            if not (view := parse_view(line)):
                continue
            when, i, who, visitor = view
            # A deep link can load the page twice; that is one view.
            if visitor != "-" and when - recent.get((i, who, visitor), -99) < 5:
                continue
            recent[i, who, visitor] = when
            e = data["ids"].setdefault(i, {"views": {"o": 0, "t": 0, "p": 0}, "visitors": [], "first": when})
            e["views"][who] = e["views"].get(who, 0) + 1
            counted += 1
            if who == "o":
                e["last_owner"] = max(e.get("last_owner") or 0, when)
                continue
            e["last"] = max(e.get("last") or 0, when)
            if visitor != "-" and visitor not in e["visitors"]:
                e["visitors"] = [*e["visitors"], visitor][-2000:]
        data["since"] = last
        store = lib.s.store
        data["ids"] = {
            i: e for i, e in data["ids"].items() if (store / i).exists() or (store / f".old-{i}").exists()
        }
        _write(lib.s.data_dir / "stats.json", json.dumps(data), 0o600)
    lib.reindex()
    return {"since": last, "counted": counted}
