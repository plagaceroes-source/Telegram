"""Telegram-бот: модерация заявок в группе + пост в канал."""
import asyncio
import html
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from pathlib import Path

from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from . import config, cover, fmt, service

log = logging.getLogger("bot")
bot: Bot | None = None
dp = Dispatcher()

METHODS = {"bizum": "Bizum", "crypto": "Крипта", "mono": "Монобанк"}


def _e(s):
    return html.escape(str(s or "—"))


def card(o, note=""):
    price = f"\nЦена слота: <b>{fmt.price(o['price'])} €</b>" if o.get("price") else f"\nЦена сейчас: <b>{fmt.price(service.next_price())} €</b>"
    return (
        f"🆕 <b>Заявка #{o['id']}</b>\n"
        f"Слово: <code>{_e(o['word'])}</code>\n"
        f"Ссылка: {_e(o['url'])}\n"
        f"Подпись: {_e(o['business']) if o['business'] or o['url'] else 'аноним (только слово)'}\n"
        f"Контакт (видит только модерация): {_e(o['contact'])}"
        f"{price}\n"
        f"Заказ: {config.SITE_URL}/o/{o['token']}"
        + (f"\n\n{note}" if note else "")
    )


def kb(*rows):
    rows = [r if isinstance(r, list) else [r] for r in rows]
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in r] for r in rows])


async def start():
    """Запуск long polling. Без токена бот отключён (сайт работает, модерации нет)."""
    global bot
    if not config.BOT_TOKEN:
        log.warning("BOT_TOKEN не задан — бот отключён")
        return
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await dp.start_polling(bot, handle_signals=False)


async def stop():
    if bot:
        await bot.session.close()


async def _send(text, markup=None, chat=None):
    if not bot:
        return None
    try:
        return await bot.send_message(chat or config.MOD_CHAT_ID, text, reply_markup=markup,
                                      disable_web_page_preview=True)
    except Exception:
        log.exception("send failed")


async def notify_new(o):
    rows = [[("✅ Одобрить", f"ok:{o['id']}"), ("❌ Отклонить", f"no:{o['id']}")]]
    path = Path(config.LOGO_DIR) / o["logo"] if o.get("logo") else None
    if bot and path and path.exists():
        rows.append([("🖼 Убрать лого (слово оставить)", f"nologo:{o['id']}")])
        try:
            await bot.send_photo(config.MOD_CHAT_ID, FSInputFile(path), caption=card(o, "🖼 С логотипом, проверь картинку"),
                                 reply_markup=kb(*rows))
            return
        except Exception:
            log.exception("send_photo failed")
    await _send(card(o), kb(*rows))


async def notify_claimed(o):
    await _send(
        f"💸 <b>Клиент нажал «Я оплатил»</b> — заявка #{o['id']}\n"
        f"Способ: <b>{METHODS.get(o['method'], o['method'])}</b>, сумма <b>{fmt.price(o['price'])} €</b>\n"
        f"Слово: <code>{_e(o['word'])}</code> · {_e(o['contact'])}\n"
        f"Проверь поступление и подтверди.",
        kb([("💰 Оплата пришла", f"paid:{o['id']}"), ("🚫 Не пришла", f"nopay:{o['id']}")]))


async def notify_expired(o):
    await _send(f"⌛ Заявка #{o['id']} ({_e(o['word'])}): время на оплату вышло, очередь сброшена.")


def post_text(o):
    """Текст поста в канал."""
    nxt = o["price"] * 2  # правило: каждая замена вдвое дороже
    who = _e(o["business"]) if o.get("business") else "Аноним"
    lines = [f"<b>На главной новое слово: {_e(o['word']).upper()}</b>", "", f"Купил: {who}"]
    if o.get("url"):
        lines.append(f"Ссылка: {_e(o['url'])}")
    lines += [
        f"Заплатили: <b>{fmt.price(o['price'])} €</b>",
        f"Чтобы перебить слово, нужно <b>{fmt.price(nxt)} €</b>",
        "",
        "Одно слово на всю Коста-Бланку. Пока кто-нибудь не заплатит больше 😎",
    ]
    return "\n".join(lines)


async def post_cover(o) -> bytes:
    path = Path(config.LOGO_DIR) / o["logo"] if o.get("logo") else None
    return await asyncio.to_thread(
        cover.make_cover, o["word"], o["price"], o["price"] * 2,
        o.get("business") or "", o.get("url") or "", path)


def post_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="⚡ Заменить слово", url=config.SITE_URL)]])


async def send_post(chat_id, o):
    """Обложка + текст + кнопка. Если картинку не нарисовать, уходит просто текст."""
    text, kb_ = post_text(o), post_keyboard()
    try:
        png = await post_cover(o)
        return await bot.send_photo(chat_id, BufferedInputFile(png, "word.png"), caption=text, reply_markup=kb_)
    except Exception:
        log.exception("cover failed, sending text only")
        return await bot.send_message(chat_id, text, reply_markup=kb_, disable_web_page_preview=True)


async def announce(o):
    """Пост в канал при смене слова. Если не вышло, пишет об этом в группу модерации."""
    if not bot:
        return
    if not config.CHANNEL_ID:
        await _send("ℹ️ Слово на сайте, но пост в канал не ушёл: в настройках не задан CHANNEL_ID.")
        return
    try:
        await send_post(config.CHANNEL_ID, o)
    except Exception as e:
        log.exception("channel post failed")
        await _send("⚠️ Слово на сайте, но пост в канал не опубликован. "
                    "Проверь CHANNEL_ID и что бот админ канала с правом публикации.\n"
                    f"Ошибка: <code>{_e(str(e)[:200])}</code>")


def _dur(sec) -> str:
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m = r // 60
    if d:
        return f"{d} д {h} ч"
    if h:
        return f"{h} ч {m} мин"
    return f"{m} мин"


def stats_text(st) -> str:
    def block(title, r):
        conv = f" ({round(r['paid'] / r['approved'] * 100)}% от одобренных)" if r["approved"] else ""
        return (f"<b>{title}</b>\n"
                f"Посетителей: {r['visitors']}\n"
                f"Заявок: {r['created']} → одобрено {r['approved']} → оплачено {r['paid']}{conv}\n"
                f"Отклонено: {r['rejected']}, не оплатили вовремя: {r['expired']}\n"
                f"Выручка: <b>{fmt.price(r['revenue'])} €</b>")
    w = st["words"]
    top = f"Рекорд: «{_e(w['top']['text'])}» за {fmt.price(w['top']['price'])} €\n" if w["top"] else ""
    tail = (f"<b>Слова</b>\nВсего куплено: {w['total']}\n{top}"
            f"Следующая цена: {fmt.price(w['next_price'])} €")
    if w["avg_seconds"]:
        tail += f"\nВ среднем слово держится: {_dur(w['avg_seconds'])}, дольше всех: {_dur(w['max_seconds'])}"
    return "📊 <b>Статистика</b>\n\n" + "\n\n".join([block("Сегодня", st["today"]), block("7 дней", st["week"]),
                                                  block("Всё время", st["all"]), tail])


@dp.message(Command("stats"))
async def on_stats(m: Message):
    """Сводка по заявкам, оплатам и посетителям: только в группе модерации."""
    if m.chat.id != config.MOD_CHAT_ID:
        return
    st = await asyncio.to_thread(service.stats)
    await m.reply(stats_text(st))


@dp.message(Command("removelast"))
async def on_removelast(m: Message):
    """Откат последней покупки (например, забыли логотип). Только в группе модерации, с подтверждением."""
    if m.chat.id != config.MOD_CHAT_ID:
        return
    cur = service.current_word()
    if not cur:
        return await m.reply("На сайте сейчас нет слова.")
    with_prev = service._one("SELECT * FROM words WHERE id < ? ORDER BY id DESC LIMIT 1", (cur["id"],))
    back = (f"На главную вернётся «{_e(with_prev['text'])}», цена замены станет {fmt.price(cur['price'])} €."
            if with_prev else f"Главная опустеет, цена вернётся к {fmt.price(cur['price'])} €.")
    await m.reply(
        f"⚠️ <b>Убрать с сайта слово «{_e(cur['text'])}»</b> ({fmt.price(cur['price'])} €)?\n{back}\n"
        "Деньги клиенту возвращаешь сам. Пост в канале удали вручную.",
        reply_markup=kb([("🗑 Да, убрать", f"rmlast:yes:{cur['id']}"), ("Отмена", "rmlast:no:0")]))


@dp.callback_query(F.data.startswith("rmlast:"))
async def on_removelast_confirm(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    _, action, wid = cb.data.split(":")
    if action != "yes":
        return await _done(cb, "Отменено, ничего не удалено.")
    try:
        cur, prev = service.remove_current_word(int(wid))
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    tail = f" На главной снова «{_e(prev['text'])}»." if prev else " Главная пуста."
    await _done(cb, f"🗑 Слово «{_e(cur['text'])}» убрано с сайта.{tail} Цена замены: {fmt.price(service.next_price())} € "
                    f"({_e(cb.from_user.full_name)})")


@dp.message(Command("backup"))
async def on_backup(m: Message):
    """Копия данных: присылает zip с базой и логотипами в группу модерации."""
    if m.chat.id != config.MOD_CHAT_ID:
        return
    import time as _t
    data = await asyncio.to_thread(service.make_backup)
    note = ""
    if len(data) > 45 * 1024 * 1024:  # лимит Telegram для ботов ~50 МБ
        data = await asyncio.to_thread(service.make_backup, False)
        note = " (без логотипов: архив слишком большой)"
    name = _t.strftime("wordsite-backup-%Y%m%d-%H%M.zip", _t.gmtime())
    st = service.state()
    await m.reply_document(
        BufferedInputFile(data, name),
        caption=f"💾 Копия данных{note}. Слов в истории: {st['total_words']}. Сохрани файл у себя.")


@dp.message(Command("cover"))
async def on_cover(m: Message):
    """Предпросмотр поста: присылает в группу модерации, в канал ничего не уходит."""
    if m.chat.id != config.MOD_CHAT_ID:
        return
    w = service.current_word()
    if w:
        o = {"word": w["text"], "price": w["price"], "business": w["business"], "url": w["url"], "logo": w["logo"]}
    else:
        o = {"word": "Привет", "price": config.START_PRICE, "business": "Пример", "url": "example.com", "logo": None}
    await m.reply("👀 Так будет выглядеть пост в канале (это только предпросмотр):")
    await send_post(m.chat.id, o)



@dp.message(Command("id"))
async def on_id(m: Message):
    """Подсказка при настройке: id чата для MOD_CHAT_ID / CHANNEL_ID."""
    await m.reply(f"id этого чата: <code>{m.chat.id}</code>")


@dp.message(Command("reset"))
async def on_reset(m: Message):
    """Очистка перед запуском: только в группе модерации и с подтверждением."""
    if m.chat.id != config.MOD_CHAT_ID:
        return
    st = service.state()
    await m.reply(
        "⚠️ <b>Стереть всё?</b> Будут удалены все слова, история, заявки и логотипы. "
        f"Сейчас в истории слов: {st['total_words']}. Цена вернётся к {fmt.price(config.START_PRICE)} €. Отменить нельзя.",
        reply_markup=kb([("🗑 Да, стереть всё", "reset:yes"), ("Отмена", "reset:no")]))


@dp.callback_query(F.data.startswith("reset:"))
async def on_reset_confirm(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    if cb.data == "reset:yes":
        w, o = service.reset_all()
        await _done(cb, f"🗑 Готово: удалено слов {w}, заявок {o}. Сайт чистый, цена {fmt.price(config.START_PRICE)} €. ({_e(cb.from_user.full_name)})")
    else:
        await _done(cb, "Отменено, ничего не удалено.")


def _allowed(cb: CallbackQuery) -> bool:
    return bool(cb.message) and cb.message.chat.id == config.MOD_CHAT_ID


async def _done(cb: CallbackQuery, text):
    try:
        if cb.message.photo:
            await cb.message.edit_caption(caption=text, reply_markup=None)
        else:
            await cb.message.edit_text(text, reply_markup=None, disable_web_page_preview=True)
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("nologo:"))
async def on_nologo(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    oid = int(cb.data[7:])
    try:
        o = service.drop_logo(oid)
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    keyboard = kb([("✅ Одобрить", f"ok:{oid}"), ("❌ Отклонить", f"no:{oid}")])
    note = f"🖼 Логотип убран ({_e(cb.from_user.full_name)}): в круге будет первая буква слова."
    try:
        if cb.message.photo:
            await cb.message.edit_caption(caption=card(o, note), reply_markup=keyboard)
        else:
            await cb.message.edit_text(card(o, note), reply_markup=keyboard, disable_web_page_preview=True)
    except Exception:
        pass
    await cb.answer("Лого убрано")


@dp.callback_query(F.data.startswith("ok:"))
async def on_ok(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    try:
        o = service.approve(int(cb.data[3:]))
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    mins = config.PAY_WINDOW // 60
    await _done(cb, card(o, f"✅ Одобрено ({_e(cb.from_user.full_name)}). У клиента {mins} мин на оплату."))


@dp.callback_query(F.data.startswith("no:"))
async def on_no(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    try:
        o = service.reject(int(cb.data[3:]))
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    await _done(cb, card(o, f"❌ Отклонено ({_e(cb.from_user.full_name)})"))


@dp.callback_query(F.data.startswith("paid:"))
async def on_paid(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    try:
        o = service.confirm_payment(int(cb.data[5:]))
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    await _done(cb, card(o, f"💰 Оплата подтверждена ({_e(cb.from_user.full_name)}). Слово на сайте!"))
    await announce(o)


@dp.callback_query(F.data.startswith("nopay:"))
async def on_nopay(cb: CallbackQuery):
    if not _allowed(cb):
        return await cb.answer("Не здесь", show_alert=True)
    try:
        o = service.deny_payment(int(cb.data[6:]))
    except service.OrderError as e:
        return await cb.answer(str(e), show_alert=True)
    await _done(cb, card(o, "🚫 Оплата не пришла, слот освобождён."))
