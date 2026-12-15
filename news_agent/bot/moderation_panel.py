"""Панель настройки модерации кнопками: /menu → «🛡 Модерация» (и команда /mod).

Callback-данные (≤ 64 байт), «id» — это moderation_chats.id, «g» — общий список стоп-слов:
  md:home            список подключённых чатов
  md:c:<id>          панель чата          md:t:<id>:<флаг>   включить/выключить
  md:fl:<id> md:mu:<id>   циклы лимита флуда и длительности мьюта
  md:sw:<id|g>       стоп-слова           md:swd:<id|g>:<id слова>   удалить слово
  md:wc:<id>         очистить исключения ссылок
  md:sv:<id>         категории системных сообщений   md:sk:<id>:<категория>   включить/выключить   md:sm:<id>   главный тумблер
  md:dg:<id>         проверка (почему не работает)   md:st:<id>         статистика           md:rm:<id>         отключить чат
  md:ch              антинакрутка по каналам   md:bt:<id> md:bw:<id>   порог и окно
Ввод текста (слова, домены, id чата) идёт через общий механизм меню (ForceReply → команда)."""
from __future__ import annotations

import datetime as dt
import html
import logging
import time
from collections import Counter

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import delete, func, select

from news_agent.bot import moderation
from news_agent.config import settings
from news_agent.db.models import ModerationChat, ModerationEvent, ModerationStopWord, TargetChannel
from news_agent.db.session import session_scope
from news_agent.moderation import rules

logger = logging.getLogger(__name__)

router = Router()

FLOOD_PRESETS = [(3, 10), (5, 10), (7, 15), (10, 20)]
MUTE_PRESETS = [5, 10, 30, 60, 1440]
BOOST_THRESHOLDS = [10, 20, 30, 50, 100]
BOOST_WINDOWS = [5, 10, 15, 30, 60]
TOGGLES = {"antispam", "antiflood", "stopwords", "block_channels", "block_links", "antiboost", "delete_service"}


def _allowed(user_id: int | None) -> bool:
    return user_id is not None and (not settings.approver_chat_ids or user_id in settings.approver_chat_ids)


def _message_allowed(message: Message) -> bool:
    return bool(message.from_user) and _allowed(message.from_user.id)


def _b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _mark(value: bool) -> str:
    return "✅" if value else "❌"


def _next(presets: list, current) -> object:
    """Следующее значение по кругу; если текущего нет в списке — первое."""
    if current in presets:
        return presets[(presets.index(current) + 1) % len(presets)]
    return presets[0]


# --- работа с БД ----------------------------------------------------------------------------

async def _get_row(row_id: int) -> ModerationChat | None:
    async with session_scope() as session:
        return await session.get(ModerationChat, row_id)


async def _list_groups() -> list[ModerationChat]:
    async with session_scope() as session:
        return list((await session.execute(select(ModerationChat).where(ModerationChat.kind == "group").order_by(ModerationChat.id))).scalars())


async def _ensure_channel_rows() -> list[ModerationChat]:
    """Строка настроек для каждого целевого канала (антинакрутка по умолчанию включена)."""
    async with session_scope() as session:
        targets = list((await session.execute(select(TargetChannel).where(TargetChannel.tg_chat_id.is_not(None)).order_by(TargetChannel.id))).scalars())
        existing = {r.tg_chat_id: r for r in (await session.execute(select(ModerationChat).where(ModerationChat.kind == "channel"))).scalars()}
        rows = []
        for t in targets:
            row = existing.get(t.tg_chat_id)
            if row is None:
                row = ModerationChat(tg_chat_id=t.tg_chat_id, title=t.title or f"@{t.username}", kind="channel", antiboost=True)
                session.add(row)
            rows.append(row)
        await session.flush()
        return rows


async def register_group(chat_id: int, title: str) -> tuple[ModerationChat, bool]:
    """Подключает группу к модерации (все фильтры выключены). Возвращает (строка, создана ли заново)."""
    async with session_scope() as session:
        row = (await session.execute(select(ModerationChat).where(ModerationChat.tg_chat_id == chat_id))).scalars().first()
        created = row is None
        if row is None:
            row = ModerationChat(tg_chat_id=chat_id, title=title, kind="group")
            session.add(row)
            await session.flush()
        elif title and row.title != title:
            row.title = title
        moderation.invalidate_cache(chat_id)
        return row, created


async def _bot_rights_note(bot: Bot, chat_id: int) -> str:
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
    except Exception:
        return "⚠ Не удалось проверить права бота в этом чате: убедитесь, что бот добавлен и назначен администратором."
    if me.status not in ("administrator", "creator"):
        return "⚠ Бот не администратор чата — сделайте его админом с правом «Удалять сообщения», иначе модерация не сработает."
    notes = []
    if me.status == "administrator":
        if not getattr(me, "can_delete_messages", False):
            notes.append("нет права «Удалять сообщения» — бот не сможет удалять нарушения")
        if not getattr(me, "can_restrict_members", False):
            notes.append("нет права «Блокировать пользователей» — мьют за флуд и спам не сработает")
    return ("⚠ " + "; ".join(notes) + ".") if notes else "✅ Права бота в порядке."


# --- отображение ----------------------------------------------------------------------------

def _ago(ts: float | None) -> str:
    if not ts:
        return "ни разу"
    seconds = int(time.time() - ts)
    if seconds < 90:
        return f"{seconds} с назад"
    if seconds < 5400:
        return f"{seconds // 60} мин назад"
    return f"{seconds // 3600} ч назад"


async def diagnose(bot: Bot, chat_id: int, title: str = "") -> str:
    """Отчёт «почему модерация не работает»: подключён ли чат, права бота, что бот реально получает."""
    async with session_scope() as session:
        row = (await session.execute(select(ModerationChat).where(ModerationChat.tg_chat_id == chat_id))).scalars().first()
    name = html.escape(title or (row.title if row else "") or str(chat_id))
    lines = [f"🔎 <b>Проверка: {name}</b>  <code>{chat_id}</code>"]
    hints: list[str] = []

    if row is None:
        lines.append("Подключение к модерации: ❌ чат не подключён")
        hints.append("Отправьте /mod прямо в этой группе (или «Подключить чат» в меню) — сейчас бот её не модерирует.")
    elif row.kind != "group":
        lines.append("Подключение к модерации: ⚠ это канал, а не группа")
    else:
        lines.append(f"Подключение к модерации: ✅ да (id {row.id})")
        on = [label for label, flag in (("антиспам", row.antispam), ("антифлуд", row.antiflood), ("стоп-слова", row.stopwords), ("запрет каналов", row.block_channels), ("запрет ссылок", row.block_links)) if flag]
        lines.append("Включено: " + (", ".join(on) if on else "ни один из фильтров"))
        kinds = moderation.parse_service_kinds(row.service_kinds)
        lines.append(
            "Системные сообщения: "
            + (f"🧹 удалять ({len(kinds)} из {len(moderation.SERVICE_KINDS)} категорий)" if row.delete_service else "✅ оставлять (удаление выключено)")
        )
        if row.delete_service and not kinds:
            hints.append("Удаление системных включено, но ни одна категория не выбрана — откройте «⚙️ Какие».")

    can_delete = None
    try:
        me = await bot.get_chat_member(chat_id, bot.id)
        if me.status in ("administrator", "creator"):
            can_delete = True if me.status == "creator" else bool(getattr(me, "can_delete_messages", False))
            restrict = True if me.status == "creator" else bool(getattr(me, "can_restrict_members", False))
            lines.append(f"Права бота: администратор · удалять сообщения: {'✅' if can_delete else '❌'} · блокировать: {'✅' if restrict else '❌'}")
            if not can_delete:
                hints.append("У бота нет права «Удалять сообщения»: в настройках группы → Администраторы → бот → включите его.")
        else:
            lines.append(f"Права бота: ❌ не администратор (статус: {html.escape(str(me.status))})")
            hints.append("Бот не администратор группы — назначьте его админом с правом «Удалять сообщения».")
    except Exception as e:
        lines.append(f"Права бота: ❌ не удалось проверить ({html.escape(str(e)[:120])})")
        hints.append("Бот не видит эту группу: проверьте, что он добавлен в неё и что id чата верный.")

    st = moderation.get_diag(chat_id)
    since = _ago(moderation._started_at)
    svc = ", ".join(f"{moderation.SERVICE_KINDS[k][0].split(' ', 1)[1].lower()} {n}" for k, n in st["service"].items()) or "нет"
    lines.append(
        f"\nС запуска бота ({since}): сообщений из этого чата получено {st['messages']} (последнее: {_ago(st['last_message_at'])}); "
        f"системных: {svc}; удалено {st['deleted']}, ошибок удаления {st['failed']}."
    )
    if st.get("unknown"):
        lines.append("Неизвестные боту типы сообщений: " + html.escape(", ".join(f"{k} ×{n}" for k, n in st["unknown"].items())))
    if st["last_error"]:
        lines.append(f"Последняя ошибка удаления: <code>{html.escape(st['last_error'])}</code>")

    if row is not None and st["messages"] == 0:
        hints.append(
            "Бот не получил ни одного сообщения из этой группы после запуска. Либо в группе пока никто не писал, "
            "либо апдейты забирает другой экземпляр бота (проверьте в Railway, что запущен один сервис с этим токеном), "
            "либо бот не администратор."
        )
    elif row is not None and row.delete_service and st["service"] and st["failed"] == 0 and st["deleted"] == 0:
        hints.append("Системные сообщения приходят, но не удаляются без ошибок — проверьте, что включена нужная категория.")
    elif row is not None and row.delete_service and st["messages"] and not st["service"]:
        hints.append("Обычные сообщения приходят, а системных не было — проверьте, что событие произошло уже после запуска бота (вступление/выход/закрепление).")
    if st["failed"]:
        hints.append("Удаление не удалось — чаще всего у бота нет права «Удалять сообщения» (см. текст ошибки выше).")
    lines.append("\n" + ("\n".join("➡️ " + h for h in hints) if hints else "✅ Явных проблем не видно."))
    return "\n".join(lines)


async def _home() -> tuple[str, InlineKeyboardMarkup]:
    groups = await _list_groups()
    rows = [[_b(f"💬 {g.title or g.tg_chat_id}", f"md:c:{g.id}")] for g in groups]
    rows.append([_b("🚨 Антинакрутка (каналы)", "md:ch")])
    rows.append([_b("➕ Подключить чат", "m:ask:mod_add"), _b("📖 Общие стоп-слова", "md:sw:g")])
    rows.append([_b("⬅️ В главное меню", "m:home")])
    text = (
        "🛡 <b>Модерация</b>\nВыберите чат, чтобы настроить фильтры. "
        "Чат подключается кнопкой «Подключить чат» или командой /mod, отправленной в самой группе. "
        "Бот должен быть администратором группы."
    )
    if not groups:
        text += "\n\nПока ни один чат не подключён."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _words_count(chat_id: int) -> tuple[int, int]:
    async with session_scope() as session:
        own = await session.scalar(select(func.count()).where(ModerationStopWord.tg_chat_id == chat_id)) or 0
        common = await session.scalar(select(func.count()).where(ModerationStopWord.tg_chat_id == 0)) or 0
    return own, common


def _service_line(row: ModerationChat) -> str:
    if not row.delete_service:
        return "Системные сообщения («вступил», «закрепил» …): ✅ оставлять"
    kinds = moderation.parse_service_kinds(row.service_kinds)
    names = ", ".join(moderation.SERVICE_KINDS[k][0].split(" ", 1)[1].lower() for k in kinds) or "ничего не выбрано"
    return f"Системные сообщения: 🧹 удалять ({names})"


def _service_panel(row: ModerationChat) -> tuple[str, InlineKeyboardMarkup]:
    enabled = set(moderation.parse_service_kinds(row.service_kinds))
    text = (
        f"🧹 <b>Системные сообщения — {html.escape(row.title or str(row.tg_chat_id))}</b>\n"
        f"Удаление {'включено' if row.delete_service else 'выключено'}. Выберите, какие сообщения убирать из ленты "
        "(сами события — вступление, закрепление — при этом происходят как обычно)."
    )
    kb = [[_b(("🧹 Удалять: включено" if row.delete_service else "✅ Оставлять: удаление выключено"), f"md:sm:{row.id}")]]
    for kind, (label, _types) in moderation.SERVICE_KINDS.items():
        kb.append([_b(f"{_mark(kind in enabled)} {label}", f"md:sk:{row.id}:{kind}")])
    kb.append([_b("⬅️ Назад", f"md:c:{row.id}")])
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


async def _group_panel(row: ModerationChat) -> tuple[str, InlineKeyboardMarkup]:
    own, common = await _words_count(row.tg_chat_id)
    wl = rules.parse_whitelist(row.link_whitelist or "")
    chans = rules.parse_channel_refs(row.allowed_channels or "")
    lines = [
        f"🛡 <b>{html.escape(row.title or str(row.tg_chat_id))}</b>  <code>{row.tg_chat_id}</code>",
        f"{_mark(row.antispam)} Антиспам (копипаст, инвайт-ссылки, типичный спам)",
        f"{_mark(row.antiflood)} Антифлуд: {row.flood_limit} сообщ. за {row.flood_window} с, мьют {row.mute_minutes} мин",
        f"{_mark(row.stopwords)} Стоп-слова: {own} в этом чате + {common} общих",
        f"Сообщения от имени каналов: {'🚫 запрещены' if row.block_channels else '✅ разрешены'}",
        f"Ссылки от пользователей: {'🚫 запрещены' if row.block_links else '✅ разрешены'}"
        + (f" (исключения: {html.escape(', '.join(wl))})" if wl else ""),
        _service_line(row),
        "📣 Разрешённые каналы (их посты и пересылки не удаляются): "
        + (html.escape(", ".join(("@" + c if not c.lstrip("-").isdigit() else c) for c in chans)) if chans else "нет"),
        "\nАдминистраторы чата и пользователи из списка апруверов не модерируются.",
    ]
    i = row.id
    kb = [
        [_b(f"{_mark(row.antispam)} Антиспам", f"md:t:{i}:antispam"), _b(f"{_mark(row.antiflood)} Антифлуд", f"md:t:{i}:antiflood")],
        [_b(f"{_mark(row.stopwords)} Стоп-слова", f"md:t:{i}:stopwords")],
        [_b("Сообщения от каналов: " + ("🚫 запрещены" if row.block_channels else "✅ разрешены"), f"md:t:{i}:block_channels")],
        [_b("Ссылки от пользователей: " + ("🚫 запрещены" if row.block_links else "✅ разрешены"), f"md:t:{i}:block_links")],
        [_b("Системные сообщения: " + ("🧹 удалять" if row.delete_service else "✅ оставлять"), f"md:t:{i}:delete_service"), _b("⚙️ Какие", f"md:sv:{i}")],
        [_b(f"⚙️ Лимит: {row.flood_limit}/{row.flood_window} с", f"md:fl:{i}"), _b(f"🔇 Мьют: {row.mute_minutes} мин", f"md:mu:{i}")],
        [_b("📝 Список стоп-слов", f"md:sw:{i}"), _b("🔗 Исключения ссылок", f"m:pa:mod_link_allow:{i}")],
        [_b("📣 Разрешённые каналы", f"m:pa:mod_channel_allow:{i}")],
        [_b("📊 Статистика", f"md:st:{i}"), _b("🔎 Проверка", f"md:dg:{i}")],
        [_b("🗑 Отключить чат", f"md:rm:{i}")],
        [_b("⬅️ К списку чатов", "md:home")],
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)


async def _words_panel(scope: str) -> tuple[str, InlineKeyboardMarkup]:
    chat_id = 0 if scope == "g" else (await _get_row(int(scope))).tg_chat_id
    async with session_scope() as session:
        words = list((await session.execute(select(ModerationStopWord).where(ModerationStopWord.tg_chat_id == chat_id).order_by(ModerationStopWord.id))).scalars())
    title = "общие стоп-слова (для всех чатов)" if scope == "g" else "стоп-слова чата"
    text = (
        f"📝 <b>{title}</b>\nСлово ловится с начала слова: «крипт» удалит «крипта», «криптовалюта». "
        "Можно добавлять фразы. Регистр, «ё» и подмена букв латиницей учитываются.\n\n"
        + (", ".join(html.escape(w.word) for w in words) if words else "Список пуст.")
    )
    kb = [[_b("➕ Добавить слова", f"m:pa:mod_word_add:{scope}")]]
    kb += [[_b(f"✖ {w.word[:40]}", f"md:swd:{scope}:{w.id}")] for w in words[:30]]
    kb.append([_b("⬅️ Назад", "md:home" if scope == "g" else f"md:c:{scope}")])
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


async def _stats_panel(row: ModerationChat) -> tuple[str, InlineKeyboardMarkup]:
    now = dt.datetime.now(dt.timezone.utc)
    async with session_scope() as session:
        events = list(
            (
                await session.execute(
                    select(ModerationEvent)
                    .where(ModerationEvent.tg_chat_id == row.tg_chat_id, ModerationEvent.created_at >= now - dt.timedelta(days=7))
                    .order_by(ModerationEvent.created_at.desc())
                )
            ).scalars()
        )

    def aware(v: dt.datetime) -> dt.datetime:
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)

    day = [e for e in events if aware(e.created_at) >= now - dt.timedelta(days=1)]
    by_reason_day = Counter(e.reason for e in day)
    by_reason_week = Counter(e.reason for e in events)
    lines = [f"📊 <b>{html.escape(row.title or str(row.tg_chat_id))}</b> — удалено модератором", f"За сутки: {len(day)} · за 7 дней: {len(events)}"]
    for key, label in moderation.REASON_LABELS.items():
        if by_reason_week.get(key):
            lines.append(f"• {label}: {by_reason_day.get(key, 0)} / {by_reason_week[key]}")
    mutes = sum(1 for e in events if e.action == "mute")
    if mutes:
        lines.append(f"Мьютов за 7 дней: {mutes}")
    if events:
        lines.append("\nПоследние:")
        for e in events[:5]:
            snippet = html.escape(e.snippet[:60])
            lines.append(f"• {aware(e.created_at).astimezone().strftime('%d.%m %H:%M')} {html.escape(e.user_label)} — {moderation.REASON_LABELS.get(e.reason, e.reason)}: «{snippet}»")
    else:
        lines.append("Пока ничего не удалялось.")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[[_b("⬅️ Назад", f"md:c:{row.id}")]])


async def _channels_panel() -> tuple[str, InlineKeyboardMarkup]:
    rows = await _ensure_channel_rows()
    lines = [
        "🚨 <b>Антинакрутка</b>\nБот следит за вступлениями в каналы и присылает оповещение, если за короткое время "
        "подписалось (или отписалось) подозрительно много людей. Вы решаете: принять меры или убедиться, что всё в порядке. "
        "Автоматические меры в разработке.\n"
    ]
    kb = []
    for r in rows:
        lines.append(f"{_mark(r.antiboost)} {html.escape(r.title or str(r.tg_chat_id))} — от {r.boost_threshold} за {r.boost_window} мин")
        kb.append([_b(f"{_mark(r.antiboost)} {r.title or r.tg_chat_id}", f"md:t:{r.id}:antiboost")])
        kb.append([_b(f"Порог: {r.boost_threshold}", f"md:bt:{r.id}"), _b(f"Окно: {r.boost_window} мин", f"md:bw:{r.id}")])
    if not rows:
        lines.append("Целевых каналов пока нет (добавьте через /add_target и укажите chat_id).")
    kb.append([_b("⬅️ К модерации", "md:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)


async def _show(callback: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer("Сообщение устарело — откройте /menu заново.", show_alert=True)
        return
    try:
        await message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise
    await callback.answer()


# --- команды --------------------------------------------------------------------------------

@router.message(Command("mod"), _message_allowed)
async def cmd_mod(message: Message, bot: Bot) -> None:
    if message.chat.type in ("group", "supergroup"):
        row, created = await register_group(message.chat.id, message.chat.title or "")
        note = await _bot_rights_note(bot, message.chat.id)
        await message.reply(
            f"{'Чат подключён к модерации' if created else 'Чат уже подключён'} (id {row.id}). Все фильтры выключены "
            f"— включите нужные: /menu → 🛡 Модерация.\n{note}"
        )
        return
    text, kb = await _home()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(Command("mod_check"), _message_allowed)
async def cmd_mod_check(message: Message, command: CommandObject, bot: Bot) -> None:
    """Диагностика модерации. В группе — для этой группы; в личке — для всех подключённых или для chat_id из аргумента."""
    arg = (command.args or "").strip()
    if message.chat.type in ("group", "supergroup"):
        targets = [(message.chat.id, message.chat.title or "")]
    elif arg:
        try:
            targets = [(int(arg.split()[0]), "")]
        except ValueError:
            await message.reply("Использование: /mod_check [chat_id]. В группе команда проверяет саму группу.")
            return
    else:
        targets = [(g.tg_chat_id, g.title) for g in await _list_groups()]
        if not targets:
            await message.reply("Подключённых чатов нет. Отправьте /mod в группе, которую нужно модерировать.")
            return
    for chat_id, title in targets:
        await message.answer(await diagnose(bot, chat_id, title), parse_mode="HTML")


@router.message(Command("mod_add"), _message_allowed)
async def cmd_mod_add(message: Message, command: CommandObject, bot: Bot) -> None:
    try:
        chat_id = int((command.args or "").strip().split()[0])
    except (ValueError, IndexError):
        await message.reply("Использование: /mod_add <chat_id группы>. Узнать id: отправьте /chatid в самой группе.")
        return
    try:
        chat = await bot.get_chat(chat_id)
    except Exception:
        await message.reply("Не нашёл такой чат. Добавьте бота в группу администратором и проверьте id (отправьте /chatid в группе).")
        return
    if chat.type not in ("group", "supergroup"):
        await message.reply("Модерация работает в группах и чатах комментариев. Для канала используйте «Антинакрутка».")
        return
    row, created = await register_group(chat.id, chat.title or "")
    note = await _bot_rights_note(bot, chat.id)
    await message.reply(
        f"{'Чат «' + (chat.title or '') + '» подключён' if created else 'Чат уже был подключён'} (id {row.id}). "
        f"Фильтры выключены — включите их в /menu → 🛡 Модерация.\n{note}"
    )


@router.message(Command("mod_word_add"), _message_allowed)
async def cmd_mod_word_add(message: Message, command: CommandObject) -> None:
    scope, _, raw = (command.args or "").partition(" ")
    words = rules.parse_words(raw)
    if not scope or not words:
        await message.reply("Использование: /mod_word_add <id чата или g> <слова через запятую>")
        return
    if scope == "g":
        chat_id = 0
    else:
        try:
            row = await _get_row(int(scope))
        except ValueError:
            row = None
        if row is None:
            await message.reply("Чат не найден.")
            return
        chat_id = row.tg_chat_id
    added = []
    async with session_scope() as session:
        existing = set((await session.execute(select(ModerationStopWord.word).where(ModerationStopWord.tg_chat_id == chat_id))).scalars())
        for word in words:
            if word not in existing:
                session.add(ModerationStopWord(tg_chat_id=chat_id, word=word))
                added.append(word)
    moderation.invalidate_cache()
    note = "" if scope == "g" or not row else ("" if row.stopwords else "\nФильтр «Стоп-слова» в этом чате выключен — включите его в панели.")
    await message.reply(f"Добавлено: {', '.join(added) if added else 'ничего нового'}.{note}")


@router.message(Command("mod_link_allow"), _message_allowed)
async def cmd_mod_link_allow(message: Message, command: CommandObject) -> None:
    scope, _, raw = (command.args or "").partition(" ")
    try:
        row = await _get_row(int(scope))
    except ValueError:
        row = None
    if row is None or not raw.strip():
        await message.reply("Использование: /mod_link_allow <id чата> <домены или ссылки через запятую> (знак «-» очищает список)")
        return
    items = [] if raw.strip() == "-" else rules.parse_whitelist(raw)
    async with session_scope() as session:
        stored = await session.get(ModerationChat, row.id)
        stored.link_whitelist = ", ".join(items)[:1000]
    moderation.invalidate_cache(row.tg_chat_id)
    await message.reply("Исключения для ссылок: " + (", ".join(items) if items else "список очищен") + ".")


@router.message(Command("mod_channel_allow"), _message_allowed)
async def cmd_mod_channel_allow(message: Message, command: CommandObject) -> None:
    scope, _, raw = (command.args or "").partition(" ")
    try:
        row = await _get_row(int(scope))
    except ValueError:
        row = None
    if row is None or not raw.strip():
        await message.reply(
            "Использование: /mod_channel_allow <id чата> <@канал, t.me/канал или id через запятую> "
            "(знак «-» очищает список). Эти каналы можно пересылать и писать от их имени — модерация их не трогает."
        )
        return
    items = [] if raw.strip() == "-" else rules.parse_channel_refs(raw)
    if raw.strip() != "-" and not items:
        await message.reply("Не нашёл ни одного канала. Пришлите @имя, ссылку t.me/имя или числовой id (-100…).")
        return
    async with session_scope() as session:
        stored = await session.get(ModerationChat, row.id)
        stored.allowed_channels = ", ".join(items)[:1000]
    moderation.invalidate_cache(row.tg_chat_id)
    shown = ", ".join(("@" + c if not c.lstrip("-").isdigit() else c) for c in items)
    await message.reply("Разрешённые каналы: " + (shown if items else "список очищен") + ".")


@router.edited_message()
async def _edited_noop(message: Message) -> None:
    """Нужен, чтобы бот получал правки сообщений: их проверяет middleware модерации, а не обработчик."""
    return None


# --- кнопки ---------------------------------------------------------------------------------

@router.callback_query(F.data.startswith("md:"))
async def on_panel_callback(callback: CallbackQuery) -> None:
    if not _allowed(callback.from_user.id):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    parts = callback.data.split(":")
    action = parts[1]

    if action == "home":
        await _show(callback, *await _home())
    elif action == "ch":
        await _show(callback, *await _channels_panel())
    elif action == "dg":
        row = await _get_row(int(parts[2]))
        if row is None:
            await callback.answer("Чат не найден", show_alert=True)
            return
        text = await diagnose(callback.bot, row.tg_chat_id, row.title)
        await _show(callback, text, InlineKeyboardMarkup(inline_keyboard=[[_b("🔄 Обновить", f"md:dg:{row.id}")], [_b("⬅️ Назад", f"md:c:{row.id}")]]))
    elif action == "sw":
        if parts[2] != "g" and await _get_row(int(parts[2])) is None:
            await callback.answer("Чат не найден", show_alert=True)
            return
        await _show(callback, *await _words_panel(parts[2]))
    elif action == "swd":
        async with session_scope() as session:
            await session.execute(delete(ModerationStopWord).where(ModerationStopWord.id == int(parts[3])))
        moderation.invalidate_cache()
        await _show(callback, *await _words_panel(parts[2]))
    else:
        row = await _get_row(int(parts[2])) if len(parts) > 2 else None
        if row is None:
            await callback.answer("Чат не найден — возможно, он отключён.", show_alert=True)
            return
        async with session_scope() as session:
            stored = await session.get(ModerationChat, row.id)
            if action == "t" and parts[3] in TOGGLES:
                setattr(stored, parts[3], not getattr(stored, parts[3]))
                if parts[3] == "delete_service" and stored.delete_service and not moderation.parse_service_kinds(stored.service_kinds):
                    stored.service_kinds = moderation.DEFAULT_SERVICE_KINDS  # включили, а категорий нет — берём все
            elif action == "sm":
                stored.delete_service = not stored.delete_service
                if stored.delete_service and not moderation.parse_service_kinds(stored.service_kinds):
                    stored.service_kinds = moderation.DEFAULT_SERVICE_KINDS
            elif action == "sk":
                stored.service_kinds = moderation.toggle_service_kind(stored.service_kinds, parts[3])
            elif action == "fl":
                stored.flood_limit, stored.flood_window = _next(FLOOD_PRESETS, (stored.flood_limit, stored.flood_window))
            elif action == "mu":
                stored.mute_minutes = _next(MUTE_PRESETS, stored.mute_minutes)
            elif action == "bt":
                stored.boost_threshold = _next(BOOST_THRESHOLDS, stored.boost_threshold)
            elif action == "bw":
                stored.boost_window = _next(BOOST_WINDOWS, stored.boost_window)
            elif action == "wc":
                stored.link_whitelist = ""
            elif action == "rm":
                await session.delete(stored)
        moderation.invalidate_cache(row.tg_chat_id)
        if action == "rm":
            await _show(callback, *await _home())
        elif action in ("bt", "bw") or (action == "t" and parts[3] == "antiboost"):
            await _show(callback, *await _channels_panel())
        elif action == "st":
            await _show(callback, *await _stats_panel(row))
        elif action in ("sv", "sk", "sm"):
            await _show(callback, *_service_panel(await _get_row(row.id)))
        else:
            await _show(callback, *await _group_panel(await _get_row(row.id)))
