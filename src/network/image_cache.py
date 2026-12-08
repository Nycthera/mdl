"""Temporary disk storage for images already loaded by a browser reader."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
from pathlib import Path
from urllib.parse import urldefrag

_storage: tempfile.TemporaryDirectory | None = None


def _key(url: str) -> str:
    return hashlib.sha256(urldefrag(url)[0].encode()).hexdigest()


async def cache_image(url: str, content: bytes) -> None:
    """Spool a browser response without retaining whole chapters in memory."""
    global _storage
    if _storage is None:
        _storage = tempfile.TemporaryDirectory(prefix="mdl-browser-images-")
    await asyncio.to_thread(Path(_storage.name, _key(url)).write_bytes, content)


def read_cached_image(url: str) -> bytes | None:
    """Read captured bytes; URL fragments only name the local output file."""
    if _storage is None:
        return None
    try:
        return Path(_storage.name, _key(url)).read_bytes()
    except FileNotFoundError:
        return None


def clear_cached_images() -> None:
    global _storage
    if _storage is not None:
        _storage.cleanup()
        _storage = None
