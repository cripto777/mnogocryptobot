"""Обмен refresh-токена Walt: запрос, разбор ответа, настоящая ошибка.

Запуск: python tests/test_mcp_auth.py   (или python -m pytest -q)

Токен-эндпоинт подменяется локальным сервером: тест не ходит в Walt и не
тратит настоящий refresh-токен.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from walt_bot import walt_auth


class _Token(BaseHTTPRequestHandler):
    reply: tuple[int, dict] = (200, {})
    seen: str = ""
    hits: int = 0

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        _Token.seen = self.rfile.read(length).decode()
        _Token.hits += 1
        code, payload = _Token.reply
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def serve(reply: tuple[int, dict]) -> tuple[HTTPServer, str]:
    _Token.reply = reply
    _Token.hits = 0
    srv = HTTPServer(("127.0.0.1", 0), _Token)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/token"


def store(url: str, client_id: str = "391306219", refresh: str = "r1") -> walt_auth.TokenStore:
    path = Path(tempfile.mkdtemp()) / "walt_oauth.json"
    return walt_auth.TokenStore(path=path, client_id=client_id,
                                refresh_token=refresh, token_url=url)


def test_refresh_sends_client_id_and_stores_rotation():
    srv, url = serve((200, {"access_token": "at1", "expires_in": 900,
                            "refresh_token": "r2",
                            "scope": "perps.readonly perps.trade"}))
    try:
        s = store(url)
        assert asyncio.run(s.access()) == "at1"
        assert "grant_type=refresh_token" in _Token.seen
        assert "client_id=391306219" in _Token.seen
        assert "refresh_token=r1" in _Token.seen
        # Walt ротирует refresh-токен: новый обязан сохраниться
        assert s.refresh_token == "r2"
        assert s.scopes == "perps.readonly perps.trade"
    finally:
        srv.shutdown()


def test_cached_access_token_is_not_re_requested():
    srv, url = serve((200, {"access_token": "at1", "expires_in": 900}))
    try:
        s = store(url)
        asyncio.run(s.access())
        asyncio.run(s.access())
        assert _Token.hits == 1
    finally:
        srv.shutdown()


def test_force_refreshes():
    srv, url = serve((200, {"access_token": "at2", "expires_in": 900}))
    try:
        s = store(url)
        asyncio.run(s.access())
        asyncio.run(s.access(force=True))
        assert _Token.hits == 2
    finally:
        srv.shutdown()


def test_real_error_from_walt_is_shown():
    srv, url = serve((400, {"error": "invalid_grant",
                            "error_description": "Refresh token is invalid or expired."}))
    try:
        s = store(url)
        try:
            asyncio.run(s.access())
        except walt_auth.AuthError as e:
            text = str(e)
            assert "HTTP 400" in text
            assert "invalid_grant" in text
            assert "Refresh token is invalid or expired." in text
            assert "walt_auth" in text          # подсказка, как починить
        else:
            raise AssertionError("ожидали AuthError на invalid_grant")
    finally:
        srv.shutdown()


def test_missing_client_id_explains_the_cause():
    srv, url = serve((200, {"access_token": "at1", "expires_in": 900}))
    try:
        s = store(url, client_id="")
        try:
            asyncio.run(s.access())
        except walt_auth.AuthError as e:
            assert "WALT_CLIENT" in str(e)
            assert _Token.hits == 0             # без client_id даже не стучимся
        else:
            raise AssertionError("ожидали AuthError без client_id")
    finally:
        srv.shutdown()


def test_env_report_hides_secret_values(monkeypatch=None):
    import os
    os.environ["WALT_REFRESH_TOKEN"] = "super-secret-token"
    os.environ["WALT_CLIENT"] = "391306219"
    try:
        report = dict(walt_auth.env_report())
        assert "super-secret-token" not in report["WALT_REFRESH_TOKEN"]
        assert "длина" in report["WALT_REFRESH_TOKEN"]
        assert report["WALT_CLIENT"] == "виден: 391306219"
    finally:
        os.environ.pop("WALT_REFRESH_TOKEN", None)
        os.environ.pop("WALT_CLIENT", None)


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
