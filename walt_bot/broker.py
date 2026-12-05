"""Адаптер между стратегией и инструментами Walt.

Имена инструментов у Walt не опубликованы, поэтому ищем по смыслу. Если ничего
не нашлось — не выдумываем вызов, а честно говорим: покажем список в /tools.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import Config
from .mcp_client import MCPError, WaltMCP
from .risk import Plan

log = logging.getLogger(__name__)


@dataclass
class Position:
    symbol: str
    side: str
    size: float
    entry: float
    pnl: float | None = None


class Broker:
    def __init__(self, mcp: WaltMCP, cfg: Config):
        self.mcp = mcp
        self.cfg = cfg

    # ---------- разведка ----------
    def names(self) -> dict[str, str | None]:
        n = {
            "balance": self.mcp.find("balance") or self.mcp.find("equity"),
            "positions": self.mcp.find("position"),
            "open": (self.mcp.find("open", "position")
                     or self.mcp.find("place", "order")
                     or self.mcp.find("create", "order")),
            "close": (self.mcp.find("close", "position")
                      or self.mcp.find("close", "order")),
            "price": self.mcp.find("price") or self.mcp.find("ticker"),
        }
        return n

    # ---------- чтение ----------
    async def balance(self) -> dict:
        name = self.names().get("balance")
        if not name:
            return {"error": "инструмент баланса не найден — смотри /tools"}
        return await self.mcp.call(name, self._with_account({}))

    async def positions(self) -> list[Position]:
        name = self.names().get("positions")
        if not name:
            return []
        data = await self.mcp.call(name, self._with_account({}))
        return _parse_positions(data, self.cfg.symbol)

    # ---------- торговля ----------
    async def open(self, plan: Plan) -> dict:
        name = self.names().get("open")
        if not name:
            raise MCPError("инструмент открытия позиции не найден — смотри /tools")

        args = self._with_account({
            "symbol": self.cfg.symbol,
            "side": "buy" if plan.side == "long" else "sell",
            "type": "market",
            "quantity": _qty(plan.notional, plan.entry),
            "notional": round(plan.notional, 2),
            "leverage": plan.leverage,
            "stopLoss": round(plan.stop, 2),
            "takeProfit": round(plan.take, 2),
        })
        # Пробуем поочерёдно варианты стопа/тейка: API у всех разное
        return await self.mcp.call(name, args)

    async def close(self, symbol: str | None = None, side: str | None = None) -> dict:
        name = self.names().get("close")
        if not name:
            raise MCPError("инструмент закрытия не найден — смотри /tools")
        args = self._with_account({"symbol": symbol or self.cfg.symbol})
        if side:
            args["side"] = side
        return await self.mcp.call(name, args)

    def _with_account(self, args: dict) -> dict:
        if self.cfg.account_id:
            args.setdefault("accountId", self.cfg.account_id)
        return args


def _qty(notional: float, price: float) -> float:
    if price <= 0:
        return 0.0
    return round(notional / price, 6)


def _parse_positions(data, symbol: str) -> list[Position]:
    """Терпимый разбор: Walt может вернуть список в разных полях."""
    if isinstance(data, dict):
        for key in ("positions", "data", "result", "items", "list"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    out: list[Position] = []
    if not isinstance(data, list):
        return out
    for row in data:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or row.get("asset") or symbol)
        size = row.get("size") or row.get("quantity") or row.get("amount") or 0
        try:
            size = float(size)
        except (TypeError, ValueError):
            continue
        if size == 0:
            continue
        side = str(row.get("side") or row.get("direction") or "").lower()
        side = "long" if side in {"buy", "long", "b"} else "short" if side in {"sell", "short", "s"} else side
        try:
            entry = float(row.get("entryPrice") or row.get("entry") or 0)
        except (TypeError, ValueError):
            entry = 0.0
        pnl = row.get("unrealizedPnl") or row.get("pnl") or row.get("unrealisedPnl")
        try:
            pnl = float(pnl) if pnl is not None else None
        except (TypeError, ValueError):
            pnl = None
        out.append(Position(symbol=sym, side=side, size=size, entry=entry, pnl=pnl))
    return out
