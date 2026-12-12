"""Read-only Saxo SIM view for the desk.

Nothing in this module can place, amend or cancel an order: it only calls the four
read-only endpoints plus instrument search. The desk receives sanitised aggregates
(counts, per-currency totals, instrument labels); account keys, client keys, tokens
and logins never leave this module.

A broker outage, an expired grant or a missing token file must never break the desk,
so the board degrades to ``available: False`` with a short reason instead of raising.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from ..trading import saxo

ROOT = Path(__file__).resolve().parents[2]
CONFIG = 'data/saxo-sim.json'
TOKEN = 'data/saxo-sim-token.json'
MAX_REASON = 160


def _reason(exc: BaseException | str) -> str:
    text = exc if isinstance(exc, str) else str(exc) or type(exc).__name__
    return text[:MAX_REASON]


def unavailable(reason: str, now: datetime | None = None) -> dict:
    return {'available': False, 'mode': 'SIM', 'readonly': True,
            'generated': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds'),
            'reason': _reason(reason)}


def _amount(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return str(number) if number.is_finite() else None


def _label(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _balance(row: dict) -> dict:
    return {'currency': _label(row.get('Currency')),
            'total': _amount(row.get('TotalValue')),
            'cash': _amount(row.get('CashBalance')),
            'margin_available': _amount(row.get('MarginAvailableForTrading')),
            'reliability': _label(row.get('CalculationReliability'))}


def _position(row: dict) -> dict:
    base = row.get('NetPositionBase') if isinstance(row.get('NetPositionBase'), dict) else {}
    view = row.get('NetPositionView') if isinstance(row.get('NetPositionView'), dict) else {}
    display = row.get('DisplayAndFormat') if isinstance(row.get('DisplayAndFormat'), dict) else {}
    return {'uic': base.get('Uic') if isinstance(base.get('Uic'), int) else None,
            'asset': _label(base.get('AssetType')),
            'symbol': _label(display.get('Symbol')),
            'amount': _amount(base.get('Amount')),
            'open_price': _amount(base.get('OpenPrice')),
            'current_price': _amount(view.get('CurrentPrice')),
            'currency': _label(display.get('Currency'))}


def _order(row: dict) -> dict:
    base = row.get('OrderBase') if isinstance(row.get('OrderBase'), dict) else {}
    display = row.get('DisplayAndFormat') if isinstance(row.get('DisplayAndFormat'), dict) else {}
    return {'status': _label(row.get('Status')),
            'side': _label(base.get('BuySell')),
            'asset': _label(base.get('AssetType')),
            'quantity': _amount(base.get('Quantity')),
            'filled': _amount(base.get('FilledQuantity')),
            'symbol': _label(display.get('Symbol'))}


def board(account_rows: list, balance_rows: list, position_rows: list, order_rows: list,
          now: datetime | None = None) -> dict:
    """Sanitised SIM state. Only whitelisted fields are copied out."""
    summary = saxo.summarize(account_rows, balance_rows, position_rows, order_rows)
    return {'available': True, 'mode': 'SIM', 'readonly': True,
            'generated': (now or datetime.now(timezone.utc)).isoformat(timespec='seconds'),
            'accounts': summary['accounts'], 'trial': summary['trial'],
            'currencies': summary['currencies'], 'reliability': summary['reliability'],
            'balances': [_balance(r) for r in balance_rows],
            'totals': {c: str(v) for c, v in summary['total_value'].items()},
            'cash': {c: str(v) for c, v in summary['cash'].items()},
            'positions': [_position(r) for r in position_rows],
            'orders': [_order(r) for r in order_rows],
            'checks': {'positions_agree': summary['positions_agree'],
                       'orders_agree': summary['orders_agree'],
                       'declared_positions': summary['declared_positions'],
                       'declared_orders': summary['declared_orders']},
            'reason': None}


class SaxoBoard:
    """Cached SIM board for the desk. ``reader`` is injectable for offline tests."""

    def __init__(self, root: Path | str = ROOT, config: str | None = None, token: str | None = None,
                 ttl: float = 20.0, reader=None):
        self.root = Path(root)
        self.config = config or os.environ.get('FANREN_SAXO_CONFIG', CONFIG)
        self.token = token or os.environ.get('FANREN_SAXO_TOKEN', TOKEN)
        self.ttl = ttl
        self.reader = reader
        self._body: dict | None = None
        self._at = 0.0
        self._lock = threading.Lock()

    def _read(self) -> dict:
        cfg_path = self.root / self.config
        token_path = self.root / self.token
        if not cfg_path.exists() or not token_path.exists():
            return unavailable('未配置 Saxo SIM 凭据')
        cfg = saxo.AppConfig.load(cfg_path)
        token = saxo.ensure_token(cfg, token_path)
        return board(saxo.accounts(cfg, token), saxo.balances(cfg, token),
                     saxo.positions(cfg, token), saxo.open_orders(cfg, token))

    def snapshot(self, force: bool = False) -> dict:
        with self._lock:
            if not force and self._body is not None and time.monotonic() - self._at <= self.ttl:
                return self._body
            try:
                self._body = (self.reader or self._read)()
            except saxo.SaxoError as exc:
                self._body = unavailable(exc)
            except OSError as exc:
                self._body = unavailable(type(exc).__name__)
            except ValueError as exc:
                self._body = unavailable(type(exc).__name__)
            except Exception as exc:  # a broker or disk hiccup must not take the desk down
                self._body = unavailable(type(exc).__name__)
            self._at = time.monotonic()
            return self._body


def _cfg(root: Path, config: str) -> saxo.AppConfig:
    return saxo.AppConfig.load(root / config)


def search(root: Path | str, config: str, token: str, keywords: str | None,
           asset_types=None, top: int = 12) -> dict:
    """Read-only instrument discovery for the desk; failures are reported, not raised."""
    try:
        cfg_path, token_path = Path(root) / config, Path(root) / token
        if not cfg_path.exists() or not token_path.exists():
            return {'available': False, 'reason': '未配置 Saxo SIM 凭据'}
        cfg = _cfg(Path(root), config)
        tok = saxo.ensure_token(cfg, token_path)
        rows = saxo.instrument_search(cfg, tok, keywords, asset_types, top=top)
    except saxo.SaxoError as exc:
        return {'available': False, 'reason': _reason(exc)}
    except (OSError, ValueError) as exc:
        return {'available': False, 'reason': type(exc).__name__}
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        out.append({'uic': row.get('Uic') if isinstance(row.get('Uic'), int) else None,
                    'asset': _label(row.get('AssetType')),
                    'symbol': _label(row.get('Symbol')),
                    'description': _label(row.get('Description')),
                    'exchange': _label(row.get('ExchangeId')),
                    'currency': _label(row.get('CurrencyCode'))})
    return {'available': True, 'count': len(out), 'instruments': out}


def details(root: Path | str, config: str, token: str, uic: int, asset: str) -> dict:
    """Read-only contract specification for one instrument."""
    try:
        cfg_path, token_path = Path(root) / config, Path(root) / token
        if not cfg_path.exists() or not token_path.exists():
            return {'available': False, 'reason': '未配置 Saxo SIM 凭据'}
        cfg = _cfg(Path(root), config)
        tok = saxo.ensure_token(cfg, token_path)
        raw = saxo.instrument_details(cfg, tok, uic, asset)
    except saxo.SaxoError as exc:
        return {'available': False, 'reason': _reason(exc)}
    except (OSError, ValueError) as exc:
        return {'available': False, 'reason': type(exc).__name__}
    keep = ('Uic', 'AssetType', 'Symbol', 'Description', 'ExchangeId', 'CurrencyCode',
            'ContractSize', 'LotSize', 'TickSize', 'TickSizeType', 'MinimumTradeSize',
            'AmountDecimals', 'PriceDecimals', 'IsTradable', 'TradingStatus')
    return {'available': True,
            'details': {k: raw[k] for k in keep if isinstance(raw.get(k), (str, int, float, bool))}}
