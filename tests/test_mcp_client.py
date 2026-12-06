"""MCP-клиент Walt против локального сервера: initialize + tools/list и 401.

Запуск: python tests/test_mcp_client.py   (или python -m pytest -q)

Сервер поднимается тут же и говорит по streamable HTTP ровно то, что нужно
клиенту: initialize, notifications/initialized, tools/list. Настоящий Walt не
нужен — проверяем сам путь подключения и текст ошибки.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot.mcp_client import WaltMCP

TOOLS = [
    {"name": "balance_get", "description": "Balance of the agent account",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "perps_prepare_order_place", "description": "Prepare order",
     "inputSchema": {"type": "object", "properties": {"side": {"enum": ["buy", "sell"]}}}},
]


class _MCP(BaseHTTPRequestHandler):
    require_auth = True

    def _json(self, code: int, payload: dict, session: bool = False):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if session:
            self.send_header("Mcp-Session-Id", "sess-1")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.require_auth and self.headers.get("Authorization") != "Bearer at-ok":
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Bearer error="invalid_token"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            msg = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "bad json"})
            return
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-walt", "version": "0"},
            }}, session=True)
        elif method == "tools/list":
            self._json(200, {"jsonrpc": "2.0", "id": mid,
                             "result": {"tools": TOOLS}})
        else:
            # notifications/initialized и прочие уведомления — 202 без тела
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):  # noqa: N802
        # у Walt SSE нет: GET отдаёт 405
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def serve(require_auth: bool) -> tuple[ThreadingHTTPServer, str]:
    handler = type("H", (_MCP,), {"require_auth": require_auth})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/mcp"


class _Tokens:
    """Поддельный TokenStore: отдаёт заданный токен."""

    def __init__(self, token: str):
        self.token = token

    async def access(self, force: bool = False) -> str:
        return self.token


def test_initialize_and_tools_list():
    srv, url = serve(require_auth=True)

    async def run():
        # connect/close — в одном цикле событий: транспорт anyio привязан к задаче
        mcp = WaltMCP(url, tokens=_Tokens("at-ok"))
        try:
            await mcp.connect()
            assert [t["name"] for t in mcp.tools] == ["balance_get", "perps_prepare_order_place"]
            assert mcp.last_error is None
            # маппинг ищет и точное имя, и по подстрокам
            assert mcp.find_exact("balance_get") == "balance_get"
            assert mcp.find("prepare", "order") == "perps_prepare_order_place"
            assert mcp.find("нет-такого") is None
        finally:
            await mcp.close()

    try:
        asyncio.run(run())
    finally:
        srv.shutdown()


def test_401_is_reported_with_real_cause():
    srv, url = serve(require_auth=True)

    async def run():
        mcp = WaltMCP(url, tokens=_Tokens("at-bad"))
        try:
            try:
                await mcp.connect()
            except Exception as e:
                assert "401" in str(e)
            else:
                raise AssertionError("ожидали ошибку 401")
            assert mcp.last_error and "401" in mcp.last_error
            assert "WALT_CLIENT" in mcp.last_error     # подсказка, что проверить
            assert mcp.tools == []
        finally:
            await mcp.close()

    try:
        asyncio.run(run())
    finally:
        srv.shutdown()


def test_call_requires_connection():
    mcp = WaltMCP("http://127.0.0.1:1/mcp", tokens=None)
    try:
        asyncio.run(mcp.call("balance_get", {}))
    except Exception as e:
        assert "MCP не подключён" in str(e)
    else:
        raise AssertionError("без подключения вызывать нечего")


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
