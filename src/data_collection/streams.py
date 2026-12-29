
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import ClassVar

from core.enums import Exchange
from core.models import Liquidation, Trade
from data_collection.http import HttpClient


class BaseExchangeStream(ABC):
    exchange: ClassVar[Exchange]
    ws_url: ClassVar[str]

    kind: ClassVar[str] = "trades"
    # Seconds between the frames sent on connecting, for venues that limit how
    # fast a client may send: Lighter allows 200 messages a minute per IP,
    # subscriptions included, so subscribing to every market takes pacing.
    send_interval: ClassVar[float] = 0.0
    # True where the public tape names both accounts (Trade.buyer/seller), so
    # tracked wallets can be matched in it.
    names_accounts: ClassVar[bool] = False
    # How many of a market's last trades the venue sends again on connecting.
    replayed_trades: ClassVar[int] = 0
    # True where the trade stream marks liquidation trades (Trade.liquidation).
    reports_liquidations: ClassVar[bool] = False
    # How long a live connection may go without data before its heartbeat
    # calls the subscription dead: a busy tape is never quiet for 10 minutes.
    # None for an event-driven feed that can be silent for hours (BULK's
    # liquidator topic), where only the transport's health counts.
    silence_seconds: ClassVar[float | None] = 600.0

    def __init__(
        self,
        symbols: Sequence[str] = (),
        venue: str | None = None,
        *,
        all_markets: bool = False,
        dexes: Sequence[str] = (),
        http: HttpClient | None = None,
    ) -> None:
        # Configured markets: the 1-minute flow and the settlement tape.
        self.symbols = tuple(symbols)
        self.venue = venue or str(self.exchange)
        # Every market as well, for tracked wallets and large trades; `dexes`
        # adds HIP-3 deployers' markets on Hyperliquid.
        self.all_markets = all_markets
        self.dexes = tuple(dexes)
        # What the connection subscribes to; discover() can widen it.
        self.markets: tuple[str, ...] = self.symbols
        # For discover()'s REST reads; the venue's own client unless given.
        self._http = http

    @property
    def stream_id(self) -> str:
        """Heartbeat key. Shares the job_runs keyspace with the polling jobs
        (`ohlcv:…`, `funding:…`), so the health page and the Discord alerts
        treat a stream exactly like any other job."""
        return f"stream:{self.venue}:{self.kind}"

    async def discover(self) -> None:
        """Resolve `markets` before connecting, and again periodically to pick
        up listings: a venue's REST market list where `all_markets` is set, or
        where its channels are keyed by something other than the symbol.
        The default subscribes the configured symbols only."""

    @abstractmethod
    def subscribe_frames(self) -> Sequence[bytes]:
        """Frames to send on every fresh connection, for `markets`.

        Called per-connect rather than once, so an adapter needing a nonce or
        a timestamp in its subscribe payload can build one; a reconnect is
        otherwise invisible to the adapter.
        """

    # Some venues require an APPLICATION-level keepalive on top of the
    # websocket protocol's own ping/pong (Bybit wants {"op":"ping"}; Hyperliquid
    # closes a connection it has sent nothing on for 60 seconds) and picows'
    # auto-ping covers the protocol level only, so this is the venue's hook.
    keepalive_seconds: ClassVar[float | None] = None

    def keepalive_frames(self) -> Sequence[bytes]:
        """Frames to send every `keepalive_seconds` while connected."""
        return ()

    @abstractmethod
    def parse(self, payload: bytes) -> Sequence[Trade | Liquidation]:
        """One raw data frame -> zero or more Trades, or Liquidations from a
        venue's liquidation stream.

        Returning empty is normal and expected: venues interleave
        subscription acknowledgements, heartbeats and errors on the same
        socket. Raise only on genuinely malformed input — the caller counts
        the error, logs it and keeps the connection up, because one bad frame
        must not cause a reconnect loop.
        """
