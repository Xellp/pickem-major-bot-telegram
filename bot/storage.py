"""Private storage primitives, schema migration and SQLite online backups."""
from __future__ import annotations

import errno
import functools
import os
import shutil
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken

SCHEMA_VERSION = 2
MARKER = "fernet:v1:"
INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS picks_major_user_stage ON picks(major,user_id,stage)",
    "CREATE INDEX IF NOT EXISTS chat_members_user_chat ON chat_members(user_id,chat_id)",
    "CREATE INDEX IF NOT EXISTS steam_pending_major_user ON steam_links(major,user_id) WHERE pending IS NOT NULL",
)
TABLES = ("users","chats","chat_members","member_checks","picks","announcements","settings","group_msgs","steam_links")
# Release v1.0 (BUG-71): the tables the bot added after the schema-2 core, by the version that first
# created them. Every start of a version creates all tables up to its own (CREATE TABLE IF NOT EXISTS),
# and none is ever dropped, so a table of a later version in the database means that every data table
# of the earlier versions must be there too. A missing one was lost (a hand edit, a copy put together
# from another database); before, the start created it empty: a lost pick_late made the late
# forecasts count, a lost archive or notify_subs dropped results and choices without a word.
TABLE_TIERS = (
    ("pick_shares", "inline_groups", "inline_group_members"),       # 1.0.6 – 1.2.x
    ("admin_audit", "share_media", "share_staging"),                # 1.3.0
    ("pick_late",),                                                 # 1.3.1
    ("inline_group_pick_consent",),                                 # 1.3.2
    ("rating_names", "archive_majors", "archive_rating"),           # 1.4.0
    ("logo_images", "team_logos"),                                  # 1.4.0 fix 3
    ("notify_subs", "notify_outbox"),                               # 1.4.0 fix 10
    ("notify_events",),                                             # 1.4.1
    ("notify_sending", "group_outbox", "group_msg_topics", "api_replays"),   # 1.5.0
    ("rating_nicks", "medal_tasks", "medal_design"),                # 1.5.1
)
# Caches and queues: the bot fills them again, and losing one forgets only copies or messages in flight
# (picture file ids, picture uploads to remove, messages not sent yet, the forum topic of a group
# message to clean up, answers to repeated Mini App requests), never a player's data; a lost one comes
# back empty instead of stopping the start.
CACHE_TABLES = frozenset({"share_media", "share_staging", "notify_outbox", "notify_sending", "group_outbox",
                          "group_msg_topics", "api_replays"})
DATA_TABLES = frozenset(t for tier in TABLE_TIERS for t in tier) - CACHE_TABLES
# Release v1.0 (BUG-71): the data tables this database had at its last start (comma-separated), so a
# table of the newest version is also missed when it is lost. Old builds ignore the key.
TABLES_KEY = "storage:tables"


def prefix_range(prefix: str) -> tuple[str, str]:
    """1.4.1: the bounds [low, high) of every text that starts with ``prefix``, for
    ``WHERE key>=? AND key<?``. SQLite answers that from the primary key of ``settings``; a
    ``LIKE 'prefix%'`` (or ``substr(key,…)=…``) tests every row of the table instead, because
    LIKE ignores letter case and the index does not. The match is exact: the same letters in the
    same case, and ``_`` or ``%`` in the prefix mean themselves."""
    if not prefix or ord(prefix[-1]) >= 0xD7FF:
        raise ValueError("prefix")
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)

# Exact legacy contract from v1.0.3 (columns and primary key order).
CONTRACT = {
    "users": ("user_id first_name last_name username updated_at", "user_id"),
    "chats": ("chat_id title type active added_at", "chat_id"),
    "chat_members": ("chat_id user_id linked_at", "chat_id user_id"),
    "member_checks": ("chat_id user_id checked_at is_member", "chat_id user_id"),
    "picks": ("major stage user_id data created_at updated_at", "major stage user_id"),
    "announcements": ("major stage kind sent_at", "major stage kind"),
    "settings": ("key value", "key"),
    "group_msgs": ("chat_id message_id kind created_at", "chat_id message_id"),
    "steam_links": ("major user_id steamid code persona autosync items pending linked_at last_sync last_report", "major user_id"),
}

def flush_dir(path: Path):
    if os.name != "nt":
        fd=os.open(path,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)

class StorageError(RuntimeError):
    pass

def private_file(path: Path) -> None:
    if os.name != "nt" and path.exists():
        path.chmod(0o600)

def private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Only call for directories dedicated to secrets/backups.
    if os.name != "nt":
        path.chmod(0o700)

class ProcessLock:
    """One bot/maintenance process per path; OS releases lock on crash."""
    def __init__(self, path: Path):
        self.file = open(str(path) + ".lock", "a+b")
        try:
            private_file(Path(str(path) + ".lock"))
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                if not self.file.read(1):
                    self.file.write(b"0"); self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise StorageError("База занята ботом/утилитой; сначала остановите процесс") from None
    def close(self):
        self.file.close()

def cipher_for(path: Path, version: int, key: str | None = None, key_file: Path | None = None,
               *, generate: bool = True) -> Fernet:
    if key and key_file:
        raise StorageError("Укажите только STEAM_ENCRYPTION_KEY или STEAM_ENCRYPTION_KEY_FILE")
    if not key:
        file = key_file or path.with_name(path.name + ".steam.key")
        if str(path) == ":memory:" and not key_file:
            return Fernet(Fernet.generate_key())
        if file.exists():
            if os.name != "nt" and stat.S_IMODE(file.stat().st_mode) & 0o077:
                raise StorageError("Ограничьте права файла ключа: chmod 600")
            try:
                key = file.read_text(encoding="ascii").strip()
            except (OSError, UnicodeError):
                raise StorageError("Не удалось прочитать ключ Steam") from None
        elif version == 0 and generate and not key_file:
            key = Fernet.generate_key().decode("ascii")
            fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(key + "\n"); out.flush(); os.fsync(out.fileno())
            flush_dir(file.parent)
        else:
            raise StorageError("Ключ Steam отсутствует; восстановите исходный ключ")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeError, TypeError):
        raise StorageError("Некорректный ключ Steam (требуется Fernet)") from None

def encrypt(cipher: Fernet, value: str) -> str:
    return MARKER + cipher.encrypt(value.encode("utf-8")).decode("ascii")

def decrypt(cipher: Fernet, value: str) -> str:
    try:
        if not isinstance(value, str) or not value.startswith(MARKER):
            raise ValueError()
        return cipher.decrypt(value[len(MARKER):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError):
        raise StorageError("Шифротекст Steam повреждён или ключ не соответствует базе") from None

def version_of(c: sqlite3.Connection) -> int:
    return c.execute("PRAGMA user_version").fetchone()[0]

def integrity(c: sqlite3.Connection) -> None:
    if [r[0] for r in c.execute("PRAGMA integrity_check")] != ["ok"]:
        raise StorageError("Проверка целостности SQLite не пройдена")
    if c.execute("PRAGMA foreign_key_check").fetchone():
        raise StorageError("Проверка связей SQLite не пройдена")

@functools.lru_cache(maxsize=1)
def reference_columns() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Release v1.0 (BUG-119): (columns, primary key) of every table the bot creates, taken from its
    own CREATE statements in an empty in-memory database."""
    from .db import INLINE_TABLES, SCHEMA as CORE
    from .queue_store import SCHEMA as QUEUE
    from .release_schema import ADDITIONS
    ref = sqlite3.connect(":memory:")
    try:
        ref.executescript(CORE)
        for statement in (*INLINE_TABLES, *QUEUE, *ADDITIONS):
            ref.execute(statement)
        out = {}
        for (name,) in ref.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            info = ref.execute(f"PRAGMA table_info({name})").fetchall()
            out[name] = (tuple(r[1] for r in info), tuple(r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])))
        return out
    finally:
        ref.close()


def check_tables(c: sqlite3.Connection, tables: set[str]) -> None:
    """Release v1.0 (BUG-71, BUG-119): no data table of the bot is missing, and every table of the bot
    in the database has the columns (names, order) and the primary key the bot creates it with. Before,
    the start compared the columns of the nine core tables and steam_jobs only: a renamed column of
    pick_imports, pick_revisions or of any later table passed and failed the first query that used it."""
    newest = max((i for i, tier in enumerate(TABLE_TIERS) if tables.intersection(tier)), default=0)
    required = {t for tier in TABLE_TIERS[:newest] for t in tier} - CACHE_TABLES
    if "settings" in tables:
        row = c.execute("SELECT value FROM settings WHERE key=?", (TABLES_KEY,)).fetchone()
        if row and isinstance(row[0], str):
            required |= set(row[0].split(",")) & DATA_TABLES
    missing = sorted(required - tables)
    if missing:
        raise StorageError(f"В базе нет таблицы с данными бота ({', '.join(missing)}); "
                           "восстановите совместимую копию базы")
    reference = reference_columns()
    for name in sorted(tables):
        if name in CONTRACT or name not in reference:
            continue           # the core tables have their own contract below; other tables are not the bot's
        info = list(c.execute(f'PRAGMA table_info("{name}")'))
        columns = tuple(r[1] for r in info)
        pk = tuple(r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5]))
        if (columns, pk) != reference[name]:
            raise StorageError(f"Схема таблицы {name} не совпадает с поддерживаемой версией; "
                               "восстановите совместимую копию базы")


def record_tables(c: sqlite3.Connection) -> None:
    """Release v1.0 (BUG-71): remembers the data tables this database has (TABLES_KEY), inside the
    caller's transaction, after the start has created the tables of this version."""
    present = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    value = ",".join(sorted(present & DATA_TABLES))
    c.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
              "WHERE settings.value IS NOT excluded.value", (TABLES_KEY, value))


def health(c: sqlite3.Connection, cipher: Fernet | None = None) -> None:
    version = version_of(c)
    if version not in (0, 1, SCHEMA_VERSION):
        raise StorageError("Неподдерживаемая версия схемы SQLite")
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not set(TABLES).issubset(tables):
        raise StorageError("Неизвестная/неполная схема базы; восстановите совместимую копию")
    check_tables(c, tables)
    for table,(columns,pk) in CONTRACT.items():
        info=list(c.execute(f"PRAGMA table_info({table})"))
        expected=columns.split()
        if table=="steam_links" and version>=1: expected[3]="code_encrypted"
        actual_pk=[r[1] for r in sorted((r for r in info if r[5]),key=lambda r:r[5])]
        if [r[1] for r in info]!=expected or actual_pk!=pk.split():
            raise StorageError("Схема таблиц не совпадает с поддерживаемой версией")
    cols = {r[1] for r in c.execute("PRAGMA table_info(steam_links)")}
    if version == 0:
        if "code" not in cols or "code_encrypted" in cols:
            raise StorageError("Некорректная legacy-схема Steam")
    else:
        if "code_encrypted" not in cols or "code" in cols or cipher is None:
            raise StorageError("Некорректная схема Steam или отсутствует ключ")
        # A sentinel verifies even empty databases, and detects a wrong key at startup.
        row = c.execute("SELECT value FROM settings WHERE key='storage:key_check'").fetchone()
        if not row or decrypt(cipher, row[0]) != "pickem-storage-v1":
            raise StorageError("Ключ Steam не соответствует базе")
        for (value,) in c.execute("SELECT code_encrypted FROM steam_links"):
            decrypt(cipher, value)
    if version == 2:
        required = {"steam_jobs", "pick_revisions", "pick_imports"}
        if not required <= tables:
            raise StorageError("Неполная схема очереди Steam")
        expected_jobs="id major_key user_id stage operation generation priority automatic status attempts next_attempt_at created_at updated_at locked_until last_error_code last_error".split()
        if [r[1] for r in c.execute("PRAGMA table_info(steam_jobs)")]!=expected_jobs:
            raise StorageError("Неверная схема очереди Steam")
        objects={r[0] for r in c.execute("SELECT name FROM sqlite_master")}
        if not {"steam_jobs_active","steam_jobs_due","picks_revision_insert","picks_revision_update","picks_revision_delete","steam_jobs_unlink","steam_jobs_relink","steam_jobs_auto_off"}<=objects:
            raise StorageError("Отсутствуют ограничения очереди Steam")
    integrity(c)

# 1.5.1 (FA-27): failures of the storage itself, which the request cannot help: «busy» (another
# process holds the database longer than the bot waits, SQLITE_BUSY or SQLITE_LOCKED) and «full» (no
# space left on the disk: SQLITE_FULL, or ENOSPC from a file the bot writes). The Mini App answers them
# 503 with a plain text and Retry-After (bot/webapp.py error_middleware); before, a general 500
# «Внутренняя ошибка сервера», the same as a bug.
_BUSY_CODES = frozenset({5, 6})          # SQLITE_BUSY, SQLITE_LOCKED (primary result codes)
_FULL_CODES = frozenset({13})            # SQLITE_FULL


def failure_kind(exc: BaseException | None) -> str | None:
    """«busy», «full» or None for an error and the errors it was raised from or during."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        if isinstance(exc, sqlite3.Error):
            code = getattr(exc, "sqlite_errorcode", None)
            if isinstance(code, int):
                if code & 0xFF in _BUSY_CODES:
                    return "busy"
                if code & 0xFF in _FULL_CODES:
                    return "full"
            else:
                text = str(exc).lower()
                if "database is locked" in text or "database table is locked" in text:
                    return "busy"
                if "disk is full" in text:
                    return "full"
        elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            return "full"
        exc = exc.__cause__ or exc.__context__
    return None


def backup(c: sqlite3.Connection, folder: Path, kind: str = "daily") -> Path:
    private_dir(folder)
    required = c.execute("PRAGMA page_count").fetchone()[0] * c.execute("PRAGMA page_size").fetchone()[0]
    if shutil.disk_usage(folder).free < required + 8 * 1024 * 1024:
        raise StorageError("Недостаточно свободного места для резервной копии")
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    from . import __version__
    name = f"{kind}-{now}-v{__version__}-schema{version_of(c)}.db"
    final = folder / name
    tmp = folder / (".partial-" + uuid.uuid4().hex)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with sqlite3.connect(tmp) as dest:
            deadline = time.monotonic() + 120
            def progress(status, remaining, total):
                if time.monotonic() > deadline:
                    raise StorageError("Превышено время резервного копирования")
            # 1.4.1 DB-01: the whole copy is read inside one read transaction of the source. Without
            # it every step read the newest database, and a forecast saved by the bot between two
            # steps sent the copy back to page 1: under steady saves a large database never finished
            # within the limit. Now the copy is the database as it was when the copy started (WAL:
            # the bot keeps saving meanwhile; those saves go into the next copy). A caller that
            # already reads inside a transaction keeps its own.
            own = not c.in_transaction
            if own:
                c.execute("BEGIN")
                c.execute("SELECT count(*) FROM sqlite_master").fetchone()
            try:
                c.backup(dest, pages=128, progress=progress, sleep=0.05)
            finally:
                if own:
                    c.rollback()
            dest.execute("PRAGMA journal_mode=DELETE")
            integrity(dest)
        dest.close()
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, final)
        flush_dir(folder)
        return final
    finally:
        tmp.unlink(missing_ok=True)
        for suffix in ("-journal","-wal","-shm"):
            Path(str(tmp)+suffix).unlink(missing_ok=True)

def prune(folder: Path, keep: int) -> None:
    # Keep at least one successful daily; never touch pre-migration/update/rotation/restore.
    for path in sorted(folder.glob("daily-*.db"), reverse=True)[max(1, keep):]:
        path.unlink()

def migrate(c: sqlite3.Connection, cipher: Fernet, folder: Path | None, existing: bool, schema: str) -> None:
    version = version_of(c)
    if version == SCHEMA_VERSION:
        health(c, cipher)
        return
    if version == 1:
        health(c, cipher)
        if folder is None: raise StorageError("Нет каталога для предмиграционной копии")
        backup(c, folder, "pre-migration")
        try:
            c.execute("BEGIN IMMEDIATE")
            from .queue_store import SCHEMA as QUEUE_SCHEMA
            for sql in QUEUE_SCHEMA: c.execute(sql)
            c.execute("PRAGMA user_version=2")
            health(c,cipher)
            c.commit()
        except BaseException:
            c.rollback()
            raise
        return
    if version != 0:
        raise StorageError("Неподдерживаемая версия схемы SQLite")
    if existing:
        health(c)
        if folder is None:
            raise StorageError("Нет каталога для предмиграционной копии")
        backup(c, folder, "pre-migration")
    c.execute("PRAGMA secure_delete=ON")
    try:
        c.execute("BEGIN IMMEDIATE")
        if not existing:
            for stmt in schema.split(";"):
                if stmt.strip():
                    c.execute(stmt)
        counts = {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
        salt = c.execute("SELECT value FROM settings WHERE key='storage:key_check'").fetchone()
        if salt:
            raise StorageError("Неожиданное состояние миграции")
        c.execute("ALTER TABLE steam_links RENAME COLUMN code TO code_encrypted")
        # Stream batches, verify each conversion before writing; PK/metadata stay untouched.
        cur = c.execute("SELECT major,user_id,code_encrypted FROM steam_links")
        while rows := cur.fetchmany(256):
            batch = []
            for major, uid, plain in rows:
                if plain.startswith(MARKER):
                    raise StorageError("Неожиданный шифротекст в legacy-схеме")
                token = encrypt(cipher, plain)
                if decrypt(cipher, token) != plain:
                    raise StorageError("Ошибка проверки миграции")
                batch.append((token, major, uid))
            c.executemany("UPDATE steam_links SET code_encrypted=? WHERE major=? AND user_id=?", batch)
        for sql in INDEX_SQL: c.execute(sql)
        if any(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] != n for t,n in counts.items()):
            raise StorageError("Число строк изменилось во время миграции")
        c.execute("INSERT INTO settings VALUES('storage:key_check',?)", (encrypt(cipher,"pickem-storage-v1"),))
        c.execute("INSERT INTO settings VALUES('storage:membership_epoch',?)", (str(int(time.time())+1 if existing else 0),))
        from .queue_store import SCHEMA as QUEUE_SCHEMA
        for sql in QUEUE_SCHEMA: c.execute(sql)
        c.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        health(c,cipher)
        c.commit()
    except BaseException:
        c.rollback()
        raise
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
