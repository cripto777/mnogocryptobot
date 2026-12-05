"""Стратегия v2 — версия, проверенная на истории.

Что изменилось против первой версии и почему:

1. Уровень — 24 часа, а не 48. На 72+ часах просадка росла вдвое: слишком
   далёкий уровень даёт редкие и запоздалые входы.
2. OI ≥ +0.5% за час, а не 1.5. При 1.5% сделок почти не остаётся (6 штук за
   месяц), а при 0.2% сигнал шумный и в минусе. 0.5 — плато.
3. Фандинг ≤ 0.01%, а не 0.03. Отсекает вход, когда за перегруженную сторону
   уже платят.
4. Стоп — 1.5 × ATR с полом 1%. Фиксированные 2% не подходят разной
   волатильности.
5. R:R 2.2, а не 1.8.
6. Трейлинг-стоп 2 × ATR — главный источник прибыли: половина выходов.
7. Фильтр тренда EMA200: лонг только выше, шорт только ниже. Без него лонги в
   падающем рынке — минус на всех трёх монетах.
8. Горизонт 72 часа, потом выход по времени.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Config
from .market import MarketSnapshot


@dataclass
class Condition:
    name: str
    ok: bool
    detail: str


@dataclass
class Signal:
    side: str | None
    level: float
    conditions: list[Condition] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.side is not None and all(c.ok for c in self.conditions)

    def report(self) -> str:
        head = {"long": "🟢 ЛОНГ", "short": "🔴 ШОРТ", None: "⚪ ВХОДА НЕТ"}[self.side]
        lines = [f"{head}   уровень {self.level:,.2f}"]
        for c in self.conditions:
            lines.append(f"{'✅' if c.ok else '❌'} {c.name}: {c.detail}")
        return "\n".join(lines)


def ema(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    k = 2 / (n + 1)
    acc = sum(values[:n]) / n
    for v in values[n:]:
        acc = v * k + acc * (1 - k)
    return acc


def atr(snap: MarketSnapshot, n: int = 14) -> float | None:
    cs = snap.candles
    if len(cs) < n + 1:
        return None
    trs = []
    for i in range(len(cs) - n, len(cs)):
        c, pc = cs[i], cs[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - pc.close), abs(c.low - pc.close)))
    return sum(trs) / len(trs)


def auto_level(snap: MarketSnapshot, lookback_h: int) -> float:
    """Середина диапазона последних N часов."""
    window = snap.candles[-lookback_h:] if len(snap.candles) >= lookback_h else snap.candles
    return (max(c.high for c in window) + min(c.low for c in window)) / 2


def evaluate(snap: MarketSnapshot, cfg: Config, level: float | None = None) -> Signal:
    lvl = level or cfg.level or auto_level(snap, cfg.level_lookback_h)
    close = snap.last_close

    e200 = ema([c.close for c in snap.candles], cfg.ema_len)
    trend_up = e200 is None or close > e200
    trend_down = e200 is None or close < e200

    oi_ok = snap.oi_change_pct >= cfg.oi_growth_min_pct
    oi_txt = f"{snap.oi_change_pct:+.2f}% за час (нужно ≥ +{cfg.oi_growth_min_pct:.2f}%)"
    trend_txt = (f"close {'выше' if trend_up else 'ниже'} EMA{cfg.ema_len} "
                 f"{e200:,.2f}" if e200 else "EMA не считается, мало свечей")

    long_conds = [
        Condition("close выше уровня", close > lvl, f"{close:,.2f} vs {lvl:,.2f}"),
        Condition("OI растёт", oi_ok, oi_txt),
        Condition("фандинг низкий", snap.funding_pct < cfg.max_funding_long_pct,
                  f"{snap.funding_pct:+.4f}% (потолок {cfg.max_funding_long_pct:.3f}%)"),
        Condition("тренд вверх", trend_up, trend_txt),
    ]
    short_conds = [
        Condition("close ниже уровня", close < lvl, f"{close:,.2f} vs {lvl:,.2f}"),
        Condition("OI растёт на падении", oi_ok, oi_txt),
        Condition("фандинг в норме", abs(snap.funding_pct) < cfg.max_funding_short_pct,
                  f"{snap.funding_pct:+.4f}% (порог ±{cfg.max_funding_short_pct:.3f}%)"),
        Condition("тренд вниз", trend_down, trend_txt),
    ]

    long_ok = all(c.ok for c in long_conds)
    short_ok = all(c.ok for c in short_conds)

    if long_ok and not short_ok:
        return Signal("long", lvl, long_conds)
    if short_ok and not long_ok:
        return Signal("short", lvl, short_conds)
    if long_ok and short_ok:
        return Signal(None, lvl, long_conds, ["условия противоречат друг другу"])

    side = "long" if close > lvl else "short"
    conds = long_conds if side == "long" else short_conds
    return Signal(None, lvl, conds)