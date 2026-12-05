"""Проверка правил геометрии. Запуск: python -m pytest -q  (или python tests/test_rules.py)"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot.config import Config
from walt_bot.risk import build_plan


def cfg(**kw) -> Config:
    c = Config()
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def test_stop_never_below_min():
    p = build_plan("long", 50_000, cfg(stop_pct=0.5))
    assert not p.valid
    assert any("ближе минимума" in x for x in p.problems)
    assert p.stop_pct >= 1.0


def test_rr_at_least_min():
    p = build_plan("long", 50_000, cfg(stop_pct=2.0, rr_min=1.8))
    assert p.rr >= 1.8 - 1e-9


def test_risk_not_above_quarter_margin():
    p = build_plan("long", 50_000, cfg(stop_pct=4.0, margin_usdt=100))
    assert p.risk_usdt <= 100 * 0.25 + 1e-6


def test_leverage_capped_by_stop():
    p = build_plan("long", 50_000, cfg(stop_pct=5.0))
    assert p.leverage <= 25 / 5.0 + 1e-6


def test_leverage_hard_cap():
    p = build_plan("long", 50_000, cfg(stop_pct=1.0, leverage_hard_cap=10))
    assert p.leverage <= 10 + 1e-6


def test_short_geometry_mirrors():
    p = build_plan("short", 50_000, cfg(stop_pct=2.0))
    assert p.stop > p.entry > p.take


def test_notional_cap():
    p = build_plan("long", 50_000, cfg(stop_pct=1.0, margin_usdt=1000, max_notional_usdt=500))
    assert p.notional <= 500 + 1e-6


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
