"""Настройки из .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

# Публичный MCP-эндпоинт Walt (агентная торговля перпетуалами).
DEFAULT_MCP_URL = "https://wallettg.net/bot-relay/public-api/mcp"
# Токен-эндпоинт Walt (OAuth 2.1, публичный клиент, PKCE). В документации Walt
# он же отдаётся discovery-документом; здесь как значение по умолчанию, чтобы
# не делать лишний запрос при каждом обновлении токена.
DEFAULT_TOKEN_URL = "https://wallettg.net/bot-relay/public-api/oauth/v1/token"

# Пары по умолчанию: BTC + три, которые добавили.
DEFAULT_SYMBOLS = "BTCUSDT,ZECUSDT,SOLUSDT,HYPEUSDT"


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _b(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _first_env(*names: str) -> str:
    """Первая непустая переменная из списка.

    Walt в разных местах называет одну и ту же переменную по-разному, а хостинг
    (bothost) показывает её в UI сокращённо: на практике приходит `WALT_CLIENT`,
    а не `WALT_CLIENT_ID`. Читаем оба, иначе client_id оказывается пустым и
    обмен refresh-токена падает.
    """
    for name in names:
        raw = (os.getenv(name) or "").strip()
        if raw:
            return raw
    return ""


def parse_symbols(raw: str) -> list[str]:
    """'btcusdt, zecusdt;solusdt' -> ['BTCUSDT', 'ZECUSDT', 'SOLUSDT'] без повторов."""
    out: list[str] = []
    for part in (raw or "").replace(";", ",").replace(" ", ",").split(","):
        sym = part.strip().upper()
        if sym and sym not in out:
            out.append(sym)
    return out


@dataclass
class Config:
    bot_token: str = os.getenv("BOT_TOKEN", "")

    mcp_url: str = os.getenv("WALT_MCP_URL") or DEFAULT_MCP_URL
    mcp_token: str = os.getenv("WALT_MCP_TOKEN", "")
    account_id: str = os.getenv("WALT_ACCOUNT_ID", "")

    # Walt не принимает статический ключ: MCP закрыт OAuth 2.1 (PKCE S256,
    # публичный клиент, refresh_token). Вход делается один раз командой
    # `python -m walt_bot.walt_auth`, дальше бот живёт на refresh-токене.
    # WALT_CLIENT — имя, которое реально приходит из переменных bothost.
    oauth_client_id: str = _first_env("WALT_CLIENT_ID", "WALT_CLIENT", "WALT_CLIENTID")
    oauth_refresh_token: str = os.getenv("WALT_REFRESH_TOKEN", "")
    oauth_scopes: str = os.getenv("WALT_SCOPES", "perps.readonly perps.trade")
    oauth_token_url: str = os.getenv("WALT_TOKEN_URL") or DEFAULT_TOKEN_URL
    auth_port: int = _i("WALT_AUTH_PORT", 8765)
    token_file: str = os.getenv("WALT_TOKEN_FILE", "")

    exchange: str = (os.getenv("MARKET_EXCHANGE") or "binance").lower()
    symbol: str = os.getenv("MARKET_SYMBOL", "BTCUSDT").upper()
    symbols: list[str] = field(default_factory=list)
    timeframe: str = os.getenv("TIMEFRAME", "1h")

    level: float = _f("LEVEL", 0.0)
    level_lookback_h: int = _i("LEVEL_LOOKBACK_H", 24)
    ema_len: int = _i("EMA_LEN", 200)

    oi_growth_min_pct: float = _f("OI_GROWTH_MIN_PCT", 0.5)
    max_funding_long_pct: float = _f("MAX_FUNDING_LONG_PCT", 0.01)
    max_funding_short_pct: float = _f("MAX_FUNDING_SHORT_PCT", 0.01)

    stop_pct_min: float = _f("STOP_PCT_MIN", 1.0)
    stop_pct: float = _f("STOP_PCT", 2.0)
    stop_atr_mult: float = _f("STOP_ATR_MULT", 1.5)
    trail_atr_mult: float = _f("TRAIL_ATR_MULT", 2.0)
    rr_min: float = _f("RR_MIN", 2.2)
    max_hold_h: int = _i("MAX_HOLD_H", 72)
    margin_risk_max: float = _f("MARGIN_RISK_MAX", 0.25)
    leverage_hard_cap: float = _f("LEVERAGE_HARD_CAP", 25.0)
    margin_usdt: float = _f("MARGIN_USDT", 50.0)

    max_trades_per_day: int = _i("MAX_TRADES_PER_DAY", 3)
    max_notional_usdt: float = _f("MAX_NOTIONAL_USDT", 500.0)

    dry_run: bool = _b("DRY_RUN", True)
    check_interval_sec: int = _i("CHECK_INTERVAL_SEC", 60)
    allowed_chat_ids: list[int] = field(default_factory=list)

    @property
    def pairs(self) -> list[str]:
        """Все пары, которые бот ведёт. Первая — «основная» (для /level без аргумента)."""
        return self.symbols or [self.symbol]

    @property
    def leverage(self) -> float:
        """Плечо ≤ 25 / стоп_%. И не выше жёсткого потолка."""
        if self.stop_pct <= 0:
            return 1.0
        by_stop = 25.0 / self.stop_pct
        return max(1.0, min(self.leverage_hard_cap, by_stop))

    def warn(self) -> list[str]:
        problems = []
        if not self.bot_token:
            problems.append("BOT_TOKEN не задан")
        if not self.mcp_token and not self.oauth_refresh_token:
            problems.append(
                "доступа к Walt нет: пусто WALT_MCP_TOKEN и WALT_REFRESH_TOKEN — "
                "сначала `python -m walt_bot.walt_auth`"
            )
        if self.oauth_refresh_token and not self.oauth_client_id:
            problems.append(
                "WALT_REFRESH_TOKEN задан, а client id пуст — нужен WALT_CLIENT "
                "(или WALT_CLIENT_ID): без него Walt не обменяет refresh-токен"
            )
        if not self.allowed_chat_ids:
            problems.append(
                "ALLOWED_CHAT_IDS пуст — бот ответит только своим chat id и не пустит дальше"
            )
        if not self.pairs:
            problems.append("список пар пуст: задай MARKET_SYMBOLS")
        if self.stop_pct < self.stop_pct_min:
            problems.append(f"STOP_PCT={self.stop_pct} меньше минимума {self.stop_pct_min}")
        if self.margin_risk_max > 0.25:
            problems.append("MARGIN_RISK_MAX больше 25% — нарушает стратегию")
        if self.rr_min < 2.2:
            problems.append("RR_MIN меньше 2.2 — нарушает проверенную настройку")
        if not 0.3 <= self.oi_growth_min_pct <= 1.0:
            problems.append(f"OI_GROWTH_MIN_PCT={self.oi_growth_min_pct} вне проверенного диапазона 0.3–1.0")
        return problems


CFG = Config()

_raw_chats = (os.getenv("ALLOWED_CHAT_IDS") or "").replace(" ", "")
if _raw_chats:
    CFG.allowed_chat_ids = [int(x) for x in _raw_chats.split(",") if x.lstrip("-").isdigit()]

# MARKET_SYMBOLS — список пар; MARKET_SYMBOL остаётся для совместимости (одна пара).
CFG.symbols = parse_symbols(
    os.getenv("MARKET_SYMBOLS") or os.getenv("MARKET_SYMBOL") or DEFAULT_SYMBOLS
)
if CFG.symbols:
    CFG.symbol = CFG.symbols[0]
