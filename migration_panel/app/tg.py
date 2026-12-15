"""Работа с Telegram через Telethon: вход, проверка групп, анализ, Dry Run и прямое добавление."""
import asyncio
import datetime
import json
import random
import re
import time

from telethon import TelegramClient, errors, functions, utils
from telethon.tl.functions.channels import InviteToChannelRequest
from telethon.tl.types import Channel, Chat, InputUser, User

from . import db
from .config import CREDS_PATH, SESSION_PATH, secure_file


def parse_group_ref(raw: str) -> str:
    """https://t.me/name, t.me/name, @name, name -> name. Инвайт-ссылки не принимаются."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Пустая ссылка/username")
    if re.search(r"t\.me/(\+|joinchat/)", s):
        raise ValueError("Пригласительные ссылки не поддерживаются — нужен публичный username")
    s = re.sub(r"^(https?://)?(www\.)?(t|telegram)\.me/", "", s).split("?")[0].strip("/@ ")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,64}", s):
        raise ValueError(f"Некорректный username: {raw!r}")
    return s


class TelegramManager:
    def __init__(self, broadcast):
        self.broadcast = broadcast          # async callable(dict)
        self.client: TelegramClient | None = None
        self.phone: str | None = None
        self.phone_code_hash: str | None = None
        self.me = None
        self.state = "idle"                 # idle | analysis | dry_run | migration
        self.progress = {"phase": "", "done": 0, "total": 0}
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.groups: dict[str, dict] = {"source": {}, "target": {}}

    # ---------- учётные данные ----------
    def has_credentials(self) -> bool:
        return CREDS_PATH.exists()

    def save_credentials(self, api_id: int, api_hash: str):
        CREDS_PATH.write_text(json.dumps({"api_id": api_id, "api_hash": api_hash}))
        secure_file(CREDS_PATH)

    def _load_credentials(self):
        d = json.loads(CREDS_PATH.read_text())
        return int(d["api_id"]), d["api_hash"]

    # ---------- подключение ----------
    async def _ensure_client(self) -> TelegramClient:
        if self.client is None:
            api_id, api_hash = self._load_credentials()
            self.client = TelegramClient(str(SESSION_PATH), api_id, api_hash)
        if not self.client.is_connected():
            await self.client.connect()
        secure_file(SESSION_PATH.with_suffix(".session"))
        return self.client

    async def connect(self, api_id=None, api_hash=None):
        if api_id and api_hash:
            if self.client and self.client.is_connected():
                await self.client.disconnect()
            self.client = None
            self.save_credentials(int(api_id), api_hash.strip())
        if not self.has_credentials():
            raise ValueError("Укажите api_id и api_hash")
        c = await self._ensure_client()
        if await c.is_user_authorized():
            await self._refresh_me()
            return {"authorized": True}
        return {"authorized": False}

    async def _refresh_me(self):
        self.me = await self.client.get_me()

    async def send_code(self, phone: str):
        c = await self._ensure_client()
        self.phone = phone.strip()
        sent = await c.send_code_request(self.phone)
        self.phone_code_hash = sent.phone_code_hash
        return {"code_sent": True}

    async def sign_in(self, code: str | None, password: str | None):
        c = await self._ensure_client()
        try:
            if code:
                await c.sign_in(self.phone, code.strip(), phone_code_hash=self.phone_code_hash)
            else:
                await c.sign_in(password=password)
        except errors.SessionPasswordNeededError:
            if not password:
                return {"authorized": False, "need_password": True}
            await c.sign_in(password=password)
        await self._refresh_me()
        return {"authorized": True}

    async def logout(self):
        if self.client:
            try:
                await self.client.log_out()
            except Exception:
                pass
            self.client = None
        self.me = None

    def connection_info(self):
        return {
            "has_credentials": self.has_credentials(),
            "connected": bool(self.client and self.client.is_connected()),
            "authorized": self.me is not None,
            "account": (
                {"id": self.me.id, "name": utils.get_display_name(self.me),
                 "username": self.me.username}
                if self.me else None
            ),
        }

    # ---------- группы ----------
    async def check_group(self, role: str, raw: str) -> dict:
        c = await self._ensure_client()
        info = {"role": role, "input": raw, "ok": False}
        try:
            name = parse_group_ref(raw)
            ent = await c.get_entity(name)
        except ValueError as e:
            info["error"] = str(e)
            return info
        except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
            info["error"] = "Группа с таким username не найдена"
            return info
        except errors.FloodWaitError as e:
            info["error"] = f"FloodWait: подождите {e.seconds} с"
            return info

        if isinstance(ent, User):
            info["error"] = "Это пользователь, а не группа"
            return info
        if not isinstance(ent, (Channel, Chat)):
            info["error"] = "Неподдерживаемый тип чата"
            return info

        info.update(
            ok=True, id=ent.id, title=getattr(ent, "title", ""),
            username=getattr(ent, "username", None),
            type="supergroup" if getattr(ent, "megagroup", False)
            else "channel" if isinstance(ent, Channel) else "group",
            access="ok",
        )
        # количество участников
        try:
            if isinstance(ent, Channel):
                full = await c(functions.channels.GetFullChannelRequest(ent))
                info["members"] = full.full_chat.participants_count
                info["can_view_participants"] = not full.full_chat.participants_hidden
            else:
                info["members"] = getattr(ent, "participants_count", None)
        except Exception as e:  # noqa: BLE001
            info["members"] = getattr(ent, "participants_count", None)
            info["access"] = f"ограниченный ({type(e).__name__})"

        # права текущего аккаунта
        info["is_member"] = not bool(getattr(ent, "left", False))
        try:
            perms = await c.get_permissions(ent, "me")
            info["is_admin"] = bool(perms.is_admin)
            info["is_creator"] = bool(perms.is_creator)
            info["can_invite"] = bool(perms.is_creator or perms.invite_users)
            info["can_add_admins"] = bool(perms.is_creator or getattr(perms, "add_admins", False))
        except Exception as e:  # noqa: BLE001
            info["is_admin"] = info["is_creator"] = info["can_invite"] = False
            info["rights_note"] = f"Права не определены: {type(e).__name__}"

        if role == "target":
            if not info.get("can_invite"):
                info["warning"] = "У аккаунта нет права «Добавлять участников» в целевой группе"
            if not info["is_admin"]:
                info["warning"] = (info.get("warning", "") +
                                   " Аккаунт не администратор целевой группы.").strip()
        self.groups[role] = {"entity": ent, "info": info}
        db.set_kv(f"{role}_info", json.dumps({k: v for k, v in info.items()}, ensure_ascii=False))
        if role == "source":
            db.set_kv("source_count", info.get("members") or 0)
        await self.push_state()
        return info

    # ---------- анализ ----------
    def start_task(self, kind: str, coro_factory):
        if self._task and not self._task.done():
            raise RuntimeError("Уже выполняется другая операция")
        self._stop.clear()
        self.state = kind
        self._task = asyncio.create_task(self._wrap(kind, coro_factory))

    async def _wrap(self, kind, coro_factory):
        try:
            await coro_factory()
        except errors.FloodWaitError as e:
            await self.broadcast({"type": "log", "level": "error",
                                  "msg": f"FloodWait {e.seconds} с — процесс остановлен"})
        except Exception as e:  # noqa: BLE001
            await self.broadcast({"type": "log", "level": "error",
                                  "msg": f"{kind}: {type(e).__name__}: {e}"})
        finally:
            self.state = "idle"
            self.progress = {"phase": "", "done": 0, "total": 0}
            await self.push_state()

    def stop(self):
        self._stop.set()

    async def analysis(self):
        src = self.groups["source"].get("entity")
        tgt = self.groups["target"].get("entity")
        if not src or not tgt:
            raise RuntimeError("Сначала выполните Check Groups для обеих групп")
        c = self.client
        now = time.time()

        # 1. участники целевой группы (для исключения уже присутствующих)
        self.progress = {"phase": "Чтение целевой группы", "done": 0,
                         "total": self.groups["target"]["info"].get("members") or 0}
        target_ids = set()
        async for u in c.iter_participants(tgt, aggressive=False):
            if self._stop.is_set():
                await self.broadcast({"type": "log", "level": "warn", "msg": "Анализ остановлен вручную"})
                return
            target_ids.add(u.id)
            if len(target_ids) % 50 == 0:
                self.progress["done"] = len(target_ids)
                await self.push_state()

        # 2. участники исходной группы
        self.progress = {"phase": "Чтение исходной группы", "done": 0,
                         "total": self.groups["source"]["info"].get("members") or 0}
        seen = set()
        batch = []
        async for u in c.iter_participants(src, aggressive=False):
            if self._stop.is_set():
                await self.broadcast({"type": "log", "level": "warn", "msg": "Анализ остановлен вручную"})
                break
            if u.id in seen:                       # дубликаты
                continue
            seen.add(u.id)
            if u.bot:
                status, reason = "excluded_bot", "Бот"
            elif u.deleted:
                status, reason = "excluded_deleted", "Удалённый аккаунт"
            elif u.id in target_ids:
                status, reason = "in_target", "Уже в целевой группе"
            else:
                status, reason = "pending", None
            batch.append((u.id, u.username, u.first_name, u.last_name, int(bool(u.bot)),
                          int(bool(u.deleted)), u.access_hash, int(u.id in target_ids),
                          status, reason, now))
            if len(batch) >= 200:
                self._flush(batch); batch = []
                self.progress["done"] = len(seen)
                await self.push_state()
        self._flush(batch)
        self.progress["done"] = len(seen)
        db.set_kv("analysis_at", time.time())
        await self.broadcast({"type": "log", "level": "info",
                              "msg": f"Анализ завершён: получено профилей {len(seen)}"})

    @staticmethod
    def _flush(batch):
        if not batch:
            return
        # Статусы added/unavailable/error (результат прошлых операций) не затираем:
        # это гарантирует, что после перезапуска успешные операции не повторяются.
        db.executemany(
            """INSERT INTO members(tg_id,username,first_name,last_name,is_bot,is_deleted,
                                   access_hash,in_target,status,reason,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(tg_id) DO UPDATE SET
                 username=excluded.username, first_name=excluded.first_name,
                 last_name=excluded.last_name, access_hash=excluded.access_hash,
                 in_target=excluded.in_target, updated_at=excluded.updated_at,
                 status=CASE WHEN members.status IN ('added','unavailable','error')
                             THEN members.status ELSE excluded.status END,
                 reason=CASE WHEN members.status IN ('added','unavailable','error')
                             THEN members.reason ELSE excluded.reason END""",
            batch,
        )


    # ---------- настройки миграции ----------
    DEFAULTS = {"daily_limit": 50, "delay_min": 30, "delay_max": 60}
    HARD_MAX_DAILY = 400
    MIN_DELAY = 15

    def get_settings(self) -> dict:
        return {k: int(db.get_kv(f"mig_{k}", v)) for k, v in self.DEFAULTS.items()}

    def save_settings(self, daily_limit: int, delay_min: int, delay_max: int) -> dict:
        if not 1 <= daily_limit <= self.HARD_MAX_DAILY:
            raise ValueError(f"Дневной лимит: от 1 до {self.HARD_MAX_DAILY}")
        if delay_min < self.MIN_DELAY or delay_max < delay_min:
            raise ValueError(f"Пауза: минимум {self.MIN_DELAY} с, максимум не меньше минимума")
        for k, v in (("daily_limit", daily_limit), ("delay_min", delay_min), ("delay_max", delay_max)):
            db.set_kv(f"mig_{k}", v)
        return self.get_settings()

    @staticmethod
    def added_today() -> int:
        start = datetime.datetime.now(datetime.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp()
        return db.query("SELECT COUNT(*) c FROM operations WHERE status='added' AND ts>=?", (start,))[0]["c"]

    def _preflight(self) -> list[str]:
        """Причины, по которым добавлять нельзя. Пустой список = можно."""
        problems = []
        until = float(db.get_kv("mig_blocked_until", 0) or 0)
        if until > time.time():
            t = datetime.datetime.fromtimestamp(until, datetime.timezone.utc).strftime("%d.%m %H:%M UTC")
            problems.append(f"Пауза после ограничения Telegram до {t} — повторные попытки только ухудшают ситуацию")
        tgt = self.groups["target"].get("info") or {}
        if not self.me:
            problems.append("Telegram не подключён")
        if not self.groups["target"].get("entity") or not self.groups["source"].get("entity"):
            problems.append("Выполните Check Groups для обеих групп в этой сессии")
        if not tgt.get("ok"):
            problems.append("Целевая группа не проверена")
        elif not tgt.get("can_invite"):
            problems.append("У аккаунта нет права «Добавлять участников» в целевой группе")
        if not db.get_kv("analysis_at"):
            problems.append("Сначала выполните Start Analysis")
        return problems

    async def dry_run(self):
        """Только диагностика: в Telegram ничего не пишется."""
        st = self.get_settings()
        pending = db.stats()["pending"]
        today = self.added_today()
        left_today = max(0, st["daily_limit"] - today)
        days = -(-pending // st["daily_limit"]) if pending else 0
        problems = self._preflight()
        avg_delay = (st["delay_min"] + st["delay_max"]) / 2
        msgs = [
            f"Dry Run: кандидатов к добавлению — {pending}",
            f"Лимит в сутки: {st['daily_limit']}, уже добавлено сегодня: {today}, осталось сегодня: {left_today}",
            f"Пауза между добавлениями: {st['delay_min']}–{st['delay_max']} с "
            f"(≈{int(left_today * avg_delay / 60)} мин на остаток сегодняшнего лимита)",
            f"Оценка: ≈{days} дн. при текущем лимите",
        ]
        for m in msgs:
            await self.broadcast({"type": "log", "level": "info", "msg": m})
        if problems:
            for pr in problems:
                await self.broadcast({"type": "log", "level": "warn", "msg": f"Блокер: {pr}"})
        else:
            await self.broadcast({"type": "log", "level": "info",
                                  "msg": "Dry Run: проверки пройдены, миграцию можно запускать"})
        db.set_kv("dry_run_at", time.time())
        return {"pending": pending, "today": today, "problems": problems, "days": days}

    async def _sleep_or_stop(self, seconds: float) -> bool:
        """True, если прервано кнопкой Stop."""
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
            return True
        except asyncio.TimeoutError:
            return False

    def _mark(self, m, status, reason=None):
        db.execute("UPDATE members SET status=?, reason=?, updated_at=? WHERE tg_id=?",
                   (status, reason, time.time(), m["tg_id"]))
        db.log_op(m["tg_id"], m["username"], status, reason)

    async def migration(self):
        problems = self._preflight()
        if problems:
            raise RuntimeError("; ".join(problems))
        st = self.get_settings()
        tgt = self.groups["target"]["entity"]
        c = self.client
        log = lambda msg, lvl="info": self.broadcast({"type": "log", "level": lvl, "msg": msg})  # noqa: E731
        consecutive_errors = 0
        await log(f"Миграция запущена: лимит {st['daily_limit']}/сутки, пауза {st['delay_min']}–{st['delay_max']} с")

        while True:
            done_today = self.added_today()
            self.progress = {"phase": "Добавление участников", "done": done_today, "total": st["daily_limit"]}
            await self.push_state()
            if done_today >= st["daily_limit"]:
                await log(f"Дневной лимит {st['daily_limit']} достигнут — остановка. Продолжите завтра.", "warn")
                return
            if self._stop.is_set():
                await log("Миграция остановлена вручную", "warn")
                return
            rows = db.query("SELECT tg_id,username,access_hash FROM members WHERE status='pending' "
                            "AND is_bot=0 AND is_deleted=0 AND access_hash IS NOT NULL "
                            "ORDER BY tg_id LIMIT 1")
            if not rows:
                await log("Нет больше кандидатов со статусом pending", "info")
                return
            m = rows[0]
            try:
                res = await c(InviteToChannelRequest(tgt, [InputUser(m["tg_id"], m["access_hash"])]))
                if getattr(res, "missing_invitees", None):
                    self._mark(m, "unavailable", "Нельзя добавить (приватность/ограничения пользователя)")
                else:
                    self._mark(m, "added", None)
                consecutive_errors = 0
            except errors.UserAlreadyParticipantError:
                self._mark(m, "in_target", "Уже в целевой группе")
            except (errors.UserPrivacyRestrictedError, errors.UserNotMutualContactError):
                self._mark(m, "unavailable", "Настройки приватности запрещают добавление")
                consecutive_errors = 0
            except (errors.UserChannelsTooMuchError, errors.UserKickedError, errors.UserBannedInChannelError,
                    errors.UserBlockedError, errors.UserIdInvalidError, errors.InputUserDeactivatedError,
                    errors.UserBotError, errors.BotsTooMuchError) as e:
                self._mark(m, "unavailable", type(e).__name__)
            except errors.PeerFloodError:
                db.set_kv("mig_blocked_until", time.time() + 24 * 3600)
                await log("PeerFlood: Telegram ограничил аккаунт на массовые добавления — остановка. "
                          "Запуск заблокирован на 24 часа.", "error")
                return
            except errors.FloodWaitError as e:
                db.set_kv("mig_blocked_until", time.time() + e.seconds + 60)
                await log(f"FloodWait {e.seconds} с — остановка. Запуск заблокирован на это время.", "error")
                return
            except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError,
                    errors.ChannelPrivateError, errors.UsersTooMuchError) as e:
                await log(f"{type(e).__name__}: нет прав/доступа к целевой группе — остановка", "error")
                return
            except errors.RPCError as e:
                self._mark(m, "error", f"{type(e).__name__}")
                consecutive_errors += 1
                if consecutive_errors >= 5:
                    await log("5 ошибок API подряд — остановка", "error")
                    return
            await self.push_state()
            if await self._sleep_or_stop(random.uniform(st["delay_min"], st["delay_max"])):
                await log("Миграция остановлена вручную", "warn")
                return

    # ---------- состояние для UI ----------
    def snapshot(self):
        s = db.stats()
        s["total"] = int(db.get_kv("source_count", 0) or 0)
        return {
            "type": "state",
            "connection": self.connection_info(),
            "groups": {r: self.groups[r].get("info") for r in ("source", "target")},
            "stats": s,
            "state": self.state,
            "progress": self.progress,
            "settings": self.get_settings(),
            "added_today": self.added_today(),
        }

    async def push_state(self):
        await self.broadcast(self.snapshot())
