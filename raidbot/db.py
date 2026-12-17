"""SQLite storage. One connection, used from the bot's single event loop."""

import sqlite3
import tempfile
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    chat_id       INTEGER PRIMARY KEY,
    title         TEXT,
    template_html TEXT,
    welcome_html  TEXT,
    last_tag_at   REAL NOT NULL DEFAULT 0,
    last_lb_week  TEXT,
    lb_reset_at   REAL NOT NULL DEFAULT 0,
    round_notified_for REAL,
    gate_on       INTEGER NOT NULL DEFAULT 0,
    purge_report_for REAL,
    purge_started_at REAL,
    purge_started_by INTEGER,
    purge_last_action REAL,
    purge_prev_permissions TEXT,
    purge_removed INTEGER NOT NULL DEFAULT 0,
    purges_done   INTEGER NOT NULL DEFAULT 0,
    lb_from_raid_no INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS users (
    user_id       INTEGER PRIMARY KEY,
    username      TEXT,
    first_name    TEXT,
    x_handle      TEXT,
    x_user_id     TEXT,
    wallet        TEXT,
    registered_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS users_x_handle ON users(lower(x_handle)) WHERE x_handle IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_x_id ON users(x_user_id) WHERE x_user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS users_wallet ON users(wallet) WHERE wallet IS NOT NULL;

-- People in each group. Rows added with /addusers have a username but no
-- user_id until that person is seen, then the user_id is filled in.
CREATE TABLE IF NOT EXISTS members (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   INTEGER NOT NULL,
    user_id   INTEGER,
    username  TEXT,
    name      TEXT,
    added_at  REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS members_uid ON members(chat_id, user_id) WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS members_uname ON members(chat_id, lower(username)) WHERE user_id IS NULL;

CREATE TABLE IF NOT EXISTS recent_links (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id    INTEGER NOT NULL,
    sender_id  INTEGER NOT NULL,
    tweet_id   TEXT NOT NULL,
    url        TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS recent_links_lookup ON recent_links(chat_id, sender_id, created_at);

CREATE TABLE IF NOT EXISTS raids (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    raid_no         INTEGER NOT NULL,
    tweet_id        TEXT NOT NULL,
    conversation_id TEXT,
    url             TEXT NOT NULL,
    started_by      INTEGER,
    started_at      REAL NOT NULL,
    ends_at         REAL NOT NULL,
    ended_at        REAL,
    end_reason      TEXT,
    status          TEXT NOT NULL DEFAULT 'active',
    message_id      INTEGER,
    since_id        TEXT,
    last_checked_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS raids_chat ON raids(chat_id, status);

CREATE TABLE IF NOT EXISTS engagements (
    raid_id        INTEGER NOT NULL,
    user_id        INTEGER NOT NULL,
    reply_tweet_id TEXT NOT NULL,
    reply_url      TEXT NOT NULL,
    replied_at     REAL NOT NULL,
    PRIMARY KEY (raid_id, user_id)
);

CREATE TABLE IF NOT EXISTS locks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id          INTEGER NOT NULL,
    raid_id          INTEGER NOT NULL,
    target           INTEGER NOT NULL,
    started_at       REAL NOT NULL,
    ends_at          REAL NOT NULL,
    prev_permissions TEXT,
    active           INTEGER NOT NULL DEFAULT 1,
    end_reason       TEXT
);

CREATE TABLE IF NOT EXISTS scheduled_deletes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    delete_at   REAL NOT NULL,
    kind        TEXT NOT NULL,
    ref_user_id INTEGER
);
CREATE INDEX IF NOT EXISTS scheduled_deletes_due ON scheduled_deletes(delete_at);

-- Named raid templates per group. photo_file_id is set when the template has an image.
CREATE TABLE IF NOT EXISTS templates (
    chat_id       INTEGER NOT NULL,
    name          TEXT NOT NULL,
    body_html     TEXT NOT NULL,
    photo_file_id TEXT,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (chat_id, name)
);

-- X accounts whose posts are forwarded into a group (/feedon, /feedoff).
CREATE TABLE IF NOT EXISTS feeds (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER NOT NULL,
    x_user_id       TEXT NOT NULL,
    handle          TEXT NOT NULL,
    name            TEXT,
    mode            TEXT NOT NULL DEFAULT 'posts',
    pin             INTEGER NOT NULL DEFAULT 0,
    since_id        TEXT,
    last_checked_at REAL NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    UNIQUE (chat_id, x_user_id)
);

-- Every reply fetched for a raid, from anyone. Members are credited from these, so
-- someone who registers (or whose X account ID is found) mid-raid still gets credit
-- for a comment made earlier, without fetching it from X again.
CREATE TABLE IF NOT EXISTS raid_replies (
    raid_id    INTEGER NOT NULL,
    tweet_id   TEXT NOT NULL,
    author_id  TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (raid_id, tweet_id)
);

-- Vercenaries: everyone who took the oath, with their number. Numbers are for the whole bot,
-- not per group. A purge retires a number (purged_at); after #100 retired numbers are reused.
CREATE TABLE IF NOT EXISTS vercenaries (
    user_id   INTEGER PRIMARY KEY,
    number    INTEGER NOT NULL,
    sworn_at  REAL NOT NULL,
    purged_at REAL
);

-- Members a group's join gate leaves alone without the oath: everyone registered when the gate
-- was switched on, plus anyone marked with /exempt.
CREATE TABLE IF NOT EXISTS gate_exempt (
    chat_id  INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    added_at REAL NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

-- New members muted until they take the oath.
CREATE TABLE IF NOT EXISTS gate_pending (
    chat_id             INTEGER NOT NULL,
    user_id             INTEGER NOT NULL,
    joined_at           REAL NOT NULL,
    welcome_message_id  INTEGER,
    reminder_message_id INTEGER,
    reminded_at         REAL,
    PRIMARY KEY (chat_id, user_id)
);

-- Usernames marked before the bot has seen them (/ambassador @name, /exempt @name). Applied
-- when they join or speak. Usernames are kept in lower case.
CREATE TABLE IF NOT EXISTS premarks (
    chat_id  INTEGER NOT NULL,
    username TEXT NOT NULL,
    kind     TEXT NOT NULL,
    added_at REAL NOT NULL,
    PRIMARY KEY (chat_id, username, kind)
);

-- Members who don't take part in raffles (/ambassador). They still earn points.
CREATE TABLE IF NOT EXISTS ambassadors (
    chat_id  INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    added_at REAL NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

-- Every raffle drawn, with what's needed to check it: the drand round and its number,
-- the entries (user ID and tickets, in ticket order) and the winners.
CREATE TABLE IF NOT EXISTS raffles (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id      INTEGER NOT NULL,
    drawn_at     REAL NOT NULL,
    round_since  REAL NOT NULL,
    raids        INTEGER NOT NULL,
    total        REAL NOT NULL,
    price        REAL NOT NULL,
    max_wins     INTEGER NOT NULL,
    drand_round  INTEGER NOT NULL,
    randomness   TEXT NOT NULL,
    entries_json TEXT NOT NULL,
    winners_json TEXT NOT NULL,
    started_by   INTEGER,
    results_sent_at REAL
);

-- Small bits of bot-wide state, such as when the last backup was sent.
CREATE TABLE IF NOT EXISTS bot_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

DEFAULT_TEMPLATE = "default"

_GROUP_FIELDS = {"title", "template_html", "welcome_html", "last_tag_at", "last_lb_week", "lb_reset_at",
                 "round_notified_for", "gate_on", "purge_report_for", "purge_started_at", "purge_started_by",
                 "purge_last_action", "purge_prev_permissions", "purge_removed", "purges_done", "lb_from_raid_no"}
_RAID_FIELDS = {"conversation_id", "since_id", "last_checked_at", "message_id", "searched_until",
                "updates_sent", "update_message_id", "bot_message", "gap_end", "done_until"}


class Database:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Bring databases made by older versions of the bot up to date."""
        lock_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(locks)")}
        if "message_id" not in lock_cols:
            self.conn.execute("ALTER TABLE locks ADD COLUMN message_id INTEGER")
        if "summary_message_id" not in lock_cols:
            self.conn.execute("ALTER TABLE locks ADD COLUMN summary_message_id INTEGER")
        raid_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(raids)")}
        if "searched_until" not in raid_cols:
            # End of the last time window whose replies were all fetched (seconds since 1970).
            self.conn.execute("ALTER TABLE raids ADD COLUMN searched_until INTEGER")
        if "updates_sent" not in raid_cols:
            # "Raid still ongoing" updates posted so far, and the latest one (replaced by the next).
            self.conn.execute("ALTER TABLE raids ADD COLUMN updates_sent INTEGER NOT NULL DEFAULT 0")
            self.conn.execute("ALTER TABLE raids ADD COLUMN update_message_id INTEGER")
        if "gap_end" not in raid_cols:
            # A window cut short by X's page limit: [searched_until, gap_end) is still to fetch,
            # and everything up to done_until after it is already fetched.
            self.conn.execute("ALTER TABLE raids ADD COLUMN gap_end INTEGER")
            self.conn.execute("ALTER TABLE raids ADD COLUMN done_until INTEGER")
        if "bot_message" not in raid_cols:
            # 1 if the bot posted the raid's message (updates reply to it), 0 if it's someone's own message.
            self.conn.execute("ALTER TABLE raids ADD COLUMN bot_message INTEGER NOT NULL DEFAULT 1")
        group_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(groups)")}
        if "lb_reset_at" not in group_cols:
            # When an admin last reset the leaderboard: only raids started after it count (0 = never).
            self.conn.execute("ALTER TABLE groups ADD COLUMN lb_reset_at REAL NOT NULL DEFAULT 0")
        if "round_notified_for" not in group_cols:
            # The week (its Monday) admins were last reminded about a raffle.
            self.conn.execute("ALTER TABLE groups ADD COLUMN round_notified_for REAL")
        if "gate_on" not in group_cols:
            # 1 if new members are muted until they take the oath (/gate on).
            self.conn.execute("ALTER TABLE groups ADD COLUMN gate_on INTEGER NOT NULL DEFAULT 0")
        if "purge_report_for" not in group_cols:
            # The end of the last 2-week cycle whose purge list was sent to admins.
            self.conn.execute("ALTER TABLE groups ADD COLUMN purge_report_for REAL")
        if "purge_started_at" not in group_cols:
            # A purge in progress: when it started and by whom, the last Remove (it ends by itself after
            # 30 minutes without one), the permissions to restore, and how many were removed. purges_done
            # counts finished purges, for "Purge #N".
            for col in ("purge_started_at REAL", "purge_started_by INTEGER", "purge_last_action REAL",
                        "purge_prev_permissions TEXT", "purge_removed INTEGER NOT NULL DEFAULT 0",
                        "purges_done INTEGER NOT NULL DEFAULT 0"):
                self.conn.execute(f"ALTER TABLE groups ADD COLUMN {col}")
        if "lb_from_raid_no" not in group_cols:
            # Set by /resetleaderboard N: raids numbered below N never count, even if they finish later.
            self.conn.execute("ALTER TABLE groups ADD COLUMN lb_from_raid_no INTEGER NOT NULL DEFAULT 0")
        raffle_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(raffles)")}
        if raffle_cols and "results_sent_at" not in raffle_cols:
            # When the raffle's results were posted; empty if the bot stopped before posting them.
            self.conn.execute("ALTER TABLE raffles ADD COLUMN results_sent_at REAL")
        feed_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(feeds)")}
        if "pin" not in feed_cols:
            self.conn.execute("ALTER TABLE feeds ADD COLUMN pin INTEGER NOT NULL DEFAULT 0")
        # Single templates from the first version become the "default" template.
        self.conn.execute(
            "INSERT OR IGNORE INTO templates(chat_id, name, body_html, photo_file_id, updated_at) "
            "SELECT chat_id, ?, template_html, NULL, ? FROM groups WHERE template_html IS NOT NULL",
            (DEFAULT_TEMPLATE, time.time()),
        )
        self.conn.execute("UPDATE groups SET template_html = NULL WHERE template_html IS NOT NULL")

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------ backups

    def backup_bytes(self) -> bytes:
        """A complete copy of the database as a file's bytes.

        Uses SQLite's own backup feature, so the copy is consistent even while
        the bot is busy. The copy can be put at DB_PATH to restore everything.
        """
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "backup.db"
            dest = sqlite3.connect(path)
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
            return path.read_bytes()

    def backup_stats(self) -> dict:
        count = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "groups": count("SELECT COUNT(*) FROM groups"),
            "registered": count("SELECT COUNT(*) FROM users WHERE registered_at IS NOT NULL"),
            "raids": count("SELECT COUNT(*) FROM raids"),
            "templates": count("SELECT COUNT(*) FROM templates"),
            "feeds": count("SELECT COUNT(*) FROM feeds"),
        }

    def get_state(self, key: str) -> str | None:
        row = self._one("SELECT value FROM bot_state WHERE key = ?", (key,))
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        self._run("INSERT INTO bot_state(key, value) VALUES(?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def _one(self, sql: str, params=()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def _run(self, sql: str, params=()) -> sqlite3.Cursor:
        cur = self.conn.execute(sql, params)
        self.conn.commit()
        return cur

    # ------------------------------------------------------------ groups

    def ensure_group(self, chat_id: int, title: str | None = None) -> None:
        self._run(
            "INSERT INTO groups(chat_id, title) VALUES(?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title = COALESCE(excluded.title, groups.title)",
            (chat_id, title),
        )

    def get_group(self, chat_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM groups WHERE chat_id = ?", (chat_id,))

    def all_groups(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM groups")

    def set_group(self, chat_id: int, field: str, value) -> None:
        if field not in _GROUP_FIELDS:
            raise ValueError(field)
        self.ensure_group(chat_id)
        self._run(f"UPDATE groups SET {field} = ? WHERE chat_id = ?", (value, chat_id))

    # ------------------------------------------------------------ templates

    def save_template(self, chat_id: int, name: str, body_html: str, photo_file_id: str | None) -> None:
        self.ensure_group(chat_id)
        self._run(
            "INSERT INTO templates(chat_id, name, body_html, photo_file_id, updated_at) VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(chat_id, name) DO UPDATE SET body_html = excluded.body_html, "
            "photo_file_id = excluded.photo_file_id, updated_at = excluded.updated_at",
            (chat_id, name.lower(), body_html, photo_file_id, time.time()),
        )

    def get_template(self, chat_id: int, name: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM templates WHERE chat_id = ? AND name = ?", (chat_id, name.lower()))

    def list_templates(self, chat_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM templates WHERE chat_id = ? ORDER BY name = ? DESC, name", (chat_id, DEFAULT_TEMPLATE)
        )

    def delete_template(self, chat_id: int, name: str) -> bool:
        cur = self._run("DELETE FROM templates WHERE chat_id = ? AND name = ?", (chat_id, name.lower()))
        return cur.rowcount == 1

    # ------------------------------------------------------------ feeds

    def add_feed(self, chat_id: int, x_user_id: str, handle: str, name: str | None,
                 mode: str, since_id: str | None, pin: bool = False) -> None:
        self.ensure_group(chat_id)
        self._run(
            "INSERT INTO feeds(chat_id, x_user_id, handle, name, mode, pin, since_id, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, x_user_id) DO UPDATE SET "
            "handle = excluded.handle, name = excluded.name, mode = excluded.mode, pin = excluded.pin, "
            "since_id = excluded.since_id",
            (chat_id, x_user_id, handle, name, mode, int(pin), since_id, time.time()),
        )

    def remove_feed(self, chat_id: int, handle: str) -> bool:
        cur = self._run("DELETE FROM feeds WHERE chat_id = ? AND lower(handle) = lower(?)", (chat_id, handle))
        return cur.rowcount > 0

    def feeds_for_chat(self, chat_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM feeds WHERE chat_id = ? ORDER BY handle", (chat_id,))

    def all_feeds(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM feeds ORDER BY x_user_id")

    def update_feed(self, feed_id: int, since_id: str | None, checked_at: float) -> None:
        self._run("UPDATE feeds SET since_id = ?, last_checked_at = ? WHERE id = ?", (since_id, checked_at, feed_id))

    # ------------------------------------------------------------ users

    def upsert_user_profile(self, user_id: int, username: str | None, first_name: str | None) -> None:
        self._run(
            "INSERT INTO users(user_id, username, first_name) VALUES(?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, "
            "first_name = excluded.first_name",
            (user_id, username, first_name),
        )

    def get_user(self, user_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM users WHERE user_id = ?", (user_id,))

    def x_owner(self, x_handle: str, x_user_id: str | None) -> int | None:
        """The Telegram user who already registered this X account, if any."""
        row = self._one(
            "SELECT user_id FROM users WHERE lower(x_handle) = lower(?) "
            "OR (? IS NOT NULL AND x_user_id = ?)",
            (x_handle, x_user_id, x_user_id),
        )
        return row["user_id"] if row else None

    def wallet_owner(self, wallet: str) -> int | None:
        row = self._one("SELECT user_id FROM users WHERE wallet = ?", (wallet,))
        return row["user_id"] if row else None

    def register_user(self, user_id: int, username: str | None, first_name: str | None,
                      x_handle: str, x_user_id: str | None, wallet: str) -> None:
        self.upsert_user_profile(user_id, username, first_name)
        self._run(
            "UPDATE users SET x_handle = ?, x_user_id = ?, wallet = ?, "
            "registered_at = COALESCE(registered_at, ?) WHERE user_id = ?",
            (x_handle, x_user_id, wallet, time.time(), user_id),
        )

    def set_x_user_id(self, user_id: int, x_user_id: str) -> None:
        self._run("UPDATE users SET x_user_id = ? WHERE user_id = ?", (x_user_id, user_id))

    # ------------------------------------------------------------ members

    def upsert_member(self, chat_id: int, user_id: int, username: str | None, name: str | None) -> bool:
        """Record that this person is in the group. Returns True if they were new."""
        row = self._one("SELECT id FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
        if row:
            self._run("UPDATE members SET username = ?, name = ? WHERE id = ?", (username, name, row["id"]))
            if username:
                # A /addusers row for the same name is now a duplicate.
                self._run(
                    "DELETE FROM members WHERE chat_id = ? AND user_id IS NULL AND lower(username) = lower(?)",
                    (chat_id, username),
                )
            return False
        if username:
            pending = self._one(
                "SELECT id FROM members WHERE chat_id = ? AND user_id IS NULL AND lower(username) = lower(?)",
                (chat_id, username),
            )
            if pending:
                self._run(
                    "UPDATE members SET user_id = ?, username = ?, name = ? WHERE id = ?",
                    (user_id, username, name, pending["id"]),
                )
                return False
        self._run(
            "INSERT INTO members(chat_id, user_id, username, name, added_at) VALUES(?, ?, ?, ?, ?)",
            (chat_id, user_id, username, name, time.time()),
        )
        return True

    def link_username_everywhere(self, user_id: int, username: str | None, name: str | None) -> None:
        """Attach a user_id to /addusers rows in every group that used this username."""
        if not username:
            return
        rows = self._all(
            "SELECT id, chat_id FROM members WHERE user_id IS NULL AND lower(username) = lower(?)",
            (username,),
        )
        for r in rows:
            exists = self._one(
                "SELECT 1 FROM members WHERE chat_id = ? AND user_id = ?", (r["chat_id"], user_id)
            )
            if exists:
                self._run("DELETE FROM members WHERE id = ?", (r["id"],))
            else:
                self._run(
                    "UPDATE members SET user_id = ?, username = ?, name = ? WHERE id = ?",
                    (user_id, username, name, r["id"]),
                )

    def add_usernames(self, chat_id: int, usernames: list[str]) -> tuple[int, int]:
        """Add /addusers names. Returns (added, already_there)."""
        added = existing = 0
        for name in usernames:
            have = self._one(
                "SELECT 1 FROM members WHERE chat_id = ? AND lower(username) = lower(?)", (chat_id, name)
            )
            if have:
                existing += 1
                continue
            known = self._one("SELECT user_id, first_name FROM users WHERE lower(username) = lower(?)", (name,))
            if known:
                if self.upsert_member(chat_id, known["user_id"], name, known["first_name"]):
                    added += 1
                else:
                    existing += 1
                continue
            self._run(
                "INSERT INTO members(chat_id, user_id, username, name, added_at) VALUES(?, NULL, ?, NULL, ?)",
                (chat_id, name, time.time()),
            )
            added += 1
        return added, existing

    def remove_member(self, chat_id: int, user_id: int) -> None:
        self._run("DELETE FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))

    def remove_member_by_username(self, chat_id: int, username: str) -> int:
        cur = self._run(
            "DELETE FROM members WHERE chat_id = ? AND lower(username) = lower(?)", (chat_id, username)
        )
        return cur.rowcount

    def remove_unseen_member(self, chat_id: int, username: str) -> int:
        """Remove someone known only by username (added with /addusers, never seen)."""
        return self._run("DELETE FROM members WHERE chat_id = ? AND user_id IS NULL AND lower(username) = lower(?)",
                         (chat_id, username)).rowcount

    def is_member(self, chat_id: int, user_id: int) -> bool:
        return self._one("SELECT 1 FROM members WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)) is not None

    def list_members(self, chat_id: int) -> list[sqlite3.Row]:
        """Everyone in the group, with their registration details if they have any."""
        return self._all(
            """
            SELECT m.user_id,
                   COALESCE(m.username, u.username) AS username,
                   COALESCE(m.name, u.first_name)   AS name,
                   u.x_handle, u.x_user_id, u.wallet,
                   (u.registered_at IS NOT NULL)    AS registered,
                   u.registered_at, m.added_at
            FROM members m
            LEFT JOIN users u ON u.user_id = m.user_id
            WHERE m.chat_id = ?
            ORDER BY m.added_at, m.id
            """,
            (chat_id,),
        )

    # ------------------------------------------------------------ links

    def add_link(self, chat_id: int, sender_id: int, tweet_id: str, url: str) -> None:
        self._run(
            "INSERT INTO recent_links(chat_id, sender_id, tweet_id, url, created_at) VALUES(?, ?, ?, ?, ?)",
            (chat_id, sender_id, tweet_id, url, time.time()),
        )

    def latest_link(self, chat_id: int, sender_id: int, since: float) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM recent_links WHERE chat_id = ? AND sender_id = ? AND created_at >= ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (chat_id, sender_id, since),
        )

    def prune_links(self, before: float) -> None:
        self._run("DELETE FROM recent_links WHERE created_at < ?", (before,))

    # ------------------------------------------------------------ raids

    def create_raid(self, chat_id: int, tweet_id: str, url: str, started_by: int | None,
                    duration: int, message_id: int | None) -> sqlite3.Row:
        now = time.time()
        row = self._one("SELECT COALESCE(MAX(raid_no), 0) + 1 AS n FROM raids WHERE chat_id = ?", (chat_id,))
        cur = self._run(
            "INSERT INTO raids(chat_id, raid_no, tweet_id, url, started_by, started_at, ends_at, message_id) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, row["n"], tweet_id, url, started_by, now, now + duration, message_id),
        )
        return self.get_raid(cur.lastrowid)

    def active_raid_for_tweet(self, chat_id: int, tweet_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM raids WHERE chat_id = ? AND tweet_id = ? AND status = 'active'",
                         (chat_id, tweet_id))

    def get_raid(self, raid_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM raids WHERE id = ?", (raid_id,))

    def get_raid_by_no(self, chat_id: int, raid_no: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM raids WHERE chat_id = ? AND raid_no = ?", (chat_id, raid_no))

    def latest_raid(self, chat_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM raids WHERE chat_id = ? ORDER BY raid_no DESC LIMIT 1", (chat_id,))

    def list_raids(self, chat_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM raids WHERE chat_id = ? ORDER BY raid_no", (chat_id,))

    def active_raids(self, chat_id: int | None = None) -> list[sqlite3.Row]:
        if chat_id is None:
            return self._all("SELECT * FROM raids WHERE status = 'active' ORDER BY started_at")
        return self._all(
            "SELECT * FROM raids WHERE status = 'active' AND chat_id = ? ORDER BY started_at", (chat_id,)
        )

    def round_raids(self, chat_id: int, since: float, include_running: bool = True) -> list[sqlite3.Row]:
        """The raids of the round that began at `since`, oldest first: those that finished since then
        (a raid counts in the round it finishes in), plus, if asked, every raid still running. Raids
        numbered below the group's /resetleaderboard N never count."""
        return self._all(
            "SELECT * FROM raids WHERE chat_id = ? AND ((status = 'ended' AND ended_at >= ?) OR (? AND status = 'active')) "
            "AND raid_no >= COALESCE((SELECT lb_from_raid_no FROM groups WHERE chat_id = ?), 0) "
            "ORDER BY started_at, raid_no",
            (chat_id, since, 1 if include_running else 0, chat_id),
        )

    def finished_raids_between(self, chat_id: int, start: float, end: float) -> list[sqlite3.Row]:
        """Raids that finished in [start, end), oldest first."""
        return self._all(
            "SELECT * FROM raids WHERE chat_id = ? AND status = 'ended' AND ended_at >= ? AND ended_at < ? "
            "ORDER BY started_at, raid_no",
            (chat_id, start, end),
        )

    def joined_raid_ids(self, user_id: int, raid_ids: list[int]) -> set[int]:
        if not raid_ids:
            return set()
        marks = ",".join("?" for _ in raid_ids)
        return {r["raid_id"] for r in self._all(
            f"SELECT raid_id FROM engagements WHERE user_id = ? AND raid_id IN ({marks})", (user_id, *raid_ids))}

    def raids_since(self, chat_id: int, since: float) -> list[sqlite3.Row]:
        """Raids started at or after `since`, oldest first."""
        return self._all(
            "SELECT * FROM raids WHERE chat_id = ? AND started_at >= ? ORDER BY started_at, raid_no",
            (chat_id, since),
        )

    def update_raid(self, raid_id: int, **fields) -> None:
        for key in fields:
            if key not in _RAID_FIELDS:
                raise ValueError(key)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._run(f"UPDATE raids SET {sets} WHERE id = ?", (*fields.values(), raid_id))

    def finish_raid(self, raid_id: int, reason: str) -> bool:
        """Mark a raid ended. Returns False if it had already ended."""
        cur = self._run(
            "UPDATE raids SET status = 'ended', ended_at = ?, end_reason = ? WHERE id = ? AND status = 'active'",
            (time.time(), reason, raid_id),
        )
        return cur.rowcount == 1

    # ------------------------------------------------------------ engagements

    def add_engagement(self, raid_id: int, user_id: int, reply_tweet_id: str,
                       reply_url: str, replied_at: float) -> bool:
        """Save a member's reply. Keeps only their earliest one. True if new."""
        row = self._one(
            "SELECT replied_at FROM engagements WHERE raid_id = ? AND user_id = ?", (raid_id, user_id)
        )
        if row is None:
            self._run(
                "INSERT INTO engagements(raid_id, user_id, reply_tweet_id, reply_url, replied_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (raid_id, user_id, reply_tweet_id, reply_url, replied_at),
            )
            return True
        if replied_at < row["replied_at"]:
            self._run(
                "UPDATE engagements SET reply_tweet_id = ?, reply_url = ?, replied_at = ? "
                "WHERE raid_id = ? AND user_id = ?",
                (reply_tweet_id, reply_url, replied_at, raid_id, user_id),
            )
        return False

    def engagements(self, raid_id: int) -> list[sqlite3.Row]:
        return self._all(
            """
            SELECT e.*, u.username, u.first_name, u.x_handle, u.wallet
            FROM engagements e LEFT JOIN users u ON u.user_id = e.user_id
            WHERE e.raid_id = ? ORDER BY e.replied_at
            """,
            (raid_id,),
        )

    def add_raid_replies(self, raid_id: int, replies) -> None:
        """Remember fetched replies (anything already saved is skipped)."""
        self.conn.executemany(
            "INSERT OR IGNORE INTO raid_replies(raid_id, tweet_id, author_id, created_at) VALUES(?, ?, ?, ?)",
            [(raid_id, r.tweet_id, r.author_id, r.created_at) for r in replies],
        )
        self.conn.commit()

    def clear_raid_replies(self, raid_id: int) -> None:
        self._run("DELETE FROM raid_replies WHERE raid_id = ?", (raid_id,))

    def raid_replies(self, raid_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM raid_replies WHERE raid_id = ? ORDER BY created_at", (raid_id,))

    def last_raid_comments(self, chat_id: int) -> dict[int, float]:
        """When each person in this group last commented on a raid (the raid's start time)."""
        rows = self._all(
            "SELECT e.user_id, MAX(r.started_at) AS last FROM engagements e JOIN raids r ON r.id = e.raid_id "
            "WHERE r.chat_id = ? GROUP BY e.user_id",
            (chat_id,),
        )
        return {r["user_id"]: r["last"] for r in rows}

    def engagement_count(self, raid_id: int) -> int:
        return self._one("SELECT COUNT(*) AS n FROM engagements WHERE raid_id = ?", (raid_id,))["n"]

    # ------------------------------------------------------------ locks

    def create_lock(self, chat_id: int, raid_id: int, target: int, duration: int,
                    prev_permissions: str | None) -> sqlite3.Row:
        now = time.time()
        cur = self._run(
            "INSERT INTO locks(chat_id, raid_id, target, started_at, ends_at, prev_permissions) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (chat_id, raid_id, target, now, now + duration, prev_permissions),
        )
        return self._one("SELECT * FROM locks WHERE id = ?", (cur.lastrowid,))

    def active_lock(self, chat_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM locks WHERE chat_id = ? AND active = 1 ORDER BY id DESC LIMIT 1", (chat_id,))

    def active_locks(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM locks WHERE active = 1")

    def set_lock_message(self, lock_id: int, message_id: int) -> None:
        self._run("UPDATE locks SET message_id = ? WHERE id = ?", (message_id, lock_id))

    def set_lock_summary(self, lock_id: int, message_id: int | None) -> None:
        self._run("UPDATE locks SET summary_message_id = ? WHERE id = ?", (message_id, lock_id))

    def lock_summaries_for_raid(self, raid_id: int) -> list[sqlite3.Row]:
        """Finished locks of a raid whose "Chat unlocked" summary is still in the chat."""
        return self._all(
            "SELECT * FROM locks WHERE raid_id = ? AND active = 0 AND summary_message_id IS NOT NULL", (raid_id,)
        )

    def lock_for_raid(self, raid_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM locks WHERE raid_id = ? AND active = 1", (raid_id,))

    def finish_lock(self, lock_id: int, reason: str) -> bool:
        cur = self._run(
            "UPDATE locks SET active = 0, end_reason = ? WHERE id = ? AND active = 1", (reason, lock_id)
        )
        return cur.rowcount == 1

    # ------------------------------------------------------------ scheduled deletes

    def schedule_delete(self, chat_id: int, message_id: int, delete_at: float,
                        kind: str, ref_user_id: int | None = None) -> None:
        self._run(
            "INSERT INTO scheduled_deletes(chat_id, message_id, delete_at, kind, ref_user_id) VALUES(?, ?, ?, ?, ?)",
            (chat_id, message_id, delete_at, kind, ref_user_id),
        )

    def due_deletes(self, now: float) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM scheduled_deletes WHERE delete_at <= ? ORDER BY delete_at", (now,))

    def scheduled_for_user(self, kind: str, user_id: int, chat_id: int | None = None) -> list[sqlite3.Row]:
        """Pending deletes of one kind tied to a person, e.g. their welcome message."""
        if chat_id is None:
            return self._all(
                "SELECT * FROM scheduled_deletes WHERE kind = ? AND ref_user_id = ?", (kind, user_id)
            )
        return self._all(
            "SELECT * FROM scheduled_deletes WHERE kind = ? AND ref_user_id = ? AND chat_id = ?",
            (kind, user_id, chat_id),
        )

    def find_scheduled(self, chat_id: int, message_id: int, kind: str) -> sqlite3.Row | None:
        return self._one(
            "SELECT * FROM scheduled_deletes WHERE chat_id = ? AND message_id = ? AND kind = ?",
            (chat_id, message_id, kind),
        )

    def remove_scheduled(self, row_id: int) -> None:
        self._run("DELETE FROM scheduled_deletes WHERE id = ?", (row_id,))

    # ------------------------------------------------------------ group upgrades

    def migrate_chat(self, old: int, new: int) -> bool:
        """Telegram upgraded a group to a supergroup, which gives it a new chat ID: move everything
        kept for the group to the new ID. Safe to run more than once. True if anything moved."""
        if old == new or not self.get_group(old):
            return False
        with self.conn:  # all or nothing
            c = self.conn
            # The bot may already have made an empty entry for the new ID; the old one has the settings.
            c.execute("DELETE FROM groups WHERE chat_id = ?", (new,))
            c.execute("UPDATE groups SET chat_id = ? WHERE chat_id = ?", (new, old))
            for table in ("members", "templates", "feeds", "ambassadors", "gate_exempt", "gate_pending",
                          "premarks"):  # these have one row per thing
                c.execute(f"UPDATE OR IGNORE {table} SET chat_id = ? WHERE chat_id = ?", (new, old))
                c.execute(f"DELETE FROM {table} WHERE chat_id = ?", (old,))
            for table in ("recent_links", "raids", "locks", "raffles", "scheduled_deletes"):
                c.execute(f"UPDATE {table} SET chat_id = ? WHERE chat_id = ?", (new, old))
            c.execute("UPDATE OR REPLACE bot_state SET key = ? WHERE key = ?",
                      (f"rules_message:{new}", f"rules_message:{old}"))
        return True

    # ------------------------------------------------------------ vercenaries and the join gate

    def vercenary(self, user_id: int) -> sqlite3.Row | None:
        """Their Vercenary record if they took the oath and weren't purged since."""
        return self._one("SELECT * FROM vercenaries WHERE user_id = ? AND purged_at IS NULL", (user_id,))

    def swear(self, user_id: int, first_number: int = 6, reuse_after: int = 100) -> int:
        """Record the oath and give a number: the next one up (from #6), or once past #100 the
        lowest retired number. Someone already sworn keeps theirs; someone purged gets a new one."""
        row = self.vercenary(user_id)
        if row:
            return row["number"]
        in_use = {r["number"] for r in self._all("SELECT number FROM vercenaries WHERE purged_at IS NULL")}
        top = self._one("SELECT MAX(number) AS n FROM vercenaries")["n"] or first_number - 1
        number = top + 1
        if number > reuse_after:
            retired = sorted({r["number"] for r in self._all(
                "SELECT number FROM vercenaries WHERE purged_at IS NOT NULL")} - in_use)
            if retired:
                number = retired[0]
        self._run("INSERT INTO vercenaries(user_id, number, sworn_at, purged_at) VALUES(?, ?, ?, NULL) "
                  "ON CONFLICT(user_id) DO UPDATE SET number = excluded.number, sworn_at = excluded.sworn_at, "
                  "purged_at = NULL", (user_id, number, time.time()))
        return number

    def retire_vercenary(self, user_id: int) -> int | None:
        """A purge: their number is retired. Returns the number, if they had one."""
        row = self.vercenary(user_id)
        if not row:
            return None
        self._run("UPDATE vercenaries SET purged_at = ? WHERE user_id = ?", (time.time(), user_id))
        return row["number"]

    def gated_groups(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM groups WHERE gate_on = 1")

    def is_exempt(self, chat_id: int, user_id: int) -> bool:
        return self._one("SELECT 1 FROM gate_exempt WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)) is not None

    def exempt(self, chat_id: int) -> set[int]:
        return {r["user_id"] for r in self._all("SELECT user_id FROM gate_exempt WHERE chat_id = ?", (chat_id,))}

    def set_exempt(self, chat_id: int, user_id: int, on: bool) -> bool:
        if on:
            cur = self._run("INSERT OR IGNORE INTO gate_exempt(chat_id, user_id, added_at) VALUES(?, ?, ?)",
                            (chat_id, user_id, time.time()))
        else:
            cur = self._run("DELETE FROM gate_exempt WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
        return cur.rowcount > 0

    def add_pending(self, chat_id: int, user_id: int, welcome_message_id: int | None) -> None:
        self._run("INSERT OR REPLACE INTO gate_pending(chat_id, user_id, joined_at, welcome_message_id) "
                  "VALUES(?, ?, ?, ?)", (chat_id, user_id, time.time(), welcome_message_id))

    def pending(self, chat_id: int, user_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM gate_pending WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))

    def pending_for_user(self, user_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM gate_pending WHERE user_id = ?", (user_id,))

    def all_pending(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM gate_pending ORDER BY joined_at")

    def set_pending_reminder(self, chat_id: int, user_id: int, message_id: int | None) -> None:
        self._run("UPDATE gate_pending SET reminded_at = ?, reminder_message_id = ? WHERE chat_id = ? AND user_id = ?",
                  (time.time(), message_id, chat_id, user_id))

    def remove_pending(self, chat_id: int, user_id: int) -> None:
        self._run("DELETE FROM gate_pending WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))

    def premark(self, chat_id: int, username: str, kind: str, on: bool = True) -> None:
        if on:
            self._run("INSERT OR IGNORE INTO premarks(chat_id, username, kind, added_at) VALUES(?, ?, ?, ?)",
                      (chat_id, username.lower(), kind, time.time()))
        else:
            self._run("DELETE FROM premarks WHERE chat_id = ? AND username = ? AND kind = ?",
                      (chat_id, username.lower(), kind))

    def premarks(self, chat_id: int, kind: str) -> list[str]:
        return [r["username"] for r in self._all(
            "SELECT username FROM premarks WHERE chat_id = ? AND kind = ? ORDER BY username", (chat_id, kind))]

    def apply_premarks(self, chat_id: int, user_id: int, username: str | None) -> list[str]:
        """Someone marked by username before the bot saw them: mark them by ID now. Returns the kinds."""
        if not username:
            return []
        kinds = [r["kind"] for r in self._all(
            "SELECT kind FROM premarks WHERE chat_id = ? AND username = ?", (chat_id, username.lower()))]
        for kind in kinds:
            if kind == "ambassador":
                self.set_ambassador(chat_id, user_id, True)
            elif kind == "exempt":
                self.set_exempt(chat_id, user_id, True)
        if kinds:
            self._run("DELETE FROM premarks WHERE chat_id = ? AND username = ?", (chat_id, username.lower()))
        return kinds

    # ------------------------------------------------------------ ambassadors and raffles

    def find_member_id(self, chat_id: int, username: str) -> int | None:
        """The Telegram user ID of @username in this group, if the bot has seen them."""
        row = self._one(
            "SELECT m.user_id FROM members m LEFT JOIN users u ON u.user_id = m.user_id "
            "WHERE m.chat_id = ? AND m.user_id IS NOT NULL "
            "AND lower(COALESCE(m.username, u.username)) = lower(?)",
            (chat_id, username),
        )
        return row["user_id"] if row else None

    def ambassadors(self, chat_id: int) -> set[int]:
        return {r["user_id"] for r in self._all("SELECT user_id FROM ambassadors WHERE chat_id = ?", (chat_id,))}

    def set_ambassador(self, chat_id: int, user_id: int, on: bool) -> bool:
        """True if something changed."""
        if on:
            cur = self._run("INSERT OR IGNORE INTO ambassadors(chat_id, user_id, added_at) VALUES(?, ?, ?)",
                            (chat_id, user_id, time.time()))
        else:
            cur = self._run("DELETE FROM ambassadors WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
        return cur.rowcount > 0

    def save_raffle(self, **fields) -> int:
        keys = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self._run(f"INSERT INTO raffles({keys}) VALUES({marks})", tuple(fields.values()))
        return cur.lastrowid

    def raffles(self, chat_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM raffles WHERE chat_id = ? ORDER BY id", (chat_id,))

    def last_raffle(self, chat_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM raffles WHERE chat_id = ? ORDER BY id DESC LIMIT 1", (chat_id,))

    def raffles_without_results(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM raffles WHERE results_sent_at IS NULL ORDER BY id")

    def mark_raffle_results_sent(self, raffle_id: int) -> None:
        self._run("UPDATE raffles SET results_sent_at = ? WHERE id = ?", (time.time(), raffle_id))
