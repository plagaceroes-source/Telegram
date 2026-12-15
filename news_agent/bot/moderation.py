"""Модерация групп и комментариев канала: антиспам, антифлуд, стоп-слова, запрет сообщений
от имени каналов и запрет ссылок. Настройки у каждого чата свои (news_agent/bot/moderation_panel.py,
кнопки в /menu → «Модерация»), по умолчанию все фильтры выключены.

Работает как внешний middleware диспетчера: проверяет каждое сообщение группы ДО остальных
обработчиков (в том числе force-sub), и если оно нарушает правила — удаляет его, а дальше
сообщение не обрабатывается. Администраторы чата, пользователи из APPROVER_CHAT_IDS, анонимные
админы и автопересылки постов канала в комментарии не модерируются.

Чтобы видеть все сообщения и удалять их, бот должен быть администратором чата с правами
«удалять сообщения» (для мьюта ещё «блокировать пользователей»)."""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot
from aiogram.types import ChatPermissions, Message, TelegramObject
from sqlalchemy import select

from news_agent.config import settings
from news_agent.db.models import ModerationChat, ModerationEvent, ModerationStopWord
from news_agent.db.session import session_scope
from news_agent.moderation import rules

logger = logging.getLogger(__name__)

CONFIG_TTL = 10  # секунд: настройки из БД кешируются, правки через панель сбрасывают кеш сразу
ADMIN_TTL = 120
LINKED_TTL = 3600
SPAM_MUTE_MINUTES = 60
SPAM_STRIKES_FOR_MUTE = 2
FLOOD_STRIKES_FOR_MUTE = 3
NOTICE_TTL = 30

# Какие типы сообщений считаем «пользовательским контентом» (остальное — служебные).
_USER_CONTENT = {
    "text", "photo", "video", "audio", "document", "voice", "video_note", "animation",
    "sticker", "poll", "contact", "location", "venue", "dice", "story", "game", "invoice",
}

# Категории системных сообщений: ключ -> (название для панели, типы сообщений Telegram).
SERVICE_KINDS: dict[str, tuple[str, tuple[str, ...]]] = {
    # community_chat_joined — «X вступил(а) в группу через сообщество» (новый тип Telegram, при вступлении участников из сообщества).
    "join": ("👋 Вступили в чат", ("new_chat_members", "community_chat_joined")),
    "leave": ("🚪 Вышли или исключены", ("left_chat_member",)),
    "pin": ("📌 Закрепления", ("pinned_message",)),
    "chat_info": (
        "✏️ Смена названия и фото, создание чата",
        (
            "new_chat_title", "new_chat_photo", "delete_chat_photo", "group_chat_created", "supergroup_chat_created",
            "channel_chat_created", "migrate_to_chat_id", "migrate_from_chat_id", "chat_background_set",
            "chat_owner_changed", "chat_owner_left",
        ),
    ),
    "video_chat": (
        "🎥 Видеочаты",
        ("video_chat_scheduled", "video_chat_started", "video_chat_ended", "video_chat_participants_invited"),
    ),
    "other": (
        "🧩 Прочие системные",
        (
            "message_auto_delete_timer_changed", "forum_topic_created", "forum_topic_edited", "forum_topic_closed",
            "forum_topic_reopened", "general_forum_topic_hidden", "general_forum_topic_unhidden", "boost_added",
            "write_access_allowed", "proximity_alert_triggered", "community_chat_added", "community_chat_removed",
        ),
    ),
}
DEFAULT_SERVICE_KINDS = ",".join(SERVICE_KINDS)
_SERVICE_TYPE_TO_KIND = {t: kind for kind, (_, types) in SERVICE_KINDS.items() for t in types}


def parse_service_kinds(raw: str) -> tuple[str, ...]:
    return tuple(k for k in (raw or "").split(",") if k in SERVICE_KINDS)


def toggle_service_kind(raw: str, kind: str) -> str:
    """Включает/выключает категорию в строке «join,leave,…», сохраняя порядок из SERVICE_KINDS."""
    current = set(parse_service_kinds(raw))
    current.symmetric_difference_update({kind} if kind in SERVICE_KINDS else set())
    return ",".join(k for k in SERVICE_KINDS if k in current)


REASON_LABELS = {
    "spam": "Спам",
    "flood": "Флуд",
    "stopword": "Стоп-слова",
    "channel": "Сообщения от каналов",
    "links": "Ссылки",
    "service": "Системные сообщения",
}


@dataclass(frozen=True)
class ChatConfig:
    tg_chat_id: int
    title: str
    antispam: bool
    antiflood: bool
    stopwords: bool
    block_channels: bool
    block_links: bool
    flood_limit: int
    flood_window: int
    mute_minutes: int
    link_whitelist: tuple[str, ...]
    delete_service: bool = False
    service_kinds: tuple[str, ...] = ()
    allowed_channels: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return (
            self.antispam or self.antiflood or self.stopwords or self.block_channels or self.block_links or self.delete_service
        )


@dataclass(frozen=True)
class Violation:
    reason: str  # ключ из REASON_LABELS
    detail: str = ""


_config_cache: dict[int, tuple[float, ChatConfig | None]] = {}
_words_cache: dict[int, tuple[float, list[str]]] = {}
_admin_cache: dict[tuple[int, int], tuple[float, bool]] = {}
_linked_cache: dict[int, tuple[float, int | None]] = {}
_no_rights_warned: dict[int, float] = {}
_duplicates = rules.DuplicateTracker()
_flood = rules.FloodTracker()
_spam_strikes: dict[tuple[int, int], list[float]] = {}
_notice_tasks: set[asyncio.Task] = set()  # сильные ссылки, иначе GC может убить задачу во время sleep()


# Счётчики «что видел бот» по чатам — для диагностики (/mod_check): работают с запуска процесса.
_started_at = time.time()
_diag: dict[int, dict] = {}


def _stats(chat_id: int) -> dict:
    return _diag.setdefault(
        chat_id,
        {"messages": 0, "service": Counter(), "deleted": 0, "failed": 0, "last_error": "", "last_message_at": None, "last_service_at": None},
    )


def get_diag(chat_id: int) -> dict:
    return _stats(chat_id)


def invalidate_cache(chat_id: int | None = None) -> None:
    """Сбрасывает кеш настроек (после правок в панели)."""
    if chat_id is None:
        _config_cache.clear()
        _words_cache.clear()
    else:
        _config_cache.pop(chat_id, None)
        _words_cache.pop(chat_id, None)


def _to_config(row: ModerationChat) -> ChatConfig:
    return ChatConfig(
        tg_chat_id=row.tg_chat_id,
        title=row.title or "",
        antispam=bool(row.antispam),
        antiflood=bool(row.antiflood),
        stopwords=bool(row.stopwords),
        block_channels=bool(row.block_channels),
        block_links=bool(row.block_links),
        flood_limit=row.flood_limit or 5,
        flood_window=row.flood_window or 10,
        mute_minutes=row.mute_minutes or 10,
        link_whitelist=tuple(rules.parse_whitelist(row.link_whitelist or "")),
        delete_service=bool(row.delete_service),
        service_kinds=parse_service_kinds(row.service_kinds),
        allowed_channels=tuple(rules.parse_channel_refs(row.allowed_channels or "")),
    )


async def get_config(chat_id: int) -> ChatConfig | None:
    cached = _config_cache.get(chat_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    async with session_scope() as session:
        row = (
            await session.execute(
                select(ModerationChat).where(ModerationChat.tg_chat_id == chat_id, ModerationChat.kind == "group")
            )
        ).scalars().first()
        config = _to_config(row) if row else None
    _config_cache[chat_id] = (time.monotonic() + CONFIG_TTL, config)
    return config


async def get_stop_words(chat_id: int) -> list[str]:
    cached = _words_cache.get(chat_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    async with session_scope() as session:
        rows = (
            await session.execute(select(ModerationStopWord.word).where(ModerationStopWord.tg_chat_id.in_((0, chat_id))))
        ).scalars()
        words = list(rows)
    _words_cache[chat_id] = (time.monotonic() + CONFIG_TTL, words)
    return words


async def _is_chat_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    cached = _admin_cache.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        is_admin = member.status in ("administrator", "creator")
    except Exception:
        logger.exception("Не удалось проверить, админ ли %s в чате %s", user_id, chat_id)
        is_admin = False
    _admin_cache[key] = (time.monotonic() + ADMIN_TTL, is_admin)
    return is_admin


async def _linked_chat_id(bot: Bot, chat_id: int) -> int | None:
    """Канал, к которому эта группа привязана как чат комментариев (его посты разрешены всегда)."""
    cached = _linked_cache.get(chat_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    linked = None
    try:
        linked = (await bot.get_chat(chat_id)).linked_chat_id
    except Exception:
        logger.exception("Не удалось получить привязанный канал чата %s", chat_id)
    _linked_cache[chat_id] = (time.monotonic() + LINKED_TTL, linked)
    return linked


def _service_type(message: Message, content_type: str) -> str | None:
    """Тип системного сообщения. Если версия aiogram не знает новый тип Telegram (content_type = unknown),
    ищем его среди «лишних» полей сообщения — aiogram их сохраняет."""
    if content_type in _SERVICE_TYPE_TO_KIND:
        return content_type
    if content_type == "unknown":
        for key in (message.model_extra or {}):
            if key in _SERVICE_TYPE_TO_KIND:
                return key
    return None


def _content_type(message: Message) -> str:
    value = message.content_type
    return getattr(value, "value", value)


def _text_parts(message: Message) -> tuple[str, list[str], int]:
    """(текст или подпись, адреса ссылок из entity, число @-упоминаний)."""
    text = message.text or message.caption or ""
    entities = (message.entities if message.text else message.caption_entities) or []
    urls: list[str] = []
    mentions = 0
    for entity in entities:
        if entity.type == "url":
            urls.append(entity.extract_from(text))
        elif entity.type == "text_link" and entity.url:
            urls.append(entity.url)
        elif entity.type in ("mention", "text_mention"):
            mentions += 1
    return text, urls, mentions


def _user_label(message: Message) -> str:
    user = message.from_user
    if message.sender_chat and message.sender_chat.id != message.chat.id:
        return (message.sender_chat.title or message.sender_chat.username or str(message.sender_chat.id))[:100]
    if user is None:
        return ""
    return (f"@{user.username}" if user.username else (user.full_name or str(user.id)))[:100]


def _origin_chats(message: Message) -> list:
    """Каналы и чаты, от имени которых написано сообщение или откуда оно переслано."""
    chats = []
    if message.sender_chat:
        chats.append(message.sender_chat)
    origin = getattr(message, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
        if chat is not None:
            chats.append(chat)
    if getattr(message, "forward_from_chat", None) is not None:
        chats.append(message.forward_from_chat)
    return chats


def from_allowed_channel(message: Message, config: ChatConfig) -> bool:
    """Пост канала из списка разрешённых (от его имени или пересылка) — модерация его не трогает."""
    if not config.allowed_channels:
        return False
    return any(rules.channel_allowed(config.allowed_channels, c.id, getattr(c, "username", None)) for c in _origin_chats(message))


async def _is_exempt(bot: Bot, message: Message) -> bool:
    if message.is_automatic_forward:
        return True  # пост канала, автоматически отправленный в комментарии
    if message.sender_chat and message.sender_chat.id == message.chat.id:
        return True  # анонимный админ группы
    user = message.from_user
    if user is None:
        return False
    if user.id == bot.id or user.id in settings.approver_chat_ids:
        return True
    if user.is_bot and not message.sender_chat:
        return True  # служебные боты (в т.ч. анонимный админ)
    if message.sender_chat is None and await _is_chat_admin(bot, message.chat.id, user.id):
        return True
    return False


async def evaluate(bot: Bot, message: Message, config: ChatConfig, *, is_edit: bool = False) -> Violation | None:
    """Первое нарушение сообщения или None. Антифлуд считает каждое сообщение, даже если ниже
    сработает другой фильтр — так «залп» из спама тоже попадёт под лимит."""
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    text, entity_urls, mentions = _text_parts(message)

    flooded = False
    if config.antiflood and not is_edit and user_id:
        flooded = _flood.record(chat_id, user_id, config.flood_window, config.flood_limit)

    if config.block_channels and message.sender_chat and message.sender_chat.id != chat_id:
        if message.sender_chat.id != await _linked_chat_id(bot, chat_id):
            return Violation("channel", message.sender_chat.title or str(message.sender_chat.id))

    if config.stopwords and text:
        word = rules.find_stop_word(text, await get_stop_words(chat_id))
        if word:
            return Violation("stopword", word)

    links = rules.extract_links(text, entity_urls) if (config.block_links or config.antispam) and text else []
    if config.block_links and links:
        bad = rules.disallowed_links(links, config.link_whitelist)
        if bad:
            return Violation("links", bad[0])

    if config.antispam and text:
        repeats = (1, 1) if is_edit else _duplicates.record(chat_id, user_id, text)
        verdict = rules.score_spam(text, links, mentions, repeats, config.link_whitelist)
        if verdict.is_spam:
            return Violation("spam", ", ".join(verdict.reasons))

    if flooded:
        return Violation("flood", f"больше {config.flood_limit} сообщений за {config.flood_window} с")
    return None


async def _schedule_delete(message: Message, ttl: int) -> None:
    await asyncio.sleep(ttl)
    try:
        await message.delete()
    except Exception:
        pass


def _notice(message: Message, text: str) -> Awaitable[Any]:
    async def run() -> None:
        try:
            sent = await message.answer(text)
        except Exception:
            logger.exception("Не удалось отправить уведомление модератора в чат %s", message.chat.id)
            return
        task = asyncio.create_task(_schedule_delete(sent, NOTICE_TTL))
        _notice_tasks.add(task)
        task.add_done_callback(_notice_tasks.discard)

    return run()


async def _warn_no_rights(bot: Bot, message: Message, error: Exception) -> None:
    """Один раз в час сообщает админам, что бот не может удалять сообщения в чате."""
    now = time.monotonic()
    if now - _no_rights_warned.get(message.chat.id, -1e9) < 3600:
        return
    _no_rights_warned[message.chat.id] = now
    recipients = [settings.approval_chat_id] if settings.approval_chat_id else list(settings.approver_chat_ids)
    for chat in recipients:
        try:
            await bot.send_message(
                chat,
                f"⚠ Модерация: в чате «{message.chat.title or message.chat.id}» бот не смог удалить сообщение "
                f"({error}). Сделайте бота администратором чата с правом «Удалять сообщения».",
            )
        except Exception:
            logger.exception("Не удалось предупредить о правах бота в чате %s", message.chat.id)


async def _mute(bot: Bot, message: Message, minutes: int) -> bool:
    if message.from_user is None:
        return False
    until = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=minutes)
    try:
        await bot.restrict_chat_member(
            message.chat.id,
            message.from_user.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until,
        )
    except Exception:
        logger.warning("Не удалось ограничить пользователя %s в чате %s", message.from_user.id, message.chat.id)
        return False
    return True


async def _log_event(message: Message, violation: Violation, action: str) -> None:
    text = (message.text or message.caption or "").replace("\n", " ")
    try:
        async with session_scope() as session:
            session.add(
                ModerationEvent(
                    tg_chat_id=message.chat.id,
                    tg_user_id=message.from_user.id if message.from_user else 0,
                    user_label=_user_label(message),
                    reason=violation.reason,
                    detail=violation.detail[:200],
                    snippet=text[:200],
                    action=action,
                )
            )
    except Exception:
        logger.exception("Не удалось записать событие модерации")


async def enforce(bot: Bot, message: Message, config: ChatConfig, violation: Violation) -> None:
    """Удаляет нарушающее сообщение; при повторах — мьют на время."""
    action = "delete"
    stats = _stats(message.chat.id)
    try:
        await message.delete()
    except Exception as e:
        logger.warning("Модерация: не удалось удалить сообщение %s в чате %s: %s", message.message_id, message.chat.id, e)
        stats["failed"] += 1
        stats["last_error"] = str(e)[:200]
        await _warn_no_rights(bot, message, e)
        return
    stats["deleted"] += 1

    user_id = message.from_user.id if message.from_user else 0
    name = _user_label(message) or "Участник"
    if user_id and not (message.sender_chat and message.sender_chat.id != message.chat.id):
        if violation.reason == "flood":
            strikes = _flood.strike(message.chat.id, user_id)
            if strikes >= FLOOD_STRIKES_FOR_MUTE and await _mute(bot, message, config.mute_minutes):
                _flood.reset_strikes(message.chat.id, user_id)
                action = "mute"
                await _notice(message, f"🔇 {name} молчит {config.mute_minutes} мин. за флуд.")
        elif violation.reason == "spam":
            now = time.monotonic()
            history = [t for t in _spam_strikes.get((message.chat.id, user_id), []) if now - t < 600] + [now]
            _spam_strikes[(message.chat.id, user_id)] = history
            if len(history) >= SPAM_STRIKES_FOR_MUTE and await _mute(bot, message, SPAM_MUTE_MINUTES):
                _spam_strikes.pop((message.chat.id, user_id), None)
                action = "mute"
                await _notice(message, f"🔇 {name} ограничен на {SPAM_MUTE_MINUTES} мин. за спам.")
    await _log_event(message, violation, action)
    logger.info("Модерация: чат %s, %s — %s (%s) → %s", message.chat.id, name, violation.reason, violation.detail, action)


async def delete_service_message(bot: Bot, message: Message, kind: str) -> None:
    """Удаляет системное сообщение («X вступил», «Y закрепил сообщение» …) и пишет событие в статистику."""
    stats = _stats(message.chat.id)
    try:
        await message.delete()
    except Exception as e:
        logger.warning("Модерация: не удалось удалить системное сообщение %s в чате %s: %s", message.message_id, message.chat.id, e)
        stats["failed"] += 1
        stats["last_error"] = str(e)[:200]
        await _warn_no_rights(bot, message, e)
        return
    stats["deleted"] += 1
    await _log_event(message, Violation("service", SERVICE_KINDS[kind][0]), "delete")


class ModerationMiddleware(BaseMiddleware):
    """Внешний middleware для message и edited_message диспетчера."""

    def __init__(self, *, is_edit: bool = False) -> None:
        self.is_edit = is_edit

    async def __call__(
        self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]], event: TelegramObject, data: dict[str, Any]
    ) -> Any:
        message = event if isinstance(event, Message) else None
        if message is None or message.chat.type not in ("group", "supergroup"):
            return await handler(event, data)
        content_type = _content_type(message)
        service_type = _service_type(message, content_type)
        service_kind = _SERVICE_TYPE_TO_KIND.get(service_type) if service_type else None
        if content_type == "unknown" and service_kind is None:
            # Тип, которого бот не знает: пишем в лог и в диагностику, чтобы его можно было добавить.
            extra = sorted((message.model_extra or {}).keys())
            _stats(message.chat.id).setdefault("unknown", Counter())[",".join(extra) or "?"] += 1
            logger.info("Модерация: неизвестный тип сообщения в чате %s, поля: %s", message.chat.id, extra)
        stats = _stats(message.chat.id)
        stats["messages"] += 1
        stats["last_message_at"] = time.time()
        if service_kind is not None:
            stats["service"][service_kind] += 1
            stats["last_service_at"] = time.time()
            decision = "ошибка"
            try:
                config = await get_config(message.chat.id)
                if config is None:
                    decision = "чат не подключён к модерации (/mod)"
                elif not config.delete_service:
                    decision = "удаление системных выключено"
                elif service_kind not in config.service_kinds:
                    decision = "эта категория выключена"
                else:
                    decision = "удаляю"
                    logger.info("Модерация: системное сообщение %s (%s) в чате %s — %s", service_kind, content_type, message.chat.id, decision)
                    await delete_service_message(data["bot"], message, service_kind)
                    return None
            except Exception:
                logger.exception("Ошибка удаления системного сообщения в чате %s", message.chat.id)
            logger.info("Модерация: системное сообщение %s (%s) в чате %s — не удаляю: %s", service_kind, content_type, message.chat.id, decision)
            return await handler(event, data)
        if content_type not in _USER_CONTENT:
            return await handler(event, data)
        try:
            config = await get_config(message.chat.id)
            if config is not None and config.active:
                bot: Bot = data["bot"]
                if not from_allowed_channel(message, config) and not await _is_exempt(bot, message):
                    violation = await evaluate(bot, message, config, is_edit=self.is_edit)
                    if violation is not None:
                        await enforce(bot, message, config, violation)
                        return None
        except Exception:
            # Сбой модерации не должен ломать остальные функции бота (force-sub, команды).
            logger.exception("Ошибка модерации сообщения в чате %s", message.chat.id)
        return await handler(event, data)


def register(dp) -> None:
    dp.message.outer_middleware(ModerationMiddleware())
    dp.edited_message.outer_middleware(ModerationMiddleware(is_edit=True))


async def cleanup_loop() -> None:
    """Раз в час чистит память трекеров и старые события (хранится 30 дней)."""
    while True:
        await asyncio.sleep(3600)
        try:
            _flood.forget_old()
            cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)
            async with session_scope() as session:
                rows = (await session.execute(select(ModerationEvent).where(ModerationEvent.created_at < cutoff))).scalars()
                for row in rows:
                    await session.delete(row)
        except Exception:
            logger.exception("Ошибка очистки данных модерации")
