"""FastAPI-приложение. Слушает только 127.0.0.1; все запросы требуют токен процесса."""
import asyncio
import csv
import io
import json
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi import Form
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from telethon import errors

from . import db
from . import auth as authmod
from .config import ALLOWED_HOSTS, API_TOKEN, PUBLIC_MODE
from .tg import TelegramManager

STATIC = Path(__file__).resolve().parent.parent / "static"
app = FastAPI(title="Telegram Migration Panel", docs_url=None, redoc_url=None, openapi_url=None)

clients: set[WebSocket] = set()
recent_logs: list[dict] = []   # последние сообщения консоли, переживают обновление страницы


async def broadcast(msg: dict):
    if msg.get("type") == "log":
        import time as _t
        msg = {**msg, "ts": _t.time()}
        recent_logs.append(msg)
        del recent_logs[:-100]
    dead = []
    for ws in clients:
        try:
            await ws.send_text(json.dumps(msg, default=str, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            dead.append(ws)
    for ws in dead:
        clients.discard(ws)


mgr = TelegramManager(broadcast)


PUBLIC_PATHS = {"/login", "/static/manifest.json"}


def _authed(request) -> bool:
    if PUBLIC_MODE:
        return authmod.verify(request.cookies.get(authmod.COOKIE))
    return request.headers.get("x-token") == API_TOKEN


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if not PUBLIC_MODE and request.headers.get("host", "") not in ALLOWED_HOSTS:
        return JSONResponse({"detail": "forbidden host"}, status_code=403)  # DNS-rebinding
    if PUBLIC_MODE and path not in PUBLIC_PATHS and not path.startswith("/static/") \
            and not authmod.verify(request.cookies.get(authmod.COOKIE)):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return RedirectResponse("/login")
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


def auth(request: Request):
    if not _authed(request):
        raise HTTPException(401, "unauthorized")


LOGIN_HTML = """<!DOCTYPE html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Вход</title>
<link rel=manifest href=/static/manifest.json><meta name=theme-color content=#000000>
<link rel=apple-touch-icon href=/static/apple-touch-icon.png>
<meta name=apple-mobile-web-app-capable content=yes><link rel=stylesheet href=/static/style.css></head>
<body><main style="max-width:360px;margin-top:20vh"><form class=panel method=post action=/login>
<h2>Migration Panel</h2>%s<input type=password name=password placeholder=Пароль autofocus
style="width:100%%;margin-bottom:10px"><button style="width:100%%">Войти</button></form></main></body></html>"""


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return LOGIN_HTML % ""


@app.post("/login")
async def login(request: Request, password: str = Form("")):
    ip = authmod.client_ip(request)
    if authmod.locked(ip):
        return HTMLResponse(LOGIN_HTML % '<p class=muted>Слишком много попыток, подождите 15 минут</p>', 429)
    if not authmod.check_password(password):
        authmod.fail(ip)
        return HTMLResponse(LOGIN_HTML % '<p class=muted style="color:#dc2626">Неверный пароль</p>', 401)
    r = RedirectResponse("/", status_code=303)
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    r.set_cookie(authmod.COOKIE, authmod.make_token(), max_age=authmod.TTL, httponly=True,
                 secure=https, samesite="strict")
    return r


@app.post("/logout")
async def web_logout():
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(authmod.COOKIE)
    return r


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


class MigrationIn(BaseModel):
    confirm: bool = False
    daily_limit: int = 50
    delay_min: int = 30
    delay_max: int = 60


@app.post("/api/dry_run", dependencies=[Depends(auth)])
async def dry_run():
    """Диагностика без записи в Telegram."""
    try:
        mgr.start_task("dry_run", mgr.dry_run)
    except Exception as e:  # noqa: BLE001
        raise err(e)
    return {"started": True}


@app.post("/api/migration/start", dependencies=[Depends(auth)])
async def migration_start(body: MigrationIn):
    if not body.confirm:
        raise HTTPException(400, "Требуется ручное подтверждение")
    try:
        mgr.save_settings(body.daily_limit, body.delay_min, body.delay_max)
        mgr.start_task("migration", mgr.migration)
    except Exception as e:  # noqa: BLE001
        raise err(e)
    await mgr.push_state()
    return {"started": True}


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
    ok = authmod.verify(ws.cookies.get(authmod.COOKIE)) if PUBLIC_MODE else (
        ws.query_params.get("token") == API_TOKEN and ws.headers.get("host", "") in ALLOWED_HOSTS)
    if not ok:
        await ws.close(code=4401)
        return
    await ws.accept()
    clients.add(ws)
    try:
        await ws.send_text(json.dumps(mgr.snapshot(), default=str, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "logs", "items": recent_logs}, default=str, ensure_ascii=False))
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
