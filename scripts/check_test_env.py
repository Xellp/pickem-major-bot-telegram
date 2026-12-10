"""Проверка окружения перед полным прогоном тестов (v1.4.0).

    python scripts/check_test_env.py

Печатает, чего не хватает для трёх наборов проверок, и как это поставить:
1) `python -m pytest -q` — обязательный набор (Python-пакеты из requirements-dev.txt
   и шрифт DejaVu Sans для тестов картинок карточек);
2) `node tests/<имя>.js` — проверки Mini App (нужен Node.js 18+);
3) `python tests/browser_*.py` — сценарии в браузере (Playwright и Chromium).

Ничего не устанавливает и не меняет. Код возврата 1, если не хватает чего-то
обязательного для pytest; браузер и Node.js не обязательны для pytest.
"""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# import name -> package in requirements.txt / requirements-dev.txt
PACKAGES = {"aiogram": "aiogram", "aiohttp": "aiohttp", "bs4": "beautifulsoup4", "curl_cffi": "curl_cffi",
            "cryptography": "cryptography", "PIL": "Pillow", "tzdata": "tzdata", "pytest": "pytest"}
FONT_FILES = ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")


def font_dir() -> Path:
    # The same rule as bot/card_renderer.py: PICKEM_FONT_DIR or the Debian/Ubuntu path.
    return Path(os.getenv("PICKEM_FONT_DIR") or "/usr/share/fonts/truetype/dejavu")


def playwright_chromium() -> Path | None:
    """Chromium installed by `python -m playwright install chromium` (the browser tests use it
    when CHROMIUM_PATH is not set). Looks only at the standard folders, launches nothing."""
    base = os.getenv("PLAYWRIGHT_BROWSERS_PATH")
    if base and base != "0":
        roots = [Path(base)]
    else:
        roots = [Path.home() / ".cache" / "ms-playwright", Path.home() / "Library" / "Caches" / "ms-playwright"]
        if os.getenv("LOCALAPPDATA"):
            roots.append(Path(os.environ["LOCALAPPDATA"]) / "ms-playwright")
    for root in roots:
        found = sorted(root.glob("chromium-*")) if root.is_dir() else []
        if found:
            return found[-1]
    return None


def line(ok: bool, text: str, hint: str = "") -> bool:
    print(("  OK    " if ok else "  НЕТ   ") + text + ("" if ok or not hint else "\n         " + hint))
    return ok


def main() -> int:
    print(f"Python {platform.python_version()} · {platform.system()} {platform.machine()} · {ROOT.name}")
    required_ok = True
    print("\npytest (обязательно):")
    required_ok &= line(sys.version_info >= (3, 11), "Python 3.11 или новее (проверено на 3.12, как в Docker-образе)",
                        "Поставьте Python 3.12 и создайте окружение: python3.12 -m venv .venv")
    missing = [pkg for mod, pkg in PACKAGES.items() if importlib.util.find_spec(mod) is None]
    required_ok &= line(not missing, "пакеты: " + ", ".join(PACKAGES.values()),
                        "Не хватает: " + ", ".join(missing) + ". Команда: python -m pip install -r requirements-dev.txt")
    fonts = font_dir()
    have_fonts = all((fonts / name).is_file() for name in FONT_FILES)
    required_ok &= line(have_fonts, f"шрифт DejaVu Sans в {fonts}",
                        "Linux: sudo apt install fonts-dejavu-core. Windows и macOS: скачайте DejaVu Sans "
                        "(DejaVuSans.ttf, DejaVuSans-Bold.ttf) в любую папку и укажите её: PICKEM_FONT_DIR=путь")

    print("\nПроверки Mini App на Node.js (по желанию):")
    node = shutil.which("node")
    version = ""
    if node:
        try:
            version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            version = ""
    major = int(version.lstrip("v").split(".")[0]) if version.lstrip("v").split(".")[0].isdigit() else 0
    line(major >= 18, "Node.js 18 или новее" + (f" (найден {version})" if version else ""), "Поставьте Node.js LTS с nodejs.org")

    print("\nСценарии в браузере (по желанию):")
    line(importlib.util.find_spec("playwright") is not None, "пакет playwright", "python -m pip install playwright")
    chromium = os.getenv("CHROMIUM_PATH")
    if chromium:
        line(Path(chromium).is_file(), f"Chromium: CHROMIUM_PATH = {chromium}",
             "Файла нет. Укажите путь к исполняемому файлу Chromium или уберите CHROMIUM_PATH")
    else:
        bundled = playwright_chromium()
        line(bundled is not None, "Chromium из Playwright" + (f" ({bundled.name})" if bundled else ""),
             "Либо python -m playwright install chromium, либо укажите свой Chromium: CHROMIUM_PATH=путь")
    print("  Нативные клиенты Telegram и WebKit (iOS) этими тестами не проверяются.")

    print("\nИтог: " + ("всё обязательное для pytest на месте. Запуск: python -m pytest -q"
                        if required_ok else "pytest пока не запустится полностью, см. строки «НЕТ» выше."))
    return 0 if required_ok else 1


if __name__ == "__main__":
    sys.exit(main())
