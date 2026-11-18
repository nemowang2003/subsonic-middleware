"""Durable track metadata and ordered playlists."""

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS tracks (
                    id TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    duration INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS playlists (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    comment TEXT NOT NULL DEFAULT '',
                    public INTEGER NOT NULL DEFAULT 0,
                    created TEXT NOT NULL,
                    changed TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS playlist_entries (
                    playlist_id TEXT NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    track_id TEXT NOT NULL REFERENCES tracks(id),
                    PRIMARY KEY (playlist_id, position)
                );
                COMMIT;
            """)

    @contextmanager
    def _connection(self, *, write=False):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def save_tracks(self, tracks):
        if not tracks:
            return
        with self._connection(write=True) as db:
            db.executemany("""
                INSERT INTO tracks(id, value, duration) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    value = json_patch(tracks.value, excluded.value),
                    duration = excluded.duration
            """, [(track["id"], json.dumps(track, ensure_ascii=False), track["duration"]) for track in tracks])

    def get_track(self, track_id):
        with self._connection() as db:
            row = db.execute("SELECT value FROM tracks WHERE id = ?", (track_id,)).fetchone()
            return json.loads(row["value"]) if row else None

    def list_tracks(self, offset, count):
        with self._connection() as db:
            rows = db.execute("SELECT value FROM tracks ORDER BY id LIMIT ? OFFSET ?", (count, offset))
            return [json.loads(row["value"]) for row in rows]

    @staticmethod
    def _summaries(db, playlist_id=None):
        rows = db.execute("""
            SELECT p.*, COUNT(e.track_id) AS songCount, COALESCE(SUM(t.duration), 0) AS duration
            FROM playlists p
            LEFT JOIN playlist_entries e ON p.id = e.playlist_id
            LEFT JOIN tracks t ON t.id = e.track_id
            WHERE p.id = COALESCE(?, p.id)
            GROUP BY p.id
            ORDER BY p.created, p.id
        """, (playlist_id,))
        return [dict(row) | {"public": bool(row["public"])} for row in rows]

    @classmethod
    def _playlist(cls, db, playlist_id):
        summaries = cls._summaries(db, playlist_id)
        if not summaries:
            return None
        rows = db.execute("""
            SELECT t.value FROM playlist_entries e JOIN tracks t ON t.id = e.track_id
            WHERE e.playlist_id = ? ORDER BY e.position
        """, (playlist_id,))
        return summaries[0] | {"entry": [json.loads(row["value"]) for row in rows]}

    @staticmethod
    def _replace_entries(db, playlist_id, song_ids):
        for song_id in dict.fromkeys(song_ids):
            if db.execute("SELECT 1 FROM tracks WHERE id = ?", (song_id,)).fetchone() is None:
                raise KeyError(song_id)
        db.execute("DELETE FROM playlist_entries WHERE playlist_id = ?", (playlist_id,))
        db.executemany(
            "INSERT INTO playlist_entries (playlist_id, position, track_id) VALUES (?, ?, ?)",
            [(playlist_id, position, song_id) for position, song_id in enumerate(song_ids)],
        )

    def playlists(self):
        with self._connection() as db:
            return self._summaries(db)

    def playlist(self, playlist_id):
        with self._connection() as db:
            return self._playlist(db, playlist_id)

    def create_playlist(self, name, song_ids, playlist_id=None):
        if (playlist_id is None and name is None) or (name is not None and not name.strip()):
            raise ValueError("Playlist name is required")
        now = datetime.now(UTC).isoformat()
        with self._connection(write=True) as db:
            if playlist_id is None:
                playlist_id = uuid.uuid4().hex
                db.execute(
                    "INSERT INTO playlists (id, name, created, changed) VALUES (?, ?, ?, ?)",
                    (playlist_id, name, now, now),
                )
            elif not db.execute(
                "UPDATE playlists SET name = COALESCE(?, name), changed = ? WHERE id = ?",
                (name, now, playlist_id),
            ).rowcount:
                raise KeyError(playlist_id)
            self._replace_entries(db, playlist_id, song_ids)
            return self._playlist(db, playlist_id)

    def update_playlist(self, playlist_id, *, name=None, comment=None, public=None, remove, add):
        if name is not None and not name.strip():
            raise ValueError("Playlist name is required")
        with self._connection(write=True) as db:
            playlist = self._playlist(db, playlist_id)
            if playlist is None:
                raise KeyError(playlist_id)
            current = [item["id"] for item in playlist["entry"]]
            indices = set(remove)
            if any(index < 0 or index >= len(current) for index in indices):
                raise ValueError("Playlist index is out of bounds")
            if indices or add:
                kept = [song_id for index, song_id in enumerate(current) if index not in indices]
                self._replace_entries(db, playlist_id, kept + add)
            db.execute("""
                UPDATE playlists SET name = COALESCE(?, name), comment = COALESCE(?, comment),
                    public = COALESCE(?, public), changed = ? WHERE id = ?
            """, (name, comment, public, datetime.now(UTC).isoformat(), playlist_id))

    def delete_playlist(self, playlist_id):
        with self._connection(write=True) as db:
            if not db.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,)).rowcount:
                raise KeyError(playlist_id)
