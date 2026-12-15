"""SQLAlchemy models — mirrors the data model in ТЗ section 4."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import JSON, BigInteger, Date, DateTime, Float, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# utcnow() returns tz-aware datetimes; every timestamp column must be TIMESTAMPTZ
# or Postgres/asyncpg rejects the insert (works on SQLite, which doesn't enforce this).
_TZ_NOW = {"type_": DateTime(timezone=True), "default": utcnow}
_TZ_NULLABLE = {"type_": DateTime(timezone=True), "nullable": True}


# --- account/source management (2.1.2) ---------------------------------

class UserbotAccount(Base):
    """A Telethon account used to monitor a subset of sources."""

    __tablename__ = "userbot_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone_masked: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(128))
    session_name: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active/limited/disabled
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    sources: Mapped[list["Source"]] = relationship(back_populates="userbot_account")

    @property
    def sources_count(self) -> int:
        return len(self.sources)


class Source(Base):
    """A channel/group to monitor for new posts."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(255), default="")
    tg_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    lang: Mapped[str] = mapped_column(String(8), default="auto")  # es/ru/uk/... or "auto"
    mode: Mapped[str] = mapped_column(String(16), default="rewrite")  # rewrite / as_is
    active: Mapped[bool] = mapped_column(default=True)
    userbot_account_id: Mapped[int | None] = mapped_column(ForeignKey("userbot_accounts.id"), nullable=True)
    added_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    added_by: Mapped[str] = mapped_column(String(128), default="")
    joined: Mapped[bool] = mapped_column(default=False)  # userbot has completed join_channel

    userbot_account: Mapped[UserbotAccount | None] = relationship(back_populates="sources")

    __table_args__ = (UniqueConstraint("username", name="uq_sources_username"),)


class TargetChannel(Base):
    """A channel in the publishing network."""

    __tablename__ = "target_channels"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(255), default="")
    tg_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    network_tag: Mapped[str] = mapped_column(String(64), default="")
    lang: Mapped[str] = mapped_column(String(8), default="ru")
    active: Mapped[bool] = mapped_column(default=True)
    added_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (UniqueConstraint("username", name="uq_target_channels_username"),)


# --- content pipeline (2.1 - 2.4) ---------------------------------------

class RawPost(Base):
    """A raw post collected by the userbot, awaiting processing."""

    __tablename__ = "raw_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    tg_message_id: Mapped[int | None] = mapped_column(nullable=True)
    text: Mapped[str] = mapped_column(default="")
    detected_lang: Mapped[str] = mapped_column(String(8), default="")
    media_paths: Mapped[list[str]] = mapped_column(JSON, default=list)
    collected_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending/processing/done/error

    source: Mapped[Source] = relationship()

    __table_args__ = (Index("ix_raw_posts_status", "status"),)


class DraftPost(Base):
    """A processed draft awaiting/undergoing approval."""

    __tablename__ = "draft_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    raw_post_id: Mapped[int] = mapped_column(ForeignKey("raw_posts.id"))
    translated_text: Mapped[str] = mapped_column(default="")
    media_paths: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="pending_approval")
    # pending_approval / delivered (карточка отправлена, кнопок нет) / approved / rejected / published / card_failed
    target_channel_id: Mapped[int | None] = mapped_column(ForeignKey("target_channels.id"), nullable=True)
    approval_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    approval_message_id: Mapped[int | None] = mapped_column(nullable=True)
    decided_by: Mapped[str] = mapped_column(String(128), default="")
    decided_at: Mapped[dt.datetime | None] = mapped_column(**_TZ_NULLABLE)
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    raw_post: Mapped[RawPost] = relationship()
    target_channel: Mapped[TargetChannel | None] = relationship()

    __table_args__ = (Index("ix_draft_posts_status", "status"),)


class PublishedPost(Base):
    """Record of a post published into a target channel."""

    __tablename__ = "published_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_post_id: Mapped[int] = mapped_column(ForeignKey("draft_posts.id"))
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    tg_message_id: Mapped[int] = mapped_column()
    published_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    draft_post: Mapped[DraftPost] = relationship()
    target_channel: Mapped[TargetChannel] = relationship()


class PostStats(Base):
    """Актуальные метрики опубликованного поста — просмотры/репосты/реакции/
    комментарии. Bot API их не отдаёт, собираются через MTProto (Telethon)."""

    __tablename__ = "post_stats"

    id: Mapped[int] = mapped_column(primary_key=True)
    published_post_id: Mapped[int] = mapped_column(ForeignKey("published_posts.id"), unique=True)
    views: Mapped[int] = mapped_column(default=0)
    forwards: Mapped[int] = mapped_column(default=0)
    reactions_count: Mapped[int] = mapped_column(default=0)
    reactions_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    comments_count: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    published_post: Mapped[PublishedPost] = relationship()


class PostForward(Base):
    """Публичный репост нашего поста в другой канал/группу (stats.getMessagePublicForwards,
    собирается через MTProto — Bot API таких данных не даёт)."""

    __tablename__ = "post_forwards"

    id: Mapped[int] = mapped_column(primary_key=True)
    published_post_id: Mapped[int] = mapped_column(ForeignKey("published_posts.id"))
    forward_chat_id: Mapped[int] = mapped_column(BigInteger)
    forward_chat_title: Mapped[str] = mapped_column(String(255), default="")
    forward_chat_username: Mapped[str] = mapped_column(String(255), default="")
    forward_chat_type: Mapped[str] = mapped_column(String(16), default="channel")  # channel / group
    forward_message_id: Mapped[int] = mapped_column()
    forwarded_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    views: Mapped[int] = mapped_column(default=0)

    published_post: Mapped[PublishedPost] = relationship()

    __table_args__ = (
        UniqueConstraint(
            "published_post_id", "forward_chat_id", "forward_message_id", name="uq_post_forwards_post_chat_msg"
        ),
        Index("ix_post_forwards_forwarded_at", "forwarded_at"),
    )


class ChannelPost(Base):
    """Реальный пост нашего канала — вне зависимости от того, как он туда попал (через систему,
    вручную, другим админом). Зеркалится из Telegram юзерботом; альбом считается одним постом.
    По этой таблице считаются отчёты и «Топ постов»."""

    __tablename__ = "channel_posts"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    tg_message_id: Mapped[int] = mapped_column()  # у альбома — id первого сообщения
    grouped_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    posted_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    snippet: Mapped[str] = mapped_column(String(300), default="")
    has_media: Mapped[bool] = mapped_column(default=False)
    is_system: Mapped[bool] = mapped_column(default=False)  # опубликован через апрув-систему
    views: Mapped[int] = mapped_column(default=0)
    forwards: Mapped[int] = mapped_column(default=0)
    reactions_count: Mapped[int] = mapped_column(default=0)
    comments_count: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (
        UniqueConstraint("target_channel_id", "tg_message_id", name="uq_channel_posts_target_msg"),
        Index("ix_channel_posts_posted_at", "posted_at"),
    )


class Competitor(Base):
    """Чужой публичный канал, за которым следим для сравнения с нашим."""

    __tablename__ = "competitors"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    last_fetched_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str] = mapped_column(String(255), default="")


class CompetitorSnapshot(Base):
    """Показатели конкурента за день (в течение дня запись обновляется): подписчики и
    метрики по постам за последние 30 дней."""

    __tablename__ = "competitor_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    competitor_id: Mapped[int] = mapped_column(ForeignKey("competitors.id"))
    snap_date: Mapped[dt.date] = mapped_column(Date)
    subscribers: Mapped[int] = mapped_column(default=0)
    posts_7d: Mapped[int] = mapped_column(default=0)
    posts_30d: Mapped[int] = mapped_column(default=0)
    avg_views_30d: Mapped[int] = mapped_column(default=0)
    captured_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (UniqueConstraint("competitor_id", "snap_date", name="uq_competitor_snapshots_day"),)


class PostViewSnapshot(Base):
    """Просмотры поста через N часов после публикации (12/24/48) — основа «рекламного охвата»
    и ERR24. Задним числом не восстановить, копится с момента запуска. Без FK на channel_posts:
    удаление поста из зеркала не должно упираться в снимки."""

    __tablename__ = "post_view_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    tg_message_id: Mapped[int] = mapped_column()
    age_hours: Mapped[int] = mapped_column()
    views: Mapped[int] = mapped_column(default=0)
    captured_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (
        UniqueConstraint("target_channel_id", "tg_message_id", "age_hours", name="uq_post_view_snapshots"),
    )


class ChannelAnalytics(Base):
    """Официальная аналитика канала от Telegram (stats.getBroadcastStats) — одна актуальная
    запись на канал: сводные значения и графики в нормализованном JSON."""

    __tablename__ = "channel_analytics"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"), unique=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    fetched_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)


class ChannelMention(Base):
    """Упоминание нашего канала (@username или ссылка t.me/...) в чужом сообщении —
    найдено глобальным поиском Telegram или поиском по каналам-источникам."""

    __tablename__ = "channel_mentions"

    id: Mapped[int] = mapped_column(primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    chat_title: Mapped[str] = mapped_column(String(255), default="")
    chat_username: Mapped[str] = mapped_column(String(255), default="")
    chat_type: Mapped[str] = mapped_column(String(16), default="channel")  # channel / group
    message_id: Mapped[int] = mapped_column()
    message_date: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    snippet: Mapped[str] = mapped_column(String(300), default="")
    matched: Mapped[str] = mapped_column(String(255), default="")  # что именно нашли: @username / t.me/+код
    views: Mapped[int] = mapped_column(default=0)
    found_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (
        UniqueConstraint("chat_id", "message_id", name="uq_channel_mentions_chat_msg"),
        Index("ix_channel_mentions_message_date", "message_date"),
    )


# --- stats / attribution (3.x) ------------------------------------------

class InviteLink(Base):
    """Named invite link created programmatically for source attribution (3.4)."""

    __tablename__ = "invite_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    name: Mapped[str] = mapped_column(String(32))  # short code, Telegram's 32-char limit
    tg_invite_link: Mapped[str] = mapped_column(String(255))
    source_label: Mapped[str] = mapped_column(String(255), default="")
    campaign_tag: Mapped[str] = mapped_column(String(128), default="")
    revoked: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    created_by: Mapped[str] = mapped_column(String(128), default="")

    target_channel: Mapped[TargetChannel] = relationship()

    __table_args__ = (Index("ix_invite_links_name", "name"),)


class InviteLinkCost(Base):
    """Стоимость размещения рекламы с этой инвайт-ссылкой — для цены подписчика и перехода.
    Отдельной таблицей, а не колонкой: create_all не меняет уже существующие таблицы."""

    __tablename__ = "invite_link_costs"

    id: Mapped[int] = mapped_column(primary_key=True)
    invite_link_id: Mapped[int] = mapped_column(ForeignKey("invite_links.id"), unique=True)
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    currency: Mapped[str] = mapped_column(String(8), default="€")
    updated_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)


class LinkClick(Base):
    """Переход по ссылке-счётчику /go/<name> (admin/app.py). Telegram не сообщает число открытий
    инвайт-ссылки, поэтому считаем сами: записываем переход и перенаправляем на инвайт-ссылку."""

    __tablename__ = "link_clicks"

    id: Mapped[int] = mapped_column(primary_key=True)
    invite_link_id: Mapped[int] = mapped_column(ForeignKey("invite_links.id"))
    clicked_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    visitor_hash: Mapped[str] = mapped_column(String(64))  # sha256(ip + user-agent + секрет) — для «уникальных»
    source: Mapped[str] = mapped_column(String(8), default="link", server_default="link")  # link | qr

    __table_args__ = (Index("ix_link_clicks_link_time", "invite_link_id", "clicked_at"),)


class SubscriberEvent(Base):
    """join/leave events, optionally attributed to an invite link (3.4.3/3.4.4)."""

    __tablename__ = "subscriber_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    # BIGINT: id новых аккаунтов Telegram давно превышают int32 (иначе вставка падает на Postgres).
    tg_user_id: Mapped[int] = mapped_column(BigInteger)
    event_type: Mapped[str] = mapped_column(String(8))  # join / leave
    invite_link_id: Mapped[int | None] = mapped_column(ForeignKey("invite_links.id"), nullable=True)
    is_direct: Mapped[bool] = mapped_column(default=False)  # joined w/o a tracked invite link
    occurred_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    target_channel: Mapped[TargetChannel] = relationship()
    invite_link: Mapped[InviteLink | None] = relationship()

    __table_args__ = (
        Index("ix_subscriber_events_channel_user", "target_channel_id", "tg_user_id"),
    )


class ChannelStatsDaily(Base):
    """Subscriber-count snapshots (3.2)."""

    __tablename__ = "channel_stats_daily"

    id: Mapped[int] = mapped_column(primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    snapshot_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    subscriber_count: Mapped[int] = mapped_column()

    target_channel: Mapped[TargetChannel] = relationship()

    __table_args__ = (Index("ix_channel_stats_daily_channel_time", "target_channel_id", "snapshot_at"),)


class ReportLog(Base):
    """Отметка об уже отправленном ежедневном/месячном отчёте (news_agent/reports/) —
    защита от повторной отправки при рестарте сервиса рядом со временем отчёта."""

    __tablename__ = "report_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # daily / monthly
    period_key: Mapped[str] = mapped_column(String(16))  # "2026-09-24" / "2026-09"
    sent_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (UniqueConstraint("kind", "period_key", name="uq_report_logs_kind_period"),)


# --- force-sub gating groups ---------------------------------------------

class GatedGroup(Base):
    """Группа, где сообщения участников, не подписанных на target_channel,
    удаляются, пока они не подпишутся (force-sub)."""

    __tablename__ = "gated_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("target_channels.id"))
    active: Mapped[bool] = mapped_column(default=True)
    added_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)
    added_by: Mapped[str] = mapped_column(String(128), default="")

    target_channel: Mapped[TargetChannel] = relationship()


# --- предложка новостей от подписчиков --------------------------------------

class NewsSubmission(Base):
    """Новость, присланная подписчиком через бот-предложку. Сама новость живёт
    как обычный DraftPost (проходит через карточку/правку/публикацию), а здесь —
    кто её прислал, чтобы редактор мог ответить автору."""

    __tablename__ = "news_submissions"

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_post_id: Mapped[int] = mapped_column(ForeignKey("draft_posts.id"), unique=True)
    tg_user_id: Mapped[int] = mapped_column(BigInteger)
    username: Mapped[str] = mapped_column(String(64), default="")
    first_name: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    draft_post: Mapped[DraftPost] = relationship()

    __table_args__ = (Index("ix_news_submissions_user", "tg_user_id"),)


# --- блогеры: кто и сколько «живой» аудитории привёл в канал -------------------

class Blogger(Base):
    """Блогер, который приводит аудиторию в канал. Площадок может быть несколько —
    по отдельной ссылке на каждую (BloggerLink)."""

    __tablename__ = "bloggers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    links: Mapped[list["BloggerLink"]] = relationship(back_populates="blogger")


class BloggerLink(Base):
    """Именная инвайт-ссылка блогера на конкретной площадке."""

    __tablename__ = "blogger_links"

    id: Mapped[int] = mapped_column(primary_key=True)
    blogger_id: Mapped[int] = mapped_column(ForeignKey("bloggers.id"))
    invite_link_id: Mapped[int] = mapped_column(ForeignKey("invite_links.id"), unique=True)
    platform: Mapped[str] = mapped_column(String(32), default="")

    blogger: Mapped[Blogger] = relationship(back_populates="links")
    invite_link: Mapped[InviteLink] = relationship()


class JoinProfile(Base):
    """Публичные признаки аккаунта в момент вступления — для оценки качества аудитории блогеров.
    Telegram отдаёт боту только эти поля; данных до включения сбора нет."""

    __tablename__ = "join_profiles"

    id: Mapped[int] = mapped_column(primary_key=True)
    subscriber_event_id: Mapped[int] = mapped_column(ForeignKey("subscriber_events.id"), unique=True)
    tg_user_id: Mapped[int] = mapped_column(BigInteger)
    has_username: Mapped[bool] = mapped_column(default=False)
    is_premium: Mapped[bool] = mapped_column(default=False)
    language_code: Mapped[str] = mapped_column(String(16), default="")


# --- модерация чатов (news_agent/bot/moderation.py) ------------------------

class ModerationChat(Base):
    """Настройки модерации одного чата: группы/комментариев (kind=group) или целевого канала
    (kind=channel — для него работает только антинакрутка). Все фильтры группы по умолчанию выключены:
    бот ничего не удаляет, пока их не включили."""

    __tablename__ = "moderation_chats"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    kind: Mapped[str] = mapped_column(String(8), default="group")  # group / channel

    antispam: Mapped[bool] = mapped_column(default=False)
    antiflood: Mapped[bool] = mapped_column(default=False)
    stopwords: Mapped[bool] = mapped_column(default=False)
    block_channels: Mapped[bool] = mapped_column(default=False)  # True: сообщения «от имени каналов» запрещены
    block_links: Mapped[bool] = mapped_column(default=False)  # True: ссылки от пользователей запрещены
    antiboost: Mapped[bool] = mapped_column(default=False)  # только для kind=channel
    delete_service: Mapped[bool] = mapped_column(default=False)  # удалять системные сообщения («вступил», «закрепил» …)
    # Какие категории системных сообщений удалять (ключи из news_agent/bot/moderation.SERVICE_KINDS).
    service_kinds: Mapped[str] = mapped_column(String(100), default="join,leave,pin,chat_info,video_chat,other")

    flood_limit: Mapped[int] = mapped_column(default=5)  # сообщений…
    flood_window: Mapped[int] = mapped_column(default=10)  # …за столько секунд
    mute_minutes: Mapped[int] = mapped_column(default=10)
    link_whitelist: Mapped[str] = mapped_column(String(1000), default="")  # разрешённые домены/ссылки через запятую
    # Каналы, чьи посты и пересылки не модерируются: @username (без @, в нижнем регистре) или числовой id, через запятую.
    allowed_channels: Mapped[str] = mapped_column(String(1000), default="")
    boost_threshold: Mapped[int] = mapped_column(default=20)  # вступлений за окно, после которого шлём оповещение
    boost_window: Mapped[int] = mapped_column(default=10)  # минут

    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)


class ModerationStopWord(Base):
    """Стоп-слово или фраза. tg_chat_id = 0 — действует во всех чатах под модерацией."""

    __tablename__ = "moderation_stop_words"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger, default=0)
    word: Mapped[str] = mapped_column(String(128))

    __table_args__ = (UniqueConstraint("tg_chat_id", "word", name="uq_moderation_stop_words_chat_word"),)


class ModerationEvent(Base):
    """Что и почему удалил модератор — для статистики и разбора спорных случаев."""

    __tablename__ = "moderation_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    tg_chat_id: Mapped[int] = mapped_column(BigInteger)
    tg_user_id: Mapped[int] = mapped_column(BigInteger, default=0)
    user_label: Mapped[str] = mapped_column(String(128), default="")
    reason: Mapped[str] = mapped_column(String(16))  # spam / flood / stopword / channel / links
    detail: Mapped[str] = mapped_column(String(200), default="")
    snippet: Mapped[str] = mapped_column(String(200), default="")
    action: Mapped[str] = mapped_column(String(16), default="delete")  # delete / mute
    created_at: Mapped[dt.datetime] = mapped_column(**_TZ_NOW)

    __table_args__ = (Index("ix_moderation_events_chat_time", "tg_chat_id", "created_at"),)
