"""Хранилище на SQLite (стандартная библиотека, без лишних зависимостей).

Запросы выполняются в отдельном потоке (asyncio.to_thread), чтобы не
блокировать бота.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterable, Callable

from .storage import (StorageError, ProcessLock, cipher_for, encrypt, decrypt, migrate, backup, prune, private_file, version_of,
                      prefix_range)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    first_name  TEXT,
    last_name   TEXT,
    username    TEXT,
    updated_at  INTEGER
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id     INTEGER PRIMARY KEY,
    title       TEXT,
    type        TEXT,
    active      INTEGER NOT NULL DEFAULT 1,
    added_at    INTEGER
);
CREATE TABLE IF NOT EXISTS chat_members (
    chat_id     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    linked_at   INTEGER,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS member_checks (
    chat_id     INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    checked_at  INTEGER NOT NULL,
    is_member   INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS picks (
    major       TEXT NOT NULL,
    stage       TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    data        TEXT NOT NULL,
    created_at  INTEGER,
    updated_at  INTEGER,
    PRIMARY KEY (major, stage, user_id)
);
CREATE TABLE IF NOT EXISTS announcements (
    major       TEXT NOT NULL,
    stage       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    sent_at     INTEGER,
    PRIMARY KEY (major, stage, kind)
);
CREATE TABLE IF NOT EXISTS settings (
    key         TEXT PRIMARY KEY,
    value       TEXT
);
CREATE TABLE IF NOT EXISTS group_msgs (
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS steam_links (
    major       TEXT NOT NULL,
    user_id     INTEGER NOT NULL,
    steamid     TEXT NOT NULL,
    code        TEXT NOT NULL,
    persona     TEXT,
    autosync    INTEGER NOT NULL DEFAULT 1,
    items       TEXT,
    pending     TEXT,
    linked_at   INTEGER,
    last_sync   INTEGER,
    last_report TEXT,
    PRIMARY KEY (major, user_id)
);
"""

log = logging.getLogger(__name__)

# Optional additive publication table and the inline groups (Database start); schema 2 readers
# ignore them. Release v1.0 (BUG-119): a constant, so the start-up check knows their columns.
INLINE_TABLES = (
    """CREATE TABLE IF NOT EXISTS pick_shares (
        token_hash TEXT PRIMARY KEY, inline_hash TEXT NOT NULL UNIQUE, owner INTEGER NOT NULL, major TEXT NOT NULL,
        data TEXT NOT NULL, expires INTEGER NOT NULL, inline_expires INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS pick_shares_expires ON pick_shares(expires)",
    "CREATE INDEX IF NOT EXISTS pick_shares_owner ON pick_shares(owner,expires)",
    # Separate identity namespace; never convert chat_instance to chat_id.
    """CREATE TABLE IF NOT EXISTS inline_groups (
        group_id TEXT PRIMARY KEY, instance TEXT NOT NULL UNIQUE)""",
    """CREATE TABLE IF NOT EXISTS inline_group_members (
        group_id TEXT NOT NULL, user_id INTEGER NOT NULL, alias TEXT NOT NULL,
        consent INTEGER NOT NULL CHECK(consent IN (0,1)), confirmed_at INTEGER NOT NULL,
        PRIMARY KEY(group_id, user_id))""",
    "CREATE INDEX IF NOT EXISTS inline_group_user ON inline_group_members(user_id)",
)

_STEAM_JSON_FIELDS = ("items", "pending", "last_report")
# Release v1.0 (BUG-21): how many unreadable forecast rows are remembered for «Система».
DAMAGED_KEEP = 256
ARCHIVED_FORECASTS = "Этот мажор уже в архиве: прогнозы на него больше не меняются"


def archived_forecasts(c: sqlite3.Connection, major: str) -> None:
    """1.4.0 fix 5: the forecasts of a Major with a complete archive entry are frozen with its
    results, even when the owner makes that Major current again. Called inside the writing
    transaction, so the archive and the forecasts it shows always agree."""
    if c.execute("SELECT 1 FROM archive_majors WHERE major=? AND complete=1", (major,)).fetchone():
        from .scoring import PickError
        raise PickError(ARCHIVED_FORECASTS)


def picks_revision(c: sqlite3.Connection, major: str) -> tuple[int, int]:
    """1.4.0 fix 6: the revision of all forecasts of a Major. ``pick_revisions`` gets a row on a
    forecast's first save and a higher generation on every change or deletion (triggers on
    ``picks``), so the pair changes whenever any forecast of the Major does."""
    row = c.execute("SELECT count(*), coalesce(sum(generation), 0) FROM pick_revisions WHERE major=?", (major,)).fetchone()
    return int(row[0]), int(row[1])


def _touch_seconds() -> int:
    from . import perf
    return perf.USER_TOUCH_SECONDS


class PickUsers(frozenset):
    """Players with a forecast (1.4.0 fix 4): a frozenset that also keeps the ids in ascending
    order, as SQLite returns them from the index, so group membership discovery can take the
    first unknown players without sorting every player."""
    __slots__ = ("_ordered",)

    def __new__(cls, ordered_ids: Iterable[int] = ()):
        ids = tuple(ordered_ids)
        obj = super().__new__(cls, ids)
        obj._ordered = ids
        return obj

    def ordered(self) -> tuple[int, ...]:
        return self._ordered


class Database:
    def __init__(self, path: Path | str, *, encryption_key: str | None = None,
                 key_file: Path | None = None, backup_keep: int = 7):
        self.path = path = Path(path)
        self.backup_folder = path.parent / (path.name + ".backups")
        self.backup_keep = max(1, backup_keep)
        self.backup_error: str | None = None
        self._backup_lock = threading.Lock()
        self._process_lock = None
        self._lock = threading.Lock()
        # Release v1.0 (BUG-21): forecast rows whose text is not a forecast, (major, stage, player) ->
        # when first seen; filled by the readers (_forecast), shown in «Система» (damaged_picks_status).
        self.damaged_picks: OrderedDict[tuple[str, str, int], int] = OrderedDict()
        self._damaged_lock = threading.Lock()
        # Release v1.0 (BUG-117): where the membership discovery of each chat goes on (service.chat_participants).
        self.member_rounds: OrderedDict[int, tuple[int, int]] = OrderedDict()
        if str(path) != ":memory:":
            path = self.path = path.resolve()
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.backup_folder = path.parent / (path.name + ".backups")
            self._process_lock = ProcessLock(path)
        try:
            existing = path.exists() and path.stat().st_size > 0
            if str(path) != ":memory:" and not path.exists():
                import os
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=5)
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.execute(f"PRAGMA busy_timeout={self.BUSY_MS}")
                version = version_of(self._conn)
                if version == 0 and not self._conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                    existing = False
                if version not in (0, 1, 2):
                    raise StorageError("Неподдерживаемая версия схемы SQLite")
                self._cipher = cipher_for(path, version, encryption_key, key_file)
                if str(path) != ":memory:":
                    for f in (path, Path(str(path)+"-wal"), Path(str(path)+"-shm")):
                        private_file(f)
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA synchronous=FULL")
                    self._conn.execute("PRAGMA wal_autocheckpoint=1000")
                migrate(self._conn, self._cipher, self.backup_folder if str(path)!=":memory:" else None,
                        existing, SCHEMA)
                # Optional additive publication table; schema 2 readers ignore it.
                with self._conn:
                    for statement in INLINE_TABLES:
                        self._conn.execute(statement)
                    from .release_schema import ADDITIONS
                    for statement in ADDITIONS:
                        self._conn.execute(statement)
                    # Release v1.0 (BUG-71): the start-up check (storage.check_tables) knows these tables from now on.
                    from .storage import record_tables
                    record_tables(self._conn)
                    # Legacy indefinite /unlock is retired. Old readers ignore safe_open,
                    # while v1.3.0 treats it as a manual mode subject to the actual deadline.
                    self._conn.execute("UPDATE settings SET value='safe_open' WHERE key>=? AND key<? AND value='open'",
                                       prefix_range("lock:"))

                self._conn.execute("PRAGMA secure_delete=ON")
                epoch=self._conn.execute("SELECT value FROM settings WHERE key='storage:membership_epoch'").fetchone()
                self.member_trust_since=int(epoch[0]) if epoch else 0
                # v1.4.0: secret for stable opaque player keys in ratings (group_view.player_key).
                # Generated once per database; never sent to clients or written to logs.
                with self._conn:
                    import secrets as _secrets
                    self._conn.execute("INSERT OR IGNORE INTO settings VALUES('storage:player_key_secret',?)",
                                       (_secrets.token_hex(32),))
                raw=self._conn.execute("SELECT value FROM settings WHERE key='storage:player_key_secret'").fetchone()[0]
                try: self.player_secret=bytes.fromhex(raw)
                except (TypeError,ValueError): self.player_secret=str(raw).encode()
                # Bumped on every forecast write; the global rating recomputes when it changes.
                self.picks_epoch=0
                # 1.5.2 (second audit, FB-03, FB-06): the players whose forecasts were written since the
                # medals last read them, by Major (see changed_players); None = too many to list.
                self._changed_players: dict[str, set[int] | None] = {}
                # 1.4.0 fix 4: bumped only when a forecast row is added or removed (not when a
                # forecast changes); get_pick_user_ids() reuses its answer until it moves.
                self.pick_rows_epoch=0
                self._pick_users: dict[tuple[str, str | None], tuple[int, PickUsers]] = {}
                # Release v1.0 (BUG-74): changes of each player's notification choice in this process.
                self._notify_generations: dict[int, int] = {}
        except BaseException:
            if hasattr(self, "_conn"): self._conn.close()
            if self._process_lock: self._process_lock.close()
            raise

    def _backup(self, kind: str = "daily") -> Path:
        if str(self.path) == ":memory:":
            raise StorageError("Резервирование памяти не поддерживается")
        with self._backup_lock:
            try:
                c = sqlite3.connect(self.path.as_uri()+"?mode=ro", uri=True, timeout=5)
                try:
                    result = backup(c, self.backup_folder, kind)
                finally:
                    c.close()
                if kind == "daily": prune(self.backup_folder, self.backup_keep)
                self.backup_error = None
                return result
            except Exception as exc:
                self.backup_error = type(exc).__name__
                raise StorageError("Резервное копирование не удалось") from None

    async def backup(self, kind: str = "daily") -> Path:
        return await asyncio.to_thread(self._backup, kind)

    def storage_status(self) -> dict:
        copies = sorted(self.backup_folder.glob("daily-*.db"))
        def size(p):
            try: return p.stat().st_size
            except OSError: return 0
        # 1.5.1 (FA-27): the free space of the database disk and whether it is low (bot/disk_watch.py).
        from .disk_watch import low_limit, measure
        free, used = measure(self.path)
        return {"db": size(self.path), "wal": size(Path(str(self.path)+"-wal")),
                "last_backup": copies[-1].name.split("-")[1] if copies else "—",
                "error": self.backup_error, "free": free,
                "low": free is not None and free < low_limit(used)}

    # ------------------------------------------------------------- forecasts
    def _forecast(self, raw: Any, major: str, stage: str, uid: int) -> dict[str, Any] | None:
        """Release v1.0 (BUG-21): one stored forecast, or None when its text is not a forecast
        (damaged JSON, or JSON that is not an object). Before, one such row raised in every bulk
        reader, so the rating, the group views, the announcements and the archive failed for every
        player. Now the row counts as no forecast: the readers skip it, the player can save a new
        one over it, and nothing else writes it; it is written to the log once and counted for
        «Система» (damaged_picks_status)."""
        try:
            value = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            value = None
        if isinstance(value, dict):
            return value
        key = (str(major), str(stage), int(uid))
        with self._damaged_lock:
            new = key not in self.damaged_picks
            if new:
                self.damaged_picks[key] = int(time.time())
                while len(self.damaged_picks) > DAMAGED_KEEP:
                    self.damaged_picks.popitem(last=False)
        if new:
            log.warning("Прогноз в базе не читается (повреждённый текст): мажор %s, стадия %s; строка "
                        "оставлена как есть и пропускается", major, stage)
        return None

    def _readable(self, major: str, stage: str, uid: int) -> None:
        """Release v1.0 (BUG-21): the row was written again, so it is readable now."""
        with self._damaged_lock:
            self.damaged_picks.pop((str(major), str(stage), int(uid)), None)

    def damaged_picks_status(self) -> dict[str, Any]:
        """Release v1.0 (BUG-21): unreadable forecast rows met by the readers since the start, for
        «Система»: how many, by Major and stage (no player ids)."""
        with self._damaged_lock:
            keys = list(self.damaged_picks)
        stages: dict[str, int] = {}
        for major, stage, _ in keys:
            name = f"{major} · {stage}"
            stages[name] = stages.get(name, 0) + 1
        return {"count": len(keys), "stages": stages}

    # ------------------------------------------------------------------ core
    def _execute(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(sql, tuple(params))
                return cur.fetchall()

    def _execute_rowcount(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            with self._conn:
                cur = self._conn.execute(sql, tuple(params))
                return cur.rowcount

    async def _q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return await asyncio.to_thread(self._execute, sql, params)

    def _logo_image_ok(self, sha: str) -> bool:
        row = self._conn.execute("SELECT data FROM logo_images WHERE sha=?", (sha,)).fetchone()
        return row is not None and row[0] is not None and hashlib.sha256(bytes(row[0])).hexdigest() == sha

    def _add_team_logo(self, major: str, team_id: int, sha: str, data: bytes, width: int, height: int,
                       at: int) -> bool:
        with self._lock:
            with self._conn:
                old = self._conn.execute("SELECT sha FROM team_logos WHERE major=? AND team_id=?",
                                         (major, team_id)).fetchone()
                if old is not None and self._logo_image_ok(old[0]):
                    return False                   # this Major keeps the logo it has: no orphan image
                self._conn.execute("INSERT INTO team_logos VALUES (?,?,?,?) ON CONFLICT(major, team_id) DO UPDATE "
                                   "SET sha=excluded.sha, fetched_at=excluded.fetched_at", (major, team_id, sha, at))
                if not self._logo_image_ok(sha):
                    self._conn.execute("INSERT OR REPLACE INTO logo_images VALUES (?,?,?,?,?)",
                                       (sha, sqlite3.Binary(data), width, height, at))
                return True

    async def add_team_logo(self, major: str, team_id: int, sha: str, data: bytes, width: int, height: int,
                            at: int) -> bool:
        """1.4.0 fix 3: one downloaded team logo, image and mapping in one transaction. Nothing is
        replaced: a Major that already has this team's logo keeps it (returns False).

        Release v1.0 (BUG-53): except a logo whose image is missing or damaged (its bytes do not match
        its hash): the new download takes its place, mapping and image. Before, such a logo stayed
        for good and the team never had a picture again in that Major."""
        return await asyncio.to_thread(self._add_team_logo, major, team_id, sha, data, width, height, at)

    async def _w(self, sql: str, params: Iterable[Any] = ()) -> int:
        return await asyncio.to_thread(self._execute_rowcount, sql, params)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            if self._process_lock: self._process_lock.close()

    # ----------------------------------------------------------------- users
    # 1.4.0 fix 4: an unchanged row is rewritten (and fsynced) at most once per
    # PERF_USER_TOUCH_SECONDS instead of on every Mini App open; a new name is saved at once.
    # Release v1.0 (BUG-73): updated_at is the time of the profile data (when Telegram showed this
    # name: the initData auth_date of a Mini App session, now for a bot update), and older data
    # never replaces newer. Before, a Mini App session opened before a rename (initData is valid
    # up to 24 h) wrote the old name back. Parameters: user_id, first, last, username, time of
    # the data, touch seconds.
    _UPSERT_USER = """INSERT INTO users (user_id, first_name, last_name, username, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                 first_name=excluded.first_name, last_name=excluded.last_name,
                 username=excluded.username, updated_at=excluded.updated_at
               WHERE excluded.updated_at >= COALESCE(users.updated_at, 0)
                 AND (first_name IS NOT excluded.first_name OR last_name IS NOT excluded.last_name
                 OR username IS NOT excluded.username OR updated_at <= excluded.updated_at - ?)"""

    async def upsert_user(self, user_id: int, first_name: str | None, last_name: str | None,
                          username: str | None, at: int | None = None) -> None:
        """``at``: when Telegram showed this profile (Release v1.0, BUG-73); default now, never
        later than now."""
        now = int(time.time())
        await self._w(self._UPSERT_USER,
                      (user_id, first_name, last_name, username, now if at is None else min(int(at), now), _touch_seconds()))

    async def get_users(self, user_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        ids = list({int(u) for u in user_ids})
        if not ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            rows = await self._q(f"SELECT * FROM users WHERE user_id IN ({marks})", chunk)
            for row in rows:
                result[row["user_id"]] = dict(row)
        return result

    # Inline context groups: additive tables, atomic join, private aliases.
    async def inline_group_join(self, instance, uid, alias, consent, picks=False):
        """picks=True only when the client showed the v1.3.2 consent text
        («участники увидят ваши очки и прогнозы»); it requires consent.

        Release v1.0 (BUG-57): for a player already in the rating of this group, a new join keeps
        the forecast visibility as the player left it: picks=True does not turn back on a
        visibility the player turned off in the group rating. Before, every join with the
        consent text turned it on again."""
        import secrets
        def work():
            now = int(time.time())
            with self._lock, self._conn:
                row = self._conn.execute("SELECT group_id FROM inline_groups WHERE instance=?", (instance,)).fetchone()
                gid = row[0] if row else "ig_" + secrets.token_urlsafe(18)
                already = self._conn.execute("SELECT m.consent, " + self._SHARES_PICKS + " AS share_picks FROM inline_group_members m "
                                             "WHERE m.group_id=? AND m.user_id=?", (gid,uid)).fetchone()
                kept_off = bool(already and already["consent"] and not already["share_picks"])
                if not already:
                    if self._conn.execute("SELECT count(*) FROM inline_group_members WHERE user_id=?", (uid,)).fetchone()[0] >= 100:
                        return None
                    if self._conn.execute("SELECT count(*) FROM inline_group_members WHERE group_id=?", (gid,)).fetchone()[0] >= 500:
                        return None
                if not row:
                    self._conn.execute("INSERT INTO inline_groups VALUES (?,?)", (gid,instance))
                self._conn.execute("""INSERT INTO inline_group_members VALUES (?,?,?,?,?)
                    ON CONFLICT(group_id,user_id) DO UPDATE SET alias=excluded.alias,consent=excluded.consent,
                    confirmed_at=excluded.confirmed_at""", (gid, uid, alias, int(consent), now))
                if consent and picks and not kept_off:
                    self._conn.execute("""INSERT INTO inline_group_pick_consent VALUES (?,?,?)
                        ON CONFLICT(group_id,user_id) DO UPDATE SET granted_at=excluded.granted_at""", (gid, uid, now))
                else:
                    self._conn.execute("DELETE FROM inline_group_pick_consent WHERE group_id=? AND user_id=?", (gid, uid))
                return gid
        return await asyncio.to_thread(work)

    async def inline_group_for_instance(self, instance, uid):
        rows = await self._q("""SELECT m.* FROM inline_group_members m JOIN inline_groups g USING(group_id)
            WHERE g.instance=? AND m.user_id=?""", (instance,uid))
        return dict(rows[0]) if rows else None

    async def inline_groups_for(self, uid):
        rows = await self._q("""SELECT m.group_id,m.alias,m.consent,
            (SELECT count(*) FROM inline_group_members x WHERE x.group_id=m.group_id AND x.consent=1) AS members
            FROM inline_group_members m WHERE m.user_id=? ORDER BY m.alias,m.group_id""", (uid,))
        return [{"chat_id":r["group_id"],"title":r["alias"],"consent":bool(r["consent"]),
                 "members":r["members"] if r["consent"] else None,"inline_context":True} for r in rows]

    _GROUP_LINKS = """SELECT
            (SELECT count(*) FROM inline_group_members WHERE user_id=?) +
            (SELECT count(*) FROM chat_members m JOIN chats c USING(chat_id)
              LEFT JOIN member_checks mc ON mc.chat_id=m.chat_id AND mc.user_id=m.user_id
              WHERE m.user_id=? AND c.active=1 AND m.chat_id<0 AND
              (CASE WHEN mc.checked_at>m.linked_at AND mc.checked_at>? THEN mc.is_member
                    ELSE m.linked_at>=? AND m.linked_at>? END)) AS n"""

    def _group_links_params(self, uid: int, now: int) -> tuple:
        from .service import MEMBER_RECHECK
        return (uid, uid, now - MEMBER_RECHECK, self.member_trust_since, now - MEMBER_RECHECK)

    async def count_visible_group_links(self, uid):
        rows = await self._q(self._GROUP_LINKS, self._group_links_params(uid, int(time.time())))
        return rows[0]["n"]

    # A forecast-sharing consent counts only for an active membership confirmed
    # no later than the consent itself (see release_schema).
    _SHARES_PICKS = """(m.consent=1 AND EXISTS(SELECT 1 FROM inline_group_pick_consent pc
        WHERE pc.group_id=m.group_id AND pc.user_id=m.user_id AND pc.granted_at>=m.confirmed_at))"""

    async def inline_group_own(self, gid, uid):
        rows = await self._q("SELECT m.*, " + self._SHARES_PICKS + " AS share_picks FROM inline_group_members m "
                             "WHERE m.group_id=? AND m.user_id=?", (gid,uid))
        return dict(rows[0]) if rows else None

    async def inline_group_members(self, gid):
        return await self._q("SELECT m.user_id, " + self._SHARES_PICKS + " AS share_picks FROM inline_group_members m "
                             "WHERE m.group_id=? AND m.consent=1", (gid,))

    async def inline_group_set_picks(self, gid, uid, share):
        """Grant or withdraw forecast sharing for an active rating member."""
        def work():
            with self._lock, self._conn:
                row = self._conn.execute("SELECT confirmed_at FROM inline_group_members WHERE group_id=? AND user_id=? AND consent=1",
                                         (gid, uid)).fetchone()
                if not row:
                    return False
                if share:
                    self._conn.execute("""INSERT INTO inline_group_pick_consent VALUES (?,?,?)
                        ON CONFLICT(group_id,user_id) DO UPDATE SET granted_at=excluded.granted_at""",
                        (gid, uid, max(int(time.time()), row[0])))
                else:
                    self._conn.execute("DELETE FROM inline_group_pick_consent WHERE group_id=? AND user_id=?", (gid, uid))
                return True
        return await asyncio.to_thread(work)

    async def inline_group_leave(self, gid, uid, disconnect=False):
        def work():
            with self._lock, self._conn:
                # Leaving the rating also withdraws forecast sharing (fail closed).
                self._conn.execute("DELETE FROM inline_group_pick_consent WHERE group_id=? AND user_id=?", (gid, uid))
                if disconnect:
                    return self._conn.execute("DELETE FROM inline_group_members WHERE group_id=? AND user_id=?", (gid,uid)).rowcount
                return self._conn.execute("UPDATE inline_group_members SET consent=0 WHERE group_id=? AND user_id=?", (gid,uid)).rowcount
        return await asyncio.to_thread(work)

    async def get_member_pick_times(self, major: str, member_ids: Iterable[int]) -> dict[str, dict[int, int | None]]:
        """Last save time of the competitive forecast per stage and member.
        None when that forecast is the on-time copy of a late edit: its own
        save time is not stored, and the late edit's time must not be shown."""
        ids = sorted(set(member_ids))
        result: dict[str, dict[int, int | None]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i+500]
            marks = ",".join("?" for _ in chunk)
            rows = await self._q(f"""SELECT p.stage, p.user_id,
                CASE WHEN l.user_id IS NULL THEN COALESCE(p.updated_at, p.created_at) END AS saved_at
                FROM picks p LEFT JOIN pick_late l ON l.major=p.major AND l.stage=p.stage AND l.user_id=p.user_id
                WHERE p.major=? AND (l.user_id IS NULL OR l.ontime_data IS NOT NULL) AND p.user_id IN ({marks})""",
                [major, *chunk])
            for r in rows:
                result.setdefault(r["stage"], {})[r["user_id"]] = r["saved_at"]
        return result

    # ----------------------------------------------------------------- chats
    # Release v1.0 (BUG-78): settings key of a group that became a supergroup: chat:migrated:<old id> =
    # the new id, written by migrate_chat in its transaction. The old id is never registered again.
    MIGRATED = "chat:migrated:"

    async def upsert_chat(self, chat_id: int, title: str | None, chat_type: str | None,
                          active: bool = True) -> bool:
        """Registers a chat (or updates its title and type). Release v1.0 (BUG-78): an id that
        migrate_chat moved to a supergroup is not registered again: nothing is written and the answer
        is False. Telegram can still deliver an update the old group sent before the move; before,
        it made the old group an active chat again next to the supergroup."""
        return bool(await self._w(
            """INSERT INTO chats (chat_id, title, type, active, added_at)
               SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key=?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 title=excluded.title, type=excluded.type, active=excluded.active""",
            (chat_id, title, chat_type, 1 if active else 0, int(time.time()), f"{self.MIGRATED}{chat_id}"),
        ))

    async def set_chat_active(self, chat_id: int, active: bool) -> None:
        await self._w("UPDATE chats SET active=? WHERE chat_id=?", (1 if active else 0, chat_id))

    async def get_chat(self, chat_id: int) -> dict[str, Any] | None:
        rows = await self._q("SELECT * FROM chats WHERE chat_id=?", (chat_id,))
        return dict(rows[0]) if rows else None

    async def get_active_chats(self) -> list[dict[str, Any]]:
        rows = await self._q("SELECT * FROM chats WHERE active=1")
        return [dict(r) for r in rows]

    async def migrate_chat(self, old_id: int, new_id: int) -> dict[str, Any]:
        """Group → supergroup: move the chat row and its members to the new ID.
        v1.4.0: one transaction (all or nothing) and a count of what moved, for the
        admin journal; no IDs or names are logged here."""
        def _do() -> dict[str, Any]:
            with self._lock, self._conn:
                c = self._conn
                old_members = c.execute("SELECT count(*) FROM chat_members WHERE chat_id=?", (old_id,)).fetchone()[0]
                had_new = c.execute("SELECT count(*) FROM chat_members WHERE chat_id=?", (new_id,)).fetchone()[0]
                # 1.4.1 ADM-01: whether there was anything to merge (a repeated message finds nothing).
                found = bool(old_members) or c.execute("SELECT 1 FROM chats WHERE chat_id=?", (old_id,)).fetchone() is not None
                c.execute("UPDATE OR IGNORE chats SET chat_id=? WHERE chat_id=?", (new_id, old_id))
                c.execute("DELETE FROM chats WHERE chat_id=?", (old_id,))
                c.execute("UPDATE OR IGNORE chat_members SET chat_id=? WHERE chat_id=?", (new_id, old_id))
                c.execute("DELETE FROM chat_members WHERE chat_id=?", (old_id,))
                c.execute("DELETE FROM member_checks WHERE chat_id=?", (old_id,))
                c.execute("DELETE FROM group_msgs WHERE chat_id=?", (old_id,))
                c.execute("DELETE FROM group_msg_topics WHERE chat_id=?", (old_id,))      # Release v1.0 (BUG-72)
                if old_id != new_id:
                    # Release v1.0 (BUG-78): the old id is remembered, so a late update from the old
                    # group registers neither the chat (upsert_chat) nor its members (link_member).
                    c.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                              "value=excluded.value", (f"{self.MIGRATED}{old_id}", str(new_id)))
                now_new = c.execute("SELECT count(*) FROM chat_members WHERE chat_id=?", (new_id,)).fetchone()[0]
                return {"old": {"members": old_members}, "new": {"members": now_new, "moved": now_new - had_new},
                        "found": found}
        return await asyncio.to_thread(_do)

    # --------------------------------------------------------------- members
    async def link_member(self, chat_id: int, user_id: int, seen_at: int | None = None) -> None:
        """The player was seen in the chat. Release v1.0 (BUG-78): nobody is linked to a group that became
        a supergroup (late updates). 1.5.1 (FA-06, Xel's A20): ``seen_at`` is the time of the Telegram
        event (the date of the message), not the time it was handled: an old message delivered after a
        leave (updates handled out of order, a retry of Telegram) no longer links the player again; a leave
        or a «not a member» stored at that second or later wins. Without ``seen_at`` (a join handled now)
        the player is linked as before."""
        now = int(time.time())
        if seen_at is None:              # a join the bot handles now (new_chat_members): it stands
            await self._w(
                "INSERT INTO chat_members (chat_id, user_id, linked_at) SELECT ?, ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key=?) "
                "ON CONFLICT(chat_id,user_id) DO UPDATE SET linked_at=excluded.linked_at",
                (chat_id, user_id, now, f"{self.MIGRATED}{chat_id}"),
            )
            return
        at = max(0, min(int(seen_at), now))
        await self._w(
            "INSERT INTO chat_members (chat_id, user_id, linked_at) SELECT ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key=?) "
            "AND NOT EXISTS (SELECT 1 FROM member_checks WHERE chat_id=? AND user_id=? AND is_member=0 AND checked_at>=?) "
            "ON CONFLICT(chat_id,user_id) DO UPDATE SET linked_at=max(coalesce(linked_at, 0), excluded.linked_at)",
            (chat_id, user_id, at, f"{self.MIGRATED}{chat_id}", chat_id, user_id, at),
        )

    def _unlink_member(self, chat_id: int, user_id: int, now: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            self._conn.execute(self._SET_CHECK, (chat_id, user_id, now, 0))

    async def unlink_member(self, chat_id: int, user_id: int) -> None:
        """A leave: the membership row goes and a negative check is written. Release v1.0 (BUG-98): in
        one transaction. Before, two writes: when the second failed, the stored positive check stayed
        and the player kept the chat's forecasts for up to six hours without a question to Telegram."""
        await asyncio.to_thread(self._unlink_member, chat_id, user_id, int(time.time()))

    def _record_member_check(self, chat_id: int, user_id: int, is_member: bool, asked_at: int) -> bool:
        with self._lock, self._conn:
            c = self._conn
            if c.execute("SELECT 1 FROM settings WHERE key=?", (f"{self.MIGRATED}{chat_id}",)).fetchone():
                # 1.5.1 (FA-09, Xel's A04): the group became a supergroup while the question was in flight:
                # the answer is about a chat that is gone and writes nothing (before, it linked the player to it).
                return False
            check = c.execute("SELECT checked_at, is_member FROM member_checks WHERE chat_id=? AND user_id=?",
                              (chat_id, user_id)).fetchone()
            if check is not None and check[0] >= asked_at:
                return bool(check[1])          # a leave or a check written after this question: it stands
            seen = c.execute("SELECT linked_at FROM chat_members WHERE chat_id=? AND user_id=?",
                             (chat_id, user_id)).fetchone()
            # 1.5.1 (FA-06, Xel's A01): seen in the chat in the same second as the question counts as newer
            # than a «not a member» (a return to the chat while the question was in flight); before, the
            # answer removed the player who had just come back.
            if not is_member and seen is not None and (seen[0] or 0) >= asked_at:
                return True                    # seen in the chat after the question: newer than the answer
            c.execute(self._SET_CHECK, (chat_id, user_id, asked_at, 1 if is_member else 0))
            if is_member:
                c.execute("""INSERT INTO chat_members (chat_id, user_id, linked_at) VALUES (?, ?, ?)
                             ON CONFLICT(chat_id, user_id) DO UPDATE SET linked_at=max(coalesce(linked_at, 0), excluded.linked_at)""",
                          (chat_id, user_id, asked_at))
            else:
                c.execute("DELETE FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            return bool(is_member)

    async def record_member_check(self, chat_id: int, user_id: int, is_member: bool, asked_at: int) -> bool:
        """Release v1.0 (BUG-40): Telegram's answer to getChatMember asked at ``asked_at``, written in one
        transaction only when nothing newer is stored: a leave or another check written after the
        question, or (for a «not a member» answer) the player seen in the chat after it. A member is
        linked, a non-member unlinked, as before. Returns the membership that stands afterwards. Before,
        a late «member» overwrote a leave recorded while the question was in flight, and the player kept
        the chat's forecasts for six hours."""
        return await asyncio.to_thread(self._record_member_check, int(chat_id), int(user_id), bool(is_member),
                                       int(asked_at))

    async def get_chat_member_ids(self, chat_id: int) -> set[int]:
        rows = await self._q("SELECT user_id FROM chat_members WHERE chat_id=?", (chat_id,))
        return {r["user_id"] for r in rows}

    async def get_chat_member_time(self, chat_id: int, uid: int) -> int:
        rows=await self._q("SELECT linked_at FROM chat_members WHERE chat_id=? AND user_id=?", (chat_id,uid))
        return (rows[0][0] or 0) if rows else 0

    async def get_chat_member_times(self, chat_id: int) -> dict[int, int]:
        return {r["user_id"]: r["linked_at"] or 0 for r in await self._q(
            "SELECT user_id,linked_at FROM chat_members WHERE chat_id=?", (chat_id,))}

    async def get_user_chat_ids(self, user_id: int) -> list[int]:
        rows = await self._q(
            """SELECT m.chat_id FROM chat_members m JOIN chats c ON c.chat_id = m.chat_id
               WHERE m.user_id=? AND c.active=1""",
            (user_id,),
        )
        return [r["chat_id"] for r in rows]

    async def get_member_check(self, chat_id: int, user_id: int) -> tuple[int, bool] | None:
        rows = await self._q(
            "SELECT checked_at, is_member FROM member_checks WHERE chat_id=? AND user_id=?",
            (chat_id, user_id),
        )
        if not rows:
            return None
        return rows[0]["checked_at"], bool(rows[0]["is_member"])

    _SET_CHECK = """INSERT INTO member_checks (chat_id, user_id, checked_at, is_member) VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id, user_id) DO UPDATE SET
                 checked_at=excluded.checked_at, is_member=excluded.is_member"""

    async def set_member_check(self, chat_id: int, user_id: int, is_member: bool, checked_at: int | None = None) -> None:
        await self._w(self._SET_CHECK,
            (chat_id, user_id, int(time.time()) if checked_at is None else checked_at, 1 if is_member else 0),
        )

    # ----------------------------------------------------------------- picks
    CHANGED_PLAYERS_MAX = 20000

    def _player_changed(self, major: str, uid: int) -> None:
        players = self._changed_players.setdefault(major, set())
        if players is not None:
            players.add(int(uid))
            if len(players) > self.CHANGED_PLAYERS_MAX:
                self._changed_players[major] = None

    def changed_players(self, major: str) -> set[int] | None:
        """1.5.2: the players whose forecasts of the Major were written since the last call, and the list
        starts again; None when there were too many to list (the caller reads every forecast)."""
        return self._changed_players.pop(major, set())

    def mark_players_changed(self, major: str, uids: Iterable[int] | None) -> None:
        """1.5.3 (third audit, FC-05): a medal pass that failed gives its players back (None: every player)."""
        if uids is None:
            self._changed_players[major] = None
            return
        for uid in uids:
            self._player_changed(major, uid)

    async def save_picks(self, major: str, stage: str, user_id: int, data: dict[str, Any],
                         guard: Callable[[], None] | None = None, *, details: bool = False, steam_outbox: bool = False, expected_revision: int | None = None,
                         late: bool = False, receipt: tuple[int, str, str, bytes, str] | None = None) -> bool | tuple[bool,bool]:
        """Сохраняет пики. Возвращает True, если это первая отправка на стадию.

        late=True (v1.3.1 manual OPEN after the official close): the new data is
        stored as the user's current local forecast, while the competitive
        on-time version is preserved once in pick_late and keeps being used by
        leaderboards. Steam outbox is never used for late saves.

        ``receipt`` (user_id, path, Idempotency-Key, digest of the request, answer): 1.5.1 (FA-12, Xel's
        #96 and A07): the answer kept for a repeat of this request (api_replays) is written in the
        transaction of the save; the Mini App API writes the full answer over it afterwards. Before, it
        was written after the save in a step of its own: when that step failed or the answer was lost
        before it, the repeat with the same key saved again and the revision check answered 409."""
        now = int(time.time())
        payload = json.dumps(data, ensure_ascii=False)

        def _do() -> bool:
            with self._lock, self._conn:
                c = self._conn
                if receipt is not None:
                    # Written first: a refusal below (PickError, PickConflict) rolls it back with the save.
                    c.execute("INSERT OR REPLACE INTO api_replays VALUES (?,?,?,?,?,?)", (*receipt, now))
                if guard: guard()
                archived_forecasts(c, major)
                if expected_revision is not None:
                    from .queue_store import revision
                    from .scoring import PickConflict
                    if revision(c, major, stage, user_id) != expected_revision:
                        raise PickConflict("Прогноз изменился. Обновите данные и разрешите конфликт.")
                exists = c.execute(
                    "SELECT data FROM picks WHERE major=? AND stage=? AND user_id=?",
                    (major, stage, user_id),
                ).fetchone()
                # Release v1.0 (BUG-21): a damaged stored forecast counts as none; this save replaces it.
                if exists and self._forecast(exists[0], major, stage, user_id) == data:
                    if late or not c.execute("SELECT 1 FROM pick_late WHERE major=? AND stage=? AND user_id=?",
                                             (major, stage, user_id)).fetchone():
                        return (False, False) if details else False
                    # Release v1.0 (BUG-18): the same forecast saved again while the stage is officially
                    # open (its start moved after the owner had opened intake by hand) is on time: the
                    # late mark goes. Before, an unchanged forecast returned here first, the mark stayed
                    # and the rating kept scoring the version saved before the old deadline. ``picks``
                    # does not change, so the revision is raised here (as import_picks does): the archive
                    # and a client holding the old revision see that the competitive forecast changed.
                    c.execute("DELETE FROM pick_late WHERE major=? AND stage=? AND user_id=?", (major, stage, user_id))
                    c.execute("UPDATE pick_revisions SET generation=generation+1 WHERE major=? AND stage=? AND user_id=?",
                              (major, stage, user_id))
                    if guard: guard()
                    if steam_outbox:
                        from .queue_store import enqueue
                        enqueue(c, major, user_id, stage, 'push', True, 20)
                    return (False, True) if details else False
                if late:
                    c.execute("""INSERT INTO pick_late(major,stage,user_id,ontime_data,first_late_at,last_late_at)
                                 VALUES(?,?,?,?,?,?) ON CONFLICT(major,stage,user_id)
                                 DO UPDATE SET last_late_at=excluded.last_late_at""",
                              (major, stage, user_id, exists[0] if exists else None, now, now))
                else:
                    # An officially open save is on time again (legitimate reopening).
                    c.execute("DELETE FROM pick_late WHERE major=? AND stage=? AND user_id=?", (major, stage, user_id))
                if exists:
                    c.execute(
                        "UPDATE picks SET data=?, updated_at=? WHERE major=? AND stage=? AND user_id=?",
                        (payload, now, major, stage, user_id),
                    )
                else:
                    c.execute(
                        """INSERT INTO picks (major, stage, user_id, data, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (major, stage, user_id, payload, now, now),
                    )
                if guard: guard()
                if steam_outbox and not late:
                    from .queue_store import enqueue
                    enqueue(c,major,user_id,stage,'push',True,20)
                if late and c.execute("""SELECT 1 FROM steam_jobs WHERE major_key=? AND user_id=? AND stage=?
                        AND operation='pull' AND automatic=1 AND status IN ('queued','running','retry_wait') LIMIT 1""",
                        (major, user_id, stage)).fetchone():
                    # 1.4.1 STM-01: the official pull of the closed stage (the picks standing in the
                    # game at Valve's close) no longer touches a late local forecast (import_picks), so
                    # a late save must not cancel it. Before, the new revision failed the pull's guard:
                    # the job ended «Отменено» and the game's on-time picks were never imported.
                    from .queue_store import enqueue
                    enqueue(c, major, user_id, stage, 'pull', True)
                return (not exists, True) if details else not exists

        added = True   # an unknown outcome counts as a new row (the cached player set is rebuilt)
        try:
            outcome = await asyncio.to_thread(_do)
            added = bool(outcome[0] if details else outcome)
            self._readable(major, stage, user_id)
            return outcome
        finally:
            self.picks_epoch += 1
            self._player_changed(major, user_id)
            if added: self.pick_rows_epoch += 1

    async def import_picks(self, major: str, stage: str, uid: int, data: dict, expected: dict | None, job: dict | None = None, mismatches: list[str] | None = None,
                           *, closed: bool = False, explicit: bool = False) -> bool:
        """Picks read from the game (Steam). ``expected``: the bot's forecast the caller compared with.

        1.4.1 STM-01, a player with a late local forecast (pick_late: saved after the official
        close while the owner had opened intake by hand):
        * ``closed`` (the stage is officially closed) and not ``explicit``: the automatic pull at the
          deadline, one hour later or at linking. The game holds the picks Valve took before its own
          close, the official on-time forecast: they replace the on-time version (ontime_data), and
          the player's late local forecast in ``picks`` stays. Before 1.4.1 the import overwrote the
          late forecast and left ontime_data alone, so a late-only player stayed out of the scoring
          although the game's on-time picks were imported.
        * ``explicit`` (the player's own «Взять из игры»): the game's picks become the forecast and
          the on-time version, the late mark goes.
        * the stage is officially open again: an on-time import, the late mark goes (as an on-time save)."""
        def commit():
            with self._lock, self._conn:
                c=self._conn
                archived_forecasts(c, major)
                row=c.execute("SELECT data FROM picks WHERE major=? AND stage=? AND user_id=?", (major,stage,uid)).fetchone()
                old=self._forecast(row[0],major,stage,uid) if row else None   # Release v1.0 (BUG-21)
                if old != expected: return False
                if job is not None:
                    # Release v1.0 (BUG-30): only the worker that holds the job's claim imports.
                    from .queue_store import holds, revision
                    if not holds(c, job) or revision(c,major,stage,uid)!=job['generation']: return False
                now=int(time.time())
                payload=json.dumps(data,ensure_ascii=False)
                late=c.execute("SELECT 1 FROM pick_late WHERE major=? AND stage=? AND user_id=?", (major,stage,uid)).fetchone()
                if late and closed and not explicit:
                    c.execute("UPDATE pick_late SET ontime_data=? WHERE major=? AND stage=? AND user_id=?",
                              (payload,major,stage,uid))
                    # The competitive forecast changed although ``picks`` did not: a new revision, so the
                    # archive freeze (picks_revision) and a client holding the old revision notice it.
                    c.execute("UPDATE pick_revisions SET generation=generation+1 WHERE major=? AND stage=? AND user_id=?",
                              (major,stage,uid))
                else:
                    if late:
                        c.execute("DELETE FROM pick_late WHERE major=? AND stage=? AND user_id=?", (major,stage,uid))
                    c.execute("""INSERT INTO picks VALUES(?,?,?,?,?,?)
                        ON CONFLICT(major,stage,user_id) DO UPDATE SET data=excluded.data,updated_at=excluded.updated_at""",
                        (major,stage,uid,payload,now,now))
                from .queue_store import revision
                c.execute("""INSERT INTO pick_imports VALUES(?,?,?,?,?,'steam',?)
                           ON CONFLICT(major,stage,user_id) DO UPDATE SET generation=excluded.generation,
                           imported_at=excluded.imported_at,source=excluded.source,mismatches=excluded.mismatches""",
                    (major,stage,uid,revision(c,major,stage,uid),time.time(),json.dumps(mismatches or [],ensure_ascii=False)))
                return True
        try:
            done = await asyncio.to_thread(commit)
            if done: self._readable(major, stage, uid)
            return done
        finally:
            self.picks_epoch += 1
            self._player_changed(major, uid)
            self.pick_rows_epoch += 1   # an import may add a row

    _PICK_IMPORTS = """SELECT i.stage,i.imported_at,i.source,i.mismatches FROM pick_imports i
            JOIN pick_revisions r ON i.major=r.major AND i.stage=r.stage AND i.user_id=r.user_id AND i.generation=r.generation
            WHERE i.major=? AND i.user_id=?"""

    @staticmethod
    def _imports(rows) -> dict[str, dict[str, Any]]:
        return {r['stage']:{"time":r["imported_at"],"source":r["source"],"mismatches":json.loads(r["mismatches"])} for r in rows}

    async def get_pick_imports(self,major,uid):
        return self._imports(await self._q(self._PICK_IMPORTS,(major,uid)))

    async def delete_picks(self, major: str, stage: str, user_id: int) -> None:
        def _do() -> None:
            with self._lock, self._conn:
                archived_forecasts(self._conn, major)
                self._conn.execute("DELETE FROM picks WHERE major=? AND stage=? AND user_id=?", (major, stage, user_id))
        try: await asyncio.to_thread(_do)
        finally:
            self.picks_epoch += 1
            self._player_changed(major, user_id)
            self.pick_rows_epoch += 1

    async def get_picks(self, major: str, stage: str, user_id: int) -> dict[str, Any] | None:
        rows = await self._q(
            "SELECT data FROM picks WHERE major=? AND stage=? AND user_id=?", (major, stage, user_id)
        )
        return self._forecast(rows[0]["data"], major, stage, user_id) if rows else None   # Release v1.0 (BUG-21)

    async def get_user_picks(self, major: str, user_id: int) -> dict[str, dict[str, Any]]:
        rows = await self._q("SELECT stage, data FROM picks WHERE major=? AND user_id=?", (major, user_id))
        found = {r["stage"]: self._forecast(r["data"], major, r["stage"], user_id) for r in rows}   # Release v1.0 (BUG-21)
        return {stage: picks for stage, picks in found.items() if picks is not None}

    _PICK_STATE = """SELECT r.stage, r.generation, p.data FROM pick_revisions r
            LEFT JOIN picks p ON p.major=r.major AND p.stage=r.stage AND p.user_id=r.user_id
            WHERE r.major=? AND r.user_id=?"""

    def _pick_state(self, rows, major: str, uid: int) -> tuple[dict[str, Any], dict[str, int]]:
        # Release v1.0 (BUG-21): a damaged forecast is left out (counts as none); its revision stays.
        found = {r["stage"]: self._forecast(r["data"], major, r["stage"], uid) for r in rows if r["data"] is not None}
        return ({stage: picks for stage, picks in found.items() if picks is not None},
                {r["stage"]: r["generation"] for r in rows})

    async def get_user_pick_state(self, major: str, uid: int):
        """Read picks and their revisions under one DB lock, including deleted picks."""
        return self._pick_state(await self._q(self._PICK_STATE, (major, uid)), major, uid)

    # Competitive readers (leaderboards, group ratings, announcements) use the
    # on-time version when a late local edit exists; late-only picks are excluded.
    _COMPETITIVE = """SELECT p.stage, p.user_id,
            CASE WHEN l.user_id IS NULL THEN p.data ELSE l.ontime_data END AS data
            FROM picks p LEFT JOIN pick_late l
            ON l.major=p.major AND l.stage=p.stage AND l.user_id=p.user_id
            WHERE p.major=? AND (l.user_id IS NULL OR l.ontime_data IS NOT NULL)"""

    _LATE_PICKS = ("SELECT stage, ontime_data IS NOT NULL AS ontime, first_late_at, last_late_at "
                   "FROM pick_late WHERE major=? AND user_id=?")

    @staticmethod
    def _late(rows) -> dict[str, dict[str, Any]]:
        return {r["stage"]: {"has_ontime": bool(r["ontime"]), "first_late_at": r["first_late_at"],
                             "last_late_at": r["last_late_at"]} for r in rows}

    async def get_late_picks(self, major: str, uid: int) -> dict[str, dict[str, Any]]:
        return self._late(await self._q(self._LATE_PICKS, (major, uid)))

    async def get_ontime_versions(self, major: str, uid: int) -> dict[str, dict[str, Any] | None]:
        """1.4.1 STM-01: for each stage where the player saved a late local forecast, the version the
        scoring uses (``None``: none). Read by a Steam sync, which compares the game with it."""
        rows = await self._q("SELECT stage, ontime_data FROM pick_late WHERE major=? AND user_id=?", (major, uid))
        # Release v1.0 (BUG-21): a damaged on-time version counts as none.
        return {r["stage"]: (self._forecast(r["ontime_data"], major, r["stage"], uid) if r["ontime_data"] is not None
                             else None) for r in rows}

    BUSY_MS = 5000          # how long a statement waits for a database another process holds
    TOUCH_BUSY_MS = 250

    def _touch(self, uid: int, touch: tuple, at: int) -> None:
        """1.5.1 (FA-27): the player's name and visit, saved when the Mini App opens. Under self._lock.

        A database that another process holds, or a full disk, skips the save, and the state is read
        all the same. Before, the save ran in the transaction of the read: on a full disk a new player
        could not open the Mini App at all (500), and a database held by another process made every
        open wait the whole busy timeout (5 s). The save waits at most TOUCH_BUSY_MS here; the name is
        saved at the next open."""
        from .storage import failure_kind
        c = self._conn
        c.execute(f"PRAGMA busy_timeout={self.TOUCH_BUSY_MS}")
        try:
            with c:
                c.execute(self._UPSERT_USER, (uid, *touch[:3], at, _touch_seconds()))
        except sqlite3.OperationalError as exc:
            kind = failure_kind(exc)
            if kind is None:
                raise
            log.warning("Имя игрока при открытии Mini App не сохранено: %s", "база занята" if kind == "busy"
                        else "на диске нет места")
        finally:
            c.execute(f"PRAGMA busy_timeout={self.BUSY_MS}")

    def _player_state(self, major: str, uid: int, steam_major: str | None, queue: bool,
                      touch: tuple | None, now: int, group_params: tuple) -> dict[str, Any]:
        with self._lock:
            if touch is not None:
                # Release v1.0 (BUG-73): a 4th element is the time of the profile data (the
                # session's initData auth_date); older data never replaces newer.
                at = min(int(touch[3]), now) if len(touch) > 3 else now
                self._touch(uid, touch, at)
            with self._conn:
                c = self._conn
                picks = c.execute(self._PICK_STATE, (major, uid)).fetchall()
                late = c.execute(self._LATE_PICKS, (major, uid)).fetchall()
                steam = self._steam_rows(c, steam_major, uid, queue) if steam_major is not None else None
                groups = c.execute(self._GROUP_LINKS, group_params).fetchone()[0]
                notify = c.execute(self._NOTIFY, (uid,)).fetchone()
                # 1.5.1: the player's medal of this Major and of the archived ones («Заслуги»).
                medal = c.execute(self._MEDAL_NOW, (major, uid, major, uid)).fetchone()
                past = c.execute(self._MEDAL_PAST, (uid, uid, major)).fetchall()
        # Decoded in the worker thread, after the lock is released.
        forecasts, revisions = self._pick_state(picks, major, uid)
        return {"picks": forecasts, "revisions": revisions, "late": self._late(late),
                "steam": self._steam_decoded(steam) if steam is not None else None,
                "groups": groups, "notify": self._notify(notify),
                "medal": {"done": medal[0], "design": medal[1], "seen": medal[2] or 0, "past": self._medal_past(past)}}

    async def player_state(self, major: str, uid: int, *, steam_major: str | None = None, queue: bool = False,
                           touch: tuple | None = None) -> dict[str, Any]:
        """1.4.1: everything the Mini App state needs about one player, in one round trip to the
        database: the forecasts with their revisions, the late marks, the Steam rows (when
        ``steam_major`` is given; see steam_state), the number of visible groups and the
        notification choice. ``touch`` = (first name, last name, username) also saves the player's
        name, as upsert_user does, in the same transaction.

        The statements are the ones the single readers use (get_user_pick_state, get_late_picks,
        get_steam_link, count_visible_group_links, get_notify …). Before 1.4.1 an open made seven
        or eight separate calls; each call is its own hand-over to the database thread, about
        0.17 ms of CPU against 0.004 ms for the statement itself (docs/PERF_1.4.1.md)."""
        uid = int(uid)
        now = int(time.time())
        return await asyncio.to_thread(self._player_state, major, uid, steam_major, queue, touch, now,
                                       self._group_links_params(uid, now))

    def _competitive_picks(self, major: str, stage: str | None) -> dict[str, dict[int, dict[str, Any]]]:
        """1.4.0 fix 4: the rows are read and their JSON decoded in the worker thread. Decoding
        every forecast in the event loop held it for 3–5 s at 0.2 vCPU with 50 000 players (load
        test), on each global rating recompute, and every request waited."""
        sql = self._COMPETITIVE + (" AND p.stage=?" if stage is not None else "") + " ORDER BY p.created_at"
        return self._competitive_rows(major, self._execute(sql, (major, stage) if stage is not None else (major,)))

    def _competitive_rows(self, major: str, rows) -> dict[str, dict[int, dict[str, Any]]]:
        """Release v1.0 (BUG-21): the decoded competitive forecasts by stage and player; a damaged row
        is skipped (see _forecast), so one row no longer fails the whole read."""
        result: dict[str, dict[int, dict[str, Any]]] = {}
        for r in rows:
            picks = self._forecast(r["data"], major, r["stage"], r["user_id"])
            if picks is not None:
                result.setdefault(r["stage"], {})[r["user_id"]] = picks
        return result

    async def get_stage_picks(self, major: str, stage: str) -> dict[int, dict[str, Any]]:
        return (await asyncio.to_thread(self._competitive_picks, major, stage)).get(stage, {})

    async def get_all_picks(self, major: str) -> dict[str, dict[int, dict[str, Any]]]:
        return await asyncio.to_thread(self._competitive_picks, major, None)

    PICKS_PAGE = 2000

    def _competitive_page(self, major: str, after: tuple[str, int]) -> tuple[list[sqlite3.Row], dict[str, dict[int, Any]]]:
        rows = self._execute(self._COMPETITIVE + " AND (p.stage, p.user_id) > (?, ?) ORDER BY p.stage, p.user_id LIMIT ?",
                             (major, after[0], after[1], self.PICKS_PAGE))
        return rows, self._competitive_rows(major, rows)

    async def get_all_picks_paged(self, major: str) -> dict[str, dict[int, dict[str, Any]]]:
        """1.5.2 (second audit, FB-03): what get_all_picks gives, read in pages of PICKS_PAGE forecasts in the
        order of the primary key, each page a short read of its own. With 50 000 players at 0.2 vCPU one
        read of every forecast kept the database for seconds and a Mini App open waited over a second. A
        forecast saved between two pages is read as it was or as it is; the medals, which use this, count
        the players who saved meanwhile in their next pass."""
        result: dict[str, dict[int, dict[str, Any]]] = {}
        after: tuple[str, int] = ("", -1)
        while True:
            rows, part = await asyncio.to_thread(self._competitive_page, major, after)
            for stage, by_user in part.items():
                result.setdefault(stage, {}).update(by_user)
            if len(rows) < self.PICKS_PAGE:
                return result
            after = (rows[-1]["stage"], rows[-1]["user_id"])

    async def picks_with_revision(self, major: str) -> tuple[tuple[int, int], dict[str, dict[int, dict[str, Any]]]]:
        """1.4.0 fix 6: the competitive forecasts of a Major and their revision (``picks_revision``),
        read under one lock, so the archive can tell whether a forecast changed after this read."""
        def work():
            with self._lock:
                with self._conn:
                    revision = picks_revision(self._conn, major)
                    rows = self._conn.execute(self._COMPETITIVE + " ORDER BY p.created_at", (major,)).fetchall()
            return revision, self._competitive_rows(major, rows)
        return await asyncio.to_thread(work)

    async def get_member_picks(self, major: str, member_ids: Iterable[int],
                               stage: str | None = None) -> dict[str, dict[int, dict]]:
        ids = sorted(set(member_ids))
        result: dict[str, dict[int, dict]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i+500]
            marks = ",".join("?" for _ in chunk)
            sql = self._COMPETITIVE + f" AND p.user_id IN ({marks})"
            params = [major, *chunk]
            if stage is not None:
                sql += " AND p.stage=?"; params.append(stage)
            # Release v1.0 (BUG-21): a damaged row is skipped.
            for name, found in self._competitive_rows(major, await self._q(sql+" ORDER BY p.created_at", params)).items():
                result.setdefault(name, {}).update(found)
        return result

    # ------------------------------------------------- global rating names (v1.4.0)
    # 1.5.1: a nick counts while rating_names still holds the choice it was written with.
    _NICK_JOIN = "k.user_id=n.user_id AND k.chosen_at=n.chosen_at AND n.variant='hidden'"

    async def rating_name_choices(self, uids: Iterable[int]) -> dict[int, tuple[str, str | None]]:
        """Each player's choice for the global rating: (variant, nick). 1.5.1: «custom» = the nick the
        player typed (rating_nicks), only while rating_names still holds the choice made with it (same
        chosen_at, stored as 'hidden'), so a later choice made by an older build after a rollback wins.
        No row = no choice (hidden)."""
        ids = sorted({int(u) for u in uids})
        result: dict[int, tuple[str, str | None]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i+500]
            marks = ",".join("?" for _ in chunk)
            for r in await self._q(f"SELECT n.user_id, n.variant, k.nick FROM rating_names n LEFT JOIN rating_nicks k "
                                   f"ON {self._NICK_JOIN} WHERE n.user_id IN ({marks})", chunk):
                result[r["user_id"]] = ("custom", r["nick"]) if r["nick"] is not None else (r["variant"], None)
        return result

    async def rating_name_variants(self, uids: Iterable[int]) -> dict[int, str]:
        return {u: variant for u, (variant, _) in (await self.rating_name_choices(uids)).items()}

    async def set_rating_name(self, uid: int, variant: str, nick: str | None = None, key: str | None = None) -> bool:
        """Stores the player's choice. 1.5.1: «custom» stores ``nick`` (checked by rating.check_nick,
        ``key`` = rating.nick_key) and answers False, storing nothing, when another player holds a nick
        with the same key. Choosing «short» or «hidden» gives the nick up. In one transaction."""
        if variant not in ("short", "hidden", "custom") or (variant == "custom" and not (nick and key)):
            raise ValueError(variant)
        uid, now = int(uid), int(time.time())

        def _do() -> bool:
            with self._lock, self._conn:
                c = self._conn
                if variant == "custom":
                    held = c.execute(f"SELECT k.user_id FROM rating_nicks k JOIN rating_names n ON {self._NICK_JOIN} "
                                     "WHERE k.nick_key=? AND k.user_id<>?", (key, uid)).fetchone()
                    if held is not None:
                        return False
                    # A nick no longer in use (its owner chose otherwise in an older build) is free.
                    c.execute("DELETE FROM rating_nicks WHERE nick_key=? AND user_id<>?", (key, uid))
                    c.execute("""INSERT INTO rating_nicks VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                        nick=excluded.nick, nick_key=excluded.nick_key, chosen_at=excluded.chosen_at""", (uid, nick, key, now))
                else:
                    c.execute("DELETE FROM rating_nicks WHERE user_id=?", (uid,))
                c.execute("""INSERT INTO rating_names VALUES (?,?,?) ON CONFLICT(user_id)
                    DO UPDATE SET variant=excluded.variant, chosen_at=excluded.chosen_at""",
                          (uid, "hidden" if variant == "custom" else variant, now))
                # 1.5.2: a new choice ends the note about a nick the bot or an admin took back.
                c.execute("DELETE FROM settings WHERE key=?", (self.NICK_REMOVED + str(uid),))
                return True
        return await asyncio.to_thread(_do)

    # 1.5.2 (second audit, FB-01): a nick taken back is told to its player once they open the rating:
    # settings «rating:nick-removed:<id>» = {"nick", "reason": rules | taken | admin, "at"}, until the
    # player chooses a name again. The player shows as «Скрытый игрок» meanwhile (rating_names keeps
    # 'hidden', the nick row goes). 1.5.3 (third audit, FC-07): the note also keeps «chosen», the time of
    # the choice the nick was taken back from; another choice since (also one made in an older build after
    # a rollback, which does not end the note) ends the note.
    NICK_REMOVED = "rating:nick-removed:"

    def _drop_nick(self, c, uid: int, nick: str, reason: str, now: int, chosen_at: int | None = None) -> None:
        c.execute("DELETE FROM rating_nicks WHERE user_id=?", (uid,))
        note = {"nick": nick, "reason": reason, "at": now}
        if chosen_at is not None:
            note["chosen"] = int(chosen_at)
        c.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (self.NICK_REMOVED + str(uid), json.dumps(note, ensure_ascii=False)))

    async def rekey_rating_nicks(self, check, key_of) -> dict[str, int] | None:
        """1.5.2: at start, a stored nick whose compared form is not that of these rules (``key_of`` =
        rating.nick_key, which names the rules' edition: a nick saved by 1.5.1, also after a rollback to
        it, never matches) is checked again (``check`` =
        rating.check_nick), in one transaction: one the rules refuse is taken back (reason «rules»); of two
        nicks that read as one, the player who chose first keeps it (the other: «taken»); the others get
        the new compared form. A nick its player no longer uses (a later choice in an older build) is
        dropped. None when nothing had to change (every start after the first costs one read)."""
        from .nick_rules import NickError
        now = int(time.time())

        def _do():
            with self._lock, self._conn:
                c = self._conn
                rows = c.execute(f"""SELECT k.user_id, k.nick, k.nick_key, k.chosen_at, n.user_id IS NOT NULL AS live
                    FROM rating_nicks k LEFT JOIN rating_names n ON {self._NICK_JOIN}
                    ORDER BY k.chosen_at, k.user_id""").fetchall()
                unused = sum(1 for r in rows if not r["live"])
                live = [r for r in rows if r["live"]]
                if not unused and all(key_of(r["nick"]) == r["nick_key"] for r in live):
                    return None
                counts = {"kept": 0, "rules": 0, "taken": 0, "unused": unused}
                keep, owners = [], set()
                for r in live:
                    key = r["nick_key"]
                    if key_of(r["nick"]) != key:
                        try:
                            _, key = check(r["nick"])
                        except NickError:
                            counts["rules"] += 1
                            self._drop_nick(c, r["user_id"], r["nick"], "rules", now, r["chosen_at"])
                            continue
                    if key in owners:
                        counts["taken"] += 1
                        self._drop_nick(c, r["user_id"], r["nick"], "taken", now, r["chosen_at"])
                        continue
                    owners.add(key)
                    keep.append((r["user_id"], r["nick"], key, r["chosen_at"]))
                c.execute("DELETE FROM rating_nicks")
                c.executemany("INSERT INTO rating_nicks VALUES (?,?,?,?)", keep)
                counts["kept"] = len(keep)
                return counts
        return await asyncio.to_thread(_do)

    async def remove_rating_nick(self, uid: int | None = None, key: str | None = None,
                                 reason: str = "admin") -> tuple[int, str] | None:
        """1.5.2: an admin takes a nick back (/nick), found by the player's id or by its compared form.
        (user id, nick), or None when no player uses such a nick."""
        now = int(time.time())

        def _do():
            with self._lock, self._conn:
                c = self._conn
                where, arg = ("k.user_id=?", int(uid)) if uid is not None else ("k.nick_key=?", key)
                row = c.execute(f"SELECT k.user_id, k.nick, n.chosen_at FROM rating_nicks k JOIN rating_names n "
                                f"ON {self._NICK_JOIN} WHERE {where}", (arg,)).fetchone()
                if row is None:
                    return None
                self._drop_nick(c, row["user_id"], row["nick"], reason, now, row["chosen_at"])
                return int(row["user_id"]), row["nick"]
        return await asyncio.to_thread(_do)

    async def rating_nick_removed(self, uid: int) -> dict[str, Any] | None:
        raw = await self.get_setting(self.NICK_REMOVED + str(int(uid)))
        try:
            note = json.loads(raw) if raw else None
        except ValueError:
            return None
        if not (isinstance(note, dict) and note.get("reason") in ("rules", "taken", "admin")):
            return None
        # 1.5.3 (third audit, FC-07): a name chosen after the note ends it too, also one chosen in an older
        # build after a rollback (1.5.1 does not know the note and leaves it).
        rows = await self._q(f"SELECT n.chosen_at, n.variant, k.user_id AS nick_uid FROM rating_names n "
                             f"LEFT JOIN rating_nicks k ON {self._NICK_JOIN} WHERE n.user_id=?", (int(uid),))
        if rows and self._note_stale(note, rows[0]):
            return None
        return note

    @staticmethod
    def _note_stale(note: dict[str, Any], row: Any) -> bool:
        """The player has chosen a name since the nick was taken back (``row``: the player's rating_names row
        with ``nick_uid``, set while a typed nick is in use): another choice than the one the note names
        (1.5.3). A note of 1.5.2 has no «chosen»: taking the nick back left the player hidden with the old
        choice time, so «Имя И.», a typed nick or a choice made after the note ends it."""
        try:
            if "chosen" in note:
                return int(row["chosen_at"] or 0) != int(note["chosen"])
            return (row["variant"] != "hidden" or row["nick_uid"] is not None
                    or int(row["chosen_at"] or 0) > int(note.get("at") or 0))
        except (TypeError, ValueError, KeyError, IndexError):
            return False

    async def drop_stale_nick_notes(self) -> int:
        """1.5.3 (third audit, FC-07): at start, the notes about a nick taken back whose player has chosen a
        name since (in an older build, after a rollback) go. The number of notes removed."""
        prefix = self.NICK_REMOVED

        def _do() -> int:
            with self._lock, self._conn:
                c = self._conn
                rows = c.execute(f"SELECT s.key, s.value, n.chosen_at, n.variant, k.user_id AS nick_uid "
                                 f"FROM settings s JOIN rating_names n ON n.user_id = CAST(substr(s.key, ?) AS INTEGER) "
                                 f"LEFT JOIN rating_nicks k ON {self._NICK_JOIN} WHERE s.key LIKE ?",
                                 (len(prefix) + 1, prefix + "%")).fetchall()
                stale = []
                for r in rows:
                    try:
                        note = json.loads(r["value"])
                    except (TypeError, ValueError):
                        continue
                    if isinstance(note, dict) and self._note_stale(note, r):
                        stale.append((r["key"],))
                if stale:
                    c.executemany("DELETE FROM settings WHERE key=?", stale)
                return len(stale)
        return await asyncio.to_thread(_do)

    # ------------------------------------------------- medals (1.5.1, bot/medals.py)
    async def medal_rows(self, major: str) -> dict[int, tuple[set[str], int | None, int]]:
        """Every player's done tasks, design and seen level of a Major."""
        def work():
            with self._lock:
                tasks: dict[int, set[str]] = {}
                for uid, task in self._conn.execute("SELECT user_id, task FROM medal_tasks WHERE major=?", (major,)):
                    tasks.setdefault(uid, set()).add(task)
                designs = {r[0]: (r[1], r[2]) for r in self._conn.execute(
                    "SELECT user_id, design, seen_level FROM medal_design WHERE major=?", (major,))}
            return {uid: (done, *designs.get(uid, (None, 0))) for uid, done in tasks.items()}
        return await asyncio.to_thread(work)

    MEDAL_WRITE_CHUNK = 1000

    async def medal_record(self, major: str, found: dict[int, set[str]], at: int,
                           seen_level: int | None = None) -> dict[int, Any]:
        """Adds the done tasks of players (existing rows stay as they are) and draws the design of each
        player's first medal of the Major. Returns uid -> Medal of those players.

        1.5.2 (second audit, FB-03): in transactions of MEDAL_WRITE_CHUNK players each, the database free
        for other requests between them (the first, retroactive computation of 50 000 players kept it for
        seconds in one transaction, and the Mini App waited). Rows are only ever added, so a pass cut short
        is completed by the next one."""
        from .medals import TASK_IDS, Medal, draw_design
        now = int(time.time())

        def work(ids: list[int]):
            with self._lock, self._conn:
                c = self._conn
                c.executemany("INSERT OR IGNORE INTO medal_tasks VALUES (?,?,?,?)",
                              [(major, u, t, at) for u in ids for t in sorted(found[u]) if t in TASK_IDS])
                result: dict[int, Any] = {}
                for i in range(0, len(ids), 500):
                    chunk = ids[i:i+500]
                    marks = ",".join("?" for _ in chunk)
                    have = {r[0]: (r[1], r[2]) for r in c.execute(
                        f"SELECT user_id, design, seen_level FROM medal_design WHERE major=? AND user_id IN ({marks})",
                        (major, *chunk))}
                    tasks: dict[int, set[str]] = {}
                    for uid, task in c.execute(f"SELECT user_id, task FROM medal_tasks WHERE major=? AND user_id IN ({marks})",
                                               (major, *chunk)):
                        tasks.setdefault(uid, set()).add(task)
                    new = [(major, u, draw_design(), now, seen_level or 0) for u in chunk if u not in have and tasks.get(u)]
                    c.executemany("INSERT OR IGNORE INTO medal_design VALUES (?,?,?,?,?)", new)
                    for row in new:
                        have[row[1]] = (row[2], row[4])
                    for u in chunk:
                        if tasks.get(u):
                            design, seen = have.get(u, (None, 0))
                            result[u] = Medal(frozenset(tasks[u]), design, seen)
                return result

        found = {int(u): done for u, done in found.items()}
        ids = sorted(found)
        result: dict[int, Any] = {}
        for i in range(0, len(ids), self.MEDAL_WRITE_CHUNK):
            result.update(await asyncio.to_thread(work, ids[i:i+self.MEDAL_WRITE_CHUNK]))
        return result

    async def medal_done_at(self, major: str, uid: int) -> dict[str, int | None]:
        """task -> when it was recorded (None: by the retroactive computation)."""
        rows = await self._q("SELECT task, done_at FROM medal_tasks WHERE major=? AND user_id=?", (major, int(uid)))
        return {r["task"]: (r["done_at"] or None) for r in rows}

    async def medal_designs(self, major: str, uids: Iterable[int]) -> dict[int, int]:
        ids = sorted({int(u) for u in uids})
        result: dict[int, int] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i+500]
            marks = ",".join("?" for _ in chunk)
            for r in await self._q(f"SELECT user_id, design FROM medal_design WHERE major=? AND user_id IN ({marks})",
                                   [major, *chunk]):
                result[r["user_id"]] = r["design"]
        return result

    _MEDAL_NOW = ("SELECT (SELECT COUNT(*) FROM medal_tasks WHERE major=? AND user_id=?), d.design, d.seen_level "
                  "FROM (SELECT 1) LEFT JOIN medal_design d ON d.major=? AND d.user_id=?")
    _MEDAL_PAST = """SELECT a.major, a.name, a.end_at, d.design,
                (SELECT COUNT(*) FROM medal_tasks t WHERE t.major=a.major AND t.user_id=?) AS done
                FROM archive_majors a LEFT JOIN medal_design d ON d.major=a.major AND d.user_id=?
                WHERE a.major<>? ORDER BY coalesce(a.end_at, a.archived_at) DESC, a.major"""

    @staticmethod
    def _medal_past(rows) -> list[dict[str, Any]]:
        from .medals import level_of
        return [{"major": r[0], "name": r[1], "end": r[2], "level": level_of(r[4]), "done": r[4], "design": r[3]}
                for r in rows if r[4]]

    async def medal_past(self, uid: int, current: str) -> list[dict[str, Any]]:
        """The player's medals of archived Majors other than ``current``, newest first."""
        return self._medal_past(await self._q(self._MEDAL_PAST, (int(uid), int(uid), current)))

    async def medal_seen(self, major: str, uid: int, index: int) -> None:
        await self._w("UPDATE medal_design SET seen_level=max(seen_level, ?) WHERE major=? AND user_id=?",
                      (int(index), major, int(uid)))

    async def late_stages(self, major: str, uid: int) -> set[str]:
        """The stages where the player has only a late forecast (no on-time version kept)."""
        rows = await self._q("SELECT stage FROM pick_late WHERE major=? AND user_id=? AND ontime_data IS NULL",
                             (major, int(uid)))
        return {r["stage"] for r in rows}

    async def get_member_checks(self, chat_id: int) -> dict:
        return {r["user_id"]: (r["checked_at"],bool(r["is_member"])) for r in await self._q(
            "SELECT user_id,checked_at,is_member FROM member_checks WHERE chat_id=?", (chat_id,))}

    def _pick_user_ids(self, major: str, stage: str | None) -> PickUsers:
        sql = "SELECT DISTINCT user_id FROM picks WHERE major=?" + (" AND stage=?" if stage else "") + " ORDER BY user_id"
        with self._lock:
            return PickUsers(r[0] for r in self._conn.execute(sql, (major, stage) if stage else (major,)))

    async def get_pick_user_ids(self, major: str, stage: str | None = None) -> PickUsers:
        """Players with a forecast in the Major (or one stage), read-only, ids in ascending order.
        1.4.0 fix 4: reused until a forecast row is added or removed; with 50 000 players the
        query costs ~15 ms of CPU and group views asked it on every open."""
        key = (major, stage or None)
        epoch = self.pick_rows_epoch
        hit = self._pick_users.get(key)
        if hit is not None and hit[0] == epoch:
            return hit[1]
        ids = await asyncio.to_thread(self._pick_user_ids, major, stage or None)
        if self.pick_rows_epoch == epoch:   # no row added or removed meanwhile
            self._pick_users.pop(key, None)
            while len(self._pick_users) >= 6:   # current Major and its stages; old Majors fall out
                self._pick_users.pop(next(iter(self._pick_users)))
            self._pick_users[key] = (epoch, ids)
        return ids

    async def count_ontime_players(self, major: str, stage: str, member_ids: Iterable[int]) -> int:
        """Release v1.0 (BUG-118): how many of ``member_ids`` have a forecast for the stage that
        counts (``_COMPETITIVE``: an on-time forecast, also when a late version followed it). The
        group note about a new forecast counted every player with a row in ``picks``, so a player
        with only a late forecast (a manual reopening after the deadline) was counted as well."""
        ids = sorted({int(u) for u in member_ids})
        total = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" for _ in chunk)
            sql = ("SELECT count(*) FROM picks p LEFT JOIN pick_late l "
                   "ON l.major=p.major AND l.stage=p.stage AND l.user_id=p.user_id "
                   f"WHERE p.major=? AND p.stage=? AND p.user_id IN ({marks}) "
                   "AND (l.user_id IS NULL OR l.ontime_data IS NOT NULL)")
            total += (await self._q(sql, [major, stage, *chunk]))[0][0]
        return total

    # --------------------------------------------------------- announcements
    async def claim_announcement(self, major: str, stage: str, kind: str) -> bool:
        """Атомарно отмечает объявление как отправленное. True — если ещё не было."""
        count = await self._w(
            "INSERT OR IGNORE INTO announcements (major, stage, kind, sent_at) VALUES (?, ?, ?, ?)",
            (major, stage, kind, int(time.time())),
        )
        return count > 0

    async def has_announcements(self, major: str) -> bool:
        rows = await self._q("SELECT 1 FROM announcements WHERE major=? LIMIT 1", (major,))
        return bool(rows)

    # -------------------------------------------------------------- settings
    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        rows = await self._q("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    async def set_setting(self, key: str, value: str) -> None:
        await self._w(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE settings.value IS NOT excluded.value",
            (key, value),
        )

    async def delete_setting(self, key: str) -> None:
        await self._w("DELETE FROM settings WHERE key=?", (key,))

    async def get_settings_prefix(self, prefix: str) -> dict[str, str]:
        """Settings whose key starts with ``prefix`` (exactly: see storage.prefix_range)."""
        rows = await self._q("SELECT key, value FROM settings WHERE key>=? AND key<?", prefix_range(prefix))
        return {r["key"]: r["value"] for r in rows}

    async def delete_settings_prefix(self, prefix: str) -> int:
        return await self._w("DELETE FROM settings WHERE key>=? AND key<?", prefix_range(prefix))

    # --------------------------------------------- сообщения бота в группах
    def _track_group_msg(self, chat_id: int, message_id: int, kind: str, topic: int | None, now: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO group_msgs (chat_id, message_id, kind, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id, message_id) DO UPDATE SET kind=excluded.kind""",
                (chat_id, message_id, kind, now))
            if topic is not None:
                self._conn.execute("INSERT OR REPLACE INTO group_msg_topics (chat_id, message_id, topic) VALUES (?, ?, ?)",
                                   (chat_id, message_id, topic))

    async def track_group_msg(self, chat_id: int, message_id: int, kind: str, topic: int | None = None) -> None:
        """Release v1.0 (BUG-72): with the forum topic of the message (None: General topic or an
        ordinary group), in the same transaction (table group_msg_topics)."""
        await asyncio.to_thread(self._track_group_msg, chat_id, message_id, kind,
                                None if topic is None else int(topic), int(time.time()))

    async def get_group_msgs(self, chat_id: int) -> list[dict[str, Any]]:
        """Tracked messages of a group; Release v1.0 (BUG-72): with ``topic`` (None outside topics)."""
        rows = await self._q(
            """SELECT g.message_id, g.kind, g.created_at, t.topic FROM group_msgs g
               LEFT JOIN group_msg_topics t ON t.chat_id=g.chat_id AND t.message_id=g.message_id
               WHERE g.chat_id=? ORDER BY g.message_id""", (chat_id,)
        )
        return [dict(r) for r in rows]

    def _forget_group_msgs(self, chat_id: int, chunk: list[int]) -> None:
        marks = ",".join("?" * len(chunk))
        with self._lock, self._conn:
            self._conn.execute(f"DELETE FROM group_msgs WHERE chat_id=? AND message_id IN ({marks})", [chat_id, *chunk])
            self._conn.execute(f"DELETE FROM group_msg_topics WHERE chat_id=? AND message_id IN ({marks})", [chat_id, *chunk])

    async def forget_group_msgs(self, chat_id: int, message_ids: Iterable[int]) -> None:
        ids = list(message_ids)
        for i in range(0, len(ids), 500):
            await asyncio.to_thread(self._forget_group_msgs, chat_id, ids[i:i + 500])

    def _clear_group_msgs(self, chat_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM group_msgs WHERE chat_id=?", (chat_id,))
            self._conn.execute("DELETE FROM group_msg_topics WHERE chat_id=?", (chat_id,))

    async def clear_group_msgs(self, chat_id: int) -> None:
        await asyncio.to_thread(self._clear_group_msgs, chat_id)

    async def save_pick_share(self, view: str, inline: str, owner: int, major: str, data: dict,
                              expires: int, inline_expires: int, revision: int) -> bool:
        # Bounded, atomic admission. Never delete existing valid snapshots to make room.
        def write():
            with self._lock, self._conn:
                c = self._conn
                now = int(time.time())
                row = c.execute("SELECT generation FROM pick_revisions WHERE major=? AND stage=? AND user_id=?",
                                (major,data["stage_key"],owner)).fetchone()
                if not row or row[0]!=revision:
                    return False
                if c.execute("SELECT count(*) FROM pick_shares WHERE expires>?", (now,)).fetchone()[0] >= 10000:
                    return False
                if c.execute("SELECT count(*) FROM pick_shares WHERE owner=? AND expires>?", (owner,now)).fetchone()[0] >= 100:
                    return False
                # Raw inline token is not retained. View token is needed to build the link for inline.
                c.execute("INSERT INTO pick_shares VALUES (?,?,?,?,?,?,?)",
                          (hashlib.sha256(view.encode()).hexdigest(), hashlib.sha256(inline.encode()).hexdigest(),
                           owner, major, json.dumps({**data, "_view": view, "_revision": revision}, ensure_ascii=False), expires, inline_expires))
                return True
        return await asyncio.to_thread(write)

    async def get_pick_share(self, token: str, *, inline: bool = False, allow_expired_inline: bool = False) -> dict | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        column = "inline_hash" if inline else "token_hash"
        extra = " AND inline_expires>?" if inline and not allow_expired_inline else ""
        now = int(time.time())
        rows = await self._q(f"SELECT owner,major,data FROM pick_shares WHERE {column}=? AND expires>?"+extra,
                             (digest, now, now) if extra else (digest, now))
        if not rows: return None
        return {**dict(rows[0]), "data": json.loads(rows[0]["data"])}

    async def revoke_pick_share(self, inline: str, owner: int) -> bool:
        return bool(await self._w("DELETE FROM pick_shares WHERE inline_hash=? AND owner=?",
                                  (hashlib.sha256(inline.encode()).hexdigest(),owner)))

    async def prune_expired(self) -> None:
        now=int(time.time())
        await self._w("DELETE FROM pick_shares WHERE rowid IN (SELECT rowid FROM pick_shares WHERE expires<=? LIMIT 1000)", (now,))
        await self._w("DELETE FROM member_checks WHERE rowid IN (SELECT rowid FROM member_checks WHERE checked_at<? LIMIT 1000)",(now-7*86400,))
        # Release v1.0 (BUG-103): records of result messages go too, once Telegram no longer lets the bot
        # delete the message itself (48 h); before, they were kept forever (a row per result per chat).
        await self._w("DELETE FROM group_msgs WHERE rowid IN (SELECT rowid FROM group_msgs WHERE created_at<? "
                      "OR (kind='result' AND created_at<?) LIMIT 1000)", (now-7*86400, now-48*3600))
        # Release v1.0 (BUG-72): topics of group messages no longer tracked (left by the line above, or
        # by an older version that does not know the table).
        await self._w("""DELETE FROM group_msg_topics WHERE rowid IN (SELECT t.rowid FROM group_msg_topics t
                         WHERE NOT EXISTS (SELECT 1 FROM group_msgs g WHERE g.chat_id=t.chat_id AND g.message_id=t.message_id)
                         LIMIT 1000)""")

    # --------------------------------------------------------- steam links
    @staticmethod
    def _steam_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        if "code_encrypted" in data:
            # 1.5.1 (FA-11, Xel's A06): the mark of this link (steam_link_mark); «Отвязать Steam» of the
            # Mini App sends it back, and only the link the screen showed is removed.
            data["mark"] = Database.steam_link_mark(data["code_encrypted"])
        data.pop("code_encrypted", None)
        for name in _STEAM_JSON_FIELDS:
            raw = data.get(name)
            try:
                data[name] = json.loads(raw) if raw else None
            except ValueError:
                data[name] = None
        data["autosync"] = bool(data.get("autosync"))
        return data

    _STEAM_LINK = ("SELECT major,user_id,steamid,persona,autosync,items,pending,linked_at,last_sync,last_report,"
                   "code_encrypted FROM steam_links WHERE major=? AND user_id=?")
    # v1.4.0: a Steam code works for one Major only; the SteamID of the newest earlier link fills
    # the profile field. 1.4.1: answered from the index steam_links_user (release_schema); without
    # it this statement read every Steam link of every Major on each open of an unlinked player.
    _STEAM_EARLIER = "SELECT steamid FROM steam_links WHERE user_id=? AND major!=? ORDER BY linked_at DESC LIMIT 1"

    async def get_steam_link(self, major: str, user_id: int) -> dict[str, Any] | None:
        rows = await self._q(self._STEAM_LINK, (major, user_id))
        return self._steam_row(rows[0]) if rows else None

    def _steam_rows(self, c: sqlite3.Connection, major: str, uid: int, queue: bool) -> dict[str, Any]:
        """What the Mini App shows about the player's Steam link (steam.SteamSync.state_of), read
        inside the caller's lock: the link, else the SteamID of an earlier Major's link; with the
        queue also the latest job of each stage and the imports that still match the forecast."""
        link = c.execute(self._STEAM_LINK, (major, uid)).fetchone()
        if link is None:
            earlier = c.execute(self._STEAM_EARLIER, (uid, major)).fetchone()
            return {"link": None, "earlier": earlier[0] if earlier else None, "jobs": None, "imports": None}
        jobs = imports = None
        if queue:
            from .queue_store import LATEST
            jobs = c.execute(LATEST, (major, uid, major, uid)).fetchall()
            imports = c.execute(self._PICK_IMPORTS, (major, uid)).fetchall()
        return {"link": link, "earlier": None, "jobs": jobs, "imports": imports}

    def _steam_decoded(self, rows: dict[str, Any]) -> dict[str, Any]:
        from .queue_store import latest_of
        return {"link": self._steam_row(rows["link"]) if rows["link"] is not None else None,
                "earlier": rows["earlier"],
                "jobs": latest_of(rows["jobs"]) if rows["jobs"] is not None else None,
                "imports": self._imports(rows["imports"]) if rows["imports"] is not None else None}

    async def steam_state(self, major: str, uid: int, queue: bool) -> dict[str, Any]:
        """1.4.1: the player's Steam rows in one round trip: {"link", "earlier", "jobs", "imports"}."""
        def work():
            with self._lock:
                with self._conn:
                    rows = self._steam_rows(self._conn, major, uid, queue)
            return self._steam_decoded(rows)
        return await asyncio.to_thread(work)

    async def get_steam_links(self, major: str, pending_only: bool = False) -> list[dict[str, Any]]:
        rows = await self._q("SELECT major,user_id,steamid,persona,autosync,pending,linked_at,last_sync FROM steam_links WHERE major=?" + (" AND pending IS NOT NULL" if pending_only else "") + " ORDER BY linked_at", (major,))
        return [self._steam_row(r) for r in rows]

    async def steam_code(self, major: str, user_id: int) -> str:
        rows = await self._q("SELECT code_encrypted FROM steam_links WHERE major=? AND user_id=?", (major,user_id))
        if not rows: raise StorageError("Steam не привязан")
        return decrypt(self._cipher, rows[0][0])

    @staticmethod
    def _forget_link(c: sqlite3.Connection, major: str, user_id: int, why: str) -> None:
        """Release v1.0: what belongs to the player's previous Steam link of the Major goes with it, in the
        transaction that replaces or removes the link. «What the bot left in the game» (steam_queue.left_key;
        1.4.0 fix 11 removed it before the write, so a job finishing in between put it back) and the right
        of an old push refused with HTTP 409 before 1.4.0 fix 9 to wait again at start (BUG-97: queue_store
        .recover revived it for the new link; its code changes to ``why``)."""
        c.execute("DELETE FROM settings WHERE key>=? AND key<?", prefix_range(f"steam:left:{major}:{user_id}:"))
        c.execute("""UPDATE steam_jobs SET last_error_code=?, updated_at=? WHERE major_key=? AND user_id=?
                     AND status='failed' AND last_error_code='409'""", (why, time.time(), major, user_id))

    _ANY_LINK = object()        # save_steam_link: no check of the link generation

    async def steam_link_generation(self, major: str, user_id: int) -> str | None:
        """Release v1.0 (BUG-76): what tells the player's link from any later one, None without a link:
        its code token (every save encrypts anew, a Fernet token never repeats). SteamSync.link reads it
        before it asks Steam and saves only while it is the same (save_steam_link ``generation``)."""
        rows = await self._q("SELECT code_encrypted FROM steam_links WHERE major=? AND user_id=?", (major, user_id))
        return rows[0][0] if rows else None

    @staticmethod
    def _epoch_key(major: str, user_id: int) -> str:
        return f"steam:epoch:{major}:{int(user_id)}"

    async def steam_link_epoch(self, major: str, user_id: int) -> int:
        """1.5.1 (FA-22, Xel's A24): how many times the player's link of the Major was saved or removed.
        The code token (steam_link_generation) cannot tell «no link» before a link and an unlink from
        «no link» after them: a link request started without a link restored its account after another
        link and an unlink of the player (ABA). The number only grows, so SteamSync.link saves only
        while it is the one the request started with."""
        rows = await self._q("SELECT value FROM settings WHERE key=?", (self._epoch_key(major, user_id),))
        return self._epoch_value(rows[0][0] if rows else None)

    @staticmethod
    def _epoch_value(raw: Any) -> int:
        try:
            return max(0, int(raw)) if raw is not None else 0
        except (TypeError, ValueError):
            return 0

    def _bump_epoch(self, c: sqlite3.Connection, major: str, user_id: int) -> None:
        key = self._epoch_key(major, user_id)
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                  (key, str(self._epoch_value(row[0] if row else None) + 1)))

    @staticmethod
    def steam_link_mark(generation: str | None) -> str:
        """Release v1.0 (BUG-130): a short mark of a link generation (steam_link_generation) that fits a button
        of the chat menu: «🔌 Отвязать» removes only the link its menu was made for. «-» = no link."""
        return hashlib.sha256(generation.encode()).hexdigest()[:12] if generation else "-"

    async def save_steam_link(self, major: str, user_id: int, steamid: str, code: str,
                              persona: str | None, items: dict[str, Any] | None, *,
                              generation: Any = _ANY_LINK, epoch: int | None = None) -> str:
        """A new link, or another account or code for the player (a relink). Release v1.0 (BUG-58): the
        last check and its report of the previous account go (last_sync, last_report): the profile said
        «синхронизирован» about the old account. See also _forget_link.

        Returns "saved", or what refused the save, writing nothing: "changed" when ``generation`` (see
        steam_link_generation) is not the player's link any more (BUG-76: an unlink or another link won
        meanwhile), "taken" when another player of the Major has linked this SteamID (BUG-109: one Steam
        account is one player of the bot)."""
        token = encrypt(self._cipher, code)

        def work() -> str:
            with self._lock, self._conn:
                c = self._conn
                if generation is not self._ANY_LINK:
                    row = c.execute("SELECT code_encrypted FROM steam_links WHERE major=? AND user_id=?",
                                    (major, user_id)).fetchone()
                    if (row[0] if row else None) != generation:
                        return "changed"
                if epoch is not None:                    # 1.5.1 (FA-22): no link, a link, no link again
                    row = c.execute("SELECT value FROM settings WHERE key=?", (self._epoch_key(major, user_id),)).fetchone()
                    if self._epoch_value(row[0] if row else None) != epoch:
                        return "changed"
                if c.execute("SELECT 1 FROM steam_links WHERE major=? AND steamid=? AND user_id!=? LIMIT 1",
                             (major, steamid, user_id)).fetchone():
                    return "taken"
                c.execute(
                    """INSERT INTO steam_links (major, user_id, steamid, code_encrypted, persona, autosync, items, pending,
                                                linked_at, last_sync, last_report)
                       VALUES (?, ?, ?, ?, ?, 1, ?, NULL, ?, NULL, NULL)
                       ON CONFLICT(major, user_id) DO UPDATE SET
                         steamid=excluded.steamid, code_encrypted=excluded.code_encrypted, persona=excluded.persona,
                         items=excluded.items, pending=NULL, linked_at=excluded.linked_at,
                         last_sync=NULL, last_report=NULL""",
                    (major, user_id, steamid, token, persona, json.dumps(items or {}), int(time.time())),
                )
                self._forget_link(c, major, user_id, "relink")
                self._bump_epoch(c, major, user_id)                  # 1.5.1 (FA-22)
                return "saved"
        return await asyncio.to_thread(work)

    async def update_steam_link(self, major: str, user_id: int, *, job: dict[str, Any] | None = None,
                                **fields: Any) -> int:
        """``job``: written by a queue job, only while its worker holds the claim (Release v1.0, BUG-34: a job
        of a link the player replaced or removed meanwhile, which the triggers cancelled, writes nothing
        into the new link; BUG-30: nor does a worker whose lease ran out). Returns the number of links
        changed (1.5.1, FA-20: 0 without a link). 1.5.1 (FA-23, Xel's #143): autosync turned off keeps the
        player's own «Взять из игры» that was merged into the bot's import (queue_store.explicit): it
        becomes the player's job in the same transaction, before the trigger steam_jobs_auto_off cancels
        the bot's automatic jobs."""
        allowed = {"persona", "autosync", "items", "pending", "last_sync", "last_report", "code"}
        sets, params = [], []
        for name, value in fields.items():
            if name not in allowed:
                raise ValueError(name)
            if name in _STEAM_JSON_FIELDS:
                value = json.dumps(value, ensure_ascii=False) if value is not None else None
            elif name == "autosync":
                value = 1 if value else 0
            if name == "code":
                name, value = "code_encrypted", encrypt(self._cipher, value)
            sets.append(f"{name}=?")
            params.append(value)
        if not sets:
            return
        if job is not None:
            from .queue_store import LEASE, lease
            return await self._w(f"UPDATE steam_links SET {', '.join(sets)} WHERE major=? AND user_id=? AND EXISTS ({LEASE})",
                                 [*params, major, user_id, *lease(job)])
        if "autosync" in fields and not fields["autosync"]:
            from .queue_store import MANUAL_PRIORITY

            def work() -> int:
                with self._lock, self._conn:
                    self._conn.execute(
                        """UPDATE steam_jobs SET automatic=0 WHERE major_key=? AND user_id=? AND operation='pull'
                           AND automatic=1 AND priority>=? AND status IN ('queued','running','retry_wait')""",
                        (major, user_id, MANUAL_PRIORITY))
                    return self._conn.execute(f"UPDATE steam_links SET {', '.join(sets)} WHERE major=? AND user_id=?",
                                              [*params, major, user_id]).rowcount
            return await asyncio.to_thread(work)
        return await self._w(f"UPDATE steam_links SET {', '.join(sets)} WHERE major=? AND user_id=?",
                             [*params, major, user_id])

    async def delete_steam_link(self, major: str, user_id: int, *, mark: str | None = None) -> bool:
        """Removes the player's link; False when nothing was removed. ``mark`` (steam_link_mark): only the
        link a menu button was made for, checked in the transaction of the delete (Release v1.0, BUG-130:
        an old «🔌 Отвязать» removed the account linked after its menu)."""
        def work() -> bool:
            with self._lock, self._conn:
                c = self._conn
                if mark is not None:
                    row = c.execute("SELECT code_encrypted FROM steam_links WHERE major=? AND user_id=?",
                                    (major, user_id)).fetchone()
                    if self.steam_link_mark(row[0] if row else None) != mark:
                        return False
                gone = c.execute("DELETE FROM steam_links WHERE major=? AND user_id=?", (major, user_id)).rowcount
                self._forget_link(c, major, user_id, "unlink")       # Release v1.0 (BUG-97)
                if gone:
                    self._bump_epoch(c, major, user_id)              # 1.5.1 (FA-22)
                return gone > 0
        return await asyncio.to_thread(work)

    # ------------------------------ stage notifications in the private chat (1.4.0 fix 10)
    _NOTIFY = "SELECT enabled, reason, changed_at FROM notify_subs WHERE user_id=?"

    @staticmethod
    def _notify(row) -> dict[str, Any]:
        if row is None:
            return {"on": False, "reason": None, "changed_at": None}
        on = bool(row["enabled"])
        return {"on": on, "reason": None if on else row["reason"], "changed_at": row["changed_at"]}

    async def get_notify(self, uid: int) -> dict[str, Any]:
        """The player's own choice: {"on", "reason" (why it is off: None, «user», «blocked»), "changed_at"}."""
        rows = await self._q(self._NOTIFY, (int(uid),))
        return self._notify(rows[0] if rows else None)

    def _set_notify(self, uid: int, on: bool, reason: str, now: int,
                    if_generation: int | None = None) -> tuple[bool, int]:
        with self._lock:
            generation = self._notify_generations.get(uid, 0)
            if if_generation is not None and generation != if_generation:
                return False, generation            # Release v1.0 (BUG-74): the choice changed meanwhile
            with self._conn:
                row = self._conn.execute("SELECT enabled FROM notify_subs WHERE user_id=?", (uid,)).fetchone()
                self._conn.execute("""INSERT INTO notify_subs VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                    enabled=excluded.enabled, changed_at=excluded.changed_at, reason=excluded.reason""",
                                   (uid, 1 if on else 0, now, None if on else reason))
                if not on:   # nothing queued is sent to a player who turned notifications off
                    self._conn.execute("DELETE FROM notify_outbox WHERE user_id=?", (uid,))
            self._notify_generations[uid] = generation + 1
            return bool(row and row[0]) != on, generation + 1

    async def set_notify(self, uid: int, on: bool, reason: str = "user", *,
                         if_generation: int | None = None) -> bool:
        """Saves the choice; True when it changed (off → on or on → off).

        ``if_generation`` (Release v1.0, BUG-74): write only while the choice is still the one of
        that generation (``switch_notify`` / ``notify_generation``). A late «blocked» answer to an
        old confirmation or message then never turns off a choice the player made after it."""
        if reason not in ("user", "blocked"):
            raise ValueError(reason)
        changed, _ = await asyncio.to_thread(self._set_notify, int(uid), bool(on), reason, int(time.time()),
                                             if_generation)
        return changed

    async def switch_notify(self, uid: int, on: bool, reason: str = "user") -> tuple[bool, int]:
        """``set_notify`` that also returns the generation of the choice it wrote (Release v1.0, BUG-74)."""
        if reason not in ("user", "blocked"):
            raise ValueError(reason)
        return await asyncio.to_thread(self._set_notify, int(uid), bool(on), reason, int(time.time()))

    def notify_generation(self, uid: int) -> int:
        """Release v1.0 (BUG-74): how many times this process changed the player's choice. Every
        change (on, off, blocked) counts; seconds are too coarse for ``changed_at`` to tell two
        changes in the same second apart. Only for answers that arrive while this process runs.
        Read without the database lock (one dict read): the event loop never waits for a query."""
        return self._notify_generations.get(int(uid), 0)

    async def notify_counts(self) -> dict[str, int]:
        row = (await self._q("SELECT (SELECT count(*) FROM notify_subs WHERE enabled=1), "
                             "(SELECT count(*) FROM notify_subs WHERE enabled=0 AND reason='blocked'), "
                             "(SELECT count(*) FROM notify_outbox) + (SELECT count(*) FROM notify_sending)"))[0]
        return {"subscribers": row[0], "blocked": row[1], "queue": row[2]}

    async def enqueue_notify(self, major: str, stage: str, kind: str, picks: bool | None) -> int:
        """Queues one notification for every subscribed player in one statement. picks: True —
        only players with a forecast for the stage, False — only players without one, None —
        everyone. A queued row is never doubled (key: Major, stage, kind, player)."""
        now = int(time.time())
        sql = ("INSERT OR IGNORE INTO notify_outbox (major, stage, kind, user_id, created_at, due_at, attempts) "
               "SELECT ?, ?, ?, s.user_id, ?, ?, 0 FROM notify_subs s WHERE s.enabled=1")
        params: list[Any] = [major, stage, kind, now, now]
        if picks is not None:
            sql += (" AND " + ("" if picks else "NOT ") +
                    "EXISTS (SELECT 1 FROM picks p WHERE p.major=? AND p.stage=? AND p.user_id=s.user_id)")
            params += [major, stage]
        return await self._w(sql, params)

    # 1.4.1 (NOT-01): the event and the promise of its private notifications are registered together.
    def _claim_event(self, major: str, stage: str, kind: str, now: int, private: bool = True,
                     groups: bool = False, fallback: str | None = None) -> bool:
        with self._lock:
            with self._conn:
                c = self._conn
                if c.execute("INSERT OR IGNORE INTO announcements (major, stage, kind, sent_at) VALUES (?, ?, ?, ?)",
                             (major, stage, kind, now)).rowcount != 1:
                    return False
                if private:
                    c.execute("INSERT OR IGNORE INTO notify_events (major, stage, kind, created_at) VALUES (?, ?, ?, ?)",
                              (major, stage, kind, now))
                if groups:
                    # Release v1.0 (BUG-11): one row per active chat for the group sender.
                    c.execute("INSERT OR IGNORE INTO group_outbox (major, stage, kind, chat_id, created_at, due_at, "
                              "attempts, part, fallback) SELECT ?, ?, ?, chat_id, ?, ?, 0, 0, ? FROM chats WHERE active=1",
                              (major, stage, kind, now, now, fallback))
                return True

    async def claim_event(self, major: str, stage: str, kind: str, *, private: bool = True, groups: bool = False,
                          fallback: str | None = None) -> bool:
        """Claims a stage event (as ``claim_announcement``) and records, in the same transaction,
        that its private notifications are still to be queued (``notify_events``) and, Release v1.0
        (BUG-11), the announcement of every active group chat (``group_outbox``, ``groups``;
        ``fallback``: what a chat gets instead if this one never reaches it). True when the event
        was not claimed before; on an SQLite error nothing is written and the event is claimed at
        the next look."""
        return await asyncio.to_thread(self._claim_event, major, stage, kind, int(time.time()), bool(private),
                                       bool(groups), fallback)

    # ------------------------------------------------------ group outbox (Release v1.0, BUG-11)
    _GROUP_KEY = "major=? AND stage=? AND kind=? AND chat_id=?"

    @staticmethod
    def _group_key(row: dict[str, Any]) -> tuple[str, str, str, int]:
        return row["major"], row["stage"], row["kind"], int(row["chat_id"])

    async def due_groups(self, now: int, limit: int) -> list[dict[str, Any]]:
        rows = await self._q("SELECT major, stage, kind, chat_id, created_at, due_at, attempts, part, fallback "
                             "FROM group_outbox WHERE due_at<=? ORDER BY due_at, created_at, chat_id LIMIT ?",
                             (int(now), int(limit)))
        return [dict(r) for r in rows]

    async def next_group_at(self) -> int | None:
        rows = await self._q("SELECT min(due_at) FROM group_outbox")
        return int(rows[0][0]) if rows and rows[0][0] is not None else None

    async def group_queue(self) -> int:
        rows = await self._q("SELECT count(*) FROM group_outbox")
        return int(rows[0][0]) if rows else 0

    async def take_group(self, row: dict[str, Any], lease_until: int) -> bool:
        """Counts the attempt before the send and keeps the row due again at ``lease_until`` in case
        the bot stops during the send. False when the row changed or went meanwhile."""
        return await self._w("UPDATE group_outbox SET attempts=attempts+1, due_at=? WHERE " + self._GROUP_KEY +
                             " AND attempts=?", (int(lease_until), *self._group_key(row), int(row["attempts"]))) == 1

    async def retry_group(self, row: dict[str, Any], due_at: int, part: int) -> None:
        await self._w("UPDATE group_outbox SET due_at=?, part=? WHERE " + self._GROUP_KEY,
                      (int(due_at), int(part), *self._group_key(row)))

    async def release_group(self, row: dict[str, Any], due_at: int, part: int) -> None:
        """A flood limit: the row goes back with the attempts it had before this send."""
        await self._w("UPDATE group_outbox SET attempts=?, due_at=?, part=? WHERE " + self._GROUP_KEY,
                      (int(row["attempts"]), int(due_at), int(part), *self._group_key(row)))

    async def done_group(self, row: dict[str, Any]) -> None:
        await self._w("DELETE FROM group_outbox WHERE " + self._GROUP_KEY, self._group_key(row))

    async def fallback_group(self, row: dict[str, Any], kind: str, now: int) -> None:
        await self._w("INSERT OR IGNORE INTO group_outbox (major, stage, kind, chat_id, created_at, due_at, attempts, part, "
                      "fallback) VALUES (?, ?, ?, ?, ?, ?, 0, 0, NULL)",
                      (row["major"], row["stage"], kind, int(row["chat_id"]), int(now), int(now)))

    async def replace_group(self, row: dict[str, Any], kind: str | None, now: int) -> None:
        """1.5.1 (FA-16, Xel's A15): a row that will not be sent goes, and the announcement that stands for
        it (``kind``, BUG-107: the reminder for an opening that never reached the chat) is queued in the
        same transaction. Before, two writes: when the second failed, the chat lost both."""
        def work() -> None:
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM group_outbox WHERE " + self._GROUP_KEY, self._group_key(row))
                if kind:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO group_outbox (major, stage, kind, chat_id, created_at, due_at, attempts, "
                        "part, fallback) VALUES (?, ?, ?, ?, ?, ?, 0, 0, NULL)",
                        (row["major"], row["stage"], kind, int(row["chat_id"]), int(now), int(now)))
        await asyncio.to_thread(work)

    async def migrated_from(self, chat_id: int) -> list[int]:
        """1.5.1 (FA-08, Xel's #145 and A03): the groups that became this supergroup (``chat:migrated:``),
        earlier moves followed back too."""
        low, high = prefix_range(self.MIGRATED)
        found: list[int] = []
        todo = [int(chat_id)]
        while todo and len(found) < 8:
            target = todo.pop()
            rows = await self._q("SELECT key FROM settings WHERE key>=? AND key<? AND value=?", (low, high, str(target)))
            for row in rows:
                try:
                    old = int(row[0][len(self.MIGRATED):])
                except ValueError:
                    continue
                if old != int(chat_id) and old not in found:
                    found.append(old)
                    todo.append(old)
        return found

    async def has_group(self, row: dict[str, Any]) -> bool:
        return bool(await self._q("SELECT 1 FROM group_outbox WHERE " + self._GROUP_KEY, self._group_key(row)))

    async def migrated_to(self, chat_id: int) -> int | None:
        """The supergroup a group became (``chat:migrated:``, written by migrate_chat, BUG-78), a later
        move followed too; None when the chat never moved. A queued announcement keeps the chat it was
        queued for, and the group sender sends it to the chat this names (Release v1.0, BUG-11)."""
        current, seen = int(chat_id), set()
        while current not in seen and len(seen) < 4:
            seen.add(current)
            rows = await self._q("SELECT value FROM settings WHERE key=?", (f"{self.MIGRATED}{current}",))
            try:
                current = int(rows[0][0]) if rows else current
            except (TypeError, ValueError):
                break
        return None if current == int(chat_id) else current

    def _queue_event(self, major: str, stage: str, kind: str, picks: bool | None, now: int, skip: bool) -> int | None:
        with self._lock:
            with self._conn:
                c = self._conn
                row = c.execute("SELECT created_at FROM notify_events WHERE major=? AND stage=? AND kind=? "
                                "AND queued_at IS NULL", (major, stage, kind)).fetchone()
                if row is None:
                    return None
                count = 0
                if not skip:
                    sql = ("INSERT OR IGNORE INTO notify_outbox (major, stage, kind, user_id, created_at, due_at, attempts) "
                           "SELECT ?, ?, ?, s.user_id, ?, ?, 0 FROM notify_subs s WHERE s.enabled=1 AND s.changed_at<=?")
                    params: list[Any] = [major, stage, kind, row[0], now, row[0]]
                    if picks is not None:
                        sql += (" AND " + ("" if picks else "NOT ") +
                                "EXISTS (SELECT 1 FROM picks p WHERE p.major=? AND p.stage=? AND p.user_id=s.user_id)")
                        params += [major, stage]
                    count = c.execute(sql, params).rowcount
                c.execute("UPDATE notify_events SET queued_at=?, players=? WHERE major=? AND stage=? AND kind=?",
                          (now, count, major, stage, kind))
                return count

    async def queue_event(self, major: str, stage: str, kind: str, picks: bool | None, *, skip: bool = False) -> int | None:
        """Queues the private notifications of a claimed event for every player subscribed at the
        moment of the event (``picks`` as in ``enqueue_notify``) and marks the event queued, in one
        transaction: both or neither, so a repeat never queues a delivered notification again.
        Returns how many rows were queued; None when the event is not waiting (queued before, or
        claimed without private notifications). ``skip``: only mark it (the event is over)."""
        return await asyncio.to_thread(self._queue_event, major, stage, kind, picks, int(time.time()), bool(skip))

    async def pending_events(self) -> list[dict[str, Any]]:
        """Claimed events whose private notifications are not queued yet, oldest first."""
        rows = await self._q("SELECT major, stage, kind, created_at FROM notify_events WHERE queued_at IS NULL "
                             "ORDER BY created_at")
        return [dict(r) for r in rows]

    async def due_notify(self, now: int, limit: int) -> list[dict[str, Any]]:
        rows = await self._q("SELECT major, stage, kind, user_id, created_at, due_at, attempts FROM notify_outbox "
                             "WHERE due_at<=? ORDER BY due_at, created_at, user_id LIMIT ?", (int(now), int(limit)))
        return [dict(r) for r in rows]

    _NOTIFY_KEY = "major=? AND stage=? AND kind=? AND user_id=?"

    @staticmethod
    def _notify_key(row: dict[str, Any]) -> tuple[str, str, str, int]:
        return row["major"], row["stage"], row["kind"], int(row["user_id"])

    def _take_notify(self, row: dict[str, Any], remind: bool, now: int) -> bool:
        key = self._notify_key(row)
        with self._lock:
            with self._conn:
                c = self._conn
                sql = ("SELECT created_at, due_at, attempts FROM notify_outbox WHERE " + self._NOTIFY_KEY +
                       " AND attempts=? AND EXISTS (SELECT 1 FROM notify_subs s WHERE s.user_id=notify_outbox.user_id"
                       " AND s.enabled=1)")
                params: list[Any] = [*key, int(row["attempts"])]
                if remind:
                    sql += " AND NOT EXISTS (SELECT 1 FROM picks p WHERE p.major=? AND p.stage=? AND p.user_id=?)"
                    params += [key[0], key[1], key[3]]
                found = c.execute(sql, params).fetchone()
                if found is None:
                    return False
                c.execute("DELETE FROM notify_outbox WHERE " + self._NOTIFY_KEY, key)
                c.execute("INSERT OR REPLACE INTO notify_sending (major, stage, kind, user_id, created_at, due_at, "
                          "attempts, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                          (*key, found["created_at"], found["due_at"], found["attempts"] + 1, now))
                return True

    async def take_notify(self, row: dict[str, Any], *, remind: bool = False) -> bool:
        """Release v1.0 (BUG-07): takes one queued notification for a send, in one write made right
        before the message goes to Telegram: the row moves from ``notify_outbox`` to
        ``notify_sending`` with the attempt counted. True only while the row is still queued as it
        was read (turning the notifications off or a block drops it), the player is still subscribed
        and, for a reminder, still has no forecast for the stage (1.4.1 NOT-03). The outcome moves it
        out again: ``done_notify``, ``retry_notify``, ``release_notify``."""
        return await asyncio.to_thread(self._take_notify, row, bool(remind), int(time.time()))

    def _back_notify(self, row: dict[str, Any], attempts: int | None, due_at: int | None, count: bool) -> None:
        key = self._notify_key(row)
        with self._lock:
            with self._conn:
                c = self._conn
                taken = c.execute("SELECT created_at, due_at, attempts FROM notify_sending WHERE " + self._NOTIFY_KEY,
                                  key).fetchone()
                if taken is None:            # never taken (it could not even be prepared): it is still queued
                    c.execute("UPDATE notify_outbox SET due_at=?, attempts=attempts+? WHERE " + self._NOTIFY_KEY,
                              (int(due_at if due_at is not None else row["due_at"]), 1 if count else 0, *key))
                    return
                c.execute("DELETE FROM notify_sending WHERE " + self._NOTIFY_KEY, key)
                if c.execute("SELECT 1 FROM notify_subs WHERE user_id=? AND enabled=1", (key[3],)).fetchone() is None:
                    return                    # turned off while it was being sent: nothing goes back
                c.execute("INSERT OR IGNORE INTO notify_outbox (major, stage, kind, user_id, created_at, due_at, attempts) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (*key, taken["created_at"], int(due_at if due_at is not None else taken["due_at"]),
                           int(attempts if attempts is not None else taken["attempts"])))

    async def release_notify(self, row: dict[str, Any]) -> None:
        """Gives a taken notification back as it was read (Telegram's flood limit refused it before
        delivery: not an attempt)."""
        await asyncio.to_thread(self._back_notify, row, int(row["attempts"]), int(row["due_at"]), False)

    async def next_notify_at(self) -> int | None:
        return (await self._q("SELECT min(due_at) FROM notify_outbox"))[0][0]

    def _done_notify(self, row: dict[str, Any]) -> None:
        key = self._notify_key(row)
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM notify_outbox WHERE " + self._NOTIFY_KEY, key)
                self._conn.execute("DELETE FROM notify_sending WHERE " + self._NOTIFY_KEY, key)

    async def done_notify(self, row: dict[str, Any]) -> None:
        """The notification is over: delivered, no longer true, or dropped (queued or being sent)."""
        await asyncio.to_thread(self._done_notify, row)

    async def retry_notify(self, row: dict[str, Any], due_at: int, count: bool = True) -> None:
        """Schedules the next attempt. A taken row goes back to the queue with the attempt counted when
        it was taken (``take_notify``); a row that was never taken counts the attempt here when
        ``count`` (it could not be prepared)."""
        await asyncio.to_thread(self._back_notify, row, None, int(due_at), bool(count))

    async def sending_notify(self) -> list[dict[str, Any]]:
        """Release v1.0 (BUG-07, BUG-81): the notifications taken for a send whose outcome is not written."""
        rows = await self._q("SELECT major, stage, kind, user_id, created_at, due_at, attempts, started_at "
                             "FROM notify_sending ORDER BY started_at")
        return [dict(r) for r in rows]
