from __future__ import annotations

import asyncio
import itertools
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiosonic import HTTPClient, TCPConnector
from aiosonic import exceptions as _aio
from aiosonic.connection import Connection
from aiosonic.timeout import Timeouts

from data_collection.ratelimit import RateLimiter
from data_collection.uptime import ANSWERED, FAILED, REFUSED

# OSError covers dropped connections and the event loop's own timeouts.
_RETRYABLE_EXC = (_aio.BaseTimeout, _aio.ConnectionDisconnected, _aio.HttpParsingError, OSError)


class HttpError(Exception):
    """Raised for non-retryable responses or once retries are exhausted."""

    def __init__(self, status: int | None, message: str, body: str = "") -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


def _retry_after(resp: Any) -> float | None:
    raw = resp.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)          # delta-seconds form (what exchanges send)
    except ValueError:
        return None                # http-date form — fall back to normal backoff


class _Connection(Connection):
    """A connection that is closed when a read on it does not finish.

    aiosonic returns a connection to its pool even when the request on it was
    abandoned (a timeout, a cancelled caller) with the answer still on its way.
    The next request on it would then read that answer as its own: one market's
    prices stored under another. A closed one reconnects when next used."""

    async def _whole(self, read: Awaitable[bytes]) -> bytes:
        try:
            return await read
        except BaseException:
            self.close()
            raise

    async def readline(self) -> bytes:
        return await self._whole(super().readline())

    async def readuntil(self, separator: bytes = b"\n") -> bytes:
        return await self._whole(super().readuntil(separator))

    async def readexactly(self, size: int) -> bytes:
        return await self._whole(super().readexactly(size))


class HttpClient:
    """Rate-limited, retrying async HTTP client. One per exchange.

    The exchange's :class:`RateLimiter` is passed in and applied to every
    request, so the per-exchange scrapers just call :meth:`get_json` and never
    have to remember to throttle. Every request asks for gzip: aiosonic
    decodes compressed responses but never asks for them.
    """

    def __init__(
        self,
        *,
        limiter: RateLimiter | None = None,
        default_headers: dict[str, str] | None = None,
        max_retries: int = 3,
        connect_timeout: float = 5.0,
        read_timeout: float = 20.0,
    ) -> None:
        self._limiter = limiter
        self._headers = {"Accept-Encoding": "gzip", **(default_headers or {})}
        self._max_retries = max_retries
        self._timeouts = Timeouts(sock_connect=connect_timeout, sock_read=read_timeout)
        self._client = HTTPClient(connector=TCPConnector(timeouts=self._timeouts, connection_cls=_Connection))
        # Told what each try came to and how many milliseconds it took
        # (data_collection/uptime.py), where anyone is keeping count.
        self.watch: Callable[[str, float], None] | None = None

    def pause(self, seconds: float) -> None:
        """Push an application-level backoff (e.g. a venue's in-envelope rate
        limit code) into the limiter — same effect as an HTTP 429 Retry-After:
        the WHOLE client slows down, not just the failing call."""
        if self._limiter is not None:
            self._limiter.pause(seconds)

    async def admit(self, weight: float = 1.0) -> None:
        """Wait for room under the exchange's limit. Also for calls made outside
        this client: opening a socket counts against the same limit."""
        if self._limiter is not None:
            await self._limiter.acquire(weight)

    def _tell(self, outcome: str, began: float) -> None:
        if self.watch is not None:
            self.watch(outcome, (time.monotonic() - began) * 1000)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        json: Any | None = None,
        weight: float = 1.0,
    ) -> Any:
        merged = {**self._headers, **(headers or {})}
        call = getattr(self._client, method)
        body = {} if json is None else {"json": json}
        for attempt in itertools.count():
            await self.admit(weight)
            wait = None
            began = time.monotonic()
            try:
                resp = await call(url, params=params, headers=merged, timeouts=self._timeouts, **body)
            except _RETRYABLE_EXC as exc:
                self._tell(FAILED, began)
                if attempt >= self._max_retries:
                    raise HttpError(None, f"network error after {attempt} retries: {exc!r}") from exc
            else:
                status = resp.status_code
                self._tell(FAILED if status >= 500 else REFUSED if status == 429 else ANSWERED, began)
                if 200 <= status < 300:
                    return resp
                if status == 429:
                    problem, wait = "rate limited", _retry_after(resp)
                    if wait is not None:
                        self.pause(wait)
                elif status >= 500:
                    problem = "server error"
                else:
                    raise HttpError(status, "client error", await resp.text())
                if attempt >= self._max_retries:
                    raise HttpError(status, problem, await resp.text())
            if wait is None:
                wait = random.uniform(0.0, min(30.0, 0.5 * 2 ** attempt))
            await asyncio.sleep(wait)

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        weight: float = 1.0,
    ) -> Any:
        resp = await self.request(
            "get", url, params=params, headers=headers, weight=weight
        )
        return await resp.json()

    async def post_json(self, url: str, *, json: Any, weight: float = 1.0) -> Any:
        return await (await self.request("post", url, json=json, weight=weight)).json()

    async def aclose(self) -> None:
        await self._client.connector.cleanup()