"""Бумажный журнал: сделки, которые бот «взял бы», и что с ними стало.

Пишем в JSONL — по строке на событие, ничего не перезаписываем. Открытие,
закрытие, всё с временем. По нему же считается статистика за прогон.

Логика выхода — по свечам, а не по тикам: берём закрытые часовые свечи после
входа и смотрим, что было раньше — стоп или тейк. Если в одной свече зацепило
и то и другое, считаем стопом: это худший вариант, и лучше пусть статистика
будет пессимистичной, чем наоборот.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .market import Candle
from .risk import Plan

# На хостинге (bothost) каталог проекта пересоздаётся при пересборке из архива,
# а data/ сохраняется между деплоями — поэтому журнал живёт там.
DEFAULT_PATH = Path(
    os.getenv("PAPER_JOURNAL") or Path(__file__).resolve().parents[1] / "data" / "paper.jsonl"
)


@dataclass
class PaperStats:
    total: int
    wins: int
    losses: int
    pnl: float
    winrate: float
    profit_factor: float
    avg_pnl: float
    best: float
    worst: float
    max_dd: float

    def text(self) -> str:
        if not self.total:
            return "журнал пуст — ни одной бумажной сделки ещё не было"
        pf = "∞" if self.profit_factor == float("inf") else f"{self.profit_factor:.2f}"
        lines = [
            f"сделок: {self.total}   выигрышей: {self.wins}   проигрышей: {self.losses}",
            f"винрейт: {self.winrate:.1f}%   профит-фактор: {pf}",
            f"итог: {self.pnl:+.2f} USDT   средняя: {self.avg_pnl:+.2f}",
            f"лучшая: {self.best:+.2f}   худшая: {self.worst:+.2f}   просадка: {self.max_dd:.2f}",
        ]
        return "\n".join(lines)


class PaperLedger:
    def __init__(self, path: Path | str = DEFAULT_PATH):
        self.path = Path(path)

    # ---------- чтение ----------
    def events(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def trades(self) -> list[dict]:
        """Склеиваем пары open/close в сделки."""
        by_id: dict[str, dict] = {}
        for e in self.events():
            tid = e.get("id")
            if not tid:
                continue
            t = by_id.setdefault(tid, {"id": tid})
            if e["event"] == "open":
                t.update({k: v for k, v in e.items() if k not in {"event"}})
                t["open_ts"] = e.get("ts")
                t["status"] = "open"
            elif e["event"] == "close":
                t.update({k: v for k, v in e.items() if k not in {"event", "id"}})
                t["status"] = "closed"
            elif e["event"] == "sync":
                t["from_ts"] = int(e.get("from_ts") or 0)
        return list(by_id.values())

    def open_trades(self) -> list[dict]:
        return [t for t in self.trades() if t.get("status") == "open"]

    # ---------- запись ----------
    def _append(self, obj: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def open(self, plan: Plan, symbol: str, note: str = "") -> dict:
        tid = uuid.uuid4().hex[:10]
        rec = {
            "event": "open", "id": tid, "ts": int(time.time()),
            "symbol": symbol, "side": plan.side, "entry": plan.entry,
            "stop": plan.stop, "take": plan.take,
            "stop_pct": plan.stop_pct, "tp_pct": plan.tp_pct,
            "leverage": plan.leverage, "margin": plan.margin,
            "notional": plan.notional, "risk": plan.risk_usdt,
            # свечи, которые уже были на момент входа, повторно не смотрим
            "from_ts": _hour_floor(int(time.time())) + 3600,
            "note": note,
        }
        self._append(rec)
        return rec

    def close(self, tid: str, exit_price: float, reason: str, ts: int | None = None):
        trade = next((t for t in self.trades() if t["id"] == tid), None)
        if not trade:
            return
        sign = 1 if trade["side"] == "long" else -1
        move_pct = (exit_price / trade["entry"] - 1) * 100 * sign
        pnl = trade["notional"] * move_pct / 100
        self._append({
            "event": "close", "id": tid, "ts": int(ts or time.time()),
            "exit": exit_price, "reason": reason, "pnl": round(pnl, 4),
        })

    # ---------- проверка по свечам ----------
    def update(self, candles: list[Candle], symbol: str | None = None) -> list[str]:
        """Закрывает те бумажные позиции, чей стоп или тейк уже был в свечах.

        symbol — проверять только сделки этой пары: свечи одной монеты нельзя
        прикладывать к позиции другой, иначе ZEC закроется по диапазону BTC.
        """
        closed: list[str] = []
        moved: list[tuple[str, int]] = []

        for t in self.open_trades():
            if symbol and t.get("symbol") != symbol:
                continue
            window = int(t.get("from_ts") or 0)
            for c in candles:
                if not c.closed or c.open_time < window:
                    continue
                if t["side"] == "long":
                    hit_stop = c.low <= t["stop"]
                    hit_take = c.high >= t["take"]
                else:
                    hit_stop = c.high >= t["stop"]
                    hit_take = c.low <= t["take"]

                # если в одной свече зацепило оба — считаем стопом (пессимистично)
                if hit_stop:
                    reason = "стоп (оба уровня в одной свече)" if hit_take else "стоп"
                    self.close(t["id"], t["stop"], reason, ts=_sec(c.open_time))
                    closed.append(t["id"])
                    break
                if hit_take:
                    self.close(t["id"], t["take"], "тейк", ts=_sec(c.open_time))
                    closed.append(t["id"])
                    break
                window = c.open_time + 3600
            else:
                if window != int(t.get("from_ts") or 0):
                    moved.append((t["id"], window))

        # сдвинутое окно записываем, чтобы не перечитывать те же свечи
        for tid, window in moved:
            self._append({"event": "sync", "id": tid, "from_ts": window})

        return closed

    # ---------- статистика ----------
    def stats(self) -> PaperStats:
        done = [t for t in self.trades() if t.get("status") == "closed" and "pnl" in t]
        pnls = [float(t["pnl"]) for t in done]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gross_w = sum(wins)
        gross_l = abs(sum(losses))

        # просадка по накопленной кривой
        curve, peak, dd = 0.0, 0.0, 0.0
        for p in pnls:
            curve += p
            peak = max(peak, curve)
            dd = max(dd, peak - curve)

        return PaperStats(
            total=len(pnls),
            wins=len(wins),
            losses=len(losses),
            pnl=sum(pnls),
            winrate=(len(wins) / len(pnls) * 100) if pnls else 0.0,
            profit_factor=(gross_w / gross_l) if gross_l else float("inf"),
            avg_pnl=(sum(pnls) / len(pnls)) if pnls else 0.0,
            best=max(pnls) if pnls else 0.0,
            worst=min(pnls) if pnls else 0.0,
            max_dd=dd,
        )

    def journal_text(self, limit: int = 10) -> str:
        done = [t for t in self.trades() if t.get("status") == "closed"]
        if not done:
            return "закрытых бумажных сделок ещё нет"
        done.sort(key=lambda t: t.get("ts", 0), reverse=True)
        lines = []
        for t in done[:limit]:
            when = time.strftime("%d.%m %H:%M", time.gmtime(t.get("ts", 0)))
            sym = t.get("symbol") or ""
            lines.append(f"{when} {sym} {t['side'].upper()} {t['entry']:,.4f} → "
                         f"{t['exit']:,.4f} {t['reason']}  {t['pnl']:+.2f}")
        return "\n".join(lines)


def _sec(ms: int) -> int:
    """Свечи приходят в миллисекундах, в журнале — секунды."""
    return ms // 1000 if ms > 10_000_000_000 else ms


def _hour_floor(ts: int) -> int:
    return ts - ts % 3600