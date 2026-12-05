"""Walk-forward и проверка чувствительности — против подгонки.

Идея: подбираем параметры на первой части истории, потом применяем их к
последней, ничего не меняя. Если результат в плюс и там — это уже похоже на
правду. Если во второй части всё рассыпается, значит первая была случайностью.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research import fetch
from research.engine import Data, Params, run, stats
from research.run import grid, load, score

D, KL = load()
N = len(KL)


def wf(mode: str, splits: tuple[float, ...] = (0.4, 0.55, 0.7)):
    """Оптимизация на части до split, тест на остатке."""
    uses_oi = mode in ("level_oi", "oi_only")
    oi_first = min(r["t"] for r in fetch.open_interest("BTCUSDT"))
    start = next(i for i, c in enumerate(KL) if c["t"] >= oi_first) if uses_oi else 0
    print(f"\n{'=' * 70}\n{mode}   {'OI-окно' if uses_oi else '4 месяца'}  "
          f"свечей {N - start}")

    params = grid(mode, uses_oi)
    for sp in splits:
        cut = start + int((N - start) * sp)
        ranked = []
        for p in params:
            st = stats(run(D, p, start_i=start, end_i=cut))
            if st.n >= 4:
                ranked.append((score(st), p, st))
        if not ranked:
            continue
        ranked.sort(key=lambda x: -x[0])
        # берём топ-20 из прошлого, смотрим их суммарно на будущем
        fut = []
        for _sc, p, tr_st in ranked[:20]:
            f = stats(run(D, p, start_i=cut))
            if f.n >= 3:
                fut.append((f.pnl, f, p))
        if not fut:
            print(f"  split {sp:.0%}: впереди слишком мало сделок")
            continue
        fut.sort(key=lambda x: -x[0])
        pos = sum(1 for x in fut if x[0] > 0)
        avg = sum(x[0] for x in fut) / len(fut)
        best_pnl, best_st, best_p = fut[0]
        print(f"  split {sp:.0%}: из топ-20 в плюсе {pos}/{len(fut)}, "
              f"средний PnL {avg:+.2f}")
        print(f"      лучший на будущем: {best_st.line()}")
        print("      параметры:", {k: v for k, v in vars(best_p).items()
                                    if k in ("level_lookback", "oi_min_pct", "rr",
                                             "stop_atr_mult", "trail_atr_mult",
                                             "require_trend", "max_hold_h",
                                             "stop_pct", "funding_max")})


def sensitivity(mode: str, p: Params):
    """Соседние значения параметра не должны валить результат."""
    uses_oi = mode in ("level_oi", "oi_only")
    oi_first = min(r["t"] for r in fetch.open_interest("BTCUSDT"))
    start = next(i for i, c in enumerate(KL) if c["t"] >= oi_first) if uses_oi else 0

    print(f"\n{'=' * 70}\nчувствительность {mode}  {vars(p)}")
    axes = {
        "rr": [1.5, 1.8, 2.2, 2.6, 3.0],
        "stop_atr_mult": [0.0, 1.0, 1.5, 2.0, 2.5, 3.5],
        "trail_atr_mult": [0.0, 1.5, 2.0, 2.5, 3.0, 4.0],
        "level_lookback": [16, 24, 32, 48, 72, 96],
        "max_hold_h": [24, 48, 72, 96, 168],
        "oi_min_pct": [0.2, 0.5, 1.0, 1.5, 2.5, 4.0],
    }
    for axis, values in axes.items():
        if not hasattr(p, axis):
            continue
        out = []
        for v in values:
            q = Params(**vars(p))
            setattr(q, axis, v)
            st = stats(run(D, q, start_i=start))
            out.append((v, st.n, st.pnl, st.pf if st.pf != float("inf") else 99, st.dd))
        print(f"  {axis}:")
        for v, n, pnl, pf, dd in out:
            flag = "ok " if pnl > 0 else "MINUS"
            print(f"    {flag} {axis}={v:<7} n={n:<3} PnL={pnl:+8.2f} PF={pf:.2f} DD={dd:5.2f}")


if __name__ == "__main__":
    wf("donchian")
    wf("ema_pullback")
    wf("level_oi")
    wf("oi_only")