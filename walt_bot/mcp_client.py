"""MCP-клиент к Walt.

Официальная библиотека `mcp` умеет streamable HTTP. Имена инструментов у Walt
известны (см. broker.KNOWN), но если он их поменяет — broker ищет по подстрокам,
а /tools в боте показывает реальный список.

Авторизация: Walt принимает только OAuth-bearer. Токен берём из TokenStore,
перед каждым вызовом проверяем срок и при истечении обновляем, а если сервер
всё равно отказал — переподключаемся с новым токеном и повторяем вызов один раз.

Ошибка подключения не теряется: она лежит в `last_error` и её показывает /tools,
чтобы не гадать по общему «MCP не подключён».
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from typing import Any

import httpx

log = logging.getLogger(__name__)


class MCPError(RuntimeError):
    pass


class WaltMCP:
    def __init__(self, url: str, token: str = "", tokens=None):
        self.url = url
        self.token = token
        self.tokens = tokens          # walt_auth.TokenStore (может быть None)
        self.last_error: str | None = None
        self._stack: AsyncExitStack | None = None
        self._session = None
        self._tools: list[dict] = []
        self._bearer = token

    async def _current_bearer(self, force: bool = False) -> str:
        if self.token:
            return self.token
        if self.tokens is not None:
            return await self.tokens.access(force=force)
        return ""

    async def connect(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        self._bearer = await self._current_bearer()
        stack = AsyncExitStack()
        headers = {}
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._bearer}"

        try:
            read, write, _ = await stack.enter_async_context(
                streamablehttp_client(self.url, headers=headers)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools = await session.list_tools()
        except BaseException as e:
            # anyio на 401 отдаёт в точку ожидания один CancelledError, а настоящая
            # ошибка (HTTPStatusError) вылезает только при закрытии task-group.
            # Поэтому закрываемся и ищем причину там, а не в CancelledError.
            close_err: BaseException | None = None
            try:
                await stack.aclose()
            except BaseException as ce:
                close_err = ce
            err = _readable(_find_http(close_err or e) or e)
            self.last_error = _explain(err)
            raise err from None

        self._stack = stack
        self._session = session
        self._tools = [
            {"name": t.name, "description": (t.description or "")[:300],
             "schema": getattr(t, "inputSchema", None)}
            for t in tools.tools
        ]
        self.last_error = None
        log.info("Walt MCP: подключено, инструментов %d", len(self._tools))

    async def close(self):
        stack, self._stack = self._stack, None
        self._session = None
        if not stack:
            return
        try:
            await stack.aclose()
        except asyncio.CancelledError:
            raise
        except BaseException as e:
            log.debug("MCP: закрытие сессии с ошибкой: %s", _leaf(e))

    @property
    def tools(self) -> list[dict]:
        return self._tools

    def find(self, *needles: str) -> str | None:
        """Ищет инструмент, в имени и описании которого есть все подстроки."""
        for t in self._tools:
            hay = (t["name"] + " " + t.get("description", "")).lower()
            if all(n.lower() in hay for n in needles):
                return t["name"]
        return None

    def find_exact(self, name: str) -> str | None:
        for t in self._tools:
            if t["name"] == name:
                return name
        return None

    async def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        if not self._session:
            raise MCPError(self.last_error or "MCP не подключён")
        await self._ensure_fresh()
        try:
            return await self._call_once(name, args)
        except Exception as e:
            if self.tokens is None or self.token:
                raise
            log.warning("MCP call %s отказал (%s) — обновляю токен и повторяю", name, type(e).__name__)
            await self.close()
            self._bearer = await self.tokens.access(force=True)
            await self.connect()
            return await self._call_once(name, args)

    async def _ensure_fresh(self):
        """Если access-токен успел обновиться — сессия с новым bearer."""
        if self.tokens is None or self.token:
            return
        fresh = await self.tokens.access()
        if fresh and fresh != self._bearer:
            log.info("Walt: токен обновился — переподключаюсь")
            await self.close()
            await self.connect()

    async def _call_once(self, name: str, args: dict[str, Any] | None = None) -> Any:
        log.info("MCP call %s %s", name, json.dumps(args or {}, ensure_ascii=False)[:400])
        try:
            result = await self._session.call_tool(name, args or {})
        except httpx.HTTPStatusError as e:
            raise MCPError(f"HTTP {e.response.status_code}: {e.response.text[:200]}") from e
        parts: list[str] = []
        for block in getattr(result, "content", []) or []:
            text = getattr(block, "text", None)
            if text:
                parts.append(text)
        raw = "\n".join(parts)
        if getattr(result, "isError", False):
            raise MCPError(raw or "инструмент вернул ошибку")
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return {"raw": raw}


def _leaf(exc: BaseException) -> BaseException:
    """Достаёт настоящую ошибку из ExceptionGroup, которым anyio оборачивает всё."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _find_http(exc: BaseException) -> httpx.HTTPStatusError | None:
    """Ищет HTTP-ошибку во всём дереве ExceptionGroup."""
    stack = [exc]
    while stack:
        e = stack.pop()
        if isinstance(e, httpx.HTTPStatusError):
            return e
        if isinstance(e, BaseExceptionGroup):
            stack.extend(e.exceptions)
    return None


def _readable(exc: BaseException) -> MCPError:
    e = _leaf(exc)
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 401:
            return MCPError(
                "Walt отклонил токен (401): Authenticate with Walt. "
                f"Токен-эндпоинт: {getattr(e.request, 'url', '')}"
            )
        if code == 403:
            return MCPError(
                "Walt: 403 — токен без нужного scope (нужен perps.readonly, для торговли perps.trade)"
            )
        return MCPError(f"Walt: HTTP {code} — {e.response.text[:200]}")
    return MCPError(f"{type(e).__name__}: {e}")


def _explain(err: MCPError) -> str:
    """Короткая подсказка рядом с настоящей ошибкой — что именно проверить."""
    text = str(err)
    if "401" in text or "Authenticate with Walt" in text:
        return (text + "\n→ проверь /mcp: видны ли WALT_CLIENT и WALT_REFRESH_TOKEN "
                       "и проходит ли обмен токена")
    if "403" in text:
        return text + "\n→ у агента нет прав на торговлю: выдай perps.trade в Walt и войди заново"
    return text
