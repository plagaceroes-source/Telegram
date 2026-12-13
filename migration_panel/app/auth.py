"""Облачный режим: пароль + подписанная cookie (работает в iOS/Android PWA), лимит попыток."""
import hashlib
import hmac
import time

from .config import PANEL_PASSWORD

COOKIE = "mig_session"
TTL = 30 * 24 * 3600
MAX_FAILS, WINDOW = 5, 15 * 60
_fails: dict[str, list[float]] = {}


def _key() -> bytes:
    return hashlib.sha256(f"{PANEL_PASSWORD}".encode()).digest()


def make_token() -> str:
    exp = str(int(time.time()) + TTL)
    return f"{exp}.{hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()}"


def verify(token: str | None) -> bool:
    if not token or not PANEL_PASSWORD:
        return False
    exp, _, sig = token.partition(".")
    good = hmac.new(_key(), exp.encode(), hashlib.sha256).hexdigest()
    return exp.isdigit() and hmac.compare_digest(sig, good) and int(exp) > time.time()


def check_password(p: str) -> bool:
    return bool(PANEL_PASSWORD) and hmac.compare_digest(
        hashlib.sha256(p.encode()).digest(), hashlib.sha256(PANEL_PASSWORD.encode()).digest())


def client_ip(request) -> str:
    return (request.headers.get("x-real-ip") or
            request.headers.get("x-forwarded-for", "").split(",")[-1].strip() or
            (request.client.host if request.client else "?"))


def locked(ip: str) -> bool:
    now = time.time()
    _fails[ip] = [t for t in _fails.get(ip, []) if now - t < WINDOW]
    return len(_fails[ip]) >= MAX_FAILS


def fail(ip: str):
    _fails.setdefault(ip, []).append(time.time())
