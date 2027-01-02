from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from picows import WSFrame, WSListener, WSMsgType, WSTransport, ws_connect

log = logging.getLogger("overseer.ws")


def json_frame(message: dict) -> bytes:
    """One outgoing text frame: `message` as compact JSON."""
    return json.dumps(message, separators=(",", ":")).encode()


class _Reading(WSListener):
    """Sends `frames`, then hands `take` each message until it returns true or the
    socket closes."""

    def __init__(self, frames: Sequence[bytes], take: Callable[[dict], bool]) -> None:
        self._frames = frames
        self._take = take
        self.done = asyncio.get_running_loop().create_future()

    def on_ws_connected(self, transport: WSTransport) -> None:
        for frame in self._frames:
            transport.send(WSMsgType.TEXT, frame)

    def on_ws_frame(self, transport: WSTransport, frame: WSFrame) -> None:
        if (frame.msg_type == WSMsgType.TEXT and not self.done.done()
                and self._take(json.loads(frame.get_payload_as_bytes()))):
            self.done.set_result(None)

    def on_ws_disconnected(self, transport: WSTransport) -> None:
        if not self.done.done():
            self.done.set_result(None)


async def read_socket(url: str, frames: Sequence[bytes], take: Callable[[dict], bool], timeout: float) -> None:
    """Open a socket for what `take` needs of it (_Reading), then close it. Opening it
    and hearing enough may take `timeout` seconds each, or it is a TimeoutError."""
    reading = _Reading(frames, take)
    transport, _ = await asyncio.wait_for(ws_connect(lambda: reading, url), timeout)
    try:
        await asyncio.wait_for(reading.done, timeout)
    finally:
        transport.disconnect()


@dataclass(frozen=True)
class WsHealth:
    """Point-in-time view of a connection, for the heartbeat translator."""

    connected: bool
    frames: int
    reconnects: int
    seconds_since_payload: float | None
    last_error: str | None


class _Listener(WSListener):
    """Bridges picows' sync callbacks onto the owning client's counters."""

    def __init__(self, client: "WsClient") -> None:
        self._client = client

    def on_ws_connected(self, transport: WSTransport) -> None:
        self._client._on_connected(transport)

    def on_ws_frame(self, transport: WSTransport, frame: WSFrame) -> None:
        client = self._client
        msg_type = frame.msg_type
        if msg_type == WSMsgType.CLOSE:
            with contextlib.suppress(Exception):
                transport.send_close(frame.get_close_code())
                transport.disconnect()
            return
        if msg_type not in (WSMsgType.TEXT, WSMsgType.BINARY):
            return

        client._frames += 1
        client._last_payload_at = time.monotonic()
        try:
            client._on_payload(frame.get_payload_as_bytes())
        except Exception:
            log.exception("%s: payload handler raised", client.name)

    def on_ws_disconnected(self, transport: WSTransport) -> None:
        self._client._on_disconnected()


class WsClient:
    """One supervised connection. Reconnects until stopped.

    `subscribe_frames` is called on every (re)connection rather than once, so
    the venue adapter can build frames fresh — some venues want a nonce or a
    timestamp in the subscribe payload.
    """

    def __init__(
        self,
        name: str,
        url: str,
        *,
        on_payload: Callable[[bytes], None],
        subscribe_frames: Callable[[], Sequence[bytes]],
        keepalive_frames: Callable[[], Sequence[bytes]],
        keepalive_seconds: float | None,
        send_interval: float,
        on_connect: Callable[[], None],
    ) -> None:
        self.name = name
        self._url = url
        self._on_payload = on_payload
        self._subscribe_frames = subscribe_frames
        self._keepalive_frames = keepalive_frames
        self._keepalive_seconds = keepalive_seconds
        # Seconds between outgoing frames: venues that cap a client's message
        # rate (Lighter) close a socket that subscribes to everything at once.
        self._send_interval = send_interval
        self._on_connect = on_connect

        self._connected = False
        self._frames = 0
        self._reconnects = 0
        self._last_payload_at: float | None = None
        self._last_error: str | None = None
        self._transport: WSTransport | None = None
        self._outbox: asyncio.Queue[bytes] | None = None

    def _on_connected(self, transport: WSTransport) -> None:
        self._connected = True
        self._transport = transport
        log.info("%s: connected", self.name)

    def _on_disconnected(self) -> None:
        self._connected = False
        self._transport = None
        log.warning("%s: disconnected", self.name)

    def health(self) -> WsHealth:
        """The counters, with the frames received since the last call."""
        frames, self._frames = self._frames, 0
        return WsHealth(
            connected=self._connected,
            frames=frames,
            reconnects=self._reconnects,
            seconds_since_payload=(
                None if self._last_payload_at is None else time.monotonic() - self._last_payload_at
            ),
            last_error=self._last_error,
        )

    def _backoff(self, attempt: int) -> float:
        return random.uniform(0.0, min(30.0, 0.5 * (2 ** attempt)))

    def send(self, frames: Sequence[bytes]) -> None:
        """Queue frames on the live connection, paced like the subscriptions:
        say, subscribing markets listed since it connected. Without a
        connection they are dropped, since the next one subscribes afresh."""
        if self._outbox is not None:
            for payload in frames:
                self._outbox.put_nowait(payload)

    async def _drain(self, transport: WSTransport, outbox: asyncio.Queue[bytes]) -> None:
        while not transport.is_disconnected:
            payload = await outbox.get()
            try:
                transport.send(WSMsgType.TEXT, payload)
            except Exception as exc:
                self._last_error = f"send failed: {exc!r}"
                log.warning("%s: send failed", self.name, exc_info=True)
                return
            if self._send_interval:
                await asyncio.sleep(self._send_interval)


    async def run(self, stop: asyncio.Event) -> None:
        """Connect, subscribe, pump until the socket drops, then reconnect.

        Returns only once `stop` is set. Never raises for connection problems:
        an unreachable venue is an alerting condition (via health()), not a
        reason to tear down the process.
        """
        attempt = 0
        while not stop.is_set():
            try:
                transport, _ = await ws_connect(
                    lambda: _Listener(self),
                    self._url,
                    enable_auto_ping=True,
                    auto_ping_idle_timeout=15.0,
                    auto_ping_reply_timeout=10.0,
                    extra_headers={"User-Agent": "overseer/0.1"},
                )
            except Exception as exc:
                self._last_error = repr(exc)
                delay = self._backoff(attempt)
                log.warning("%s: connect failed (%r), retrying in %.1fs",
                            self.name, exc, delay)
                attempt += 1
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                continue

            attempt = 0
            self._last_error = None
            outbox: asyncio.Queue[bytes] = asyncio.Queue()
            try:
                for payload in self._subscribe_frames():
                    outbox.put_nowait(payload)
            except Exception as exc:
                self._last_error = f"subscribe failed: {exc!r}"
                log.exception("%s: subscribe failed", self.name)
            self._outbox = outbox
            sender = asyncio.ensure_future(self._drain(transport, outbox))
            try:
                self._on_connect()
            except Exception:
                log.exception("%s: connect hook raised", self.name)

            keepalive = None
            if self._keepalive_seconds:
                keepalive = asyncio.ensure_future(
                    self._keepalive(transport, stop)
                )
            try:
                await self._pump(transport, stop)
            finally:
                self._outbox = None
                for task in (sender, keepalive):
                    if task is not None:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task

            if not stop.is_set():
                self._reconnects += 1
                delay = self._backoff(0)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=delay)

        with contextlib.suppress(Exception):
            if self._transport is not None:
                self._transport.disconnect()

    async def _keepalive(self, transport: WSTransport, stop: asyncio.Event) -> None:
        """Send the venue's application-level keepalive until disconnect.

        Distinct from picows' auto-ping, which operates at the websocket
        protocol level: some venues ignore protocol pings for idle-timeout
        purposes and want their own JSON heartbeat instead.
        """
        while not stop.is_set() and not transport.is_disconnected:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._keepalive_seconds)
            if stop.is_set() or transport.is_disconnected:
                return
            try:
                for payload in self._keepalive_frames():
                    transport.send(WSMsgType.TEXT, payload)
            except Exception:
              
                log.warning("%s: keepalive send failed", self.name, exc_info=True)
                return

    async def _pump(self, transport: WSTransport, stop: asyncio.Event) -> None:
        """Wait for either the socket to drop or a shutdown request.

        Frames arrive on picows' own callbacks, so there is nothing to read
        here — this just parks until one of the two exits happens.
        """
        disconnected = asyncio.ensure_future(transport.wait_disconnected())
        stopping = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait(
                {disconnected, stopping}, return_when=asyncio.FIRST_COMPLETED
            )
            if stopping.done():
                with contextlib.suppress(Exception):
                    transport.disconnect()
                with contextlib.suppress(Exception):
                    await disconnected
        finally:
            for task in (disconnected, stopping):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
