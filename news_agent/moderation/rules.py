"""Правила модерации без привязки к Telegram: стоп-слова, ссылки, спам-оценка, антифлуд.

Всё здесь — чистые функции и небольшие классы с состоянием в памяти, поэтому правила легко
проверять тестами. Сам бот (удаление, мьют, настройки) — в news_agent/bot/moderation.py."""
from __future__ import annotations

import re
import time
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Iterable, Sequence

# --- нормализация текста --------------------------------------------------------------------

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"))
# Латиница и цифры, которые спамеры подставляют вместо похожих русских букв («казiно», «cасino»).
_LOOKALIKE = str.maketrans(
    {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с", "x": "х", "y": "у", "k": "к", "m": "м", "t": "т", "h": "н", "b": "в", "i": "и", "0": "о", "3": "з"}
)
_CYR = re.compile("[а-яё]")
_LAT = re.compile("[a-z]")


def normalize(text: str) -> str:
    """Нижний регистр, ё→е, без невидимых символов и «украшений» (диакритика, схожие юникод-символы)."""
    text = unicodedata.normalize("NFKC", text or "").translate(_ZERO_WIDTH).lower().replace("ё", "е")
    text = "".join(ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", text).strip()


def deobfuscate(text: str) -> str:
    """Версия для поиска «зашифрованных» слов: в словах, где смешаны латиница и кириллица,
    латинские двойники заменяются русскими буквами."""

    def fix(match: re.Match) -> str:
        word = match.group(0)
        if _CYR.search(word) and _LAT.search(word):
            return word.translate(_LOOKALIKE)
        return word

    return re.sub(r"[\w]+", fix, text)


# --- стоп-слова -----------------------------------------------------------------------------

def parse_words(raw: str) -> list[str]:
    """Слова/фразы из текста пользователя: через запятую или с новой строки."""
    words = []
    for part in re.split(r"[,\n;]+", raw or ""):
        word = normalize(part).strip(" \"'«»")
        if word and len(word) <= 100 and word not in words:
            words.append(word)
    return words


def find_stop_word(text: str, words: Iterable[str]) -> str | None:
    """Первое найденное стоп-слово. Слово ищется с начала слова, поэтому основа «крипт» ловит
    «крипта», «криптовалюта», а целое слово «чат» — не срабатывает на «качать» (середина слова)."""
    if not text:
        return None
    haystacks = {normalize(text)}
    haystacks.add(deobfuscate(next(iter(haystacks))))
    for word in words:
        needle = normalize(word)
        if not needle:
            continue
        pattern = re.compile(r"(?<![\w])" + re.escape(needle))
        if any(pattern.search(h) for h in haystacks):
            return word
    return None


# --- ссылки ---------------------------------------------------------------------------------

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+|\b(?:t|telegram)\.me/[^\s<>\"']+")
_BARE_DOMAIN_RE = re.compile(
    r"(?i)(?<![@\w.-])((?:[a-z0-9-]+\.)+(?:com|net|org|ru|ua|by|kz|es|io|me|co|info|biz|xyz|top|site|online|shop|club|link|app|dev|cc|ly|gl|gg|tv|su|pro|store))(?![\w-])(/[^\s]*)?"
)
_INVITE_RE = re.compile(r"(?i)(?:t|telegram)\.me/(?:\+|joinchat/)|tg://join")


def _clean_url(url: str) -> str:
    url = url.strip().rstrip(".,;:!?)»”\"'")
    url = re.sub(r"(?i)^(?:https?://)", "", url)
    url = re.sub(r"(?i)^www\.", "", url)
    return url.lower().rstrip("/")


def extract_links(text: str, entity_urls: Sequence[str] = ()) -> list[str]:
    """Ссылки сообщения в виде «домен/путь» без схемы: явные URL из текста, ссылки из entity
    (в том числе спрятанные за словами) и голые домены вроде «site.com/promo»."""
    found: list[str] = []
    for url in entity_urls:
        cleaned = _clean_url(url)
        if cleaned:
            found.append(cleaned)
    for match in _URL_RE.finditer(text or ""):
        found.append(_clean_url(match.group(0)))
    for match in _BARE_DOMAIN_RE.finditer(text or ""):
        found.append(_clean_url(match.group(1) + (match.group(2) or "")))
    unique = []
    for link in found:
        if link and not any(link == other or other.startswith(link + "/") for other in unique):
            unique.append(link)
    # Убираем «домен» если уже есть более длинная ссылка с этим доменом, найденная другим шаблоном.
    return [u for u in unique if not any(o != u and o.startswith(u + "/") for o in unique)]


def is_invite_link(link: str) -> bool:
    return bool(_INVITE_RE.search(link)) or bool(re.match(r"(?i)(?:t|telegram)\.me/(?:\+|joinchat/)", link))


def parse_whitelist(raw: str) -> list[str]:
    return [item for item in (_clean_url(part) for part in re.split(r"[,\s;]+", raw or "")) if item]


def parse_channel_refs(raw: str) -> list[str]:
    """Каналы из текста: «@name», «t.me/name», «https://t.me/name/123» → «name» (нижний регистр);
    числовой id («-1001234567890») остаётся как есть. Служебные ссылки t.me/+… и c/… не подходят."""
    refs: list[str] = []
    for part in re.split(r"[,\s;]+", raw or ""):
        part = part.strip().rstrip(".,;:!?)»”\"'")
        if not part:
            continue
        if re.fullmatch(r"-?\d{5,}", part):
            ref = part
        else:
            part = re.sub(r"(?i)^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/", "", part)
            part = part.lstrip("@").split("/", 1)[0].split("?", 1)[0].lower()
            if not re.fullmatch(r"[a-z][a-z0-9_]{3,31}", part):
                continue
            ref = part
        if ref not in refs:
            refs.append(ref)
    return refs


def channel_allowed(allowed: Iterable[str], chat_id: int | None, username: str | None) -> bool:
    """Канал (по id или @username) есть в списке разрешённых."""
    allowed = set(allowed)
    return bool((chat_id is not None and str(chat_id) in allowed) or (username and username.lower() in allowed))


def link_allowed(link: str, whitelist: Iterable[str]) -> bool:
    """Ссылка разрешена, если совпадает с записью белого списка: домен («example.com» разрешает и
    поддомены) или домен с путём («t.me/budvkurse_cb» разрешает ссылки внутри этого канала)."""
    host = link.split("/", 1)[0]
    for entry in whitelist:
        if "/" in entry:
            if link == entry or link.startswith(entry + "/"):
                return True
        elif host == entry or host.endswith("." + entry):
            return True
    return False


def disallowed_links(links: Iterable[str], whitelist: Iterable[str]) -> list[str]:
    wl = list(whitelist)
    return [link for link in links if not link_allowed(link, wl)]


# --- антиспам -------------------------------------------------------------------------------

# Шаблоны типичного спама. Один шаблон сам по себе — не приговор: в сумме с ссылкой, @-упоминанием
# или вторым шаблоном набирается порог.
SPAM_PATTERNS: list[re.Pattern] = [
    re.compile(p)
    for p in (
        r"заработ\w*\s+(на\s+дому|удален|онлайн|в\s+интернет|на\s+телефон)",
        r"(быстр|лёгк|легк|простой)\w*\s+(заработ|деньги|доход)",
        r"пассивн\w+\s+доход",
        r"работа\s+(на\s+)?(удален|дистанц|дом)",
        r"без\s+вложени",
        r"пиши\w*\s+(мне\s+)?в\s+(лс|личк|директ|л\.с)",
        r"(подробност\w+|детал\w+)\s+в\s+(лс|личк|директ)",
        r"бинарн\w+\s+опцион",
        r"казино|\bcasino\b|\bбукмекер",
        r"крипто\w*\s+(сигнал|инвест|арбитраж|проект)",
        r"инвестиц\w+.{0,40}(прибыл|процент|доход)",
        r"гарантирован\w+\s+(доход|прибыл|заработ)",
        r"(набира\w+|ищу)\s+(людей|команду|партнер|сотрудник)",
        r"порно|интим\s*услуг|секс\s*знакомств|эскорт",
        r"(18\+|🔞)",
        r"\bforex\b|\bbetting\b|\bairdrop\b",
        r"earn\s+\$?\d+|dm\s+me|write\s+me\s+in\s+(dm|pm)",
    )
]

DUPLICATE_MIN_LEN = 12
SPAM_THRESHOLD = 3


@dataclass
class SpamVerdict:
    score: int
    reasons: list[str] = field(default_factory=list)

    @property
    def is_spam(self) -> bool:
        return self.score >= SPAM_THRESHOLD


class DuplicateTracker:
    """Помнит недавние сообщения чата, чтобы заметить копипаст: один и тот же текст от одного
    человека несколько раз подряд или от разных людей волной."""

    def __init__(self, max_per_chat: int = 300) -> None:
        self._recent: dict[int, deque] = defaultdict(lambda: deque(maxlen=max_per_chat))

    def record(self, chat_id: int, user_id: int, text: str, now: float | None = None) -> tuple[int, int]:
        """Записывает сообщение и возвращает (сколько раз этот текст написал этот же человек за 10 минут,
        сколько разных людей написали его за 5 минут) — с учётом текущего сообщения."""
        now = time.monotonic() if now is None else now
        key = normalize(text)
        recent = self._recent[chat_id]
        while recent and now - recent[0][0] > 600:
            recent.popleft()
        recent.append((now, user_id, key))
        if len(key) < DUPLICATE_MIN_LEN:
            return 1, 1
        same_user = sum(1 for _, uid, k in recent if k == key and uid == user_id)
        users = {uid for ts, uid, k in recent if k == key and now - ts <= 300}
        return same_user, len(users)


def score_spam(text: str, links: Sequence[str], mention_count: int, repeats: tuple[int, int], whitelist: Iterable[str] = ()) -> SpamVerdict:
    """Оценка «похоже на спам»: сумма баллов за признаки, порог — SPAM_THRESHOLD."""
    verdict = SpamVerdict(0)
    wl = list(whitelist)
    foreign = disallowed_links(links, wl)
    if any(is_invite_link(link) for link in foreign):
        verdict.score += 3
        verdict.reasons.append("инвайт-ссылка в чужой чат")
    if len(foreign) >= 3:
        verdict.score += 2
        verdict.reasons.append(f"много ссылок ({len(foreign)})")
    elif foreign:
        verdict.score += 1
        verdict.reasons.append("ссылка")
    if mention_count >= 4:
        verdict.score += 2
        verdict.reasons.append(f"много упоминаний ({mention_count})")
    elif mention_count:
        verdict.score += 1
        verdict.reasons.append("упоминание")
    norm = normalize(text)
    probe = [norm, deobfuscate(norm)]
    matched = [p.pattern for p in SPAM_PATTERNS if any(p.search(h) for h in probe)]
    if matched:
        verdict.score += min(2 * len(matched), 4)
        verdict.reasons.append("типичный спам-текст")
    same_user, distinct_users = repeats
    if same_user >= 3:
        verdict.score += 3
        verdict.reasons.append(f"один текст {same_user} раза подряд")
    elif distinct_users >= 3:
        verdict.score += 3
        verdict.reasons.append(f"один текст от {distinct_users} разных людей")
    return verdict


# --- антифлуд -------------------------------------------------------------------------------

class FloodTracker:
    """Скользящее окно сообщений по паре (чат, пользователь) и счётчик нарушений для мьюта."""

    def __init__(self) -> None:
        self._messages: dict[tuple[int, int], deque] = defaultdict(deque)
        self._strikes: dict[tuple[int, int], deque] = defaultdict(deque)

    def record(self, chat_id: int, user_id: int, window: int, limit: int, now: float | None = None) -> bool:
        """True, если это сообщение превысило лимит «limit сообщений за window секунд»."""
        now = time.monotonic() if now is None else now
        q = self._messages[(chat_id, user_id)]
        q.append(now)
        while q and now - q[0] > window:
            q.popleft()
        return len(q) > limit

    def strike(self, chat_id: int, user_id: int, within: int = 300, now: float | None = None) -> int:
        """Регистрирует нарушение, возвращает число нарушений за последние within секунд."""
        now = time.monotonic() if now is None else now
        q = self._strikes[(chat_id, user_id)]
        q.append(now)
        while q and now - q[0] > within:
            q.popleft()
        return len(q)

    def reset_strikes(self, chat_id: int, user_id: int) -> None:
        self._strikes.pop((chat_id, user_id), None)

    def forget_old(self, max_age: int = 3600, now: float | None = None) -> None:
        """Чистит память от давно молчавших пользователей."""
        now = time.monotonic() if now is None else now
        for store in (self._messages, self._strikes):
            for key in [k for k, q in store.items() if not q or now - q[-1] > max_age]:
                del store[key]
