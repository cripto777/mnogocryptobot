"""Прогон вариантов стратегии на реальной истории.

Честность важнее красивых цифр, поэтому:
- OI-зависимые варианты тестируются ТОЛЬКО на 30 днях (столько Binance хранит OI)
- каждый лучший результат проверяется на второй половине периода отдельно
- издержки и фандинг всегда внутри
"""
from __future__ import annotations

import itertools
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research import fetch
from research.engine import Data, Params, run, stats

SYMBOL = "BTCUSDT"


def load() -> tuple[Data, list[dict]]:
    kl = fetch.klines(SYMBOL)
    oi = fetch.open_interest(SYMBOL)
    fu = fetch.funding(SYMBOL)
    return Data(kl, oi, fu), kl


def grid(mode: str, oi_window: bool) -> list[Params]:
    out: list[Params] = []
    base = dict(mode=mode)
    if mode == "donchian":
        for lb, rr, atr_m, trail, trend, hold in itertools.product(
            [24, 48, 72, 96], [1.5, 1.8, 2.2, 2.6], [0.0, 1.5, 2.5],
            [0.0, 2.0, 3.0], [True, False], [48, 96, 168],
        ):
            out.append(Params(**base, level_lookback=lb, rr=rr, stop_atr_mult=atr_m,
                              trail_atr_mult=trail, require_trend=trend, max_hold_h=hold))
    elif mode == "ema_pullback":
        for rr, atr_m, trail, hold, ema in itertools.product(
            [1.5, 1.8, 2.2, 2.6], [0.0, 1.5, 2.5], [0.0, 2.0, 3.0], [48, 96, 168], [100, 200],
        ):
            out.append(Params(**base, rr=rr, stop_atr_mult=atr_m, trail_atr_mult=trail,
                              max_hold_h=hold, ema_len=ema, require_trend=True))
    elif mode == "level_oi":
        for lb, oi_min, rr, atr_m, trail, fm in itertools.product(
            [24, 48, 72], [0.5, 1.0, 1.5, 2.5], [1.5, 1.8, 2.2], [1.5, 2.5], [0.0, 2.5], [0.01, 0.03],
        ):
            out.append(Params(**base, level_lookback=lb, oi_min_pct=oi_min, rr=rr,
                              stop_atr_mult=atr_m, trail_atr_mult=trail, funding_max=fm))
    elif mode == "oi_only":
        for oi_min, rr, atr_m, trail, hold in itertools.product(
            [1.0, 1.5, 2.5, 4.0], [1.5, 1.8, 2.2], [1.5, 2.5], [0.0, 2.5], [24, 48, 96],
        ):
            out.append(Params(**base, oi_min_pct=oi_min, rr=rr, stop_atr_mult=atr_m,
                              trail_atr_mult=trail, max_hold_h=hold))
    return out


def score(st) -> float:
    """Оценка: прибыль, но с наказанием за мало сделок и большую просадку."""
    if st.n < 5:
        return -1e9
    return st.pnl / max(1.0, st.dd) * min(1.0, st.n / 15)


def main():
    d, kl = load()
    oi_first = min(r["t"] for r in fetch.open_interest(SYMBOL))
    oi_start_i = next(i for i, c in enumerate(kl) if c["t"] >= oi_first)
    n = len(kl)
    print(f"свечей {n}, OI начинается с индекса {oi_start_i} ({n - oi_start_i} часов)")
    print(f"период свечей: {kl[0]['t']} → {kl[-1]['t']}\n")

    results = []

    for mode in ("donchian", "ema_pullback", "level_oi", "oi_only"):
        uses_oi = mode in ("level_oi", "oi_only")
        start = oi_start_i if uses_oi else 0
        span = f"{'OI-окно 30д' if uses_oi else '4 месяца'}"
        best = []
        for p in grid(mode, uses_oi):
            tr = run(d, p, start_i=start)
            st = stats(tr)
            if st.n < 5:
                continue
            best.append((score(st), p, st, tr))
        best.sort(key=lambda x: -x[0])
        print(f"=== {mode}  ({span}) — вариантов {len(best)}")
        for _, p, st, _tr in best[:5]:
            print("   ", st.line(),
                  f"lb={p.level_lookback} oi>={p.oi_min_pct} rr={p.rr} "
                  f"atr={p.stop_atr_mult} trail={p.trail_atr_mult} "
                  f"fmax={p.funding_max} trend={p.require_trend} hold={p.max_hold_h}")
        if best:
            results.append((mode, span, best[0]))
        print()

    # ---- проверка лучшего на второй половине
    print("=== проверка устойчивости лучших\n")
    for mode, span, (sc, p, st, tr) in results:
        uses_oi = mode in ("level_oi", "oi_only")
        start = oi_start_i if uses_oi else 0
        mid = start + (n - start) // 2
        first = stats(run(d, p, start_i=start, end_i=mid))
        second = stats(run(d, p, start_i=mid))
        print(f"{mode}: всё {st.line()}")
        print(f"   1-я половина {first.line()}")
        print(f"   2-я половина {second.line()}\n")

    Path("research/last-run.json").write_text(json.dumps([{
        "mode": m, "span": s, "stats": asdict(st), "params": asdict(p)
    } for m, s, (_sc, p, st, _t) in results], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()