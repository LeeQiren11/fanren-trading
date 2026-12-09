"""Market plugins. ``load_market("cn_a")`` returns the configured plugin."""
from __future__ import annotations

from .base import Fees, Instrument, MarketConfigError, MarketPlugin
from .cn_a import CnAPlugin
from .futures import ComexPlugin, FuturesCNPlugin
from .hk import HKPlugin
from .us import USPlugin

PLUGINS: dict[str, type[MarketPlugin]] = {
    "cn_a": CnAPlugin,
    "hk": HKPlugin,
    "us": USPlugin,
    "futures_cn": FuturesCNPlugin,
    "comex": ComexPlugin,
}

# The four desks of the trading system and the plugins behind each.
DESKS: dict[str, tuple[str, ...]] = {
    "A 股": ("cn_a",),
    "港股": ("hk",),
    "美股": ("us",),
    "贵金属与期货": ("futures_cn", "comex"),
}


def load_market(market_id: str) -> MarketPlugin:
    if market_id not in PLUGINS:
        raise MarketConfigError(f"unknown market {market_id!r}")
    return PLUGINS[market_id].load()


__all__ = ["DESKS", "PLUGINS", "Fees", "Instrument", "MarketConfigError", "MarketPlugin", "load_market"]
