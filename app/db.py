import sqlite3
import datetime as dt

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY, at TEXT, sender TEXT, status TEXT, unlimited INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS credit (
    id INTEGER PRIMARY KEY, set_at TEXT, amount_usd REAL, alerted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY,
    source TEXT, region TEXT, url TEXT UNIQUE, title TEXT, summary TEXT,
    published TEXT, fetched_at TEXT, body TEXT
);
CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT, finished_at TEXT, status TEXT, message TEXT,
    input_tokens INTEGER DEFAULT 0, output_tokens INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY,
    run_id INTEGER, rank INTEGER, section TEXT, headline TEXT, body TEXT,
    sources TEXT
);
CREATE TABLE IF NOT EXISTS subscribers (
    email TEXT PRIMARY KEY, subscribed_at TEXT
);
CREATE TABLE IF NOT EXISTS pending_subscribers (
    email TEXT PRIMARY KEY, code TEXT, requested_at TEXT
);
CREATE TABLE IF NOT EXISTS inbox_log (
    id INTEGER PRIMARY KEY, at TEXT, sender TEXT, action TEXT
);
CREATE TABLE IF NOT EXISTS feed_status (
    url TEXT PRIMARY KEY, source TEXT, last_checked TEXT, ok INTEGER,
    items INTEGER, error TEXT
);
"""


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# Fulltextindex för artiklarna, så att frågor kan söka i ett arkiv med hundratusentals artiklar (version 33).
# Indexet följer tabellen articles via triggers. remove_diacritics 0: å, ä och ö är egna bokstäver.
FTS = """
CREATE VIRTUAL TABLE articles_fts USING fts5(
    title, summary, body, content='articles', content_rowid='id', tokenize='unicode61 remove_diacritics 0'
);
CREATE TRIGGER articles_fts_ins AFTER INSERT ON articles BEGIN
    INSERT INTO articles_fts(rowid, title, summary, body) VALUES (new.id, new.title, new.summary, new.body);
END;
CREATE TRIGGER articles_fts_del AFTER DELETE ON articles BEGIN
    INSERT INTO articles_fts(articles_fts, rowid, title, summary, body)
    VALUES ('delete', old.id, old.title, old.summary, old.body);
END;
CREATE TRIGGER articles_fts_upd AFTER UPDATE ON articles BEGIN
    INSERT INTO articles_fts(articles_fts, rowid, title, summary, body)
    VALUES ('delete', old.id, old.title, old.summary, old.body);
    INSERT INTO articles_fts(rowid, title, summary, body) VALUES (new.id, new.title, new.summary, new.body);
END;
INSERT INTO articles_fts(articles_fts) VALUES ('rebuild');
"""


def init():
    with connect() as conn:
        conn.executescript(SCHEMA)
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='articles_fts'").fetchone():
            conn.executescript(FTS)  # skapar indexet och bygger det från befintliga artiklar
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(runs)")]
        if "debug" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN debug TEXT")
        if "billing_error" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN billing_error INTEGER DEFAULT 0")
        if "health" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN health TEXT")
        if "cost_usd" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN cost_usd REAL")  # NULL = okänd (före version 28)
        if "cost_alert" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN cost_alert INTEGER DEFAULT 0")
        story_cols = [r["name"] for r in conn.execute("PRAGMA table_info(stories)")]
        if "update_of" not in story_cols:
            conn.execute("ALTER TABLE stories ADD COLUMN update_of INTEGER")  # id i stories för nyheten som uppdateras
        if "article_ids" not in story_cols:
            conn.execute("ALTER TABLE stories ADD COLUMN article_ids TEXT")  # JSON-lista med id i articles (version 33)
        q_cols = [r["name"] for r in conn.execute("PRAGMA table_info(questions)")]
        for col in ("question TEXT", "answer TEXT", "message_id TEXT", "parent_id INTEGER"):  # version 34
            if col.split()[0] not in q_cols:
                conn.execute(f"ALTER TABLE questions ADD COLUMN {col}")
        sub_cols = [r["name"] for r in conn.execute("PRAGMA table_info(subscribers)")]
        if "sections" not in sub_cols:
            conn.execute("ALTER TABLE subscribers ADD COLUMN sections TEXT")  # kommaseparerad lista, NULL = alla


def cleanup(conn):
    """Tar bort gamla artiklar (KEEP_ARTICLES_DAYS), obekräftade prenumerationer och gamla körningar (KEEP_STORIES_DAYS).

    0 eller lägre betyder att artiklar respektive körningar och utskickade nyheter aldrig raderas.
    """
    now = dt.datetime.now(dt.timezone.utc)
    a_cut = (now - dt.timedelta(days=config.KEEP_ARTICLES_DAYS)).isoformat(timespec="seconds")
    p_cut = (now - dt.timedelta(days=config.CONFIRM_DAYS)).isoformat(timespec="seconds")
    if config.KEEP_ARTICLES_DAYS > 0:
        conn.execute("DELETE FROM articles WHERE fetched_at < ?", (a_cut,))
    conn.execute("DELETE FROM pending_subscribers WHERE requested_at < ?", (p_cut,))
    # Frågornas och svarens text behövs bara för följdfrågor
    q_cut = (now - dt.timedelta(days=config.ASK_CONTEXT_DAYS)).isoformat(timespec="seconds")
    conn.execute("UPDATE questions SET question=NULL, answer=NULL WHERE at < ? AND question IS NOT NULL", (q_cut,))
    if config.KEEP_STORIES_DAYS <= 0:
        conn.commit()
        return
    r_cut = (now - dt.timedelta(days=config.KEEP_STORIES_DAYS)).isoformat(timespec="seconds")
    conn.execute("DELETE FROM questions WHERE at < ?", (r_cut,))
    old = [r["id"] for r in conn.execute("SELECT id FROM runs WHERE started_at < ?", (r_cut,))]
    for rid in old:
        conn.execute("DELETE FROM stories WHERE run_id = ?", (rid,))
        conn.execute("DELETE FROM runs WHERE id = ?", (rid,))
    conn.commit()
