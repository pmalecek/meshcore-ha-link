"""Small helpers shared by the integration."""

from __future__ import annotations

import asyncio
import re
from fnmatch import fnmatchcase

from .const import PEER_PREFIX_LEN

_SPLIT = re.compile(r"[\s,;]+")
_HEX = re.compile(r"^[0-9a-f]+$")


def parse_list(value: str | list | None) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        items = value
    else:
        items = _SPLIT.split(str(value))
    return [i.strip() for i in items if i and i.strip()]


def normalize_peer(value: str) -> str | None:
    """Accept a 12+ hex char public key (prefix), return 12-char lowercase."""
    peer = value.strip().lower()
    if len(peer) < PEER_PREFIX_LEN or not _HEX.match(peer):
        return None
    return peer[:PEER_PREFIX_LEN]


def match_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(name, p) for p in patterns)


def truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode()
    if len(raw) <= max_bytes:
        return text
    # "…" takes 3 bytes in UTF-8
    return raw[: max(max_bytes - 3, 0)].decode(errors="ignore") + "…"


async def check_internet(timeout: float = 3.0) -> bool:
    """True if a public DNS server is reachable over TCP."""
    for host in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(host, 53), timeout)
        except (OSError, asyncio.TimeoutError):
            continue
        writer.close()
        return True
    return False
