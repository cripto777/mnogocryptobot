"""Маппинг пар на контракты Walt и двухшаговая сделка (prepare -> execute).

Запуск: python tests/test_broker.py   (или python -m pytest -q)
Walt тут поддельный: проверяем логику, а не сеть.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot.broker import Broker, base_asset
from walt_bot.config import Config
from walt_bot.mcp_client import MCPError
from walt_bot.risk import build_plan

TOOLS = [
    {"name": "perps_list_contracts", "description": "", "schema": {}},
    {"name": "perps_list_positions", "description": "", "schema": {}},
    {"name": "perps_latest_rate", "description": "", "schema": {}},
    {"name": "perps_prepare_order_place", "description": "", "schema": {
        "properties": {"side": {"enum": ["buy", "sell"]}}}},
    {"name": "perps_prepare_position_close", "description": "", "schema": {}},
    {"name": "perps_execute_operation", "description": "", "schema": {}},
    {"name": "balance_get", "description": "", "schema": {}},
]

CONTRACTS = {"contracts": [
    {"contract_id": 3, "base_asset": "BTC", "contract_name": "BTC-USD-PERP"},
    {"contract_id": 7, "base_asset": "ZEC", "contract_name": "ZEC-USD-PERP"},
    {"contract_id": 9, "base_asset": "HYPE", "contract_name": "HYPE-USD-PERP"},
]}


class FakeMCP:
    def __init__(self, tools=TOOLS, answers=None):
        self.tools = tools
        self.answers = answers or {}
        self.calls: list[tuple[str, dict]] = []

    def find_exact(self, name):
        return name if any(t["name"] == name for t in self.tools) else None

    def find(self, *needles):
        for t in self.tools:
            hay = (t["name"] + " " + t.get("description", "")).lower()
            if all(n.lower() in hay for n in needles):
                return t["name"]
        return None

    async def call(self, name, args=None):
        self.calls.append((name, args or {}))
        return self.answers.get(name, {})


def broker(answers=None) -> tuple[Broker, FakeMCP]:
    mcp = FakeMCP(answers=answers or {
        "perps_list_contracts": CONTRACTS,
        "perps_prepare_order_place": {"confirmationToken": "tok-1",
                                      "summary": "Open LONG ZEC at market: margin 50 USDT"},
        "perps_execute_operation": {"status": "ok", "orderId": "ord-1"},
    })
    cfg = Config()
    cfg.symbols = ["ZECUSDT"]
    cfg.symbol = "ZECUSDT"
    return Broker(mcp, cfg), mcp


def test_base_asset_strips_quote():
    assert base_asset("ZECUSDT") == "ZEC"
    assert base_asset("HYPEUSDT") == "HYPE"
    assert base_asset("SOL-USDT") == "SOL"


def test_contract_id_resolved_from_base_asset():
    b, _ = broker()
    assert asyncio.run(b.contract_id("ZECUSDT")) == 7
    assert asyncio.run(b.contract_id("hypeusdt")) == 9


def test_unknown_pair_reports_available_contracts():
    b, _ = broker()
    try:
        asyncio.run(b.contract_id("DOGEUSDT"))
    except MCPError as e:
        assert "DOGE" in str(e) and "BTC" in str(e)
    else:
        raise AssertionError("ожидали MCPError для пары без контракта")


def test_open_prepares_then_executes():
    b, mcp = broker()
    plan = build_plan("long", 640.0, Config(), atr=4.0)
    asyncio.run(b.open(plan, "ZECUSDT"))

    names = [n for n, _ in mcp.calls]
    assert names == ["perps_list_contracts", "perps_prepare_order_place", "perps_execute_operation"]

    prep = mcp.calls[1][1]
    assert prep["contractId"] == 7
    assert prep["type"] == "market"
    assert prep["side"] == "buy"                 # значение из enum схемы
    assert prep["amount"] == str(round(plan.margin, 8)).rstrip("0").rstrip(".")
    assert prep["leverage"] == int(round(plan.leverage))
    assert prep["autoClose"]["stopLoss"]["priceQuote"].startswith("6")
    assert isinstance(prep["price"], str)        # Walt ждёт decimal string

    execute = mcp.calls[2][1]
    assert execute["confirmationToken"] == "tok-1"
    assert "ZEC" in execute["summary"]


def test_short_maps_to_sell():
    b, mcp = broker()
    plan = build_plan("short", 640.0, Config(), atr=4.0)
    asyncio.run(b.open(plan, "ZECUSDT"))
    assert mcp.calls[1][1]["side"] == "sell"


def test_side_enum_long_short_is_understood():
    tools = [dict(t) for t in TOOLS]
    for t in tools:
        if t["name"] == "perps_prepare_order_place":
            t["schema"] = {"properties": {"side": {"enum": ["long", "short"]}}}
    mcp = FakeMCP(tools=tools, answers={
        "perps_list_contracts": CONTRACTS,
        "perps_prepare_order_place": {"confirmationToken": "t"},
        "perps_execute_operation": {"ok": True},
    })
    cfg = Config()
    cfg.symbols, cfg.symbol = ["ZECUSDT"], "ZECUSDT"
    b = Broker(mcp, cfg)
    asyncio.run(b.open(build_plan("long", 640.0, Config(), atr=4.0), "ZECUSDT"))
    assert mcp.calls[1][1]["side"] == "long"


def test_missing_confirmation_token_is_an_error():
    b, _ = broker({"perps_list_contracts": CONTRACTS,
                   "perps_prepare_order_place": {"summary": "no token"},
                   "perps_execute_operation": {}})
    try:
        asyncio.run(b.open(build_plan("long", 640.0, Config(), atr=4.0), "ZECUSDT"))
    except MCPError as e:
        assert "confirmationToken" in str(e)
    else:
        raise AssertionError("без токена исполнять нечего")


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
