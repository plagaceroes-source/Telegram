"""FastAPI-приложение. Слушает только 127.0.0.1; все запросы требуют токен процесса."""
import asyncio
import csv
import io
import json
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from telethon import errors

from . import db
from .config import ALLOWED_HOSTS, API_TOKEN
from .tg import TelegramManager

STATIC = Path(__file__).resolve().parent.parent / "static"
app = FastAPI(title="Telegram Migration Panel", docs_url=None, redoc_url=None, openapi_url=None)

clients: set[WebSocket] = set()


async def broadcast(msg: dict):
    dead = []
    for ws in clients:
        try:
            await ws.send_text(json.dumps(msg, default=str, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


mgr = TelegramManager(broadcast)


@app.middleware("http")
async def host_guard(request: Request, call_next):
    # защита от DNS-rebinding: принимаем только localhost
    if request.headers.get("host", "") not in ALLOWED_HOSTS:
        return JSONResponse({"detail": "forbidden host"}, status_code=403)
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


def auth(request: Request):
    if request.headers.get("x-token") != API_TOKEN:
        raise HTTPException(401, "bad token")


def err(e: Exception) -> HTTPException:
    if isinstance(e, errors.FloodWaitError):
        return HTTPException(429, f"FloodWait: подождите {e.seconds} с")
    if isinstance(e, errors.PhoneCodeInvalidError):
        return HTTPException(400, "Неверный код")
    if isinstance(e, errors.PasswordHashInvalidError):
        return HTTPException(400, "Неверный пароль 2FA")
    if isinstance(e, errors.ApiIdInvalidError):
        return HTTPException(400, "Неверные api_id / api_hash")
    if isinstance(e, (ValueError, RuntimeError)):
        return HTTPException(400, str(e))
    return HTTPException(500, f"{type(e).__name__}: {e}")


# ---------- модели ----------
class ConnectIn(BaseModel):
    api_id: int | None = None
    api_hash: str | None = None


class PhoneIn(BaseModel):
    phone: str


class SignInIn(BaseModel):
    code: str | None = None
    password: str | None = None


class GroupsIn(BaseModel):
    source: str
    target: str


class ConfirmIn(BaseModel):
    confirm: bool = False


# ---------- API ----------
@app.get("/api/state", dependencies=[Depends(auth)])
async def state():
    return mgr.snapshot()


@app.post("/api/connect", dependencies=[Depends(auth)])
async def connect(body: ConnectIn):
    try:
        r = await mgr.connect(body.api_id, body.api_hash)
        await mgr.push_state()
        return r
    except Exception as e:  # noqa: BLE001
        raise err(e)


@app.post("/api/send_code", dependencies=[Depends(auth)])
async def send_code(body: PhoneIn):
    try:
        return await mgr.send_code(body.phone)
    except Exception as e:  # noqa: BLE001
        raise err(e)


@app.post("/api/sign_in", dependencies=[Depends(auth)])
async def sign_in(body: SignInIn):
    try:
        r = await mgr.sign_in(body.code, body.password)
        await mgr.push_state()
        return r
    except Exception as e:  # noqa: BLE001
        raise err(e)


@app.post("/api/logout", dependencies=[Depends(auth)])
async def logout():
    await mgr.logout()
    await mgr.push_state()
    return {"ok": True}


@app.post("/api/check_groups", dependencies=[Depends(auth)])
async def check_groups(body: GroupsIn):
    if not mgr.me:
        raise HTTPException(400, "Сначала подключите Telegram")
    try:
        src = await mgr.check_group("source", body.source)
        tgt = await mgr.check_group("target", body.target)
        db.set_kv("source_input", body.source)
        db.set_kv("target_input", body.target)
        return {"source": src, "target": tgt}
    except Exception as e:  # noqa: BLE001
        raise err(e)


@app.post("/api/analysis/start", dependencies=[Depends(auth)])
async def analysis_start(body: ConfirmIn):
    if not body.confirm:
        raise HTTPException(400, "Требуется ручное подтверждение")
    if not mgr.me:
        raise HTTPException(400, "Telegram не подключён")
    try:
        mgr.start_task("analysis", mgr.analysis)
    except Exception as e:  # noqa: BLE001
        raise err(e)
    await mgr.push_state()
    return {"started": True}


@app.post("/api/stop", dependencies=[Depends(auth)])
async def stop():
    mgr.stop()
    return {"stopping": True}


# Этап 2 (не реализован намеренно): Dry Run и Start Migration.
@app.post("/api/dry_run", dependencies=[Depends(auth)])
@app.post("/api/migration/start", dependencies=[Depends(auth)])
async def not_yet():
    raise HTTPException(501, "Будет реализовано на втором этапе после проверки ограничений и прав")


@app.get("/api/members", dependencies=[Depends(auth)])
async def members(status: str = "all", limit: int = 200, offset: int = 0):
    where, p = _filter(status)
    rows = db.query(
        f"SELECT tg_id,username,status,reason,updated_at FROM members {where} "
        "ORDER BY updated_at DESC LIMIT ? OFFSET ?", (*p, min(limit, 1000), offset))
    total = db.query(f"SELECT COUNT(*) c FROM members {where}", p)[0]["c"]
    return {"rows": rows, "total": total}


def _filter(status: str):
    m = {
        "success": ("WHERE status='added'", ()),
        "unavailable": ("WHERE status='unavailable'", ()),
        "error": ("WHERE status='error'", ()),
        "in_target": ("WHERE status='in_target'", ()),
        "pending": ("WHERE status='pending'", ()),
    }
    return m.get(status, ("", ()))


@app.get("/api/export.csv", dependencies=[Depends(auth)])
async def export_csv(status: str = "all"):
    where, p = _filter(status)
    rows = db.query(f"SELECT tg_id,username,status,reason,updated_at FROM members {where}", p)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["telegram_id", "username", "status", "reason", "time"])
    import datetime
    for r in rows:
        w.writerow([r["tg_id"], r["username"] or "", r["status"], r["reason"] or "",
                    datetime.datetime.fromtimestamp(r["updated_at"]).isoformat(timespec="seconds")])
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=members.csv"})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if ws.query_params.get("token") != API_TOKEN or ws.headers.get("host", "") not in ALLOWED_HOSTS:
        await ws.close(code=4401)
        return
    await ws.accept()
    clients.add(ws)
    try:
        await ws.send_text(json.dumps(mgr.snapshot(), default=str, ensure_ascii=False))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(ws)


@app.on_event("startup")
async def startup():
    # автоподключение, если сессия уже сохранена
    if mgr.has_credentials():
        try:
            await mgr.connect()
        except Exception:  # noqa: BLE001
            pass
    for role in ("source", "target"):
        raw = db.get_kv(f"{role}_info")
        if raw:
            mgr.groups[role] = {"info": json.loads(raw)}


@app.get("/", response_class=HTMLResponse)
async def index():
    return (STATIC / "index.html").read_text(encoding="utf-8")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
