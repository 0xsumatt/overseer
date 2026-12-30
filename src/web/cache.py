from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Hashable
from contextlib import suppress
from threading import Lock
from time import monotonic, time
from typing import Any

from flask import Response

# Headers that belong to one response, not to every visitor served its copy.
_NOT_STORED = frozenset({"age", "content-length", "set-cookie", "x-overseer-cache"})
# How long past its time an answer is kept, to be given while a new one is worked out.
SPARE_SECONDS = 60


class Memo:
    """Process-local values recomputed at most every `ttl_seconds` per key: a
    read shared by a page and an API response, where caching the response
    alone would leave the page reading storage on every load."""

    def __init__(self, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.ttl_seconds = ttl_seconds
        self._entries: dict[Hashable, tuple[float, Any]] = {}
        self._lock = Lock()
        self._working: dict[Hashable, Lock] = {}

    def _fresh(self, key: Hashable) -> tuple[float, Any] | None:
        entry = self._entries.get(key)
        return entry if entry is not None and entry[0] > monotonic() else None

    def get(self, key: Hashable, compute: Callable[[], Any]) -> Any:
        """The value for `key`, from `compute()` when missing or expired. One caller
        works it out while the others wait for it."""
        with self._lock:
            if entry := self._fresh(key):
                return entry[1]
            working = self._working.setdefault(key, Lock())
        with working:
            if entry := self._fresh(key):
                return entry[1]
            now = monotonic()
            value = compute()
            self._entries[key] = (now + self.ttl_seconds, value)
            return value


class ResponseCache:
    """Public GET responses, one file each in `directory`, so what one Gunicorn
    worker computed every worker serves. A file's modification time is when it
    expires, and files are replaced whole, never edited. Any file error is a
    miss: losing the directory costs speed, never a page.

    `generation` keeps apart what different runs of the code stored;
    deploy/gunicorn.conf.py starts a new one on every start and reload.
    """

    def __init__(
        self,
        directory: str,
        ttl_seconds: int = 30,
        max_entries: int = 512,
        max_bytes: int = 64 * 1024 * 1024,
        generation: str = "",
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.directory = directory
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.generation = generation

    def _path(self, key: str) -> str:
        name = hashlib.sha256(f"{self.generation}\n{key}".encode()).hexdigest()
        return os.path.join(self.directory, name)

    def get(self, key: str, spare: float = 0) -> Response | None:
        """The answer stored for `key`, unless its time ran out over `spare` seconds ago."""
        now = time()
        try:
            with open(self._path(key), "rb") as file:
                if os.fstat(file.fileno()).st_mtime + spare <= now:
                    return None
                stored = json.loads(file.readline())
                body = file.read()
        except (OSError, ValueError):
            return None
        response = Response(body, headers=[(name, value) for name, value in stored["headers"]])
        response.headers["Age"] = str(max(0, int(now - stored["at"])))
        response.headers["X-Overseer-Cache"] = "HIT"
        return response

    def claim(self, key: str) -> int | None:
        """The right to work `key` out, given back with os.close(), or None while
        another request in any worker has it. One that dies loses it."""
        try:
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            claim = os.open(f"{self._path(key)}.claim", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return os.open(os.devnull, os.O_RDONLY)
        try:
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(claim)
            return None
        return claim

    def put(self, key: str, response: Response, ttl_seconds: int | None = None) -> Response:
        """Store a 200 response for `ttl_seconds`, the cache's default if None."""
        if response.status_code != 200:
            return response

        ttl = self.ttl_seconds if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            raise ValueError("ttl_seconds must be positive")
        response.headers["Cache-Control"] = f"public, max-age={ttl}, stale-while-revalidate={ttl}"
        response.headers["X-Overseer-Cache"] = "MISS"
        body = response.get_data()
        if len(body) > self.max_bytes:
            response.headers["X-Overseer-Cache"] = "BYPASS"
            return response

        now = time()
        headers = [(name, value) for name, value in response.headers.items() if name.lower() not in _NOT_STORED]
        with suppress(OSError):
            os.makedirs(self.directory, mode=0o700, exist_ok=True)
            handle, unfinished = tempfile.mkstemp(dir=self.directory, prefix=".")
            with os.fdopen(handle, "wb") as file:
                file.write(json.dumps({"at": now, "headers": headers}).encode() + b"\n" + body)
            os.utime(unfinished, (now + ttl, now + ttl))
            os.replace(unfinished, self._path(key))
            self._trim(now)
        return response

    def _trim(self, now: float) -> None:
        """Delete what is a minute past its time, then the soonest to expire until the
        rest fit. Another worker may be trimming too, so a file can already be gone."""
        kept = []
        for entry in os.scandir(self.directory):
            with suppress(FileNotFoundError):
                info = entry.stat()
                if info.st_mtime <= now - SPARE_SECONDS:
                    os.unlink(entry.path)
                # Not another request's half-written file or claim.
                elif not entry.name.startswith(".") and not entry.name.endswith(".claim"):
                    kept.append((info.st_mtime, info.st_size, entry.path))
        total = sum(size for _, size, _ in kept)
        for index, (_, size, path) in enumerate(sorted(kept)):
            if total <= self.max_bytes and len(kept) - index <= self.max_entries:
                break
            with suppress(FileNotFoundError):
                os.unlink(path)
            total -= size
