"""Антинакрутка: следит за вступлениями в целевые каналы и присылает оповещение, если за короткое
окно подписалось подозрительно много людей (или массово отписались). Автоматических мер нет:
бот только оповещает, а решение — принять меры или убедиться, что всё в порядке — за вами.

Основа — события вступления/выхода, которые бот уже собирает (news_agent/stats/events.py), и признаки
вступивших (JoinProfile: есть ли username, Premium, язык). Настройки — по каналу, в панели
«Модерация → Антинакрутка»."""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging
import time
from collections import Counter

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select

from news_agent.config import settings
from news_agent.db.models import InviteLink, JoinProfile, ModerationChat, SubscriberEvent, TargetChannel
from news_agent.db.session import session_scope

logger = logging.getLogger(__name__)

router = Router()

CHECK_INTERVAL = 300  # секунд
COOLDOWN = 3600  # не чаще одного оповещения о канале в час
BASELINE_DAYS = 7
SPIKE_FACTOR = 3  # всплеск = минимум во столько раз выше обычного темпа
NO_USERNAME_SUSPICIOUS = 0.7  # доля вступивших без username, после которой пишем «подозрительно»
MAX_LISTED = 30

_last_alert: dict[tuple[int, str], float] = {}


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=dt.timezone.utc)


def is_spike(count: int, threshold: int, expected: float) -> bool:
    """Всплеск: не меньше порога и заметно выше обычного темпа за такое же окно."""
    return count >= threshold and count >= SPIKE_FACTOR * max(expected, 1.0)


async def _count(session, target_id: int, event_type: str, since: dt.datetime, until: dt.datetime) -> int:
    return (
        await session.scalar(
            select(func.count()).where(
                SubscriberEvent.target_channel_id == target_id,
                SubscriberEvent.event_type == event_type,
                SubscriberEvent.occurred_at >= since,
                SubscriberEvent.occurred_at < until,
            )
        )
    ) or 0


async def expected_per_window(session, target_id: int, event_type: str, window_min: int, now: dt.datetime) -> float:
    """Обычное число событий за окно: среднее за последние BASELINE_DAYS дней (до текущего окна)."""
    until = now - dt.timedelta(minutes=window_min)
    since = until - dt.timedelta(days=BASELINE_DAYS)
    total = await _count(session, target_id, event_type, since, until)
    windows = BASELINE_DAYS * 24 * 60 / window_min
    return total / windows


async def _joins_breakdown(session, target_id: int, since: dt.datetime, until: dt.datetime) -> dict:
    rows = (
        await session.execute(
            select(SubscriberEvent.id, SubscriberEvent.tg_user_id, SubscriberEvent.is_direct, InviteLink.source_label, InviteLink.name)
            .select_from(SubscriberEvent)
            .outerjoin(InviteLink, SubscriberEvent.invite_link_id == InviteLink.id)
            .where(
                SubscriberEvent.target_channel_id == target_id,
                SubscriberEvent.event_type == "join",
                SubscriberEvent.occurred_at >= since,
                SubscriberEvent.occurred_at < until,
            )
        )
    ).all()
    sources: Counter = Counter()
    event_ids = []
    for event_id, _user, is_direct, label, name in rows:
        event_ids.append(event_id)
        sources["Прямые (без ссылки)" if is_direct else (label or name or "Без метки")] += 1

    profiles = []
    if event_ids:
        profiles = (
            await session.execute(select(JoinProfile).where(JoinProfile.subscriber_event_id.in_(event_ids)))
        ).scalars().all()
    no_username = sum(1 for p in profiles if not p.has_username)
    premium = sum(1 for p in profiles if p.is_premium)
    languages = Counter((p.language_code or "—") for p in profiles)
    return {
        "total": len(rows),
        "sources": sources,
        "profiled": len(profiles),
        "no_username": no_username,
        "premium": premium,
        "languages": languages,
    }


def _alert_recipients() -> list[int]:
    if settings.approval_chat_id:
        return [settings.approval_chat_id]
    return list(settings.approver_chat_ids)


def _format_alert(title: str, kind: str, count: int, expected: float, window: int, b: dict | None, leaves: int) -> str:
    what = "вступило" if kind == "join" else "отписалось"
    usual = "обычно почти никто" if expected < 0.5 else f"обычно ≈ {expected:.0f}"
    lines = [
        f"🚨 <b>Возможная накрутка — {html.escape(title)}</b>",
        f"За последние {window} мин {what} <b>{count}</b> ({usual}).",
    ]
    if kind == "join" and b:
        top = ", ".join(f"{html.escape(name)} — {n}" for name, n in b["sources"].most_common(5))
        lines.append(f"Откуда: {top}")
        if b["profiled"]:
            share = b["no_username"] / b["profiled"]
            langs = ", ".join(f"{html.escape(lang)} {n}" for lang, n in b["languages"].most_common(3))
            lines.append(
                f"Без username: {b['no_username']} из {b['profiled']} ({share:.0%}) · Premium: {b['premium']} · языки: {langs}"
            )
            if share >= NO_USERNAME_SUSPICIOUS:
                lines.append("⚠ Почти все новые аккаунты без username — похоже на ботов.")
        lines.append(f"Отписалось за то же время: {leaves}.")
    lines.append("\nПосмотрите вступивших и решите: принять меры или всё в порядке (например, это реклама).")
    return "\n".join(lines)


def _keyboard(target_id: int, kind: str, window: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Список аккаунтов", callback_data=f"mb:l:{target_id}:{kind}:{window}")],
            [InlineKeyboardButton(text="✅ Всё в порядке", callback_data="mb:ok")],
        ]
    )


async def check_channel(bot: Bot, config: ModerationChat, now: dt.datetime | None = None) -> bool:
    """Проверяет один канал; True, если отправлено оповещение."""
    now = now or dt.datetime.now(dt.timezone.utc)
    async with session_scope() as session:
        target = (
            await session.execute(select(TargetChannel).where(TargetChannel.tg_chat_id == config.tg_chat_id))
        ).scalars().first()
        if target is None:
            return False
        window = config.boost_window or 10
        since = now - dt.timedelta(minutes=window)
        joins = await _count(session, target.id, "join", since, now + dt.timedelta(seconds=1))
        leaves = await _count(session, target.id, "leave", since, now + dt.timedelta(seconds=1))
        exp_joins = await expected_per_window(session, target.id, "join", window, now)
        exp_leaves = await expected_per_window(session, target.id, "leave", window, now)
        title = target.title or f"@{target.username}"

        kind = None
        if is_spike(joins, config.boost_threshold, exp_joins):
            kind, count, expected = "join", joins, exp_joins
        elif is_spike(leaves, config.boost_threshold, exp_leaves):
            kind, count, expected = "leave", leaves, exp_leaves
        if kind is None:
            return False
        if time.monotonic() - _last_alert.get((target.id, kind), -1e9) < COOLDOWN:
            return False
        breakdown = await _joins_breakdown(session, target.id, since, now + dt.timedelta(seconds=1)) if kind == "join" else None
        target_id = target.id

    text = _format_alert(title, kind, count, expected, window, breakdown, leaves)
    sent = False
    for chat_id in _alert_recipients():
        try:
            await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=_keyboard(target_id, kind, window))
            sent = True
        except Exception:
            logger.exception("Не удалось отправить оповещение о накрутке в чат %s", chat_id)
    if sent:
        _last_alert[(target_id, kind)] = time.monotonic()
        logger.warning("Антинакрутка: канал %s, %s=%s за %s мин (обычно %.1f)", target_id, kind, count, window, expected)
    return sent


async def check_all(bot: Bot) -> int:
    async with session_scope() as session:
        configs = list(
            (
                await session.execute(
                    select(ModerationChat).where(ModerationChat.kind == "channel", ModerationChat.antiboost.is_(True))
                )
            ).scalars()
        )
    alerts = 0
    for config in configs:
        try:
            alerts += int(await check_channel(bot, config))
        except Exception:
            logger.exception("Ошибка антинакрутки для канала %s", config.tg_chat_id)
    return alerts


async def run_boost_monitor(bot: Bot, interval: int = CHECK_INTERVAL) -> None:
    logger.info("Антинакрутка запущена, проверка раз в %s с", interval)
    while True:
        try:
            await check_all(bot)
        except Exception:
            logger.exception("Ошибка цикла антинакрутки")
        await asyncio.sleep(interval)


def _allowed(user_id: int) -> bool:
    return not settings.approver_chat_ids or user_id in settings.approver_chat_ids


@router.callback_query(F.data.startswith("mb:"))
async def on_boost_callback(callback: CallbackQuery) -> None:
    if not _allowed(callback.from_user.id):
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    parts = callback.data.split(":")
    message = callback.message
    if parts[1] == "ok":
        who = callback.from_user.full_name
        stamp = dt.datetime.now().strftime("%d.%m %H:%M")
        await callback.answer("Отмечено")
        if message is not None and hasattr(message, "edit_text"):
            try:
                await message.edit_text(f"{message.html_text}\n\n✅ Отмечено «всё в порядке»: {html.escape(who)}, {stamp}", parse_mode="HTML", reply_markup=None)
            except Exception:
                logger.exception("Не удалось обновить оповещение о накрутке")
        return

    if parts[1] == "l":
        target_id, kind, window = int(parts[2]), parts[3], int(parts[4])
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=window)
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(SubscriberEvent.tg_user_id, SubscriberEvent.occurred_at)
                    .where(
                        SubscriberEvent.target_channel_id == target_id,
                        SubscriberEvent.event_type == kind,
                        SubscriberEvent.occurred_at >= since - dt.timedelta(minutes=5),
                    )
                    .order_by(SubscriberEvent.occurred_at.desc())
                    .limit(MAX_LISTED)
                )
            ).all()
            profiles = {
                p.tg_user_id: p
                for p in (
                    await session.execute(select(JoinProfile).where(JoinProfile.tg_user_id.in_([r[0] for r in rows] or [0])))
                ).scalars()
            }
        await callback.answer()
        if not rows:
            await message.answer("Событий не нашлось.")
            return
        lines = [f"Последние {len(rows)} аккаунтов ({'вступили' if kind == 'join' else 'отписались'}):"]
        for user_id, occurred in rows:
            p = profiles.get(user_id)
            flags = "" if p is None else (" · без username" if not p.has_username else "") + (" · premium" if p.is_premium else "")
            when = _aware(occurred).astimezone().strftime("%H:%M:%S")
            lines.append(f'<a href="tg://user?id={user_id}">{user_id}</a> — {when}{flags}')
        await message.answer("\n".join(lines), parse_mode="HTML")
        return
    await callback.answer("Неизвестная кнопка", show_alert=True)
