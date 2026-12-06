"""OAuth 2.1 для MCP-эндпоинта Walt.

MCP Walt не принимает статический ключ. Проверка эндпоинта:

    POST /bot-relay/public-api/mcp  ->  401
    WWW-Authenticate: Bearer resource_metadata=".../oauth/v1/protected-resource"

Метаданные сервера авторизации (проверено на живом эндпоинте):

    authorization_endpoint  .../oauth/v1/authorize   (только response_type=code)
    token_endpoint          .../oauth/v1/token
    registration_endpoint   .../oauth/v1/register    (динамическая регистрация)
    code_challenge_methods  S256   (без PKCE — 400)
    grant_types             authorization_code, refresh_token
    token_endpoint_auth     none   (публичный клиент, без client_secret)
    scopes                  perps.readonly, perps.trade

Из этого следует главное: client_credentials нет, значит токен нельзя получить
без человека. Вход делается один раз — в Telegram Wallet подтверждается запрос,
страница согласия редиректит на redirect_uri с кодом. Дальше бот живёт на
refresh-токене и обновляет access сам.

    python -m walt_bot.walt_auth            # вход через браузер (localhost:8765)
    python -m walt_bot.walt_auth --paste    # вставить URL редиректа руками
    python -m walt_bot.walt_auth --print-url  # только выдать ссылку, без ожидания

После входа скрипт печатает WALT_CLIENT_ID и WALT_REFRESH_TOKEN — их нужно
положить в переменные окружения на хостинге (bothost), тогда контейнеру не
нужен файл с токенами.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .config import CFG, DEFAULT_MCP_URL

log = logging.getLogger(__name__)

CALLBACK_PATH = "/callback"
DEFAULT_TOKEN_FILE = Path(__file__).resolve().parents[1] / "data" / "walt_oauth.json"


class AuthError(RuntimeError):
    pass


# ------------------------------------------------------------------ discovery
def _header_param(header: str, name: str) -> str | None:
    """Достаёт параметр из WWW-Authenticate: Bearer a="b", c="d"."""
    marker = f'{name}="'
    i = header.find(marker)
    if i < 0:
        return None
    start = i + len(marker)
    end = header.find('"', start)
    return header[start:end] if end > 0 else None


async def discover(mcp_url: str | None = None) -> dict:
    """Возвращает метаданные сервера авторизации по RFC 8414.

    Идём тем же путём, что и MCP-клиенты: неавторизованный запрос отдаёт 401 со
    ссылкой на protected-resource, оттуда берём issuer.
    """
    mcp_url = mcp_url or CFG.mcp_url or DEFAULT_MCP_URL
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as c:
        probe = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "walt-trading-bot", "version": "1"}},
        }
        r = await c.post(mcp_url, json=probe,
                         headers={"Content-Type": "application/json",
                                  "Accept": "application/json, text/event-stream"})
        resource_meta_url = _header_param(r.headers.get("www-authenticate", ""), "resource_metadata")
        issuer = ""
        if resource_meta_url:
            pr = await c.get(resource_meta_url)
            if pr.status_code == 200:
                issuer = (pr.json().get("authorization_servers") or [""])[0]
        if not issuer:
            raise AuthError(
                "не смог определить сервер авторизации Walt "
                f"(HTTP {r.status_code} на {mcp_url}). Проверь WALT_MCP_URL."
            )

        parsed = urlparse(issuer.rstrip("/"))
        well_known = (f"{parsed.scheme}://{parsed.netloc}"
                      f"/.well-known/oauth-authorization-server{parsed.path}")
        meta = await c.get(well_known)
        if meta.status_code != 200:
            raise AuthError(f"метаданные OAuth недоступны: {well_known} -> HTTP {meta.status_code}")
        data = meta.json()
    for key in ("authorization_endpoint", "token_endpoint"):
        if not data.get(key):
            raise AuthError(f"в метаданных Walt нет {key}")
    data.setdefault("issuer", issuer)
    log.info("OAuth Walt: issuer %s, scopes %s", data.get("issuer"), data.get("scopes_supported"))
    return data


async def register_client(meta: dict, redirect_uri: str, scopes: str) -> str:
    """Динамическая регистрация публичного клиента (RFC 7591)."""
    url = meta.get("registration_endpoint")
    if not url:
        raise AuthError("Walt не отдал registration_endpoint — зарегистрируй клиента вручную")
    body = {
        "client_name": "walt-trading-bot",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": scopes,
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(url, json=body)
    if r.status_code not in (200, 201):
        raise AuthError(f"регистрация клиента не прошла: HTTP {r.status_code} {r.text[:200]}")
    client_id = r.json().get("client_id")
    if not client_id:
        raise AuthError("Walt не вернул client_id")
    return client_id


# ------------------------------------------------------------------ PKCE
def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).decode().rstrip("=")
    return verifier, challenge


def authorize_url(meta: dict, client_id: str, redirect_uri: str, scopes: str,
                  state: str, challenge: str) -> str:
    q = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{meta['authorization_endpoint']}?{urlencode(q)}"


# ------------------------------------------------------------------ токены
def token_path() -> Path:
    return Path(CFG.token_file) if CFG.token_file else DEFAULT_TOKEN_FILE


class TokenStore:
    """Access-токен Walt: из файла, из .env или обновлением по refresh-токену.

    Refresh-токен Walt ротируется, поэтому каждый обновлённый токен сразу
    сохраняется на диск (в data/, этот каталог bothost сохраняет между
    пересборками). Если записать нельзя — работаем на том, что есть в памяти,
    но после рестарта понадобится свежий WALT_REFRESH_TOKEN.
    """

    def __init__(self, path: Path | str | None = None, client_id: str = "",
                 refresh_token: str = "", scopes: str = "", meta: dict | None = None,
                 token_url: str | None = None):
        self.path = Path(path) if path else token_path()
        self.client_id = client_id
        self.refresh_token = refresh_token
        self.scopes = scopes
        self.meta = meta
        # Токен-эндпоинт берём из настроек: Walt документирует его как постоянный,
        # а discovery на каждом обновлении — лишний запрос и лишняя точка отказа.
        self.token_url = token_url or CFG.oauth_token_url
        self.access_token = ""
        self.expires_at = 0.0
        self._lock = asyncio.Lock()
        self.load()

    # ---- файл
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            log.warning("файл токенов не прочитан (%s): %s", self.path, e)
            return
        self.client_id = self.client_id or d.get("client_id", "")
        self.refresh_token = self.refresh_token or d.get("refresh_token", "")
        self.access_token = d.get("access_token", "") or self.access_token
        self.expires_at = float(d.get("expires_at") or 0)
        self.meta = self.meta or d.get("meta")
        self.scopes = d.get("scope") or self.scopes

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "client_id": self.client_id,
            "refresh_token": self.refresh_token,
            "access_token": self.access_token,
            "expires_at": self.expires_at,
            "scope": self.scopes,
            "issuer": (self.meta or {}).get("issuer"),
            "saved_at": int(time.time()),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @property
    def configured(self) -> bool:
        return bool(self.refresh_token or self.access_token)

    # ---- сеть
    async def _metadata(self) -> dict:
        if not self.meta:
            self.meta = await discover(CFG.mcp_url or DEFAULT_MCP_URL)
        return self.meta

    async def access(self, force: bool = False) -> str:
        async with self._lock:
            if not force and self.access_token and time.time() < self.expires_at - 120:
                return self.access_token
            if not self.refresh_token:
                if self.access_token:
                    return self.access_token          # статический ключ, обновлять нечего
                raise AuthError(
                    "нет доступа к Walt: пуст WALT_REFRESH_TOKEN — пройди один раз "
                    "`python -m walt_bot.walt_auth` и положи токен в переменные окружения"
                )
            await self._refresh()
            return self.access_token

    async def _refresh(self) -> None:
        if not self.client_id:
            raise AuthError(
                "client id пуст — Walt не обменяет refresh-токен без client_id. "
                "Задай WALT_CLIENT (можно и WALT_CLIENT_ID): без него обмен всегда "
                "отвечает invalid_client/invalid_grant."
            )
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
        }
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(self.token_url, data=payload,
                             headers={"Accept": "application/json"})
        if r.status_code != 200:
            raise AuthError(_token_error(r))
        self._apply(r.json())
        log.info("Walt: access-токен обновлён, живёт ещё %s c", int(self.expires_at - time.time()))

    def _apply(self, data: dict) -> None:
        if not data.get("access_token"):
            raise AuthError("Walt вернул ответ без access_token")
        self.access_token = data["access_token"]
        # ротация: новый refresh-токен обязателен, старый после обмена недействителен
        if data.get("refresh_token"):
            self.refresh_token = data["refresh_token"]
        self.expires_at = time.time() + int(data.get("expires_in") or 3600)
        if data.get("scope"):
            self.scopes = data["scope"]
        try:
            self.save()
        except OSError as e:
            log.warning("не смог сохранить токены в %s: %s", self.path, e)


def build_store() -> TokenStore:
    """Единая точка: статический ключ, refresh-токен из env и файл с диска."""
    return TokenStore(
        path=token_path(),
        client_id=CFG.oauth_client_id,
        refresh_token=CFG.oauth_refresh_token,
        scopes=CFG.oauth_scopes,
        token_url=CFG.oauth_token_url,
    )


def env_report() -> list[tuple[str, str]]:
    """Что процесс реально видит в окружении.

    Секреты показываем только длиной: по ним видно, доехала переменная или нет,
    но само значение в логи и в чат не попадает. Client id секретом не является
    (публичный клиент OAuth), поэтому его печатаем целиком — по нему сразу
    видно, тот ли агент.
    """

    def show(name: str, secret: bool) -> str:
        raw = (os.getenv(name) or "").strip()
        if not raw:
            return "НЕ виден"
        return f"виден (длина {len(raw)})" if secret else f"виден: {raw}"

    return [
        ("WALT_CLIENT", show("WALT_CLIENT", False)),
        ("WALT_CLIENT_ID", show("WALT_CLIENT_ID", False)),
        ("WALT_REFRESH_TOKEN", show("WALT_REFRESH_TOKEN", True)),
        ("WALT_MCP_TOKEN", show("WALT_MCP_TOKEN", True)),
        ("WALT_MCP_URL", show("WALT_MCP_URL", False)),
        ("WALT_TOKEN_FILE", show("WALT_TOKEN_FILE", False)),
        ("ALLOWED_CHAT_IDS", show("ALLOWED_CHAT_IDS", False)),
    ]


def _token_error(r: httpx.Response) -> str:
    """Настоящая причина отказа Walt вместо общего текста."""
    code = desc = ""
    try:
        data = r.json()
        code = str(data.get("error") or "")
        desc = str(data.get("error_description") or "")
    except ValueError:
        pass
    head = f"обмен refresh-токена Walt не прошёл: HTTP {r.status_code}"
    if code or desc:
        head += f" — {code}: {desc}".rstrip(": ")
    else:
        head += f" — {r.text[:300]}"
    if code == "invalid_grant":
        head += ("\n→ refresh-токен истёк или отозван (живёт 30 дней) либо client_id "
                 "не тот, с которым его выдавали. Пройди вход заново: "
                 "`python -m walt_bot.walt_auth`")
    elif code == "invalid_client":
        head += "\n→ Walt не знает такой client id: сверь WALT_CLIENT (WALT_CLIENT_ID)"
    return head


# ------------------------------------------------------------------ вход
class _Callback(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != CALLBACK_PATH:
            self.send_error(404)
            return
        q = parse_qs(parsed.query)
        if q.get("error"):
            self.server.result = {"error": q["error"][0],
                                  "desc": (q.get("error_description") or [""])[0]}
        else:
            self.server.result = {"code": (q.get("code") or [""])[0],
                                  "state": (q.get("state") or [""])[0]}
        body = ("<html><meta charset='utf-8'><body style='font:16px sans-serif;padding:40px'>"
                "<h3>Готово</h3><p>Можно закрыть вкладку и вернуться в терминал.</p>"
                "</body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # тишина в консоли
        pass


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


async def _wait_callback(port: int, state: str, timeout: float = 600) -> str:
    server = HTTPServer(("127.0.0.1", port), _Callback)
    server.result = None
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"\nЖду подтверждения в Telegram Wallet (до {int(timeout / 60)} мин)…")
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if server.result:
                break
            await asyncio.sleep(0.5)
    finally:
        server.shutdown()
    res = server.result
    if not res:
        raise AuthError("время ожидания истекло — запусти вход заново")
    if res.get("error"):
        raise AuthError(f"Walt отклонил вход: {res['error']} {res.get('desc') or ''}".strip())
    if res.get("state") and res["state"] != state:
        raise AuthError("state не совпал — вход прерван (возможна подмена запроса)")
    if not res.get("code"):
        raise AuthError("в редиректе нет кода")
    return res["code"]


async def _read_pasted() -> str:
    print("\nВставь URL, на который перекинуло браузер (там ?code=…), и Enter:")
    raw = (await asyncio.to_thread(sys.stdin.readline)).strip()
    if not raw:
        raise AuthError("пусто")
    q = parse_qs(urlparse(raw).query)
    if q.get("code"):
        return q["code"][0]
    return raw          # пользователь вставил сам код


async def _exchange(meta: dict, client_id: str, code: str, verifier: str,
                    redirect_uri: str) -> dict:
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(meta["token_endpoint"], data=payload,
                         headers={"Accept": "application/json"})
    if r.status_code != 200:
        raise AuthError(f"обмен кода на токен не прошёл: HTTP {r.status_code} {r.text[:300]}")
    return r.json()


async def _client_problem(url: str) -> str:
    """Проверяет, что Walt знает клиента и принимает redirect_uri.

    Пустая строка — всё в порядке (Walt отдаёт страницу согласия или редирект на
    неё). Иначе возвращает текст причины: `OAuth client is not registered` и т.п.
    Без этой проверки человек узнаёт о проблеме уже в браузере.
    """
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as c:
        r = await c.get(url, headers={"Accept": "text/html"})
    if r.status_code in (200, 302):
        return ""
    text = (r.text or "").strip()
    low = text.lower()
    marks = ("not registered", "invalid_client", "unknown client",
             "invalid redirect", "redirect_uri")
    if any(m in low for m in marks):
        return f"HTTP {r.status_code}: {text[:200]}"
    return ""


async def login(print_only: bool = False, paste: bool = False) -> TokenStore:
    mcp_url = CFG.mcp_url or DEFAULT_MCP_URL
    print(f"MCP: {mcp_url}")
    meta = await discover(mcp_url)
    print(f"issuer: {meta.get('issuer')}   scopes: {CFG.oauth_scopes}")

    port = CFG.auth_port
    redirect_uri = f"http://127.0.0.1:{port}{CALLBACK_PATH}"
    store = TokenStore(client_id=CFG.oauth_client_id, scopes=CFG.oauth_scopes, meta=meta)
    if not store.client_id:
        store.client_id = await register_client(meta, redirect_uri, CFG.oauth_scopes)
        store.save()
        print(f"клиент зарегистрирован: {store.client_id}")
    else:
        print(f"клиент из WALT_CLIENT_ID: {store.client_id}")

    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(16)
    url = authorize_url(meta, store.client_id, redirect_uri, CFG.oauth_scopes,
                        state, challenge)

    # В WALT_CLIENT_ID может лежать не OAuth-клиент Walt, а Telegram id: тогда
    # браузер показывает «OAuth client is not registered». Проверяем заранее и
    # регистрируем публичного клиента сами (RFC 7591), не гоняя человека по кругу.
    problem = await _client_problem(url)
    if problem:
        print(f"\nWalt не принимает клиента {store.client_id}: {problem}")
        print("регистрирую нового клиента через Dynamic Client Registration…")
        store.client_id = await register_client(meta, redirect_uri, CFG.oauth_scopes)
        store.save()
        print(f"клиент зарегистрирован: {store.client_id}")
        print("этот client id нужен на bothost в WALT_CLIENT_ID вместо старого")
        url = authorize_url(meta, store.client_id, redirect_uri, CFG.oauth_scopes,
                            state, challenge)
        again = await _client_problem(url)
        if again:
            print(f"и новый клиент не принят: {again}")

    print("\n1. Открой ссылку в браузере (можно на телефоне, где Telegram с Walt):")
    print(f"\n{url}\n")
    print("2. На странице «Confirm in Telegram» нажми кнопку — откроется Telegram Wallet.")
    print("3. Подтверди запрос. Браузер вернётся на localhost с кодом, скрипт его поймает.")
    if print_only:
        print("\n--print-url: на этом останавливаюсь, токенов не получил.")
        return store

    if paste or not _port_free(port):
        if not paste:
            print(f"\nпорт {port} занят — переключаюсь на вставку URL руками")
        code = await _read_pasted()
    else:
        code = await _wait_callback(port, state)

    tokens = await _exchange(meta, store.client_id, code, verifier, redirect_uri)
    store._apply(tokens)
    print(f"\n✅ вход выполнен, токены в {store.path}")
    print(f"   scopes: {store.scopes}")
    print("\nПеременные для хостинга (bothost → Переменные окружения):")
    print(f"   WALT_CLIENT_ID={store.client_id}")
    print(f"   WALT_REFRESH_TOKEN={store.refresh_token}")
    print("\nЗначения секретные: не в git и не в чат.")
    return store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Вход в Walt по OAuth (однократно)")
    ap.add_argument("--print-url", action="store_true", help="только выдать ссылку")
    ap.add_argument("--paste", action="store_true", help="вставить URL редиректа вручную")
    args = ap.parse_args()
    try:
        asyncio.run(login(print_only=args.print_url, paste=args.paste))
    except AuthError as e:
        print(f"\n✖ {e}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
