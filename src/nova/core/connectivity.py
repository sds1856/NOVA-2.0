"""Internet connectivity monitoring (privacy-first; see ADR-0003)."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_PORT = 443


@dataclass(frozen=True, slots=True)
class Target:
    host: str
    port: int = DEFAULT_PORT

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


def parse_target(text: str) -> Target:
    """Parse ``host``, ``host:port`` or ``[ipv6]:port``. URLs are rejected on purpose."""
    raw = text.strip()
    if not raw:
        raise ValueError("connectivity target must not be empty")
    if "://" in raw or "/" in raw or "@" in raw:
        raise ValueError(f"connectivity target must be 'host' or 'host:port', not a URL: {raw!r}")
    host, port_text = raw, ""
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            raise ValueError(f"invalid IPv6 connectivity target: {raw!r}")
        host, rest = raw[1:end], raw[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                raise ValueError(f"invalid connectivity target: {raw!r}")
            port_text = rest[1:]
    elif raw.count(":") == 1:
        host, port_text = raw.split(":")
    elif raw.count(":") > 1:
        raise ValueError(f"IPv6 connectivity targets must use [brackets]: {raw!r}")
    if not host or any(c.isspace() for c in host):
        raise ValueError(f"invalid connectivity target host: {raw!r}")
    port = DEFAULT_PORT
    if port_text:
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError(f"invalid connectivity target port: {raw!r}")
        port = int(port_text)
    return Target(host, port)
