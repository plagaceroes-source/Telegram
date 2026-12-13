"""Пути и общие настройки. Все данные (БД, ключи, сессия) лежат вне репозитория."""
import os
import secrets
from pathlib import Path

DATA_DIR = Path(os.environ.get("TGMIG_DATA", Path.home() / ".telegram_migration_panel"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
try:
    os.chmod(DATA_DIR, 0o700)
except OSError:
    pass

DB_PATH = DATA_DIR / "state.db"
SESSION_PATH = DATA_DIR / "telegram"          # Telethon добавит .session
CREDS_PATH = DATA_DIR / "credentials.json"    # api_id / api_hash, chmod 600

# Облачный режим (Railway): задан PANEL_PASSWORD -> слушаем 0.0.0.0:$PORT, вход по паролю + cookie.
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "")
PUBLIC_MODE = bool(PANEL_PASSWORD)
HOST = "0.0.0.0" if PUBLIC_MODE else "127.0.0.1"
PORT = int(os.environ.get("PORT") or os.environ.get("TGMIG_PORT", "8765"))

# Токен процесса: без него API недоступно (защита от чужих вкладок/CSRF).
API_TOKEN = os.environ.get("TGMIG_TOKEN") or secrets.token_urlsafe(24)
ALLOWED_HOSTS = None if PUBLIC_MODE else {f"127.0.0.1:{PORT}", f"localhost:{PORT}", "127.0.0.1", "localhost"}


def secure_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
