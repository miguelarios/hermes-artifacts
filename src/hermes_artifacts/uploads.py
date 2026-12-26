"""One-time upload links, so an agent can send files without putting them, or its own
token, through the model. Kept in memory: a restart only means asking for a new link."""

import secrets
import time
from dataclasses import dataclass

from .publishing import BadRequest

LIFETIME = 15 * 60  # seconds to start the upload
MAX_OPEN = 100  # links one agent may have waiting


@dataclass
class Ticket:
    """What was agreed when the link was made. The upload can only add the files."""

    agent: str
    key: str  # the token it was asked for with; a new token ends the link
    title: str | None
    note: str | None
    artifact_id: str | None  # None publishes something new
    main: str | None
    folder: bool
    expires: float
    busy: bool = False  # an upload is under way
    result: dict | None = None  # once done, a retry gets the same answer


class Tickets:
    """Used from the event loop only, so nothing here needs a lock."""

    def __init__(self):
        self._open: dict[str, Ticket] = {}

    def issue(self, **fields) -> tuple[str, Ticket]:
        now = time.time()
        self._open = {k: t for k, t in self._open.items() if t.busy or t.expires > now}
        ticket = Ticket(**fields, expires=now + LIFETIME)
        if sum(t.agent == ticket.agent and not t.result for t in self._open.values()) >= MAX_OPEN:
            raise BadRequest("too many unused upload links; use those or wait a few minutes")
        secret = secrets.token_urlsafe(32)
        self._open[secret] = ticket
        return secret, ticket

    def find(self, secret: str) -> Ticket | None:
        ticket = self._open.get(secret)
        return ticket if ticket and (ticket.busy or ticket.expires > time.time()) else None
