"""Стратегия v2: три условия + фильтр тренда. Синтетические сценарии."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot.config import Config
from walt_bot.market import Candle, MarketSnapshot
from walt_bot.strategy import atr, ema, evaluate


def cfg(**kw) -> Config:
    c = Config()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def snap(prices: list[float], oi_pct: float, funding: float, level_price: float) -> MarketSnapshot:
    cs = [Candle(i * 3_600_000, p, p * 1.003, p * 0.997, p, 1.0, True) for i, p in enumerate(prices)]
    return MarketSnapshot(
        symbol="BTCUSDT", price=prices[-1], last_close=prices[-1],
        prev_close=prices[-2], open_interest=1e5, oi_change_pct=oi_pct,
        funding_pct=funding, high_24h=max(prices[-24:]) * 1.01,
        low_24h=min(prices[-24:]) * 0.99, candles=cs,
    )


DOWN = [120 - i * 0.2 for i in range(300)]
UP = [100 + i * 0.2 for i in range(300)]


def test_short_all_conditions():
    s = snap(DOWN, 0.9, 0.005, level_price=DOWN[-1] + 5)
    sig = evaluate(s, cfg(), level=DOWN[-1] + 5)
    assert sig.side == "short" and sig.ready


def test_short_blocked_by_oi():
    s = snap(DOWN, -0.2, 0.005, level_price=DOWN[-1] + 5)
    sig = evaluate(s, cfg(), level=DOWN[-1] + 5)
    assert not sig.ready


def test_long_all_conditions():
    s = snap(UP, 0.9, 0.005, level_price=UP[-1] - 5)
    sig = evaluate(s, cfg(), level=UP[-1] - 5)
    assert sig.side == "long" and sig.ready


def test_long_blocked_by_trend():
    s = snap(DOWN, 0.9, 0.005, level_price=DOWN[-1] - 5)
    sig = evaluate(s, cfg(), level=DOWN[-1] - 5)
    assert not sig.ready
    assert any(c.name == "тренд вверх" and not c.ok for c in sig.conditions)


def test_funding_blocks_long():
    s = snap(UP, 0.9, 0.02, level_price=UP[-1] - 5)
    sig = evaluate(s, cfg(), level=UP[-1] - 5)
    assert not sig.ready


def test_oi_threshold_is_05_percent():
    s = snap(UP, 0.4, 0.005, level_price=UP[-1] - 5)
    assert not evaluate(s, cfg(), level=UP[-1] - 5).ready
    s2 = snap(UP, 0.6, 0.005, level_price=UP[-1] - 5)
    assert evaluate(s2, cfg(), level=UP[-1] - 5).ready


def test_ema_needs_enough_data():
    assert ema([1.0] * 50, 200) is None
    assert ema([float(x) for x in range(300)], 200) is not None


def test_atr_positive():
    s = snap(UP, 0.5, 0.0, UP[-1])
    a = atr(s)
    assert a is not None and a > 0


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except AssertionError as e:
                failed += 1
                print("FAIL", name, e)
    raise SystemExit(1 if failed else 0)