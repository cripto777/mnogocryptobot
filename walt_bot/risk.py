"""Геометрия сделки. Здесь всё, что защищает депозит.

Правила из стратегии проверяются ДО ордера: если хоть одно нарушено, сделка не
создаётся, а не «создаётся с пометкой». Это единственный способ гарантировать, что
бот не обходит правила.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import Config


@dataclass
class Plan:
    side: str
    entry: float
    stop: float
    take: float
    stop_pct: float
    tp_pct: float
    rr: float
    leverage: float
    margin: float
    notional: float
    risk_usdt: float
    valid: bool
    problems: list[str]

    def text(self) -> str:
        mark = "✅" if self.valid else "⛔"
        lines = [
            f"{mark} {self.side.upper()}  вход {self.entry:,.2f}",
            f"стоп {self.stop:,.2f} ({self.stop_pct:.2f}%)  тейк {self.take:,.2f} ({self.tp_pct:.2f}%)",
            f"R:R {self.rr:.2f}   плечо {self.leverage:g}x   маржа {self.margin:.0f} USDT",
            f"позиция {self.notional:,.0f} USDT   риск {self.risk_usdt:.2f} USDT",
        ]
        if self.problems:
            lines.append("— " + "; ".join(self.problems))
        return "\n".join(lines)


def build_plan(side: str, entry: float, cfg: Config, atr: float | None = None) -> Plan:
    """Считает сделку. Стоп — от волатильности, но не ближе минимума.

    atr: если передан (средний ход за час), стоп ставится за 1.5 ATR, чтобы шум
    не выбивал. Иначе — ровно STOP_PCT.
    """
    problems: list[str] = []

    stop_pct = cfg.stop_pct
    if atr and entry > 0 and cfg.stop_atr_mult > 0:
        atr_pct = atr / entry * 100
        stop_pct = max(cfg.stop_pct_min, round(atr_pct * cfg.stop_atr_mult, 2))

    if stop_pct < cfg.stop_pct_min:
        problems.append(f"стоп {stop_pct:.2f}% ближе минимума {cfg.stop_pct_min}%")
        stop_pct = cfg.stop_pct_min

    # тейк из R:R
    tp_pct = stop_pct * cfg.rr_min

    # плечо: ограничено и стратегией, и жёстким потолком
    lev_by_stop = 25.0 / stop_pct
    leverage = max(1.0, min(cfg.leverage_hard_cap, lev_by_stop))

    margin = cfg.margin_usdt
    notional = margin * leverage

    # риск в деньгах = потеря при срабатывании стопа
    risk_usdt = notional * stop_pct / 100

    # риск ≤ 25% маржи
    risk_cap = margin * cfg.margin_risk_max
    if risk_usdt > risk_cap + 1e-9:
        # уменьшаем позицию так, чтобы риск влез в лимит
        allowed_notional = risk_cap / (stop_pct / 100)
        if allowed_notional < 1:
            problems.append("маржи не хватает даже на минимальную позицию")
        notional = min(notional, allowed_notional)
        risk_usdt = notional * stop_pct / 100
        leverage = max(1.0, notional / margin)

    if notional > cfg.max_notional_usdt:
        notional = cfg.max_notional_usdt
        risk_usdt = notional * stop_pct / 100

    rr = tp_pct / stop_pct if stop_pct else 0.0
    if rr < cfg.rr_min - 1e-9:
        problems.append(f"R:R {rr:.2f} ниже минимума {cfg.rr_min}")

    if leverage > cfg.leverage_hard_cap + 1e-9:
        problems.append(f"плечо {leverage:.2f} выше потолка {cfg.leverage_hard_cap}")

    sign = 1 if side == "long" else -1
    stop = entry * (1 - sign * stop_pct / 100)
    take = entry * (1 + sign * tp_pct / 100)

    if stop <= 0 or take <= 0:
        problems.append("некорректные цены стопа/тейка")

    return Plan(
        side=side, entry=entry, stop=stop, take=take,
        stop_pct=stop_pct, tp_pct=tp_pct, rr=rr,
        leverage=leverage, margin=margin, notional=notional,
        risk_usdt=risk_usdt, valid=not problems, problems=problems,
    )
