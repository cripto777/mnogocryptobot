"""Рыночные данные: свечи 1h, открытый интерес, фандинг.

Публичные эндпоинты биржи — без ключей. Источник тот же, что смотрит трейдер,
поэтому сигналы совпадают с тем, что видно на графике.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

import httpx

BINANCE = "https://fapi.binance.com"
BYBIT = "https://api.bybit.com"
HOUR_MS = 3_600_000


@dataclass
class Candle:
    open_time: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    closed: bool


@dataclass
class MarketSnapshot:
    symbol: str
    price: float
    last_close: float          # close последней ЗАКРЫТОЙ свечи
    prev_close: float
    open_interest: float
    oi_change_pct: float       # % за последний час
    funding_pct: float         # % за 8ч
    high_24h: float
    low_24h: float
    candles: list[Candle]


class Market:
    def __init__(self, exchange: str = "binance", timeout: float = 15.0):
        self.exchange = exchange
        self._c = httpx.AsyncClient(timeout=timeout)

    async def close(self):
        await self._c.aclose()

    # ---------- свечи ----------
    async def candles(self, symbol: str, interval: str = "1h", limit: int = 60) -> list[Candle]:
        if self.exchange == "bybit":
            r = await self._c.get(
                f"{BYBIT}/v5/market/kline",
                params={"category": "linear", "symbol": symbol, "interval": {"1h": "60", "4h": "240"}.get(interval, "60"), "limit": limit},
            )
            r.raise_for_status()
            data = r.json()["result"]
            rows = list(reversed(data["list"]))  # newest first -> oldest first
            # Bybit отдаёт и текущую незакрытую свечу; с ней нельзя: стратегия
            # требует close ЗАКРЫТОЙ свечи
            now_ms = int(data.get("time") or 0) or int(time.time() * 1000)
            step = {"1h": HOUR_MS, "4h": 4 * HOUR_MS}.get(interval, HOUR_MS)
            out = []
            for row in rows:
                open_time = int(row[0])
                out.append(Candle(
                    open_time=open_time, open=float(row[1]), high=float(row[2]),
                    low=float(row[3]), close=float(row[4]), volume=float(row[5]),
                    closed=(open_time + step) <= now_ms,
                ))
            return out

        r = await self._c.get(f"{BINANCE}/fapi/v1/klines", params={"symbol": symbol, "interval": interval, "limit": limit})
        r.raise_for_status()
        rows = r.json()
        now_ms = await self._server_time()
        out = []
        for row in rows:
            open_time = int(row[0])
            out.append(Candle(
                open_time=open_time, open=float(row[1]), high=float(row[2]),
                low=float(row[3]), close=float(row[4]), volume=float(row[5]),
                # свеча закрыта, если её конец уже в прошлом
                closed=(open_time + 3_600_000) <= now_ms,
            ))
        return out

    async def _server_time(self) -> int:
        r = await self._c.get(f"{BINANCE}/fapi/v1/time")
        r.raise_for_status()
        return int(r.json()["serverTime"])

    # ---------- открытый интерес ----------
    async def open_interest(self, symbol: str) -> float:
        if self.exchange == "bybit":
            r = await self._c.get(f"{BYBIT}/v5/market/open-interest",
                                  params={"category": "linear", "symbol": symbol, "intervalTime": "1h", "limit": 2})
            r.raise_for_status()
            rows = r.json()["result"]["list"]
            return float(rows[0]["openInterest"])
        r = await self._c.get(f"{BINANCE}/fapi/v1/openInterest", params={"symbol": symbol})
        r.raise_for_status()
        return float(r.json()["openInterest"])

    async def oi_change_pct(self, symbol: str) -> tuple[float, float]:
        """(текущий OI, изменение % за час) по истории.

        Сравниваем два последних ЗАКРЫТЫХ часовых бакета — так же, как в бэктесте
        (OI(t) / OI(t-1ч)). Текущий незакрытый час не берём: он растягивает «час»
        до двух и незаметно ослабляет фильтр 0.5% примерно вдвое.
        """
        if self.exchange == "bybit":
            r = await self._c.get(f"{BYBIT}/v5/market/open-interest",
                                  params={"category": "linear", "symbol": symbol,
                                          "intervalTime": "1h", "limit": 4})
            r.raise_for_status()
            data = r.json()["result"]
            now_ms = int(data.get("time") or 0) or int(time.time() * 1000)
            pairs = sorted((int(row["timestamp"]), float(row["openInterest"]))
                           for row in data["list"])
            return _delta(pairs, now_ms)

        r = await self._c.get(f"{BINANCE}/futures/data/openInterestHist",
                              params={"symbol": symbol, "period": "1h", "limit": 4})
        r.raise_for_status()
        rows = r.json()
        pairs = sorted((int(x["timestamp"]), float(x["sumOpenInterest"])) for x in rows)
        return _delta(pairs, await self._server_time())

    # ---------- фандинг ----------
    async def funding_pct(self, symbol: str) -> float:
        if self.exchange == "bybit":
            r = await self._c.get(f"{BYBIT}/v5/market/tickers", params={"category": "linear", "symbol": symbol})
            r.raise_for_status()
            return float(r.json()["result"]["list"][0]["fundingRate"]) * 100
        r = await self._c.get(f"{BINANCE}/fapi/v1/premiumIndex", params={"symbol": symbol})
        r.raise_for_status()
        return float(r.json()["lastFundingRate"]) * 100

    # ---------- всё сразу ----------
    async def snapshot(self, symbol: str, interval: str = "1h") -> MarketSnapshot:
        candles, oi_res, funding = await asyncio.gather(
            self.candles(symbol, interval, 300),
            self.oi_change_pct(symbol),
            self.funding_pct(symbol),
        )
        closed = [c for c in candles if c.closed] or candles
        last = closed[-1]
        prev = closed[-2] if len(closed) > 1 else last
        oi_now, oi_pct = oi_res
        window = closed[-24:] if len(closed) >= 24 else closed
        return MarketSnapshot(
            symbol=symbol,
            price=last.close,
            last_close=last.close,
            prev_close=prev.close,
            open_interest=oi_now,
            oi_change_pct=oi_pct,
            funding_pct=funding,
            high_24h=max(c.high for c in window),
            low_24h=min(c.low for c in window),
            candles=closed,
        )


def _delta(pairs: list[tuple[int, float]], now_ms: int) -> tuple[float, float]:
    """Изменение OI за последний закрытый час по парам (timestamp, OI)."""
    complete = [p for p in pairs if p[0] + HOUR_MS <= now_ms]
    if len(complete) < 2:
        # истории меньше двух закрытых часов — берём что есть, но не выдумываем
        complete = pairs[-2:]
    if not complete:
        return 0.0, 0.0
    cur = complete[-1][1]
    if len(complete) < 2 or complete[-2][1] <= 0:
        return cur, 0.0
    return cur, (cur / complete[-2][1] - 1) * 100
