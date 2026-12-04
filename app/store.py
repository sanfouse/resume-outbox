import sqlite3
import time
from pathlib import Path


class Store:
    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.conn = sqlite3.connect(directory / "outbox.sqlite3")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS resumes (
                id INTEGER PRIMARY KEY, filename TEXT NOT NULL, original BLOB NOT NULL,
                text TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1), required TEXT DEFAULT '', excluded TEXT DEFAULT '',
                background INTEGER DEFAULT 0, auto_since REAL DEFAULT 0,
                resume INTEGER REFERENCES resumes(id), preview INTEGER REFERENCES resumes(id),
                last_scan REAL DEFAULT 0, flood_until REAL DEFAULT 0
            );
            INSERT OR IGNORE INTO settings (id) VALUES (1);
            CREATE TABLE IF NOT EXISTS connections (
                id INTEGER PRIMARY KEY CHECK(id=1),
                api_id TEXT NOT NULL DEFAULT '', api_hash TEXT NOT NULL DEFAULT '',
                deepseek_key TEXT NOT NULL DEFAULT ''
            );
            INSERT OR IGNORE INTO connections (id) VALUES (1);
            CREATE TABLE IF NOT EXISTS ai_config (
                id INTEGER PRIMARY KEY CHECK(id=1), url TEXT NOT NULL,
                model TEXT NOT NULL, auth TEXT NOT NULL, api_key TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, username TEXT, cursor INTEGER DEFAULT 0,
                start_at REAL NOT NULL, active INTEGER DEFAULT 1, error TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY, source INTEGER NOT NULL REFERENCES sources(id), msg INTEGER NOT NULL,
                posted REAL NOT NULL, url TEXT NOT NULL, post TEXT NOT NULL, author INTEGER,
                resume INTEGER NOT NULL REFERENCES resumes(id), state TEXT NOT NULL DEFAULT 'pending',
                title TEXT DEFAULT '', evidence TEXT DEFAULT '', target TEXT DEFAULT '',
                letter TEXT DEFAULT '', note TEXT DEFAULT '', UNIQUE(source,msg)
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, item INTEGER NOT NULL REFERENCES items(id), kind TEXT NOT NULL,
                target TEXT NOT NULL, letter TEXT NOT NULL, automatic INTEGER NOT NULL,
                random_id INTEGER NOT NULL UNIQUE, state TEXT DEFAULT 'queued', detail TEXT DEFAULT '',
                peer INTEGER, sent_at REAL, UNIQUE(item,kind)
            );
            CREATE INDEX IF NOT EXISTS items_state ON items(state,id);
            CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state,id);
        """)
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(settings)")}
        if "processing_paused" not in columns:
            self.conn.execute("ALTER TABLE settings ADD COLUMN processing_paused INTEGER NOT NULL DEFAULT 0")
            self.conn.commit()
        for table, column, definition in (
            ("sources", "reload_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("items", "auto_eligible", "INTEGER NOT NULL DEFAULT 1"),
        ):
            columns = {row["name"] for row in self.conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        self.conn.commit()
        # Only a job which crossed the sendMedia boundary has an ambiguous outcome.
        self.run(
            "UPDATE jobs SET state='unknown', detail='Проверьте переписку в Telegram.' WHERE state='sending'"
        )

    def run(self, sql, args=()):
        with self.conn:
            return self.conn.execute(sql, args)

    def all(self, sql, args=()):
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def settings(self):
        return self.one("SELECT * FROM settings WHERE id=1")

    def ingest(self, source, message, resume, keep, auto_eligible=True):
        with self.conn:
            if keep:
                self.conn.execute(
                    """INSERT OR IGNORE INTO items
                    (source,msg,posted,url,post,author,resume,auto_eligible) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        source,
                        message.id,
                        message.date.timestamp(),
                        message.url,
                        message.text,
                        message.author,
                        resume,
                        int(auto_eligible),
                    ),
                )
            self.conn.execute(
                "UPDATE sources SET cursor=max(cursor,?), error='' WHERE id=?",
                (message.id, source),
            )

    def pause(self, seconds):
        self.run(
            "UPDATE settings SET flood_until=max(flood_until,?)",
            (time.time() + seconds,),
        )

    def cards(self, tab, offset=0, limit=30, *, statuses=()):
        states = [s for s in GROUPS[tab] if not statuses or s in statuses]
        placeholders = ",".join("?" for _ in states)
        return self.all(
            """SELECT * FROM (
            SELECT i.*, s.title AS source_name, r.filename, coalesce(j.state,i.state) AS status,
                   j.detail AS delivery_note, j.peer, j.target AS delivered_target,
                   t.state AS test_state, t.detail AS test_detail
            FROM items i JOIN sources s ON s.id=i.source JOIN resumes r ON r.id=i.resume
            LEFT JOIN jobs j ON j.item=i.id AND j.kind='apply'
            LEFT JOIN jobs t ON t.item=i.id AND t.kind='test'
        ) WHERE status IN ("""
            + placeholders
            + ") ORDER BY posted DESC,id DESC LIMIT ? OFFSET ?",
            (*states, limit, offset),
        )

    def status_counts(self):
        rows = self.all("""SELECT coalesce(j.state,i.state) AS status, count(*) AS n FROM items i
            LEFT JOIN jobs j ON j.item=i.id AND j.kind='apply' GROUP BY status""")
        return {r["status"]: r["n"] for r in rows}

    def counts(self):
        return tab_totals(self.status_counts())


GROUPS = {
    "queue": (
        "draft",
        "pending",
        "analysis_error",
        "queued",
        "sending",
        "unknown",
        "failed",
    ),
    "sent": ("sent",),
    "skipped": ("skipped",),
}
STATUS_LABELS = {
    "draft": "Черновик",
    "pending": "Разбирается",
    "analysis_error": "Ошибка разбора",
    "queued": "В очереди",
    "sending": "Отправляется",
    "unknown": "Проверить отправку",
    "sent": "Отправлено",
    "skipped": "Пропущено",
    "failed": "Ошибка отправки",
}


def tab_totals(status_counts):
    return {
        tab: sum(status_counts.get(s, 0) for s in states)
        for tab, states in GROUPS.items()
    }
