"""Бэктест-движок. Без заглядывания вперёд, с комиссиями и слиппеджем.

Правила, которые нельзя нарушать, иначе результат — фантазия:
1. Сигнал считается по ЗАКРЫТОЙ свече i, вход — по open свечи i+1.
2. Стоп и тейк проверяются по high/low следующих свечей. Если в одной свече
   зацепило оба — считаем стоп (худший вариант).
3. Комиссия и слиппедж снимаются дважды: на входе и на выходе.
4. Фандинг списывается за каждый 8-часовой расчёт, пока позиция открыта.
5. Одновременно одна позиция.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class Params:
    mode: str = "level_oi"          # level_oi | donchian | ema_pullback | oi_only
    # --- сигнал
    level_lookback: int = 48        # часов для уровня/канала
    oi_min_pct: float = 1.5         # рост OI за час, %
    funding_max: float = 0.03       # % за 8ч
    ema_len: int = 200
    require_trend: bool = False     # фильтр по EMA
    vol_min_mult: float = 0.0       # объём свечи ≥ x * среднего (0 = выкл)
    # --- геометрия
    stop_atr_mult: float = 0.0      # 0 = использовать stop_pct
    stop_pct: float = 2.0
    stop_pct_min: float = 1.0
    rr: float = 1.8
    # --- выходы
    max_hold_h: int = 72
    trail_atr_mult: float = 0.0     # 0 = выкл
    breakeven_after_r: float = 0.0  # 0 = выкл
    # --- издержки
    fee_pct: float = 0.04           # за сторону
    slip_pct: float = 0.02          # за сторону
    leverage: float = 10.0
    margin: float = 50.0


@dataclass
class Trade:
    side: str
    entry_i: int
    entry_t: int
    entry: float
    stop: float
    take: float
    exit_i: int = 0
    exit_t: int = 0
    exit: float = 0.0
    reason: str = ""
    gross_pct: float = 0.0
    cost_pct: float = 0.0
    net_pct: float = 0.0
    pnl: float = 0.0
    mfe_r: float = 0.0


def _ema(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    acc = sum(values[:n]) / n
    out[n - 1] = acc
    for i in range(n, len(values)):
        acc = values[i] * k + acc * (1 - k)
        out[i] = acc
    return out


def _atr(kl: list[dict], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(kl)
    trs = []
    for i, c in enumerate(kl):
        if i == 0:
            tr = c["h"] - c["l"]
        else:
            pc = kl[i - 1]["c"]
            tr = max(c["h"] - c["l"], abs(c["h"] - pc), abs(c["l"] - pc))
        trs.append(tr)
        if i >= n - 1:
            out[i] = sum(trs[-n:]) / n
    return out


class Data:
    """Быстрый доступ по времени: OI и фандинг в словарях."""

    def __init__(self, klines: list[dict], oi: list[dict] | None, funding: list[dict] | None):
        self.kl = klines
        self.oi_by_t = {r["t"]: r["oi"] for r in (oi or [])}
        self.oi_ts = sorted(self.oi_by_t)
        self.fu = sorted((funding or []), key=lambda r: r["t"])
        self.fu_ts = [r["t"] for r in self.fu]
        self.closes = [c["c"] for c in klines]
        self.ema = {}
        self.atr_cache = {}

    def oi_at(self, t: int) -> float | None:
        return self.oi_by_t.get(t)

    def oi_prev_hour(self, t: int) -> float | None:
        return self.oi_by_t.get(t - 3_600_000)

    def funding_at(self, t: int) -> float:
        """Последний известный фандинг на момент t."""
        import bisect
        i = bisect.bisect_right(self.fu_ts, t) - 1
        return self.fu[i]["r"] if i >= 0 else 0.0

    def funding_between(self, t0: int, t1: int) -> float:
        """Сумма фандинга, списанного в интервале."""
        import bisect
        a = bisect.bisect_right(self.fu_ts, t0)
        b = bisect.bisect_right(self.fu_ts, t1)
        return sum(self.fu[i]["r"] for i in range(a, b))

    def ema_at(self, n: int, i: int) -> float | None:
        if n not in self.ema:
            self.ema[n] = _ema(self.closes, n)
        return self.ema[n][i]

    def atr_at(self, i: int, n: int = 14) -> float | None:
        key = n
        if key not in self.atr_cache:
            self.atr_cache[key] = _atr(self.kl, n)
        return self.atr_cache[key][i]


def _level(kl: list[dict], i: int, lookback: int) -> float:
    lo = max(0, i - lookback + 1)
    win = kl[lo:i + 1]
    return (max(c["h"] for c in win) + min(c["l"] for c in win)) / 2


def _donchian(kl: list[dict], i: int, n: int) -> tuple[float, float]:
    lo = max(0, i - n + 1)
    win = kl[lo:i + 1]
    return max(c["h"] for c in win), min(c["l"] for c in win)


def signals(d: Data, p: Params) -> list[tuple[int, str]]:
    """Возвращает [(i, side)] — i это ЗАКРЫТАЯ свеча, вход будет на i+1."""
    out: list[tuple[int, str]] = []
    kl = d.kl

    for i in range(max(p.level_lookback, p.ema_len, 30) + 1, len(kl) - 1):
        c = kl[i]
        close = c["c"]
        t = c["t"]

        trend_ok_long = trend_ok_short = True
        if p.require_trend:
            e = d.ema_at(p.ema_len, i)
            if e is None:
                continue
            trend_ok_long = close > e
            trend_ok_short = close < e

        vol_ok = True
        if p.vol_min_mult > 0:
            lo = max(0, i - 20)
            avg_v = sum(x["v"] for x in kl[lo:i]) / max(1, i - lo)
            vol_ok = c["v"] >= avg_v * p.vol_min_mult

        side = None

        if p.mode == "donchian":
            hi, low = _donchian(kl, i - 1, p.level_lookback)
            if close > hi and trend_ok_long:
                side = "long"
            elif close < low and trend_ok_short:
                side = "short"

        elif p.mode == "ema_pullback":
            e = d.ema_at(p.ema_len, i)
            if e is None:
                continue
            hi_prev = kl[i - 1]["h"]
            lo_prev = kl[i - 1]["l"]
            # откат к EMA и возврат в сторону тренда
            if close > e and lo_prev <= e * 1.002 and close > hi_prev:
                side = "long"
            elif close < e and hi_prev >= e * 0.998 and close < lo_prev:
                side = "short"

        elif p.mode == "oi_only":
            oi_now = d.oi_at(t)
            oi_prev = d.oi_prev_hour(t)
            if oi_now is None or oi_prev is None or oi_prev <= 0:
                continue
            growth = (oi_now / oi_prev - 1) * 100
            if growth >= p.oi_min_pct:
                # направление — по свече
                if close > c["o"] and trend_ok_long:
                    side = "long"
                elif close < c["o"] and trend_ok_short:
                    side = "short"

        else:  # level_oi
            lvl = _level(kl, i, p.level_lookback)
            above = close > lvl
            below = close < lvl

            oi_now = d.oi_at(t)
            oi_prev = d.oi_prev_hour(t)
            oi_ok = False
            if oi_now is not None and oi_prev is not None and oi_prev > 0:
                oi_ok = (oi_now / oi_prev - 1) * 100 >= p.oi_min_pct

            fr = d.funding_at(t)

            if above and oi_ok and fr < p.funding_max and trend_ok_long:
                side = "long"
            elif below and oi_ok and abs(fr) < p.funding_max and trend_ok_short:
                side = "short"

        if side and vol_ok:
            out.append((i, side))

    return out


def run(d: Data, p: Params, start_i: int = 0, end_i: int | None = None) -> list[Trade]:
    kl = d.kl
    end_i = end_i if end_i is not None else len(kl) - 1
    sig = [(i, s) for i, s in signals(d, p) if start_i <= i < end_i]

    trades: list[Trade] = []
    busy_until = -1

    for i, side in sig:
        if i + 1 <= busy_until or i + 1 >= len(kl):
            continue

        atr = d.atr_at(i)
        stop_pct = p.stop_pct
        if p.stop_atr_mult > 0 and atr:
            stop_pct = max(p.stop_pct_min, atr * p.stop_atr_mult / kl[i]["c"] * 100)
        stop_pct = max(stop_pct, p.stop_pct_min)
        tp_pct = stop_pct * p.rr

        nxt = kl[i + 1]
        raw_entry = nxt["o"]
        sign = 1 if side == "long" else -1
        entry = raw_entry * (1 + sign * p.slip_pct / 100)

        stop = entry * (1 - sign * stop_pct / 100)
        take = entry * (1 + sign * tp_pct / 100)

        tr = Trade(side=side, entry_i=i + 1, entry_t=nxt["t"], entry=entry,
                   stop=stop, take=take)

        moved_stop = stop
        mfe = 0.0
        exit_price = None
        reason = ""
        j = i + 1
        while j < len(kl):
            c = kl[j]
            held_h = (c["t"] - tr.entry_t) / 3_600_000

            # движение в пользу позиции для трейлинга
            fav = (c["h"] - entry) if side == "long" else (entry - c["l"])
            if entry != 0:
                mfe = max(mfe, fav / entry * 100)

            hit_stop = (c["l"] <= moved_stop) if side == "long" else (c["h"] >= moved_stop)
            hit_take = (c["h"] >= take) if side == "long" else (c["l"] <= take)

            if hit_stop:
                exit_price = moved_stop * (1 - sign * p.slip_pct / 100)
                reason = "стоп" if moved_stop == stop else "трейлинг-стоп"
                tr.exit_i, tr.exit_t = j, c["t"]
                break
            if hit_take:
                exit_price = take * (1 - sign * p.slip_pct / 100)
                reason = "тейк"
                tr.exit_i, tr.exit_t = j, c["t"]
                break

            if held_h >= p.max_hold_h:
                exit_price = c["c"] * (1 - sign * p.slip_pct / 100)
                reason = "по времени"
                tr.exit_i, tr.exit_t = j, c["t"]
                break

            # трейлинг по ATR
            if p.trail_atr_mult > 0 and atr:
                if side == "long":
                    cand = c["c"] - atr * p.trail_atr_mult
                    if cand > moved_stop and cand < c["c"]:
                        moved_stop = cand
                else:
                    cand = c["c"] + atr * p.trail_atr_mult
                    if cand < moved_stop and cand > c["c"]:
                        moved_stop = cand

            j += 1

        if exit_price is None:
            c = kl[-1]
            exit_price = c["c"]
            reason = "конец данных"
            tr.exit_i, tr.exit_t = len(kl) - 1, c["t"]

        gross_pct = (exit_price / entry - 1) * 100 * sign
        fee = (p.fee_pct + p.slip_pct) * 2
        fr = d.funding_between(tr.entry_t, tr.exit_t)
        # лонг платит положительный фандинг, шорт — отрицательный
        funding_cost = fr if side == "long" else -fr
        cost_pct = fee + funding_cost

        tr.exit = exit_price
        tr.reason = reason
        tr.gross_pct = gross_pct
        tr.cost_pct = cost_pct
        tr.net_pct = gross_pct - cost_pct
        tr.mfe_r = mfe / stop_pct if stop_pct else 0.0
        tr.pnl = tr.net_pct * p.leverage * p.margin / 100

        trades.append(tr)
        busy_until = tr.exit_i

    return trades


@dataclass
class Stats:
    n: int = 0
    wins: int = 0
    losses: int = 0
    pnl: float = 0.0
    gross_pnl: float = 0.0
    costs: float = 0.0
    winrate: float = 0.0
    pf: float = 0.0
    avg: float = 0.0
    best: float = 0.0
    worst: float = 0.0
    dd: float = 0.0
    sharpe: float = 0.0
    avg_hold: float = 0.0
    longs: int = 0
    shorts: int = 0
    expectancy_r: float = 0.0

    def line(self) -> str:
        pf = "∞" if self.pf == math.inf else f"{self.pf:.2f}"
        return (f"n={self.n} WR={self.winrate:.1f}% PF={pf} "
                f"PnL={self.pnl:+.2f} DD={self.dd:.2f} "
                f"SR={self.sharpe:.2f} hold={self.avg_hold:.1f}h "
                f"L/S={self.longs}/{self.shorts}")


def stats(trades: list[Trade]) -> Stats:
    s = Stats(n=len(trades))
    if not trades:
        return s
    pnls = [t.pnl for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    s.wins, s.losses = len(wins), len(losses)
    s.pnl = sum(pnls)
    s.gross_pnl = sum(t.gross_pct * 10 * 50 / 100 for t in trades)  # приблизительно
    gw = sum(wins)
    gl = abs(sum(losses))
    s.pf = (gw / gl) if gl > 0 else (math.inf if gw > 0 else 0.0)
    s.winrate = len(wins) / len(pnls) * 100
    s.avg = s.pnl / len(pnls)
    s.best = max(pnls)
    s.worst = min(pnls)

    curve = peak = dd = 0.0
    for p in pnls:
        curve += p
        peak = max(peak, curve)
        dd = max(dd, peak - curve)
    s.dd = dd

    if len(pnls) > 1:
        m = s.avg
        var = sum((p - m) ** 2 for p in pnls) / (len(pnls) - 1)
        sd = math.sqrt(var)
        s.sharpe = (m / sd * math.sqrt(len(pnls))) if sd > 0 else 0.0

    s.avg_hold = sum((t.exit_t - t.entry_t) / 3_600_000 for t in trades) / len(trades)
    s.longs = sum(1 for t in trades if t.side == "long")
    s.shorts = sum(1 for t in trades if t.side == "short")
    s.costs = sum(t.cost_pct * 10 * 50 / 100 for t in trades)
    return s