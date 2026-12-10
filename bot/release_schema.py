"""Additive, schema-2-compatible operational metadata and indexes. No photo bytes of people;
since 1.4.0 fix 3 the public team logos downloaded from HLTV (WebP, at most 128×128)."""
ADDITIONS = (
    """CREATE TABLE IF NOT EXISTS admin_audit (
        id TEXT PRIMARY KEY, actor INTEGER NOT NULL, op TEXT NOT NULL,
        target TEXT NOT NULL, old_value TEXT, new_value TEXT,
        at INTEGER NOT NULL, status TEXT NOT NULL, code TEXT NOT NULL, request_hash TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS admin_audit_at ON admin_audit(at DESC)",
    """CREATE TABLE IF NOT EXISTS share_media (
        cache_key TEXT PRIMARY KEY, bot_scope TEXT NOT NULL, owner INTEGER NOT NULL,
        file_id TEXT NOT NULL, created INTEGER NOT NULL, used INTEGER NOT NULL,
        expires INTEGER NOT NULL, bytes INTEGER NOT NULL, content_key TEXT NOT NULL, captured INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS share_media_content ON share_media(content_key,expires)",
    "CREATE INDEX IF NOT EXISTS share_media_expiry ON share_media(expires)",
    "CREATE INDEX IF NOT EXISTS share_media_used ON share_media(used)",
    """CREATE TABLE IF NOT EXISTS share_staging (
        bot_scope TEXT NOT NULL, channel INTEGER NOT NULL, message INTEGER NOT NULL,
        created INTEGER NOT NULL, due INTEGER NOT NULL, status TEXT NOT NULL,
        PRIMARY KEY(bot_scope,channel,message))""",
    "CREATE INDEX IF NOT EXISTS share_staging_due ON share_staging(status,due)",
    # v1.3.1: late local picks saved while an admin manually reopened an
    # officially closed stage. ontime_data preserves the competitive on-time
    # version (NULL = no on-time forecast existed). Additive; older readers ignore it.
    """CREATE TABLE IF NOT EXISTS pick_late (
        major TEXT NOT NULL, stage TEXT NOT NULL, user_id INTEGER NOT NULL,
        ontime_data TEXT, first_late_at INTEGER NOT NULL, last_late_at INTEGER NOT NULL,
        PRIMARY KEY(major,stage,user_id))""",
    # v1.3.2: members of card-connected groups who agreed that the other rating
    # members see their saved forecasts, not only scores. A row counts only while
    # granted_at >= the membership's confirmed_at, so a later re-join through an
    # older client (results-only consent text) never inherits it. Additive;
    # older readers ignore the table and keep showing scores only.
    """CREATE TABLE IF NOT EXISTS inline_group_pick_consent (
        group_id TEXT NOT NULL, user_id INTEGER NOT NULL, granted_at INTEGER NOT NULL,
        PRIMARY KEY(group_id,user_id))""",
    # v1.4.0: how a player is named in the global rating, chosen by the player
    # («short» = first name and last-name initial, «hidden» = «Скрытый игрок»).
    # No row = hidden. Group ratings never read this table.
    """CREATE TABLE IF NOT EXISTS rating_names (
        user_id INTEGER PRIMARY KEY, variant TEXT NOT NULL CHECK(variant IN ('short','hidden')),
        chosen_at INTEGER NOT NULL)""",
    # v1.4.0: archive of finished Majors. Frozen when the bot switches to the next
    # Major and never recomputed: the final tournament snapshot, the scoring rules
    # version and threshold, and every player's final global result. Forecasts stay
    # in picks under the Major key. Additive; older readers ignore both tables.
    """CREATE TABLE IF NOT EXISTS archive_majors (
        major TEXT PRIMARY KEY, name TEXT NOT NULL, start_at INTEGER, end_at INTEGER,
        champion TEXT, complete INTEGER NOT NULL CHECK(complete IN (0,1)), threshold INTEGER NOT NULL,
        rules_version TEXT NOT NULL, players INTEGER NOT NULL, snapshot TEXT NOT NULL,
        archived_at INTEGER NOT NULL, source TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS archive_rating (
        major TEXT NOT NULL, user_id INTEGER NOT NULL, place INTEGER, points INTEGER NOT NULL,
        passes INTEGER NOT NULL, stages TEXT NOT NULL, PRIMARY KEY(major,user_id))""",
    "CREATE INDEX IF NOT EXISTS archive_rating_user ON archive_rating(user_id)",
    # 1.4.0 fix 3: team logos downloaded from HLTV once per Major (bot/team_logos.py). Each WebP
    # is stored once by its SHA-256; (major, HLTV team id) points at it. Rows are only added,
    # never replaced or deleted, so the archive keeps the logos of its Major (Release v1.0, BUG-53:
    # except a logo whose image is missing or damaged, replaced by its new download). Public images,
    # no personal data. Additive; older readers ignore both tables.
    """CREATE TABLE IF NOT EXISTS logo_images (
        sha TEXT PRIMARY KEY CHECK(length(sha)=64), data BLOB NOT NULL, width INTEGER NOT NULL,
        height INTEGER NOT NULL, created_at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS team_logos (
        major TEXT NOT NULL, team_id INTEGER NOT NULL, sha TEXT NOT NULL, fetched_at INTEGER NOT NULL,
        PRIMARY KEY(major, team_id))""",
    "CREATE INDEX IF NOT EXISTS team_logos_team ON team_logos(team_id)",
    # 1.4.0 fix 4: one player's forecast revisions, read on every Mini App open. The primary key
    # starts with the stage, so without this index the read scanned the whole Major: 4 ms →
    # 0.01 ms per open with 50 000 players (synthetic database). Additive; older readers ignore it.
    "CREATE INDEX IF NOT EXISTS pick_revisions_user ON pick_revisions(major,user_id)",
    # 1.4.0 fix 10: stage notifications in the private chat with the bot, only by the player's own
    # choice (Mini App «Профиль › Уведомления» or /notify). No row or enabled=0 = off. reason
    # says why it is off: «user» (turned off by the player) or «blocked» (Telegram refused to
    # deliver: the player stopped or blocked the bot). Additive; older readers ignore both tables.
    """CREATE TABLE IF NOT EXISTS notify_subs (
        user_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        changed_at INTEGER NOT NULL, reason TEXT)""",
    # Notifications still to deliver, one per (Major, stage, kind, player): kept across restarts,
    # sent in order of due_at at a bounded rate (bot/private_notify.py) and deleted once sent or
    # no longer true (stage closed, forecast made meanwhile, player turned them off).
    """CREATE TABLE IF NOT EXISTS notify_outbox (
        major TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL, user_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL, due_at INTEGER NOT NULL, attempts INTEGER NOT NULL,
        PRIMARY KEY(major, stage, kind, user_id))""",
    "CREATE INDEX IF NOT EXISTS notify_outbox_due ON notify_outbox(due_at)",
    # 1.4.1 (NOT-01): a stage event whose private notifications are due. The row is written in the
    # transaction that claims the event (``announcements``), so the claim and the promise of the
    # notifications are registered together; queued_at is set in the transaction that puts the
    # players' rows into notify_outbox (players: how many). A row with queued_at NULL is an event
    # still to be queued: after an SQLite error or a stop of the bot between the two steps the
    # Announcer queues it at the next data update (fix 11 lost such notifications). One row per
    # (Major, stage, kind): at most 16 per Major. Additive; older readers ignore the table.
    """CREATE TABLE IF NOT EXISTS notify_events (
        major TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL, created_at INTEGER NOT NULL,
        queued_at INTEGER, players INTEGER, PRIMARY KEY(major, stage, kind))""",
    "CREATE INDEX IF NOT EXISTS notify_events_pending ON notify_events(created_at) WHERE queued_at IS NULL",
    # 1.4.1: a player's request never reads a growing table row by row (docs/PERF_1.4.1.md; kept so
    # by tests/test_query_plans_141.py). Additive; older readers ignore the indexes.
    # steam_links: the earlier Steam link of a player who has none for this Major, asked on every
    # Mini App open; the primary key starts with the Major, so the read walked all links of all
    # Majors (2.5 ms with 45 000 links, now 0.005 ms).
    "CREATE INDEX IF NOT EXISTS steam_links_user ON steam_links(user_id,linked_at)",
    # pick_late: one player's late marks, read on every open; the primary key has the stage before
    # the player, so the read walked the late rows of the whole Major.
    "CREATE INDEX IF NOT EXISTS pick_late_user ON pick_late(major,user_id)",
    # archive_rating: how many players share the viewer's place (archive page of a Major): counted
    # from the index instead of reading the rating of every player of that Major.
    "CREATE INDEX IF NOT EXISTS archive_rating_place ON archive_rating(major,place)",
    # notify_outbox: turning notifications off drops the player's queued messages by player.
    "CREATE INDEX IF NOT EXISTS notify_outbox_user ON notify_outbox(user_id)",
    # Release v1.0 (BUG-07, BUG-81): a private notification that is being sent. Taking a queued row
    # for a send moves it from notify_outbox to here in one transaction; the outcome moves it out:
    # deleted once Telegram accepted it, back to notify_outbox when Telegram surely did not get it
    # (it answered with an error, or no connection could be made), dropped when the outcome is
    # unknown (a timeout or a broken connection after the request left). A row still here when the
    # bot starts was being sent when it stopped: its outcome is unknown, so it is dropped and never
    # sent again (1.4.1 sent it again, and a player could get the same message twice). At most a
    # few rows at a time. Additive; older readers ignore the table.
    """CREATE TABLE IF NOT EXISTS notify_sending (
        major TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL, user_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL, due_at INTEGER NOT NULL, attempts INTEGER NOT NULL,
        started_at INTEGER NOT NULL, PRIMARY KEY(major, stage, kind, user_id))""",
    # Release v1.0 (BUG-96): the answer to a Mini App request sent with an Idempotency-Key, kept
    # for 10 minutes (bot/webapp.py REPLAY_TTL) so that a repeat of the same request gets the same
    # answer even after many other players' requests or a restart. Before, a process-wide memory
    # cache of 256 answers for all players: once evicted, the repeat of a saved forecast was a
    # revision conflict (409). Only the key, a digest of the request body and the small JSON answer
    # without the player's state; rows older than the limit are deleted on each write. Additive;
    # older readers ignore the table.
    """CREATE TABLE IF NOT EXISTS api_replays (
        user_id INTEGER NOT NULL, path TEXT NOT NULL, ident TEXT NOT NULL, digest BLOB NOT NULL,
        body TEXT NOT NULL, created_at INTEGER NOT NULL, PRIMARY KEY(user_id, path, ident))""",
    "CREATE INDEX IF NOT EXISTS api_replays_created ON api_replays(created_at)",
    # Release v1.0 (BUG-11, BUG-16, BUG-107): announcements to the group chats waiting for the group
    # sender (bot/group_notify.py): one row per active chat, written in the transaction that claims
    # the event. attempts: sends counted before each send; part: parts of a long message the chat
    # has already got; fallback: the event the chat gets instead when this one never reaches it (an
    # opening that stood for the reminder). A queue: it may come back empty. Additive; older readers
    # ignore the table.
    """CREATE TABLE IF NOT EXISTS group_outbox (
        major TEXT NOT NULL, stage TEXT NOT NULL, kind TEXT NOT NULL, chat_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL, due_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
        part INTEGER NOT NULL DEFAULT 0, fallback TEXT, PRIMARY KEY(major, stage, kind, chat_id))""",
    "CREATE INDEX IF NOT EXISTS group_outbox_due ON group_outbox(due_at)",
    # Release v1.0 (BUG-72): the forum topic of a tracked group message (group_msgs), only for messages
    # inside a topic; no row = the General topic or an ordinary group. The chat cleanup removes the
    # commands and replies of the topic a new command came from, not those of other topics. Rows go
    # with their group_msgs row (forget, clear, migrate) and orphans are pruned with the expired data.
    # A cache in the start-up check (storage.CACHE_TABLES). Additive; older readers ignore the table.
    """CREATE TABLE IF NOT EXISTS group_msg_topics (
        chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, topic INTEGER NOT NULL,
        PRIMARY KEY(chat_id, message_id))""",
    # 1.5.1 (Xel 2026-12-05): «Свой ник», the nick a player typed for the global rating
    # (bot/rating.py check_nick). Written in one transaction with rating_names.variant='hidden' and the
    # same chosen_at: a build without this table (a rollback to 1.5.0) shows «Скрытый игрок», never the
    # Telegram name, and the nick counts only while rating_names still holds that very choice (a choice
    # made by an older build afterwards wins). nick_key = the compared form (rating.nick_key), unique:
    # one nick belongs to one player. Group ratings never read it. Additive; older readers ignore it.
    """CREATE TABLE IF NOT EXISTS rating_nicks (
        user_id INTEGER PRIMARY KEY, nick TEXT NOT NULL, nick_key TEXT NOT NULL UNIQUE,
        chosen_at INTEGER NOT NULL)""",
    # 1.5.1 (Xel 2026-12-06 … 09): «Медаль мажора» (bot/medals.py). medal_tasks: the tasks T01-T11 a
    # player has done in a Major; rows are only added, never changed or deleted (a done task is never
    # taken back); done_at 0 = found by the first, retroactive computation of the Major. medal_design:
    # the design (1-20) drawn at random at the player's first done task of the Major, never changed;
    # seen_level: the highest level (index of medals.LEVELS) whose window «Новый уровень» the player
    # has seen. Additive; older readers ignore both tables.
    """CREATE TABLE IF NOT EXISTS medal_tasks (
        major TEXT NOT NULL, user_id INTEGER NOT NULL, task TEXT NOT NULL, done_at INTEGER NOT NULL,
        PRIMARY KEY(major, user_id, task))""",
    """CREATE TABLE IF NOT EXISTS medal_design (
        major TEXT NOT NULL, user_id INTEGER NOT NULL, design INTEGER NOT NULL CHECK(design BETWEEN 1 AND 20),
        drawn_at INTEGER NOT NULL, seen_level INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(major, user_id))""",
    "CREATE INDEX IF NOT EXISTS medal_tasks_user ON medal_tasks(user_id, major)",
)
