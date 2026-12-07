"""Networking helpers for ccxt / aiohttp."""
from __future__ import annotations

import os
import sys

_patched = False


def ensure_threaded_dns() -> None:
    """Make aiohttp use the OS resolver (via threads) instead of aiodns.

    On Windows ``aiodns``/``pycares`` frequently fails with
    "Could not contact DNS servers" even though normal DNS works. ccxt's async
    and pro (websocket) clients both build their sessions through aiohttp's
    ``TCPConnector``, so patching the default resolver fixes both.
    Set ``USE_AIODNS=1`` to keep aiodns.
    """
    global _patched
    if _patched or os.getenv("USE_AIODNS") == "1":
        return
    if sys.platform.startswith("win") or os.getenv("FORCE_THREADED_DNS") == "1":
        import aiohttp.connector
        import aiohttp.resolver

        aiohttp.resolver.DefaultResolver = aiohttp.resolver.ThreadedResolver  # type: ignore[misc]
        aiohttp.connector.DefaultResolver = aiohttp.resolver.ThreadedResolver  # type: ignore[attr-defined]
    _patched = True
