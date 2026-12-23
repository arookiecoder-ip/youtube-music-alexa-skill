"""SQLite schema and lazy initialization for the web player and Jam."""
import sqlite3
import threading


def connect(filename):
    conn = sqlite3.connect(filename, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


class SchemaReady:
    """Run a repository migration once per database, retrying after failures."""

    def __init__(self, initialize, key):
        self._initialize = initialize
        self._key = key
        self._ready = object()
        self._lock = threading.Lock()

    def __call__(self):
        key = self._key()
        if key == self._ready:
            return
        with self._lock:
            if key != self._ready:
                self._initialize()
                self._ready = key


def initialize(database):
    with database() as conn:
        # Serialize schema inspections with ALTERs, including across processes.
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS web_sessions (
                sid TEXT PRIMARY KEY,
                created_at REAL
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS kv (
                k TEXT PRIMARY KEY,
                v TEXT
            )
        ''')
        # Artist subscriptions are authoritative in YouTube Music. Remove
        # records written by older releases so stale local follows can never
        # appear in the library after an upgrade.
        migration = conn.execute(
            "SELECT v FROM kv WHERE k = 'artist_subscription_migration_v2'"
        ).fetchone()
        if migration is None:
            conn.execute("DELETE FROM kv WHERE k IN ('subscribed_artists', 'unsubscribed_artists')")
            conn.execute(
                "INSERT INTO kv (k, v) VALUES ('artist_subscription_migration_v2', '1')"
            )
        conn.execute('''
            CREATE TABLE IF NOT EXISTS jam_tokens (
                token TEXT PRIMARY KEY,
                created_at REAL,
                user_id TEXT
            )
        ''')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(jam_tokens)')}
        for column in ('user_id', 'invite'):
            if column not in columns:
                conn.execute(f'ALTER TABLE jam_tokens ADD COLUMN {column} TEXT')
        conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS jam_invite ON jam_tokens(invite)')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                uuid TEXT PRIMARY KEY,
                playlist_id TEXT NOT NULL,
                video_id TEXT NOT NULL,
                thumbnail_url TEXT DEFAULT '',
                UNIQUE(playlist_id, video_id)
            )
        ''')
