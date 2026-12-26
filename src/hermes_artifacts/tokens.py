"""Per-agent bearer tokens. Only hashes are stored: DATA_DIR/agents/agents.json."""

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path


class Tokens:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        return {str(k): str(v) for k, v in data.items()}

    def _save(self, data: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        tmp.replace(self.path)

    def add(self, agent: str) -> str:
        """Create or replace an agent's token. This is the only time it can be read."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", agent):
            raise ValueError("agent names use letters, digits, - and _")
        token = "ha_" + secrets.token_urlsafe(32)
        self._save(self._load() | {agent: hashlib.sha256(token.encode()).hexdigest()})
        return token

    def remove(self, agent: str) -> bool:
        data = self._load()
        found = data.pop(agent, None) is not None
        self._save(data)
        return found

    def key(self, agent: str) -> str | None:
        """Changes whenever the agent gets a new token, and is gone when it has none."""
        return self._load().get(agent)

    def names(self) -> list[str]:
        return sorted(self._load())

    def agent(self, token: str) -> str | None:
        """Whose token this is. Read every time, so removing one works at once."""
        digest = hashlib.sha256(token.encode()).hexdigest()
        match = None
        for name, want in self._load().items():
            if hmac.compare_digest(digest, want):
                match = name
        return match
