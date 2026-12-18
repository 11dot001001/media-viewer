"""Журнал удалений: «отпечатки» всех файлов, удалённых из папок (облака).

Сами файлы не хранятся — только то, по чему потом можно узнать их копию на телефоне:
дата съёмки, камера, разрешение, размер, SHA-1, перцептивные хэши и миниатюра для показа.
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS deleted(
  id INTEGER PRIMARY KEY,
  name TEXT, path TEXT, source TEXT,
  kind TEXT, size INTEGER, sha1 TEXT,
  ts REAL, ts_source TEXT, model TEXT, width INTEGER, height INTEGER, duration REAL,
  phash INTEGER, dhash INTEGER,
  deleted_at REAL,
  thumb BLOB
);
CREATE INDEX IF NOT EXISTS ix_deleted_ts ON deleted(ts);
CREATE INDEX IF NOT EXISTS ix_deleted_sha1 ON deleted(sha1);
CREATE TABLE IF NOT EXISTS cleanups(
  id INTEGER PRIMARY KEY,
  at REAL,
  source TEXT,          -- папка (или телефон в режиме «Телефон»), из корзины которой удаляли
  what TEXT,            -- cloud — файлы папки, phone — файлы на телефоне, ios_photos — объекты из «Фото»
  device TEXT,          -- имя телефона для what=phone или what=ios_photos
  files INTEGER, bytes INTEGER,
  estimated INTEGER NOT NULL DEFAULT 0  -- восстановлено из журнала (без парных RAW/Live)
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS phone_deletions(
  id INTEGER PRIMARY KEY, at REAL, finished REAL, device TEXT, path TEXT,
  sha1 TEXT, status TEXT NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS ios_deletion_receipts(
  token TEXT NOT NULL, capture INTEGER NOT NULL, PRIMARY KEY(token, capture)
);
CREATE INDEX IF NOT EXISTS ix_ios_cleanup_source ON cleanups(source, at) WHERE what='ios_photos';
CREATE INDEX IF NOT EXISTS ix_ios_deletion_finished ON phone_deletions(finished) WHERE status='ios_recently_deleted';
"""

FIELDS = ("name", "path", "source", "kind", "size", "sha1", "ts", "ts_source", "model", "width", "height",
          "duration", "phash", "dhash", "thumb")


class Journal:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.executescript(SCHEMA)
            self._backfill(c)

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=30)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            with c:
                yield c
        finally:
            c.close()

    def record(self, rows: list[dict]) -> None:
        if not rows:
            return
        now = time.time()
        with self.connect() as c:
            c.executemany(
                f"INSERT INTO deleted({', '.join(FIELDS)}, deleted_at) VALUES({', '.join('?' * len(FIELDS))}, ?)",
                [tuple(r.get(k) for k in FIELDS) + (now,) for r in rows])

    def _backfill(self, c) -> None:
        """Однократно (при первом запуске с учётом): история очисток из журнала удалений."""
        if c.execute("SELECT 1 FROM meta WHERE key='backfilled'").fetchone():
            return
        c.execute("""INSERT INTO cleanups(at, source, what, files, bytes, estimated)
                     SELECT MIN(deleted_at), source, 'cloud', COUNT(*), SUM(size), 1 FROM deleted
                     GROUP BY source, CAST(deleted_at / 60 AS INTEGER)""")
        c.execute("INSERT INTO meta(key, value) VALUES('backfilled', '1')")

    def record_cleanup(self, source: str, what: str, files: int, size: int, device: str | None = None) -> None:
        if not files:
            return
        with self.connect() as c:
            c.execute("INSERT INTO cleanups(at, source, what, device, files, bytes) VALUES(?, ?, ?, ?, ?, ?)",
                      (time.time(), source, what, device, files, size))

    def stats(self, source: str | None) -> dict:
        with self.connect() as c:
            totals = [dict(r) for r in c.execute(
                """SELECT source, what, SUM(files) AS files, SUM(bytes) AS bytes, COUNT(*) AS sessions,
                          MIN(at) AS first, MAX(at) AS last, MAX(estimated) AS estimated
                   FROM cleanups GROUP BY source, what ORDER BY MAX(at) DESC""")]
            history = [dict(r) for r in c.execute(
                "SELECT at, what, device, files, bytes, estimated FROM cleanups WHERE source=? ORDER BY at DESC LIMIT 100",
                (source,))] if source else []
        return {"totals": totals, "history": history}

    def count(self) -> int:
        with self.connect() as c:
            return c.execute("SELECT COUNT(*) FROM deleted").fetchone()[0]

    def begin_phone_delete(self, device, path, sha1):
        with self.connect() as c:
            return c.execute("INSERT INTO phone_deletions(at,device,path,sha1,status) VALUES(?,?,?,?, 'pending')",
                             (time.time(), device, path, sha1)).lastrowid

    def finish_phone_delete(self, aid, error):
        with self.connect() as c:
            c.execute("UPDATE phone_deletions SET finished=?,status=?,error=? WHERE id=?",
                      (time.time(), 'unconfirmed' if error else 'confirmed', error, aid))

    def phone_history(self):
        with self.connect() as c:
            return [dict(r) for r in c.execute('SELECT * FROM phone_deletions ORDER BY id DESC LIMIT 500')]

    def ios_deleted_files(self, source):
        with self.connect() as c:
            return [(row['path'], row['sha1']) for row in c.execute('''
                SELECT DISTINCT p.path, p.sha1 FROM cleanups AS cleanup
                JOIN phone_deletions AS p ON p.finished = cleanup.at
                WHERE cleanup.source = ? AND cleanup.what = 'ios_photos' AND p.status = 'ios_recently_deleted'
            ''', (source,))]

    def record_ios_deletion(self, source, token, items):
        """Record each verified Photos asset at most once for this QR list."""
        now = time.time()
        with self.connect() as c:
            recorded = []
            for capture, name, digest in items:
                inserted = c.execute('INSERT OR IGNORE INTO ios_deletion_receipts VALUES (?, ?)', (token, capture))
                if inserted.rowcount:
                    recorded.append((now, now, name, digest))
            if recorded:
                c.executemany('''INSERT INTO phone_deletions(at, finished, device, path, sha1, status)
                                 VALUES (?, ?, 'iPhone / Фото', ?, ?, 'ios_recently_deleted')''', recorded)
                c.execute('''INSERT INTO cleanups(at, source, what, device, files, bytes)
                             VALUES (?, ?, 'ios_photos', 'iPhone / Фото', ?, 0)''', (now, source, len(recorded)))
        return len(items)

    def fingerprints(self, *, latest_source: str | None = None) -> list[dict]:
        sql = """SELECT id, name, path, source, kind, size, sha1, ts, ts_source, model, width, height, duration,
                        phash, dhash, deleted_at FROM deleted"""
        params = ()
        if latest_source is not None:
            # record() assigns one timestamp to all fingerprints from a single cleanup.
            sql += """ WHERE source=? AND deleted_at=(SELECT MAX(deleted_at) FROM deleted WHERE source=?)
                       ORDER BY id"""
            params = (latest_source, latest_source)
        with self.connect() as c:
            return [dict(r) for r in c.execute(sql, params)]

    def thumb(self, jid: int) -> bytes | None:
        with self.connect() as c:
            r = c.execute("SELECT thumb FROM deleted WHERE id=?", (jid,)).fetchone()
            return r[0] if r else None
