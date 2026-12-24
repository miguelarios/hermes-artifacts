"""hermes-artifacts serve | token add <agent> | token remove <agent> | token list"""

import argparse
import logging
import os
import secrets
import shutil
import tempfile

import uvicorn

from .config import load
from .library import _write
from .service import create_app
from .tokens import Tokens


def main() -> None:
    p = argparse.ArgumentParser(prog="hermes-artifacts")
    sub = p.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    token = sub.add_parser("token")
    token.add_argument("action", choices=["add", "remove", "list"])
    token.add_argument("agent", nargs="?")
    a = p.parse_args()
    s = load()
    secret = s.token_key.parent
    if a.cmd == "serve":
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        if not s.token_key.exists():  # first start: the key that signs content links
            secret.mkdir(parents=True, exist_ok=True)
            _write(s.token_key, secrets.token_urlsafe(48), 0o600)
        # Uploads and builds in progress; none survive a restart. Always our own folder,
        # never an inherited TMPDIR, because it is emptied here.
        tmp = s.data_dir / "tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, mode=0o700)
        os.environ["TMPDIR"] = tempfile.tempdir = str(tmp)
        # access_log off: the service logs who did what itself
        uvicorn.run(create_app(s), host=a.host, port=a.port, access_log=False, server_header=False)
        return
    tokens = Tokens(s.agents)
    if a.action == "list":
        print("\n".join(tokens.names()))
    elif not a.agent:
        p.error("name the agent")
    elif a.action == "add":
        print(tokens.add(a.agent))
    else:
        print("removed" if tokens.remove(a.agent) else "no such agent")


if __name__ == "__main__":
    main()
