"""Адаптер между стратегией и инструментами Walt.

MCP Walt (`net.wallettg/walt`) устроен так: любое изменение — два вызова.
Сначала `perps_prepare_*` — превью с риск-проверками, оно ничего не меняет и
возвращает `confirmationToken` (~90 c) и `summary`. Потом
`perps_execute_operation` с этим токеном и summary.

Инструменты ищем по известным именам, а если Walt их переименует — по
подстрокам. Контракт (`contractId`) берём из `perps_list_contracts` по
base_asset: у Walt это числовой id, а не тикер биржи.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .config import Config
from .mcp_client import MCPError, WaltMCP
from .risk import Plan

log = logging.getLogger(__name__)

# Имена, которые Walt отдаёт сейчас (walt.io/docs/mcp).
KNOWN = {
    "balance": "balance_get",
    "positions": "perps_list_positions",
    "contracts": "perps_list_contracts",
    "price": "perps_latest_rate",
    "open": "perps_prepare_order_place",
    "close": "perps_prepare_position_close",
    "auto_close": "perps_prepare_auto_close_set",
    "execute": "perps_execute_operation",
}

# Запасной поиск по подстрокам, если имя изменилось.
FALLBACK = {
    "balance": (("balance",), ("equity",)),
    "positions": (("position",),),
    "contracts": (("contract",),),
    "price": (("rate",), ("price",)),
    "open": (("prepare", "order"), ("order", "place")),
    "close": (("prepare", "close"), ("close", "position")),
    "auto_close": (("auto", "close"),),
    "execute": (("execute", "operation"),),
}

QUOTE_SUFFIXES = ("USDT", "USDC", "USD", "PERP")


@dataclass
class Position:
    symbol: str
    side: str
    size: float
    entry: float
    pnl: float | None = None


def base_asset(symbol: str) -> str:
    """'ZECUSDT' -> 'ZEC'. У Walt контракты ищутся по base_asset."""
    sym = (symbol or "").upper().replace("-", "").replace("/", "")
    for suffix in QUOTE_SUFFIXES:
        if sym.endswith(suffix) and len(sym) > len(suffix):
            return sym[: -len(suffix)]
    return sym


class Broker:
    def __init__(self, mcp: WaltMCP, cfg: Config):
        self.mcp = mcp
        self.cfg = cfg
        self._contracts: dict[str, Any] | None = None

    # ---------- разведка ----------
    def name(self, key: str) -> str | None:
        if self.mcp.find_exact(KNOWN[key]):
            return KNOWN[key]
        for needles in FALLBACK[key]:
            found = self.mcp.find(*needles)
            if found:
                return found
        return None

    def names(self) -> dict[str, str | None]:
        return {key: self.name(key) for key in KNOWN}

    def _tool_schema(self, name: str | None) -> dict:
        for t in self.mcp.tools:
            if t["name"] == name:
                return t.get("schema") or {}
        return {}

    # ---------- контракты ----------
    async def contracts(self) -> dict[str, Any]:
        """base_asset (в верхнем регистре) -> contractId. Кэшируется на процесс."""
        if self._contracts is not None:
            return self._contracts
        name = self.name("contracts")
        if not name:
            raise MCPError("Walt не отдал perps_list_contracts — смотри /tools")
        data = await self.mcp.call(name, {})
        out: dict[str, Any] = {}
        for row in _as_list(data):
            if not isinstance(row, dict):
                continue
            cid = _pick(row, "contract_id", "contractId", "id")
            if cid is None:
                continue
            key = str(_pick(row, "base_asset", "baseAsset", "base") or "").upper()
            if not key:
                key = base_asset(str(_pick(row, "contract_name", "contractName", "symbol") or ""))
            if key:
                out[key] = cid
        self._contracts = out
        log.info("Walt: контрактов %d (%s)", len(out), ", ".join(sorted(out)[:12]))
        return out

    async def contract_id(self, symbol: str) -> Any:
        key = base_asset(symbol)
        ids = await self.contracts()
        if key in ids:
            return ids[key]
        raise MCPError(
            f"у Walt нет контракта {key} (есть: {', '.join(sorted(ids))[:300]}) — "
            "пару нужно убрать из MARKET_SYMBOLS или открыть её в Walt"
        )

    # ---------- чтение ----------
    async def balance(self) -> dict:
        name = self.name("balance")
        if not name:
            return {"error": "инструмент баланса не найден — смотри /tools"}
        return await self.mcp.call(name, {})

    async def price(self, symbol: str) -> Any:
        name = self.name("price")
        if not name:
            raise MCPError("Walt не отдал perps_latest_rate — смотри /tools")
        return await self.mcp.call(name, {"contractId": await self.contract_id(symbol)})

    async def positions(self) -> list[Position]:
        name = self.name("positions")
        if not name:
            return []
        data = await self.mcp.call(name, {})
        return _parse_positions(data, self.cfg.symbol)

    # ---------- торговля ----------
    async def open(self, plan: Plan, symbol: str | None = None) -> dict:
        """Готовит и исполняет открытие. Токен превью живёт ~90 c, поэтому сразу."""
        prep = self.name("open")
        execute = self.name("execute")
        if not prep or not execute:
            raise MCPError(
                f"Walt не отдал инструменты открытия/исполнения — смотри /tools"
            )
        contract = await self.contract_id(symbol or self.cfg.symbol)
        args = {
            "contractId": contract,
            "side": self._side_value(prep, plan.side),
            "type": "market",
            # для маркет-ордера это reference price (слиппедж), а не лимит
            "price": _dec(plan.entry),
            # amount у Walt — маржа в USDT, не размер позиции
            "amount": _dec(plan.margin),
            "leverage": int(round(plan.leverage)),
            "autoClose": {
                "takeProfit": {"action": "set", "priceQuote": _dec(plan.take)},
                "stopLoss": {"action": "set", "priceQuote": _dec(plan.stop)},
            },
        }
        prepared = await self.mcp.call(prep, args)
        token = _pick(prepared, "confirmationToken", "confirmation_token", "token")
        if not token:
            raise MCPError(f"Walt не выдал confirmationToken: {str(prepared)[:300]}")
        summary = _pick(prepared, "summary") or (
            f"Open {plan.side.upper()} {symbol or self.cfg.symbol} at market: "
            f"margin {plan.margin:.0f} USDT, leverage {plan.leverage:g}x, "
            f"reference price {plan.entry:,.2f}"
        )
        return await self.mcp.call(execute, {"confirmationToken": token, "summary": summary})

    async def close(self, symbol: str | None = None, side: str | None = None) -> dict:
        prep = self.name("close")
        execute = self.name("execute")
        if not prep or not execute:
            raise MCPError("Walt не отдал инструмент закрытия — смотри /tools")
        prepared = await self.mcp.call(prep, {"contractId": await self.contract_id(symbol or self.cfg.symbol)})
        token = _pick(prepared, "confirmationToken", "confirmation_token", "token")
        if not token:
            raise MCPError(f"Walt не выдал confirmationToken: {str(prepared)[:300]}")
        summary = _pick(prepared, "summary") or f"Close {symbol or self.cfg.symbol} position"
        return await self.mcp.call(execute, {"confirmationToken": token, "summary": summary})

    # ---------- мелочи ----------
    def _side_value(self, tool: str, side: str) -> str:
        """Значение side из схемы инструмента: у Walt это buy/sell, но не факт."""
        schema = self._tool_schema(tool)
        props = (schema.get("properties") or {}) if isinstance(schema, dict) else {}
        enum = (props.get("side") or {}).get("enum") or []
        if enum:
            wanted = ("buy", "long", "b") if side == "long" else ("sell", "short", "s")
            for option in enum:
                if str(option).lower() in wanted:
                    return option
            return enum[0]
        return "buy" if side == "long" else "sell"


def _dec(value: float, digits: int = 8) -> str:
    """Walt ждёт числа строками (decimal string)."""
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return text or "0"


def _as_list(data: Any) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("contracts", "positions", "items", "list", "data", "result"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def _pick(row: dict, *names: str) -> Any:
    for name in names:
        if row.get(name) not in (None, ""):
            return row[name]
    return None


def _parse_positions(data: Any, symbol: str) -> list[Position]:
    """Терпимый разбор: Walt может вернуть список в разных полях."""
    out: list[Position] = []
    for row in _as_list(data):
        if not isinstance(row, dict):
            continue
        sym = str(_pick(row, "symbol", "asset", "contract_name", "contractName") or symbol)
        size = _pick(row, "size", "quantity", "amount", "positionSize")
        try:
            size = float(size or 0)
        except (TypeError, ValueError):
            continue
        if size == 0:
            continue
        side = str(_pick(row, "side", "direction") or "").lower()
        side = "long" if side in {"buy", "long", "b"} else "short" if side in {"sell", "short", "s"} else side
        try:
            entry = float(_pick(row, "entryPrice", "entry", "entry_price", "avgPrice") or 0)
        except (TypeError, ValueError):
            entry = 0.0
        pnl = _pick(row, "unrealizedPnl", "pnl", "unrealisedPnl", "unrealized_pnl")
        try:
            pnl = float(pnl) if pnl is not None else None
        except (TypeError, ValueError):
            pnl = None
        out.append(Position(symbol=sym, side=side, size=size, entry=entry, pnl=pnl))
    return out
