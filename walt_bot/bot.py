"""Telegram-бот: состояние, сигналы, подтверждение сделки."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date
from html import escape

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .broker import Broker
from .config import CFG
from .market import Market
from .mcp_client import MCPError, WaltMCP
from .paper import PaperLedger
from .risk import build_plan
from .strategy import auto_level, evaluate
from .walt_auth import build_store, env_report

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("walt-bot")

market = Market(CFG.exchange)
# Статический ключ Walt (если его выдали) важнее OAuth: он не истекает.
mcp = WaltMCP(CFG.mcp_url, CFG.mcp_token,
              tokens=None if CFG.mcp_token else build_store())
broker = Broker(mcp, CFG)

paper = PaperLedger()

# Ручной уровень — свой у каждой пары (/level ZECUSDT 640). Ноль = авто:
# авто-уровень пересчитывается на каждом снимке, иначе значение, посчитанное
# один раз, навсегда застывает и сделки идут не по стратегии.
state = {"manual_levels": {}, "trades_today": 0, "day": date.today()}
_pending: dict[int, dict] = {}

dp = Dispatcher()


def pairs() -> list[str]:
    return CFG.pairs


def level_for(symbol: str) -> float:
    return state["manual_levels"].get(symbol, 0.0)


def _chat_id(event) -> int | None:
    if isinstance(event, Message):
        return event.chat.id
    if isinstance(event, CallbackQuery):
        return event.message.chat.id if event.message else None
    return None


def allowed(event) -> bool:
    """Пустой ALLOWED_CHAT_IDS — закрыто для всех: это деньги, а не демо."""
    cid = _chat_id(event)
    return cid is not None and cid in CFG.allowed_chat_ids


class Access(BaseMiddleware):
    """Не пускает чужих и подсказывает chat id владельцу при первом запуске."""

    async def __call__(self, handler, event, data):
        if allowed(event):
            return await handler(event, data)
        cid = _chat_id(event)
        try:
            if isinstance(event, CallbackQuery):
                await event.answer("Нет доступа", show_alert=True)
            else:
                await event.answer(
                    "Доступ закрыт.\n"
                    f"Ваш chat id: <code>{cid}</code>\n"
                    "Добавь его в ALLOWED_CHAT_IDS и перезапусти бота.",
                    parse_mode="HTML")
        except Exception:
            log.exception("не смог ответить отказом")
        return None


dp.message.middleware(Access())
dp.callback_query.middleware(Access())


def _bump_trades():
    if state["day"] != date.today():
        state["day"] = date.today()
        state["trades_today"] = 0
    state["trades_today"] += 1


def _short(e: BaseException) -> str:
    text = str(e).strip() or type(e).__name__
    return escape(text[:300])


async def _snap(symbol: str):
    return await market.snapshot(symbol, CFG.timeframe)


async def _atr_hour(candles) -> float | None:
    """ATR часовых свечей — для стопа и трейлинга."""
    if len(candles) < 15:
        return None
    trs = []
    for i in range(len(candles) - 14, len(candles)):
        c, pc = candles[i], candles[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - pc.close), abs(c.low - pc.close)))
    return sum(trs) / len(trs)


async def _evaluate(symbol: str):
    """(снимок, сигнал) по паре. Ошибка рынка — понятным текстом."""
    snap = await _snap(symbol)
    return snap, evaluate(snap, CFG, level_for(symbol) or None)


# ---------------------------------------------------------------- команды
@dp.message(CommandStart())
async def start(m: Message):
    mode = "🧪 DRY-RUN (не торгует)" if CFG.dry_run else "⚠️ БОЕВОЙ РЕЖИМ"
    walt = "подключён" if mcp.tools else "НЕ подключён — /mcp покажет причину"
    await m.answer(
        f"<b>Walt Trading Bot</b>\n{mode}\nWalt MCP: {walt}\n\n"
        f"Пары: {', '.join(pairs())} · ТФ: {CFG.timeframe} · данные: {CFG.exchange}\n"
        f"Стоп {CFG.stop_atr_mult}×ATR · R:R ≥ {CFG.rr_min} · риск ≤ {CFG.margin_risk_max:.0%} маржи · "
        f"плечо ≤ {CFG.leverage:g}x · трейлинг {CFG.trail_atr_mult}×ATR\n\n"
        "/status — рынок и условия по всем парам\n"
        "/signal — прогнать стратегию\n"
        "/plan — расчёт сделки без ордера\n"
        "/trade [ПАРА] — исполнить (с подтверждением)\n"
        "/positions — открытые позиции\n"
        "/tools — инструменты Walt\n"
        "/mcp — проверка подключения по шагам\n"
        "/paper — статистика бумажных сделок\n"
        "/journal — последние бумажные сделки\n"
        "/level [ПАРА] 68500 — задать уровень (или auto)\n"
        "/dry — переключить режим",
        parse_mode="HTML",
    )


@dp.message(Command("status"))
async def status(m: Message):
    blocks = []
    for sym in pairs():
        try:
            snap = await _snap(sym)
        except Exception as e:
            blocks.append(f"<b>{sym}</b> — рынок недоступен: <code>{_short(e)}</code>")
            continue
        manual = level_for(sym)
        lvl = manual or auto_level(snap, CFG.level_lookback_h)
        lvl_txt = f"{lvl:,.2f}" + ("" if manual else " (авто, 24ч)")
        blocks.append(
            f"<b>{snap.symbol}</b>  {snap.price:,.4f}\n"
            f"закрытие 1h: {snap.last_close:,.4f} (пред. {snap.prev_close:,.4f})\n"
            f"24ч: {snap.low_24h:,.4f} — {snap.high_24h:,.4f}\n"
            f"OI: {snap.open_interest:,.0f} ({snap.oi_change_pct:+.2f}% / 1ч)\n"
            f"фандинг: {snap.funding_pct:+.4f}% / 8ч\n"
            f"уровень: {lvl_txt}"
        )
    await m.answer("\n\n".join(blocks)[:4000], parse_mode="HTML")


@dp.message(Command("signal"))
async def signal(m: Message):
    blocks = []
    for sym in pairs():
        try:
            snap, sig = await _evaluate(sym)
        except Exception as e:
            blocks.append(f"<b>{sym}</b> — <code>{_short(e)}</code>")
            continue
        head = "🟢 сигнал есть" if sig.ready else "⚪ условий нет"
        blocks.append(f"<b>{sym}</b> — {head}\n<code>{escape(sig.report())}</code>")
    await m.answer("\n\n".join(blocks)[:4000], parse_mode="HTML")


@dp.message(Command("plan"))
async def plan_cmd(m: Message):
    blocks = []
    for sym in pairs():
        try:
            snap, sig = await _evaluate(sym)
        except Exception as e:
            blocks.append(f"<b>{sym}</b> — <code>{_short(e)}</code>")
            continue
        if not sig.ready:
            blocks.append(f"<b>{sym}</b> — сделки нет\n<code>{escape(sig.report())}</code>")
            continue
        atr = await _atr_hour(snap.candles)
        plan = build_plan(sig.side, snap.price, CFG, atr)
        blocks.append(f"<b>{sym}</b>\n<code>{escape(plan.text())}</code>")
    await m.answer("\n\n".join(blocks)[:4000], parse_mode="HTML")


@dp.message(Command("trade"))
async def trade(m: Message):
    args = (m.text or "").split()[1:]
    want = args[0].upper() if args else ""
    if want and want not in pairs():
        await m.answer(f"Пары {want} нет в списке: {', '.join(pairs())}")
        return

    targets = [want] if want else pairs()
    ready: list[tuple[str, object, object]] = []
    blocks = []
    for sym in targets:
        try:
            snap, sig = await _evaluate(sym)
        except Exception as e:
            blocks.append(f"<b>{sym}</b> — <code>{_short(e)}</code>")
            continue
        if sig.ready:
            ready.append((sym, snap, sig))
        else:
            blocks.append(f"<b>{sym}</b> — не готово\n<code>{escape(sig.report())}</code>")

    if not ready:
        await m.answer("\n\n".join(blocks)[:4000] or "Нет данных", parse_mode="HTML")
        return
    if len(ready) > 1:
        names = "\n".join(f"· /trade {sym}" for sym, _, _ in ready)
        await m.answer(f"Сигнал сразу по нескольким парам — выбери одну:\n{names}")
        return

    sym, snap, sig = ready[0]
    atr = await _atr_hour(snap.candles)
    plan = build_plan(sig.side, snap.price, CFG, atr)
    if not plan.valid:
        await m.answer(f"<b>{sym}: сделка отклонена геометрией</b>\n<code>{escape(plan.text())}</code>",
                       parse_mode="HTML")
        return
    if state["trades_today"] >= CFG.max_trades_per_day:
        await m.answer(f"Лимит сделок на сегодня: {CFG.max_trades_per_day}")
        return

    mode = "🧪 DRY-RUN — ордер не уйдёт" if CFG.dry_run else "⚠️ РЕАЛЬНЫЙ ОРДЕР"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data="go"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="no"),
    ]])
    _pending[m.chat.id] = {"plan": plan, "symbol": sym}
    await m.answer(f"{sym}\n{mode}\n<code>{escape(plan.text())}</code>\n\nПодтверждаешь?",
                   reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.in_({"go", "no"}))
async def on_confirm(cb: CallbackQuery):
    item = _pending.pop(cb.message.chat.id, None)
    if not item:
        await cb.answer("Устарело")
        return
    if cb.data == "no":
        await cb.message.edit_text("Отменено")
        await cb.answer()
        return

    plan = item["plan"]
    symbol = item.get("symbol") or CFG.symbol
    if CFG.dry_run:
        rec = paper.open(plan, symbol)
        await cb.message.edit_text(
            f"<b>DRY-RUN</b> — ордер не отправлен, записал в бумажный журнал:\n"
            f"<code>{escape(plan.text())}</code>\n\n"
            f"id {rec['id']} · закрою сам, когда цена дойдёт до стопа или тейка\n"
            "/paper — статистика, /journal — сделки", parse_mode="HTML")
        await cb.answer()
        return

    try:
        res = await broker.open(plan, symbol)
        _bump_trades()
        await cb.message.edit_text(
            f"<b>Ордер отправлен</b>\n<code>{escape(plan.text())}</code>\n\n"
            f"Ответ Walt: <code>{escape(str(res)[:600])}</code>", parse_mode="HTML")
    except MCPError as e:
        await cb.message.edit_text(f"Walt отказал: <code>{escape(str(e))}</code>", parse_mode="HTML")
    except Exception as e:
        log.exception("trade failed")
        await cb.message.edit_text(f"Ошибка исполнения: <code>{escape(f'{type(e).__name__}: {e}')}</code>",
                                   parse_mode="HTML")
    await cb.answer()


@dp.message(Command("positions"))
async def positions(m: Message):
    try:
        pos = await broker.positions()
    except Exception as e:
        await m.answer(f"Не смог прочитать позиции: <code>{_short(e)}</code>", parse_mode="HTML")
        return
    if not pos:
        await m.answer("Открытых позиций нет")
        return
    lines = [f"{p.side.upper()} {p.symbol} {p.size} @ {p.entry:,.4f}"
             + (f"  PnL {p.pnl:+.2f}" if p.pnl is not None else "") for p in pos]
    await m.answer("<code>" + escape("\n".join(lines)[:3500]) + "</code>", parse_mode="HTML")


@dp.message(Command("paper"))
async def paper_stats(m: Message):
    await m.answer(f"<b>Бумажный журнал</b>\n<code>{escape(paper.stats().text())}</code>",
                   parse_mode="HTML")


@dp.message(Command("journal"))
async def journal(m: Message):
    await m.answer(f"<b>Последние сделки</b>\n<code>{escape(paper.journal_text())}</code>",
                   parse_mode="HTML")


@dp.message(Command("tools"))
async def tools(m: Message):
    if not mcp.tools:
        err = mcp.last_error or "инструменты не пришли, причина не записана"
        await m.answer(
            "<b>MCP не подключён</b>\n"
            f"<code>{escape(err)}</code>\n\n"
            "Пошаговая проверка (env → обмен токена → initialize + tools/list): /mcp",
            parse_mode="HTML")
        return
    names = broker.names()
    found = "\n".join(f"{k}: {v or '— не найден'}" for k, v in names.items())
    listing = "\n".join(f"· {t['name']}" for t in mcp.tools[:40])
    await m.answer(f"<b>Маппинг</b>\n<code>{escape(found)}</code>\n\n"
                   f"<b>Все инструменты</b>\n<code>{escape(listing)}</code>",
                   parse_mode="HTML")


@dp.message(Command("mcp"))
async def mcp_check(m: Message):
    """Проверка связи с Walt по шагам — и настоящая ошибка на каждом шаге."""
    lines = ["<b>Walt MCP — по шагам</b>", "", "<b>1. Переменные окружения процесса</b>"]
    for name, state_txt in env_report():
        lines.append(f"· {name}: {escape(state_txt)}")
    lines.append("")

    lines.append("<b>2. Обмен токена</b>")
    store = mcp.tokens
    if CFG.mcp_token:
        lines.append("· WALT_MCP_TOKEN задан — используется статический ключ, обмен не нужен")
    elif store is None:
        lines.append("· ❌ TokenStore не создан")
    else:
        try:
            await store.access(force=True)
            ttl = max(0, int(store.expires_at - time.time()))
            lines.append(f"· ✅ access-токен получен, scope: {escape(store.scopes or 'не указан')}, живёт {ttl} c")
        except Exception as e:
            lines.append(f"· ❌ {type(e).__name__}: {escape(str(e))}")
    lines.append("")

    lines.append("<b>3. initialize + tools/list</b>")
    try:
        await mcp.connect()
        lines.append(f"· ✅ подключено, инструментов {len(mcp.tools)}")
    except Exception as e:
        lines.append(f"· ❌ {type(e).__name__}: {escape(str(e))}")
    if mcp.tools:
        mapping = broker.names()
        lines.append("· маппинг: " + escape(", ".join(f"{k}={v or '—'}" for k, v in mapping.items())))

    await m.answer("\n".join(lines)[:4000], parse_mode="HTML")


@dp.message(Command("level"))
async def set_level(m: Message):
    args = (m.text or "").split()[1:]
    if not args:
        lines = []
        for sym in pairs():
            val = level_for(sym)
            lines.append(f"{sym}: {val:,.4f}" if val else f"{sym}: авто (24ч)")
        await m.answer("Уровни\n<code>" + escape("\n".join(lines)) + "</code>\n\n"
                       "Пример: /level 68500 · /level ZECUSDT 640 · /level auto",
                       parse_mode="HTML")
        return

    symbol = args[0].upper()
    if symbol in pairs() and len(args) > 1:
        value_raw = args[1]
    elif symbol in pairs():
        val = level_for(symbol)
        await m.answer(f"{symbol}: " + (f"{val:,.4f}" if val else "авто (24ч)"))
        return
    else:
        symbol = pairs()[0]
        value_raw = args[0]

    raw = value_raw.replace(",", ".").replace(" ", "")
    if raw.lower() in {"auto", "0", "авто"}:
        state["manual_levels"].pop(symbol, None)
        await m.answer(f"{symbol}: уровень снова авто (середина 24ч диапазона)")
        return
    try:
        val = float(raw)
    except ValueError:
        await m.answer("Не понял число")
        return
    state["manual_levels"][symbol] = val
    await m.answer(f"{symbol}: уровень {val:,.4f}")


@dp.message(Command("dry"))
async def toggle_dry(m: Message):
    CFG.dry_run = not CFG.dry_run
    await m.answer("🧪 DRY-RUN включён" if CFG.dry_run else "⚠️ БОЕВОЙ режим включён")


# ---------------------------------------------------------------- фоновый монитор
async def monitor(bot: Bot):
    """Раз в CHECK_INTERVAL_SEC смотрит сигналы по всем парам (алерт не чаще раза в час)."""
    last_alert: dict[str, float] = {}
    while True:
        await asyncio.sleep(CFG.check_interval_sec)
        for symbol in pairs():
            try:
                snap = await _snap(symbol)

                # бумажный журнал живёт своей жизнью: закрываем то, что дошло до цели
                if paper.open_trades():
                    done = paper.update(snap.candles, symbol=symbol)
                    if done:
                        log.info("paper closed (%s): %s", symbol, done)

                sig = evaluate(snap, CFG, level_for(symbol) or None)
                if sig.ready and time.time() - last_alert.get(symbol, 0.0) > 3600:
                    last_alert[symbol] = time.time()
                    text = f"<b>{symbol}</b> — сигнал!\n<code>{escape(sig.report())}</code>"
                    for cid in CFG.allowed_chat_ids:
                        await bot.send_message(cid, text, parse_mode="HTML")
            except Exception:
                log.exception("monitor tick failed (%s)", symbol)


async def main():
    if not CFG.bot_token:
        raise SystemExit("BOT_TOKEN не задан — бот не может стартовать "
                         "(BotFather -> токен -> переменные окружения хостинга)")

    # Что процесс реально видит: без этого на хостинге не понять, доехала
    # переменная или нет (частая причина — имя WALT_CLIENT вместо WALT_CLIENT_ID).
    for name, state_txt in env_report():
        log.info("env %s: %s", name, state_txt)
    log.info("пары: %s", ", ".join(pairs()))

    for p in CFG.warn():
        log.warning("конфиг: %s", p)

    if CFG.mcp_token or (mcp.tokens and mcp.tokens.configured):
        try:
            await mcp.connect()
        except Exception as e:
            # логиним текст, а не только traceback: причина обычно внятная (401/сеть)
            log.error("MCP не подключился: %s: %s — торговля недоступна, анализ работает",
                      type(e).__name__, e)
    else:
        log.error("Walt не подключён: пройди `python -m walt_bot.walt_auth` "
                  "и задай WALT_REFRESH_TOKEN — торговля недоступна")

    bot = Bot(CFG.bot_token)
    asyncio.create_task(monitor(bot))
    try:
        await dp.start_polling(bot)
    finally:
        await mcp.close()
        await market.close()


if __name__ == "__main__":
    asyncio.run(main())
