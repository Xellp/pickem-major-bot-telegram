"""Signed, code-only release updater. This bootstrap is updated manually."""
from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parent
STAGING = ROOT / ".updates"
CODE_RESTART = 75
MAJOR_RESTART = 76
# Release v1.0 (BUG-20): the release archive as the owner ships it (documentation and its pictures
# included, about 70 MiB) was refused at 30 MiB. Only bot/, webapp/ and requirements.txt are
# extracted (MAX_UNPACK), and the bot writes the download to a file (STAGE_FILE), not to memory.
MAX_DOWNLOAD = 128 * 1024 * 1024
MAX_UNPACK = 100 * 1024 * 1024
MAX_ENTRIES = 20000
# What this bootstrap offers the bot (bot/code_updates.py checks it: an older bootstrap has none of it).
FEATURES = frozenset({"stage-file", "start-confirm", "retry"})
REQUIRED = {"bot/__init__.py", "bot/__main__.py", "webapp/index.html",
            "webapp/app.js", "webapp/style.css", "requirements.txt"}
# Release v1.0 (BUG-25, BUG-51): an install is journaled in .updates/install.json; the bot confirms
# its start in .updates/started.json; a version that did not start is recorded in failed.json.
JOURNAL, STARTED, FAILED = "install.json", "started.json", "failed.json"
TRIAL_SECONDS = 180                # the trial start of a new version (BUG-122)
START_LIMIT = 600                  # seconds a new version has to confirm its start (BUG-51)
OWNER_LOGO = re.compile(r"[1-9][0-9]{0,9}\.png")
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?:-hotfix([1-9]\d{0,5}))?")


def version_tuple(value: str) -> tuple[int, ...]:
    """``x.y.z`` or ``x.y.z-hotfixN`` as (x, y, z, N), N = 0 without a hotfix: 1.4.1 < 1.4.1-hotfix1
    < 1.4.1-hotfix2 < 1.4.2. Release v1.0 (BUG-20): the owner's hotfix names were refused."""
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError("Некорректная версия релиза")
    return tuple(int(part or 0) for part in match.groups())


def read_version(root: Path = ROOT) -> str:
    tree = ast.parse((root / "bot/__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets):
            val = ast.literal_eval(node.value)
            version_tuple(val)
            return val
    raise ValueError("В релизе нет версии")


def https_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Некорректный URL обновления")
    u = urlsplit(value)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.fragment:
        raise ValueError("Для обновления необходим HTTPS URL без учётных данных")
    return value


def signed_payload(manifest: dict) -> bytes:
    return json.dumps({k: manifest[k] for k in ("version", "url", "sha256")},
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_manifest(manifest: dict, public_key: str) -> None:
    if not isinstance(manifest, dict):
        raise ValueError("Некорректный манифест")
    version_tuple(manifest["version"])
    https_url(manifest["url"])
    if not isinstance(manifest["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", manifest["sha256"]):
        raise ValueError("Неверный SHA256")
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
    key.verify(base64.b64decode(manifest["signature"], validate=True), signed_payload(manifest))


def extract_code(archive: Path, destination: Path, manifest: dict, root: Path) -> None:
    """Extract only runtime files, never configuration, DB, bootstrap or arbitrary paths."""
    if archive.stat().st_size > MAX_DOWNLOAD:
        raise ValueError("Слишком большой архив")
    if not hmac.compare_digest(_sha256_file(archive), manifest["sha256"]):
        raise ValueError("SHA256 архива не совпадает")
    destination.mkdir(parents=True, exist_ok=False)
    seen: set[str] = set()
    total = 0
    with zipfile.ZipFile(archive) as z:
        if len(z.infolist()) > MAX_ENTRIES:
            raise ValueError("Слишком много файлов")
        for item in z.infolist():
            name = item.filename
            p = PurePosixPath(name)
            if ("\\" in name or ":" in name or p.is_absolute() or ".." in p.parts
                    or stat.S_ISLNK(item.external_attr >> 16) or not p.parts):
                raise ValueError("Небезопасный путь в архиве")
            parts = p.parts
            if parts and parts[0] == "cs2-pickem-bot":
                parts = parts[1:]
            if not parts or item.is_dir():
                continue
            rel = "/".join(parts)
            if parts[0] not in ("bot", "webapp") and rel != "requirements.txt":
                continue
            if any(part.startswith(".") or part == "__pycache__" for part in parts) or rel.endswith(".pyc"):
                continue
            if rel.casefold() in seen:
                raise ValueError("Повторный путь в архиве")
            seen.add(rel.casefold())
            total += item.file_size
            if total > MAX_UNPACK:
                raise ValueError("Слишком большой распакованный архив")
            target = destination.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(item) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    if not REQUIRED <= seen:
        raise ValueError("Не хватает файлов приложения")
    if (destination / "requirements.txt").read_bytes() != (root / "requirements.txt").read_bytes():
        raise ValueError("Релиз меняет зависимости — требуется ручное обновление")
    if read_version(destination) != manifest["version"]:
        raise ValueError("Версия кода не совпадает с манифестом")
    for p in (destination / "bot").rglob("*.py"):
        compile(p.read_bytes(), str(p), "exec")
    # Release v1.0 (BUG-122): six required files were the whole check; a signed archive without
    # bot/config.py was installed and the bot did not start. Every module the code imports from
    # its own package must be in the archive (the trial start before the switch checks the rest).
    missing = missing_modules(destination)
    if missing:
        raise ValueError("В релизе нет модулей бота: " + ", ".join(missing[:5]) + (" …" if len(missing) > 5 else ""))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _module_exists(code: Path, parts: list[str]) -> bool:
    base = code.joinpath(*parts) if parts else code
    return bool(parts) and (base.with_suffix(".py").is_file() or (base / "__init__.py").is_file())


def _package_names(code: Path, parts: list[str]) -> set[str]:
    """Names a package's __init__.py defines at its top level (``from package import name``)."""
    try:
        tree = ast.parse((code.joinpath(*parts) / "__init__.py").read_bytes())
    except (OSError, SyntaxError, ValueError):
        return set()
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
    return names


def missing_modules(code: Path) -> list[str]:
    """Release v1.0 (BUG-122): modules of the ``bot`` package that the extracted code imports (also
    inside functions) but does not contain, read from the code without running it."""
    missing: set[str] = set()
    for path in sorted((code / "bot").rglob("*.py")):
        package = list(path.relative_to(code).with_suffix("").parts[:-1])
        try:
            tree = ast.parse(path.read_bytes(), str(path))
        except (SyntaxError, ValueError):
            continue                                    # compile() above has refused it already
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if parts[0] == "bot" and not _module_exists(code, parts):
                        missing.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    if node.level - 1 > len(package):
                        missing.add("." * node.level + (node.module or ""))
                        continue
                    target = package[:len(package) - (node.level - 1)] + (node.module.split(".") if node.module else [])
                elif node.module and node.module.split(".")[0] == "bot":
                    target = node.module.split(".")
                else:
                    continue
                if not _module_exists(code, target):
                    missing.add(".".join(target))
                elif (code.joinpath(*target) / "__init__.py").is_file():
                    defined = None
                    for alias in node.names:
                        if alias.name != "*" and not _module_exists(code, target + [alias.name]):
                            defined = _package_names(code, target) if defined is None else defined
                            if alias.name not in defined:
                                missing.add(".".join(target + [alias.name]))
    return sorted(missing)


_TRIAL = """
import importlib, importlib.util, pkgutil, sys
code, root = sys.argv[1], sys.argv[2]
sys.path[:0] = [code, root]
import bot
names = ["bot"] + sorted(m.name for m in pkgutil.walk_packages(bot.__path__, "bot."))
for name in names:
    importlib.import_module(name)
if importlib.util.find_spec("bot.webapp"):
    from bot import webapp
    lost = sorted(n for n in getattr(webapp, "STATIC_FILES", {}) if not (webapp.WEBAPP_DIR / n).is_file())
    if lost:
        sys.exit("нет файлов Mini App: " + ", ".join(lost))
"""


def trial_start(code: Path, root: Path = ROOT) -> None:
    """Release v1.0 (BUG-122): before the switch the new code is imported in a separate process,
    every module of its ``bot`` package with the installed dependencies, and the files of the Mini
    App that the server hands out are checked. Nothing runs: no Telegram, no database."""
    try:
        done = subprocess.run([sys.executable, "-B", "-c", _TRIAL, str(code), str(root)], cwd=code,
                              capture_output=True, text=True, timeout=TRIAL_SECONDS)
    except subprocess.TimeoutExpired:
        raise ValueError(f"Пробный запуск новой версии не уложился в {TRIAL_SECONDS} с") from None
    if done.returncode:
        lines = (done.stderr or "").strip().splitlines()
        raise ValueError("Пробный запуск новой версии не удался: " + (lines[-1][:300] if lines else f"код {done.returncode}"))


def _flush_dir(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_json(path: Path, data: dict) -> None:
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    _flush_dir(path.parent)


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def failed_release(root: Path = ROOT) -> dict | None:
    """The version that did not start and was rolled back (Release v1.0, BUG-51), if any."""
    return _read_json(root / ".updates" / FAILED)


def stage_release(manifest: dict, content: bytes | Path, public_key: str, root: Path = ROOT,
                  retry: bool = False) -> None:
    """Verify a downloaded release and publish .updates/ready.json for the launcher. ``content`` is
    the archive, or (Release v1.0, BUG-20) the path of the file it was downloaded to, in .updates.
    Release v1.0: the code is checked in full and started on trial here, while the running bot goes
    on (BUG-122), and a version that did not start is not staged again unless ``retry`` (the
    owner's /updatecheck, BUG-51)."""
    verify_manifest(manifest, public_key)
    if isinstance(content, (bytes, bytearray)) and len(content) > MAX_DOWNLOAD:
        raise ValueError("Слишком большой архив")
    if version_tuple(manifest["version"]) <= version_tuple(read_version(root)):
        raise ValueError("Релиз не новее установленного")
    failed = failed_release(root)
    if failed and failed.get("version") == manifest["version"] and not retry:
        raise ValueError(f"Версия {manifest['version']} не запустилась и была откачена; нужна более новая")
    staging = root / ".updates"
    staging.mkdir(exist_ok=True)
    # Marker is published only once the archive has been verified and validated.
    (staging / "ready.json").unlink(missing_ok=True)
    archive = staging / "release.zip"
    if isinstance(content, (bytes, bytearray)):
        archive.write_bytes(content)
    else:
        os.replace(content, archive)
    with tempfile.TemporaryDirectory(dir=staging) as d:
        extract_code(archive, Path(d) / "code", manifest, root)
        trial_start(Path(d) / "code", root)
    temp = staging / "ready.tmp"
    temp.write_text(json.dumps(manifest), encoding="utf-8")
    os.replace(temp, staging / "ready.json")


def owner_logo_dir(root: Path = ROOT) -> Path:
    """Release v1.0 (BUG-120): the owner's team pictures live next to the database (in Docker the
    data volume), outside the code that an update replaces; the same rule as bot/logos.py."""
    db = Path((os.getenv("DB_PATH") or "").strip() or "data/bot.db")
    return (db if db.is_absolute() else root / db).parent / "share_logos"


def keep_owner_logos(root: Path = ROOT) -> list[str]:
    """Release v1.0 (BUG-120): an update replaced bot/ as a whole, and the owner's own PNGs in
    bot/share_logos went with it. Before the switch they are copied to ``owner_logo_dir`` (a file of
    the same name there is kept); the bot reads that folder first. Returns the names copied."""
    source = root / "bot" / "share_logos"
    files = [p for p in sorted(source.glob("*.png")) if OWNER_LOGO.fullmatch(p.name) and p.is_file()
             and not p.is_symlink()] if source.is_dir() else []
    copied: list[str] = []
    if not files:
        return copied
    target = owner_logo_dir(root)
    try:
        target.mkdir(parents=True, exist_ok=True)
        for path in files:
            if not (target / path.name).exists():
                shutil.copy2(path, target / path.name)
                copied.append(path.name)
    except OSError as exc:
        raise ValueError(f"Логотипы владельца не перенесены в {target} ({type(exc).__name__})") from None
    return copied


def install_staged(public_key: str, root: Path = ROOT) -> Path:
    """Switch bot/ and webapp/ to the staged release. Release v1.0:
    - BUG-122: the full check of the extracted code and a trial start come first; a refusal changes nothing;
    - BUG-120: the owner's PNGs of bot/share_logos are copied out of the code first;
    - BUG-25: the switch is two directory moves per folder; it is journaled (install.json, state
      «switching»), so a stop in the middle is undone at the next start of the launcher
      (``recover_install``), never left half old, half new;
    - BUG-51: afterwards the journal waits («installed») until the new version confirms its start
      (started.json); the launcher rolls back a version that exits before that (``settle_install``).
    Returns the folder that keeps the previous code."""
    staging = root / ".updates"
    marker = staging / "ready.json"
    manifest = json.loads(marker.read_text(encoding="utf-8"))
    verify_manifest(manifest, public_key)
    if version_tuple(manifest["version"]) <= version_tuple(read_version(root)):
        raise ValueError("Релиз не новее установленного")
    archive = staging / "release.zip"
    work = Path(tempfile.mkdtemp(prefix="install-", dir=staging))
    try:
        code = work / "code"
        extract_code(archive, code, manifest, root)
        trial_start(code, root)
        keep_owner_logos(root)
        previous = read_version(root)
        backup = Path(tempfile.mkdtemp(prefix=f"backup-{previous}-", dir=staging))
        (staging / STARTED).unlink(missing_ok=True)
        journal = {"version": manifest["version"], "previous": previous, "backup": backup.name,
                   "state": "switching", "at": int(time.time())}
        _write_json(staging / JOURNAL, journal)
        try:
            for name in ("bot", "webapp"):
                os.replace(root / name, backup / name)
                os.replace(code / name, root / name)
            _flush_dir(root)
        except BaseException:
            roll_back(root, "установка прервана", failed=False)
            raise
        journal["state"] = "installed"
        _write_json(staging / JOURNAL, journal)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    marker.unlink(missing_ok=True)
    archive.unlink(missing_ok=True)
    return backup


def roll_back(root: Path = ROOT, reason: str = "", failed: bool = True) -> str | None:
    """Release v1.0 (BUG-25, BUG-51): put the code of the journaled install's backup back in place.
    Every step is one rename and the steps can be repeated, so a stop in the middle is finished by
    the next call. The new code is kept in .updates/failed-<version>-<random>/. A version that did not
    start (``failed``) is recorded in failed.json, so the bot does not stage it again; an install
    that was only interrupted may be tried again. Returns the version undone."""
    staging = root / ".updates"
    journal = _read_json(staging / JOURNAL)
    name = journal.get("backup") if journal else None
    if not isinstance(name, str) or not name or Path(name).name != name:
        return None
    backup = staging / name
    # 1.5.1 (FA-03, Xel #144): the journal says «rolling_back» before the first rename, with what the
    # rollback is for, so that a stop in the middle (power, kill) is finished by recover_install at
    # the next start. Before, a rollback of a version that did not start ran under «installed», which
    # recover_install does not touch: bot/ could stay missing (the launcher then cannot start) or
    # half old, half new.
    if journal.get("state") != "rolling_back":
        journal = {**journal, "state": "rolling_back", "failed": bool(failed), "reason": reason}
        _write_json(staging / JOURNAL, journal)
    aside = None
    for name in ("bot", "webapp"):
        if (backup / name).exists():
            if (root / name).exists():
                if aside is None:
                    label = re.sub(r"[^0-9A-Za-z.-]", "", str(journal.get("version")))[:40]
                    aside = Path(tempfile.mkdtemp(prefix=f"failed-{label}-", dir=staging))
                os.replace(root / name, aside / name)
            os.replace(backup / name, root / name)
    _flush_dir(root)
    if failed:
        _write_json(staging / FAILED, {"version": journal.get("version"), "previous": journal.get("previous"),
                                       "reason": reason, "at": int(time.time())})
    (staging / JOURNAL).unlink(missing_ok=True)
    _flush_dir(staging)
    return journal.get("version")


def recover_install(root: Path = ROOT) -> str | None:
    """Release v1.0 (BUG-25): at the launcher's start, an install stopped in the middle of the switch
    is undone. Returns a line for the console, or None."""
    staging = root / ".updates"
    for work in staging.glob("install-*") if staging.is_dir() else ():
        shutil.rmtree(work, ignore_errors=True)         # what an install stopped by force left behind
    journal = _read_json(staging / JOURNAL)
    if not journal or journal.get("state") not in ("switching", "rolling_back"):
        return None
    if journal.get("state") == "rolling_back":
        # 1.5.1 (FA-03): a rollback stopped in the middle is finished with its own reason and mark
        failed = bool(journal.get("failed"))
        version = roll_back(root, str(journal.get("reason") or "установка прервана"), failed=failed)
        if version is None:
            return "Журнал установки повреждён: проверьте папки bot/ и webapp/ (прежний код в .updates/backup-*)."
        return f"Откат версии {version} был прерван и доведён до конца: возвращена версия {read_version(root)}."
    version = roll_back(root, "установка прервана", failed=False)
    if version is None:
        return "Журнал установки повреждён: проверьте папки bot/ и webapp/ (прежний код в .updates/backup-*)."
    return f"Установка версии {version} была прервана: возвращена версия {read_version(root)}."


def start_pending(root: Path = ROOT) -> bool:
    """Release v1.0 (BUG-51): an install waits for the new version to confirm its start."""
    journal = _read_json(root / ".updates" / JOURNAL)
    if not journal or journal.get("state") != "installed":
        return False
    started = _read_json(root / ".updates" / STARTED)
    return not (started and started.get("version") == journal.get("version"))


def settle_install(root: Path, code: int | None) -> str | None:
    """Release v1.0 (BUG-51): after the bot exits, an install waiting for its start is confirmed (the
    new version wrote started.json) or, when the bot exited before that (``code`` None: it was
    stopped because it did not start in time), rolled back. A restart for an update or a new Major
    decides nothing yet. Returns "confirmed", "rolled back" or None."""
    staging = root / ".updates"
    journal = _read_json(staging / JOURNAL)
    if not journal or journal.get("state") != "installed":
        return None
    if not start_pending(root):
        (staging / JOURNAL).unlink(missing_ok=True)       # the backup folder stays for a return by hand
        failed = failed_release(root)
        if failed and failed.get("version") == journal.get("version"):
            (staging / FAILED).unlink(missing_ok=True)    # tried again (/updatecheck) and it started
        return "confirmed"
    if code in (CODE_RESTART, MAJOR_RESTART):
        return None
    roll_back(root, f"код выхода {code}" if code is not None else f"нет подтверждения запуска за {START_LIMIT} с")
    return "rolled back"


def confirm_start(version: str, root: Path = ROOT) -> None:
    """Release v1.0 (BUG-51): the bot, run by the launcher, writes this once it works (bot/code_updates.py);
    the launcher keeps a newly installed version only after it."""
    staging = root / ".updates"
    staging.mkdir(exist_ok=True)
    _write_json(staging / STARTED, {"version": version, "at": int(time.time())})


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_bot(command: list[str], env: dict, root: Path = ROOT, limit: float = START_LIMIT) -> int | None:
    """Run the bot once and return its exit code. Release v1.0 (BUG-51): while an install waits for
    the start of the new version, the bot has ``limit`` seconds to confirm it; one that does not is
    stopped and None is returned (``settle_install`` then rolls it back)."""
    with subprocess.Popen(command, env=env) as proc:
        try:
            deadline = time.monotonic() + limit
            while start_pending(root):
                try:
                    return proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    if time.monotonic() > deadline:
                        _stop(proc)
                        return None
            return proc.wait()
        except BaseException:
            proc.kill()
            raise
