"""Telegram-бот: состояние, сигналы, подтверждение сделки."""
from __future__ import annotations

import asyncio
import logging
from datetime import date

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
from .walt_auth import build_store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("walt-bot")

market = Market(CFG.exchange)
# Статический ключ Walt (если его выдали) важнее OAuth: он не истекает.
mcp = WaltMCP(CFG.mcp_url, CFG.mcp_token,
              tokens=None if CFG.mcp_token else build_store())
broker = Broker(mcp, CFG)

paper = PaperLedger()

# level — только ручной (/level); авто-уровень считается на каждом снимке рынка.
# Иначе значение, посчитанное один раз, навсегда застывает и сделки идут не по
# стратегии (в бэктесте уровень пересчитывается каждую свечу).
state = {"manual_level": CFG.level or 0.0, "trades_today": 0, "day": date.today()}
_pending: dict[int, dict] = {}

dp = Dispatcher()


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


async def _atr_hour(candles) -> float | None:
    """ATR часовых свечей — для стопа и трейлинга."""
    if len(candles) < 15:
        return None
    trs = []
    for i in range(len(candles) - 14, len(candles)):
        c, pc = candles[i], candles[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - pc.close), abs(c.low - pc.close)))
    return sum(trs) / len(trs)


# ---------------------------------------------------------------- команды
@dp.message(CommandStart())
async def start(m: Message):
    if not allowed(m):
        return
    mode = "🧪 DRY-RUN (не торгует)" if CFG.dry_run else "⚠️ БОЕВОЙ РЕЖИМ"
    walt = "подключён" if mcp.tools else "НЕ подключён"
    await m.answer(
        f"<b>Walt Trading Bot</b>\n{mode}\nWalt MCP: {walt}\n\n"
        f"Пара: {CFG.symbol} · ТФ: {CFG.timeframe} · источник данных: {CFG.exchange}\n"
        f"Стоп {CFG.stop_atr_mult}×ATR · R:R ≥ {CFG.rr_min} · риск ≤ {CFG.margin_risk_max:.0%} маржи · "
        f"плечо ≤ {CFG.leverage:g}x · трейлинг {CFG.trail_atr_mult}×ATR\n\n"
        "/status — рынок и условия\n"
        "/signal — прогнать стратегию\n"
        "/plan — расчёт сделки без ордера\n"
        "/trade — исполнить (с подтверждением)\n"
        "/positions — открытые позиции\n"
        "/tools — инструменты Walt\n"
        "/paper — статистика бумажных сделок\n"
        "/journal — последние бумажные сделки\n"
        "/level 68500 — задать уровень\n"
        "/dry — переключить режим",
        parse_mode="HTML",
    )


@dp.message(Command("status"))
async def status(m: Message):
    snap = await market.snapshot(CFG.symbol, CFG.timeframe)
    manual = state["manual_level"]
    lvl = manual or auto_level(snap, CFG.level_lookback_h)
    lvl_txt = f"{lvl:,.2f}" + ("" if manual else " (авто, 24ч)")
    await m.answer(
        f"<b>{snap.symbol}</b>  {snap.price:,.2f}\n"
        f"закрытие 1h: {snap.last_close:,.2f} (пред. {snap.prev_close:,.2f})\n"
        f"24ч: {snap.low_24h:,.0f} — {snap.high_24h:,.0f}\n"
        f"OI: {snap.open_interest:,.0f} ({snap.oi_change_pct:+.2f}% / 1ч)\n"
        f"фандинг: {snap.funding_pct:+.4f}% / 8ч\n"
        f"уровень: {lvl_txt}",
        parse_mode="HTML",
    )


@dp.message(Command("signal"))
async def signal(m: Message):
    snap = await market.snapshot(CFG.symbol, CFG.timeframe)
    sig = evaluate(snap, CFG, state["manual_level"] or None)
    header = "Сигнал есть — можно смотреть /plan" if sig.ready else "Условия не сходятся"
    await m.answer(f"<b>{header}</b>\n<code>{sig.report()}</code>", parse_mode="HTML")


@dp.message(Command("plan"))
async def plan_cmd(m: Message):
    snap = await market.snapshot(CFG.symbol, CFG.timeframe)
    sig = evaluate(snap, CFG, state["manual_level"] or None)
    if not sig.ready:
        await m.answer(f"Сделки нет:\n<code>{sig.report()}</code>", parse_mode="HTML")
        return
    atr = await _atr_hour(snap.candles)
    plan = build_plan(sig.side, snap.price, CFG, atr)
    await m.answer(f"<b>Расчёт</b>\n<code>{plan.text()}</code>", parse_mode="HTML")


@dp.message(Command("trade"))
async def trade(m: Message):
    snap = await market.snapshot(CFG.symbol, CFG.timeframe)
    sig = evaluate(snap, CFG, state["manual_level"] or None)
    if not sig.ready:
        await m.answer(f"Не готово:\n<code>{sig.report()}</code>", parse_mode="HTML")
        return

    atr = await _atr_hour(snap.candles)
    plan = build_plan(sig.side, snap.price, CFG, atr)
    if not plan.valid:
        await m.answer(f"<b>Сделка отклонена геометрией</b>\n<code>{plan.text()}</code>", parse_mode="HTML")
        return
    if state["trades_today"] >= CFG.max_trades_per_day:
        await m.answer(f"Лимит сделок на сегодня: {CFG.max_trades_per_day}")
        return

    mode = "🧪 DRY-RUN — ордер не уйдёт" if CFG.dry_run else "⚠️ РЕАЛЬНЫЙ ОРДЕР"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data="go"),
        InlineKeyboardButton(text="✖️ Отмена", callback_data="no"),
    ]])
    _pending[m.chat.id] = {"plan": plan}
    await m.answer(f"{mode}\n<code>{plan.text()}</code>\n\nПодтверждаешь?", reply_markup=kb, parse_mode="HTML")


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
    if CFG.dry_run:
        rec = paper.open(plan, CFG.symbol)
        await cb.message.edit_text(
            "<b>DRY-RUN</b> — ордер не отправлен, записал в бумажный журнал:\n"
            f"<code>{plan.text()}</code>\n\n"
            f"id {rec['id']} · закрою сам, когда цена дойдёт до стопа или тейка\n"
            "/paper — статистика, /journal — сделки", parse_mode="HTML")
        await cb.answer()
        return

    try:
        res = await broker.open(plan)
        _bump_trades()
        await cb.message.edit_text(
            f"<b>Ордер отправлен</b>\n<code>{plan.text()}</code>\n\n"
            f"Ответ Walt: <code>{str(res)[:400]}</code>", parse_mode="HTML")
    except MCPError as e:
        await cb.message.edit_text(f"Walt отказал: <code>{e}</code>", parse_mode="HTML")
    except Exception as e:
        log.exception("trade failed")
        await cb.message.edit_text(f"Ошибка исполнения: <code>{type(e).__name__}</code>")
    await cb.answer()


@dp.message(Command("positions"))
async def positions(m: Message):
    try:
        pos = await broker.positions()
    except Exception as e:
        await m.answer(f"Не смог прочитать позиции: <code>{type(e).__name__}</code>", parse_mode="HTML")
        return
    if not pos:
        await m.answer("Открытых позиций нет")
        return
    lines = [f"{p.side.upper()} {p.symbol} {p.size} @ {p.entry:,.2f}"
             + (f"  PnL {p.pnl:+.2f}" if p.pnl is not None else "") for p in pos]
    await m.answer("<code>\n".join(lines) + "</code>", parse_mode="HTML")


@dp.message(Command("paper"))
async def paper_stats(m: Message):
    await m.answer(f"<b>Бумажный журнал</b>\n<code>{paper.stats().text()}</code>", parse_mode="HTML")


@dp.message(Command("journal"))
async def journal(m: Message):
    await m.answer(f"<b>Последние сделки</b>\n<code>{paper.journal_text()}</code>", parse_mode="HTML")


@dp.message(Command("tools"))
async def tools(m: Message):
    if not mcp.tools:
        await m.answer(
            "MCP не подключён или не отдал инструменты.\n\n"
            "Вход в Walt делается один раз — <code>python -m walt_bot.walt_auth</code>, "
            "потом WALT_CLIENT_ID и WALT_REFRESH_TOKEN в переменные окружения.",
            parse_mode="HTML")
        return
    names = broker.names()
    found = "\n".join(f"{k}: {v or '— не найден'}" for k, v in names.items())
    listing = "\n".join(f"· {t['name']}" for t in mcp.tools[:40])
    await m.answer(f"<b>Маппинг</b>\n<code>{found}</code>\n\n<b>Все инструменты</b>\n<code>{listing}</code>",
                   parse_mode="HTML")


@dp.message(Command("level"))
async def set_level(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await m.answer(f"Сейчас уровень: {state['manual_level'] or 'авто (24ч)'}\n"
                       "Пример: /level 68500 · /level auto — вернуть авто")
        return
    raw = parts[1].replace(",", ".").replace(" ", "")
    if raw.lower() in {"auto", "0", "авто"}:
        state["manual_level"] = 0.0
        await m.answer("Уровень снова авто (середина 24ч диапазона)")
        return
    try:
        val = float(raw)
    except ValueError:
        await m.answer("Не понял число")
        return
    state["manual_level"] = val
    await m.answer(f"Уровень: {val:,.2f}")


@dp.message(Command("dry"))
async def toggle_dry(m: Message):
    CFG.dry_run = not CFG.dry_run
    await m.answer("🧪 DRY-RUN включён" if CFG.dry_run else "⚠️ БОЕВОЙ режим включён")


# ---------------------------------------------------------------- фоновый монитор
async def monitor(bot: Bot):
    """Раз в CHECK_INTERVAL_SEC смотрит сигнал и пишет при готовности (не чаще раза в час)."""
    last_alert = 0.0
    while True:
        await asyncio.sleep(CFG.check_interval_sec)
        try:
            snap = await market.snapshot(CFG.symbol, CFG.timeframe)

            # бумажный журнал живёт своей жизнью: закрываем то, что дошло до цели
            if paper.open_trades():
                done = paper.update(snap.candles)
                if done:
                    log.info("paper closed: %s", done)

            sig = evaluate(snap, CFG, state["manual_level"] or None)
            if sig.ready:
                import time
                if time.time() - last_alert > 3600:
                    last_alert = time.time()
                    for cid in CFG.allowed_chat_ids:
                        await bot.send_message(cid, f"Сигнал!\n<code>{sig.report()}</code>", parse_mode="HTML")
        except Exception:
            log.exception("monitor tick failed")


async def main():
    if not CFG.bot_token:
        raise SystemExit("BOT_TOKEN не задан — бот не может стартовать "
                         "(BotFather -> токен -> переменные окружения хостинга)")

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
