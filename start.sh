#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -f .env ]; then
  cp .env.example .env
  echo
  echo "Создан файл .env — впишите BOT_TOKEN от @BotFather и запустите ./start.sh ещё раз."
  echo
  exit 0
fi

if [ ! -x .venv/bin/python ]; then
  echo "Создаю виртуальное окружение…"
  python3 -m venv .venv
fi
# 1.5.1 (FA-26): the bot needs Python 3.11 or newer.
if ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "Нужен Python 3.11 или новее: установите его, удалите папку .venv и запустите ./start.sh ещё раз." >&2
  exit 1
fi

. .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
python -m pip install -r requirements.txt
exec python launcher.py
