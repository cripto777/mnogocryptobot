"""Проверка бумажного журнала на синтетических свечах."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot.config import Config
from walt_bot.market import Candle
from walt_bot.paper import PaperLedger
from walt_bot.risk import build_plan


def cfg(**kw) -> Config:
    c = Config()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def candle(ot_ms: int, o, h, l, c) -> Candle:
    return Candle(open_time=ot_ms, open=o, high=h, low=l, close=c, volume=1.0, closed=True)


def fresh_ledger() -> PaperLedger:
    return PaperLedger(Path(tempfile.mkdtemp()) / "paper.jsonl")


def test_long_take_hit():
    led = fresh_ledger()
    p = build_plan("long", 50_000, cfg(stop_pct=2.0))   # стоп 49 000, тейк 51 800
    rec = led.open(p, "BTCUSDT")
    led._append({"event": "sync", "id": rec["id"], "from_ts": 0})
    closed = led.update([candle(0, 50_000, 52_300, 49_900, 52_100)])
    assert closed == [rec["id"]]
    t = led.trades()[0]
    assert t["reason"] == "тейк"
    assert t["pnl"] > 0


def test_long_stop_hit():
    led = fresh_ledger()
    p = build_plan("long", 50_000, cfg(stop_pct=2.0))
    rec = led.open(p, "BTCUSDT")
    led._append({"event": "sync", "id": rec["id"], "from_ts": 0})
    led.update([candle(0, 50_000, 50_100, 48_900, 49_000)])
    t = led.trades()[0]
    assert t["reason"] == "стоп"
    assert t["pnl"] < 0
    # риск не превышает четверть маржи
    assert abs(t["pnl"]) <= p.margin * 0.25 + 1e-6


def test_both_levels_in_one_candle_counts_as_stop():
    led = fresh_ledger()
    p = build_plan("long", 50_000, cfg(stop_pct=2.0))
    rec = led.open(p, "BTCUSDT")
    led._append({"event": "sync", "id": rec["id"], "from_ts": 0})
    led.update([candle(0, 50_000, 52_500, 48_500, 51_500)])
    t = led.trades()[0]
    assert t["reason"].startswith("стоп")
    assert t["pnl"] < 0


def test_waiting_candle_does_not_close():
    led = fresh_ledger()
    p = build_plan("long", 50_000, cfg(stop_pct=2.0))
    rec = led.open(p, "BTCUSDT")
    led._append({"event": "sync", "id": rec["id"], "from_ts": 0})
    closed = led.update([candle(0, 50_000, 50_500, 49_800, 50_200)])
    assert closed == []
    assert led.trades()[0]["status"] == "open"


def test_candles_before_entry_ignored():
    led = fresh_ledger()
    p = build_plan("long", 50_000, cfg(stop_pct=2.0))
    led.open(p, "BTCUSDT")   # from_ts = следующий час от сейчас
    # свеча из прошлого, где стоп был бы пробит
    closed = led.update([candle(0, 50_000, 50_100, 10_000, 49_000)])
    assert closed == []


def test_free_text_not_broken_by_sync_events():
    led = fresh_ledger()
    p = build_plan("short", 50_000, cfg(stop_pct=2.0))
    rec = led.open(p, "BTCUSDT")
    led._append({"event": "sync", "id": rec["id"], "from_ts": 0})
    led._append({"event": "sync", "id": rec["id"], "from_ts": 3600000})
    assert len(led.trades()) == 1
    assert led.trades()[0]["from_ts"] == 3600000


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