"""Single-host, append-only run journal. Persist an intent before every broker write."""

from contextlib import contextmanager
import hashlib
import json
import sqlite3

from .settings import Halt


class Journal:
    def __init__(self, db):
        self.db = db

    def record(self, event, **fields):
        with self.db:
            self.db.execute("INSERT INTO events(kind, detail) VALUES(?, ?)",
                            (event, json.dumps(fields, default=str)))

    def last(self):
        row = self.db.execute(
            "SELECT kind, detail FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
        if not row:
            return {}
        kind, data = row
        if kind != "complete":
            order_id = json.loads(data).get("order_id", "unknown")
            raise Halt(f"Unresolved Schwab execution ({kind}, ID {order_id}). Review orders and journal "
                       "before running rotation recover.")
        return json.loads(data)

    def previous(self):
        row = self.db.execute(
            "SELECT detail FROM events WHERE kind='complete' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        return json.loads(row[0]) if row else {}


@contextmanager
def journal(settings):
    settings.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = settings.root / (settings.mode + ".sqlite3")
    db = sqlite3.connect(path, timeout=0)
    try:
        # EXCLUSIVE locking mode retains the file lock across intent commits.
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN EXCLUSIVE")
        db.execute("CREATE TABLE IF NOT EXISTS owner (identity TEXT NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            created_utc TEXT DEFAULT CURRENT_TIMESTAMP, kind TEXT NOT NULL, detail TEXT NOT NULL
        )""")
        identity = hashlib.sha256((settings.mode + settings.account).encode()).hexdigest()
        owner = db.execute("SELECT identity FROM owner").fetchone()
        if owner is None:
            db.execute("INSERT INTO owner VALUES(?)", (identity,))
        elif owner[0] != identity:
            if db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
                raise Halt("Rotation journal belongs to a different account")
            # Failed first-time setup must not bind an empty journal to a typo.
            db.execute("UPDATE owner SET identity=?", (identity,))
        db.commit()
        yield Journal(db)
    except sqlite3.Error:
        raise Halt("Rotation journal locked or unavailable. Check for another runner.") from None
    finally:
        db.close()
