"""Загрузка и кэширование истории с Binance Futures.

OI Binance отдаёт только ~30 дней назад (постранично 500 строк), фандинг — 500
точек по 8ч (~166 дней), свечи можно листать глубже. Поэтому длина бэктеста
упирается в OI: всё, что требует подтверждения открытым интересом, проверяется
только на последних ~30 днях. Это ограничение данных, а не наше желание.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

B = "https://fapi.binance.com"
CACHE = Path(__file__).resolve().parent / "cache"


def _get(c: httpx.Client, path: str, params: dict) -> list:
    for attempt in range(4):
        r = c.get(B + path, params=params)
        if r.status_code == 200:
            return r.json()
        if r.status_code in (429, 418):
            time.sleep(2 + attempt * 2)
            continue
        raise RuntimeError(f"{path} {r.status_code}: {r.text[:150]}")
    raise RuntimeError(f"{path}: не удалось после повторов")


def klines(symbol: str, interval: str = "1h", days: int = 120) -> list[dict]:
    CACHE.mkdir(exist_ok=True)
    f = CACHE / f"klines-{symbol}-{interval}-{days}.json"
    if f.exists():
        return json.loads(f.read_text())

    c = httpx.Client(timeout=30)
    out: list[dict] = []
    end = None
    need = days * 24
    while len(out) < need:
        p = {"symbol": symbol, "interval": interval, "limit": 1500}
        if end:
            p["endTime"] = end
        rows = _get(c, "/fapi/v1/klines", p)
        if not rows:
            break
        batch = [
            {"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4]), "v": float(r[5])}
            for r in rows
        ]
        out = batch + out
        end = int(rows[0][0]) - 1
        time.sleep(0.15)
    c.close()
    out.sort(key=lambda x: x["t"])
    f.write_text(json.dumps(out))
    return out


def open_interest(symbol: str) -> list[dict]:
    CACHE.mkdir(exist_ok=True)
    f = CACHE / f"oi-{symbol}.json"
    if f.exists():
        return json.loads(f.read_text())

    c = httpx.Client(timeout=30)
    out: list[dict] = []
    end = None
    for _ in range(12):
        p = {"symbol": symbol, "period": "1h", "limit": 500}
        if end:
            p["endTime"] = end
        rows = _get(c, "/futures/data/openInterestHist", p)
        if not rows:
            break
        batch = [{"t": int(r["timestamp"]), "oi": float(r["sumOpenInterest"])} for r in rows]
        out = batch + out
        end = int(rows[0]["timestamp"]) - 1
        time.sleep(0.15)
    c.close()
    out.sort(key=lambda x: x["t"])
    f.write_text(json.dumps(out))
    return out


def funding(symbol: str) -> list[dict]:
    CACHE.mkdir(exist_ok=True)
    f = CACHE / f"funding-{symbol}.json"
    if f.exists():
        return json.loads(f.read_text())

    c = httpx.Client(timeout=30)
    out: list[dict] = []
    end = None
    for _ in range(4):
        p = {"symbol": symbol, "limit": 1000}
        if end:
            p["endTime"] = end
        rows = _get(c, "/fapi/v1/fundingRate", p)
        if not rows:
            break
        batch = [{"t": int(r["fundingTime"]), "r": float(r["fundingRate"]) * 100} for r in rows]
        out = batch + out
        end = int(rows[0]["fundingTime"]) - 1
        time.sleep(0.15)
    c.close()
    out.sort(key=lambda x: x["t"])
    f.write_text(json.dumps(out))
    return out


if __name__ == "__main__":
    import datetime as dt

    def fmt(ms):
        return dt.datetime.fromtimestamp(ms / 1000, dt.UTC).strftime("%Y-%m-%d %H:%M")

    k = klines("BTCUSDT")
    o = open_interest("BTCUSDT")
    fu = funding("BTCUSDT")
    print(f"свечей {len(k)}: {fmt(k[0]['t'])} → {fmt(k[-1]['t'])}")
    print(f"OI {len(o)}: {fmt(o[0]['t'])} → {fmt(o[-1]['t'])}")
    print(f"фандинг {len(fu)}: {fmt(fu[0]['t'])} → {fmt(fu[-1]['t'])}")