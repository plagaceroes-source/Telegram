"""Работа с Telegram через Telethon: вход, проверка групп, анализ участников.

Этап 1: НИКАКИХ операций записи в группы здесь нет (inviteToChannel не вызывается).
"""
import asyncio
import json
import re
import time

from telethon import TelegramClient, errors, functions, utils
from telethon.tl.types import Channel, Chat, User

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
        }

    async def push_state(self):
        await self.broadcast(self.snapshot())
