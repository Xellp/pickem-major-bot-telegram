"""Local supervisor: bot requests an authenticated update only after shutdown."""
from __future__ import annotations
import os
import subprocess
import sys

if sys.version_info < (3, 11):          # 1.5.1 (FA-26): the code needs Python 3.11 or newer
    sys.exit("Нужен Python 3.11 или новее (сейчас %d.%d): установите его, удалите папку .venv и запустите "
             "start.bat или ./start.sh ещё раз." % sys.version_info[:2])

from release_update import (CODE_RESTART, MAJOR_RESTART, ROOT, failed_release, install_staged, read_version,
                            recover_install, run_bot, settle_install, version_tuple)


def main() -> int:
    os.chdir(ROOT)
    # Release v1.0 (BUG-25): an install stopped in the middle of the switch is undone first, before
    # anything is imported from bot/, which may be half old, half new at this moment.
    try:
        note = recover_install(ROOT)
    except Exception as exc:
        print(f"Прерванная установка не возвращена ({type(exc).__name__}): проверьте папки bot/, webapp/ "
              "и .updates/.", file=sys.stderr)
        return 1
    if note:
        print(note, flush=True)
    from bot.config import load_dotenv
    load_dotenv(ROOT / ".env")
    env = {**os.environ, "PICKEM_SUPERVISED": "1"}
    from pathlib import Path
    import sqlite3
    db_path=Path(os.getenv("DB_PATH") or ROOT/"data/bot.db").resolve()
    if db_path.is_file():
        with sqlite3.connect(db_path.as_uri()+"?mode=ro",uri=True) as conn:
            schema=conn.execute("PRAGMA user_version").fetchone()[0]
        if schema>=2 and version_tuple(read_version(ROOT))<version_tuple("1.0.5"):
            print("Схема требует v1.0.5+; используйте совместимое восстановление.",file=sys.stderr)
            return 1
        if schema>=1 and version_tuple(read_version(ROOT))<version_tuple("1.0.4"):
            print("Схема требует v1.0.4+; используйте совместимое восстановление.",file=sys.stderr)
            return 1
    while True:
        try:
            code = run_bot([sys.executable, "-m", "bot"], env)
        except KeyboardInterrupt:
            return 0
        # Release v1.0 (BUG-51): a new version that stops (or does not confirm its start in time)
        # before it works is rolled back, and the previous one starts again.
        if settle_install(ROOT, code) == "rolled back":
            failed = failed_release(ROOT) or {}
            print(f"Новая версия {failed.get('version')} не запустилась ({failed.get('reason')}): возвращена "
                  f"версия {read_version(ROOT)}. Бот не скачает её снова; /updatecheck попробует ещё раз.",
                  flush=True)
            env["PICKEM_UPDATE_DEFER"] = "1"
            continue
        if code == MAJOR_RESTART:
            print("Перезапускаю бота для нового мажора.", flush=True)
            continue
        if code != CODE_RESTART:
            return 1 if code is None else code
        try:
            subprocess.run([sys.executable, "-m", "bot.maintenance", "backup", "--kind", "pre-update"], env=env, check=True)
            backup = install_staged(os.environ.get("UPDATE_PUBLIC_KEY", ""))
            print(f"Код обновлён до версии {read_version(ROOT)}. Прежний код: {backup}", flush=True)
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            # Release v1.0 (BUG-122): the reason in words (a missing module, a failed trial start)
            reason = str(exc) if isinstance(exc, ValueError) and str(exc) else type(exc).__name__
            print(f"Обновление не установлено: {reason}", flush=True)
            (ROOT / ".updates/ready.json").unlink(missing_ok=True)
            # Prevent immediate retry loop if installation fails; restart current code.
            env["PICKEM_UPDATE_DEFER"] = "1"


if __name__ == "__main__":
    sys.exit(main())
