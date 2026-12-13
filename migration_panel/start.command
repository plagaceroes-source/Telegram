#!/bin/bash
# Запуск панели на Mac: двойной клик в Finder или ./start.command
cd "$(dirname "$0")" || exit 1
if [ ! -d .venv ]; then
  echo "Создаю виртуальное окружение…"
  python3 -m venv .venv || { echo "Нужен Python 3.11+ (brew install python)"; exit 1; }
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi
export TGMIG_TOKEN="$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')"
PORT="${TGMIG_PORT:-8765}"
( sleep 2; open "http://localhost:${PORT}/?token=${TGMIG_TOKEN}" ) &
exec .venv/bin/python run.py
