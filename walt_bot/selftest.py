"""Прогон стратегии на живых данных — без бота и без ордеров.

python -m walt_bot.selftest

Заодно проверяет, что с этого хоста вообще доступна биржа: Binance отдаёт 451
с российских IP, Bybit — 403 с американских. Ошибка печатается по-человечески,
потому что на хостинге это первое, что нужно увидеть.
"""
from __future__ import annotations

import asyncio

import httpx

from .config import CFG
from .market import Market
from .risk import build_plan
from .strategy import evaluate


async def main():
    print(f"источник данных: {CFG.exchange}  пара: {CFG.symbol}  ТФ: {CFG.timeframe}")
    for p in CFG.warn():
        print("  ! ", p)

    market = Market(CFG.exchange)
    try:
        try:
            snap = await market.snapshot(CFG.symbol, CFG.timeframe)
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            other = "bybit" if CFG.exchange == "binance" else "binance"
            print(f"\n✖ биржа {CFG.exchange} отказала: HTTP {code}")
            if code in (403, 451):
                print(f"  похоже на блокировку по IP/стране — попробуй MARKET_EXCHANGE={other}")
            print(f"  ответ: {e.response.text[:200]}")
            return
        except Exception as e:
            print(f"\n✖ рынок недоступен: {type(e).__name__}: {e}")
            return

        print(f"\nцена {snap.price:,.2f}  закрытие 1h {snap.last_close:,.2f}")
        print(f"OI {snap.open_interest:,.0f}  ({snap.oi_change_pct:+.2f}% / 1ч)")
        print(f"фандинг {snap.funding_pct:+.4f}% / 8ч")
        print(f"24ч {snap.low_24h:,.0f} — {snap.high_24h:,.0f}")

        sig = evaluate(snap, CFG, CFG.level or None)
        print("\n" + sig.report())

        if sig.ready:
            ranges = [c.high - c.low for c in snap.candles[-14:]]
            atr = sum(ranges) / len(ranges) if ranges else None
            plan = build_plan(sig.side, snap.price, CFG, atr)
            print("\n" + plan.text())
        else:
            print("\nсделки нет — условия не сошлись")
    finally:
        await market.close()


if __name__ == "__main__":
    asyncio.run(main())
