"""Public JSON API feeding the analytics pages, one route module per domain."""

from web.views.api import flow, funding, history, large_trades, market, wallets
from web.views.api.common import bp

__all__ = ["bp", "flow", "funding", "history", "large_trades", "market", "wallets"]
