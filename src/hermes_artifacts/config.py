"""Deployment settings, read once from the environment.

Nothing else in the package may hard-code a hostname, login, network or path.
"""

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


class ConfigError(ValueError):
    """A setting is missing or unusable."""


@dataclass(frozen=True)
class Settings:
    app_origin: str
    content_origin: str
    owner_login: str
    internal_cidrs: tuple[IPNetwork, ...]
    data_dir: Path
    brand_dir: Path | None
    print_origin: str | None = None  # where the PDF browser reaches the content server
    pdf_browser: str = "chrome-headless-shell"
    pdf_browser_sandbox: bool = True
    api_origin: str = "http://127.0.0.1:8092"  # where agents reach the API; upload links use it
    api_hosts: tuple[str, ...] = ()  # Host headers the API answers to
    max_upload: int = 512 * 1024 * 1024

    @property
    def store(self) -> Path:
        return self.data_dir / "store"

    @property
    def flags(self) -> Path:
        return self.data_dir / "flags"

    @property
    def agents(self) -> Path:
        """Token hashes. Not in secret/, which the web containers can read."""
        return self.data_dir / "agents" / "agents.json"

    @property
    def token_key(self) -> Path:
        return self.data_dir / "secret" / "token.key"


def _origin(name: str, value: str) -> str:
    """Normalize to scheme://host[:port]; these values end up inside CSP headers."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as e:
        raise ConfigError(f"{name}: not a valid URL") from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"{name}: expected an origin like https://artifacts.example.com")
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ConfigError(f"{name}: must be an origin only, with no login, path or query")
    host = parts.hostname
    if not all(c.isascii() and (c.isalnum() or c in "-.:") for c in host):
        raise ConfigError(f"{name}: host has unsupported characters")
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


def load(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    def need(name: str) -> str:
        value = env.get(name, "").strip()
        if not value:
            raise ConfigError(f"{name} is required")
        return value

    app = _origin("APP_ORIGIN", need("APP_ORIGIN"))
    content = _origin("CONTENT_ORIGIN", need("CONTENT_ORIGIN"))
    # Same host on another port still shares cookies, so compare hosts, not origins.
    if urlsplit(app).hostname == urlsplit(content).hostname:
        raise ConfigError("CONTENT_ORIGIN must use a different host than APP_ORIGIN")

    try:
        cidrs = tuple(ipaddress.ip_network(c.strip()) for c in need("INTERNAL_CIDRS").split(",") if c.strip())
    except ValueError as e:
        raise ConfigError(f"INTERNAL_CIDRS: {e}") from e
    if not cidrs:
        raise ConfigError("INTERNAL_CIDRS is required")
    if any(n.prefixlen == 0 for n in cidrs):
        raise ConfigError("INTERNAL_CIDRS: a /0 network would make every visitor internal")

    data = Path(need("DATA_DIR"))
    if not data.is_absolute():
        raise ConfigError("DATA_DIR must be an absolute path")
    brand = env.get("BRAND_DIR", "").strip()
    printer = env.get("PRINT_ORIGIN", "").strip()
    return Settings(
        app_origin=app,
        content_origin=content,
        owner_login=need("OWNER_LOGIN"),
        internal_cidrs=cidrs,
        data_dir=data,
        brand_dir=Path(brand) if brand else None,
        print_origin=_origin("PRINT_ORIGIN", printer) if printer else None,
        pdf_browser=env.get("PDF_BROWSER", "").strip() or "chrome-headless-shell",
        pdf_browser_sandbox=env.get("PDF_BROWSER_SANDBOX", "").strip() != "off",
        api_origin=_origin("API_ORIGIN", env.get("API_ORIGIN", "").strip() or "http://127.0.0.1:8092"),
        api_hosts=tuple(h.strip().lower() for h in env.get("API_HOSTS", "").split(",") if h.strip()),
    )
