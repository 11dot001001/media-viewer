"""Match a completed iPhone Favorites export to local media in the background."""

import json
import logging
import sqlite3
import threading
from contextlib import closing
from functools import lru_cache

from .ios_handoff import FAVORITES_REPORT, SHA1


@lru_cache(maxsize=4)
def _read_report(path, modified, length):
    report = json.loads(path.read_text(encoding='utf-8'))
    hashes = report['sha1']
    if not isinstance(hashes, list) or not all(isinstance(h, str) and SHA1.fullmatch(h) for h in hashes):
        raise ValueError('Invalid Favorites report')
    sizes = report.get('sizes')
    # Older reports and reports with a missing size still support exact matches.
    size_filter = (frozenset(sizes) if isinstance(sizes, list) and len(sizes) == len(hashes)
                   and all(type(size) is int and size > 0 for size in sizes) else None)
    return report.get('received_at'), len(hashes), frozenset(hashes), size_filter


class FavoritesMatcher:
    def __init__(self, library):
        self.library = library
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._job = None
        self._key = None
        self._state = {'ids': [], 'phase': 'idle', 'checked': 0, 'total': 0}

    def stop(self):
        self._stop.set()

    def snapshot(self):
        library = self.library
        path = library.data_dir / FAVORITES_REPORT
        state = {'source': library.title, 'imported': None, 'received_at': None, 'ids': [],
                 'phase': 'idle', 'checked': 0, 'total': 0}
        try:
            stat = path.stat()
            modified, length = stat.st_mtime_ns, stat.st_size
            received, imported, hashes, sizes = _read_report(path, modified, length)
        except FileNotFoundError:
            return state
        except (OSError, ValueError, KeyError, TypeError):
            return {**state, 'phase': 'error'}

        key = modified, length, library.status['started']
        state.update(imported=imported, received_at=received)
        with self._lock:
            if self._key != key and not self._stop.is_set():
                # The file scan owns index changes. Use its finished snapshot.
                if library.scanning or (self._job is not None and self._job.is_alive()):
                    return {**state, 'phase': 'waiting'}
                self._key = key
                self._state = {'ids': [], 'phase': 'matching', 'checked': 0, 'total': 0}
                self._job = threading.Thread(target=self._match, args=(hashes, sizes), daemon=True,
                                             name='ios-favorites-match')
                self._job.start()
            return {**state, **self._state}

    def _update(self, **fields):
        with self._lock:
            self._state.update(fields)

    def _match(self, hashes, sizes):
        # Import here because Library owns FavoritesMatcher and defines these file helpers.
        from .library import CLOUD_ONLY_ATTRS, _file_signature

        library = self.library
        ids = set()
        try:
            if not hashes:
                self._update(phase='done')
                return
            with closing(library.connect()) as connection:
                rows = connection.execute('''SELECT COALESCE(m.parent_id, m.id) AS tile, m.path, m.size, m.mtime,
                        COALESCE(cache.sha1, CASE WHEN ? AND m.parent_id IS NULL THEN m.sha1 END) AS sha1
                    FROM media m LEFT JOIN ios_favorite_hashes cache
                    ON m.path=cache.path AND m.size=cache.size AND m.mtime=cache.mtime
                    WHERE m.kind='image' ''', (library.kind == 'folder',)).fetchall()
                candidates = []
                for row in rows:
                    if row['sha1'] in hashes:
                        ids.add(row['tile'])
                    elif row['sha1'] is None and (sizes is None or row['size'] in sizes):
                        candidates.append(row)
                total = len(candidates)
                self._update(ids=sorted(ids), total=total)
                pending = []
                for done, row in enumerate(candidates, 1):
                    if self._stop.is_set():
                        return
                    # PhoneLibrary.local_path can download from the USB device.
                    path = library.root / row['path']
                    try:
                        before = path.stat()
                        if (before.st_size != row['size'] or before.st_mtime != row['mtime'] or
                                getattr(before, 'st_file_attributes', 0) & CLOUD_ONLY_ATTRS):
                            continue
                        digest = library._sha1(path)
                        if _file_signature(path.stat()) != _file_signature(before):
                            continue
                    except OSError:
                        continue
                    pending.append((row['path'], row['size'], row['mtime'], digest))
                    if digest in hashes:
                        ids.add(row['tile'])
                    if len(pending) >= 32:
                        self._save_hashes(connection, pending)
                        pending.clear()
                        self._update(ids=sorted(ids), checked=done)
                self._save_hashes(connection, pending)
            self._update(ids=sorted(ids), phase='done', checked=total)
        except (OSError, ValueError, sqlite3.Error):
            logging.getLogger('uvicorn.error').exception('Could not match iPhone Favorites')
            self._update(phase='error')

    @staticmethod
    def _save_hashes(connection, rows):
        if not rows:
            return
        with connection:
            connection.executemany('''INSERT INTO ios_favorite_hashes(path, size, mtime, sha1) VALUES (?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, sha1=excluded.sha1''', rows)
