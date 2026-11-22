"""On-disk message cache so a room opens with its history already there."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .parse import Line
from .state import RoomRow


class MessageCache:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                room_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                ts INTEGER NOT NULL,
                sender TEXT,
                sender_id TEXT,
                body TEXT,
                kind TEXT,
                mine INTEGER,
                reply_to TEXT,
                edited INTEGER,
                reactions TEXT,
                mxc TEXT,
                PRIMARY KEY (room_id, event_id)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS members (
                room_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                name TEXT,
                PRIMARY KEY (room_id, user_id)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS drafts (
                room_id TEXT PRIMARY KEY,
                text TEXT NOT NULL
            )
            """
        )
        self._db.execute("CREATE TABLE IF NOT EXISTS pins (room_id TEXT PRIMARY KEY)")
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS rooms (
                room_id TEXT PRIMARY KEY,
                name TEXT,
                preview TEXT,
                ts INTEGER,
                unread INTEGER,
                highlight INTEGER,
                encrypted INTEGER,
                invite INTEGER,
                direct INTEGER,
                pinned INTEGER
            )
            """
        )
        cols = {row[1] for row in self._db.execute("PRAGMA table_info(messages)")}
        if "media" not in cols:
            self._db.execute("ALTER TABLE messages ADD COLUMN media TEXT")
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS locked (
                room_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (room_id, event_id)
            )
            """
        )
        self._db.commit()

    def load_tail(self, room_id: str, count: int) -> list[Line]:
        return self.load(room_id, count)

    def load(self, room_id: str, newest: int | None = None) -> list[Line]:
        query = """
            SELECT event_id, sender, sender_id, body, ts, kind, mine,
                   reply_to, edited, reactions, mxc, media
            FROM messages WHERE room_id = ?
        """
        with self._lock:
            if newest:
                rows = self._db.execute(
                    query + " ORDER BY ts DESC, event_id DESC LIMIT ?",
                    (room_id, newest),
                ).fetchall()
                rows.reverse()
            else:
                rows = self._db.execute(query + " ORDER BY ts, event_id", (room_id,)).fetchall()
        lines = []
        for row in rows:
            reactions = json.loads(row[9] or "{}")
            media = json.loads(row[11]) if row[11] else None
            lines.append(
                Line(
                    event_id=row[0],
                    sender=row[1] or "",
                    sender_id=row[2] or "",
                    body=row[3] or "",
                    ts=row[4] or 0,
                    kind=row[5] or "text",
                    mine=bool(row[6]),
                    reply_to=row[7],
                    edited=bool(row[8]),
                    reactions=reactions,
                    mxc=row[10],
                    media=media if isinstance(media, dict) else None,
                )
            )
        return lines

    def save(self, room_id: str, lines: list[Line]) -> None:
        with self._lock:
            for line in lines:
                if not line.event_id or line.event_id.startswith("~local"):
                    continue
                self._db.execute(
                    """
                    INSERT INTO messages (
                        room_id, event_id, ts, sender, sender_id, body, kind,
                        mine, reply_to, edited, reactions, mxc, media
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(room_id, event_id) DO UPDATE SET
                        ts=excluded.ts, sender=excluded.sender, sender_id=excluded.sender_id,
                        body=excluded.body, kind=excluded.kind, mine=excluded.mine,
                        reply_to=excluded.reply_to, edited=excluded.edited,
                        reactions=excluded.reactions, mxc=excluded.mxc,
                        media=excluded.media
                    """,
                    (
                        room_id,
                        line.event_id,
                        line.ts,
                        line.sender,
                        line.sender_id,
                        line.body,
                        line.kind,
                        int(line.mine),
                        line.reply_to,
                        int(line.edited),
                        json.dumps(line.reactions),
                        line.mxc,
                        json.dumps(line.media) if line.media else None,
                    ),
                )
            self._db.commit()

    def clear_room(self, room_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM messages WHERE room_id = ?", (room_id,))
            self._db.commit()

    def save_members(self, room_id: str, names: dict[str, str]) -> None:
        with self._lock:
            for user_id, name in names.items():
                self._db.execute(
                    """
                    INSERT INTO members (room_id, user_id, name) VALUES (?, ?, ?)
                    ON CONFLICT(room_id, user_id) DO UPDATE SET name=excluded.name
                    """,
                    (room_id, user_id, name),
                )
            self._db.commit()

    def load_members(self, room_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT user_id, name FROM members WHERE room_id = ?",
                (room_id,),
            ).fetchall()
        return {user_id: name or "" for user_id, name in rows}

    def load_draft(self, room_id: str) -> str:
        with self._lock:
            row = self._db.execute("SELECT text FROM drafts WHERE room_id = ?", (room_id,)).fetchone()
        return row[0] if row and row[0] else ""

    def save_draft(self, room_id: str, text: str) -> None:
        with self._lock:
            if text.strip():
                self._db.execute(
                    """
                    INSERT INTO drafts (room_id, text) VALUES (?, ?)
                    ON CONFLICT(room_id) DO UPDATE SET text = excluded.text
                    """,
                    (room_id, text),
                )
            else:
                self._db.execute("DELETE FROM drafts WHERE room_id = ?", (room_id,))
            self._db.commit()

    def pins(self) -> set[str]:
        with self._lock:
            rows = self._db.execute("SELECT room_id FROM pins").fetchall()
        return {row[0] for row in rows}

    def load_rooms(self) -> list[RoomRow]:
        with self._lock:
            rows = self._db.execute(
                """
                SELECT room_id, name, preview, ts, unread, highlight,
                       encrypted, invite, direct, pinned
                FROM rooms
                """
            ).fetchall()
        return [
            RoomRow(
                room_id=row[0],
                name=row[1] or "",
                preview=row[2] or "",
                ts=row[3] or 0,
                unread=row[4] or 0,
                highlight=row[5] or 0,
                encrypted=bool(row[6]),
                invite=bool(row[7]),
                direct=bool(row[8]),
                pinned=bool(row[9]),
            )
            for row in rows
        ]

    def save_rooms(self, rows: list[RoomRow]) -> None:
        with self._lock:
            self._db.execute("DELETE FROM rooms")
            self._db.executemany(
                """
                INSERT INTO rooms (
                    room_id, name, preview, ts, unread, highlight,
                    encrypted, invite, direct, pinned
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row.room_id,
                        row.name,
                        row.preview,
                        row.ts,
                        row.unread,
                        row.highlight,
                        int(row.encrypted),
                        int(row.invite),
                        int(row.direct),
                        int(row.pinned),
                    )
                    for row in rows
                ],
            )
            self._db.commit()

    def save_locked(self, room_id: str, source: dict) -> None:
        event_id = source.get("event_id") or ""
        if not event_id:
            return
        with self._lock:
            self._db.execute(
                """
                INSERT INTO locked (room_id, event_id, source) VALUES (?, ?, ?)
                ON CONFLICT(room_id, event_id) DO UPDATE SET source=excluded.source
                """,
                (room_id, event_id, json.dumps(source)),
            )
            self._db.commit()

    def load_locked(self, room_id: str) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT source FROM locked WHERE room_id = ?",
                (room_id,),
            ).fetchall()
        out = []
        for (raw,) in rows:
            try:
                source = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(source, dict):
                out.append(source)
        return out

    def rooms_needing_keys(self) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                """
                SELECT room_id FROM locked
                UNION SELECT room_id FROM messages WHERE kind = 'encrypted'
                """
            ).fetchall()
        return [row[0] for row in rows]

    def drop_locked(self, room_id: str, event_id: str) -> None:
        with self._lock:
            self._db.execute(
                "DELETE FROM locked WHERE room_id = ? AND event_id = ?",
                (room_id, event_id),
            )
            self._db.commit()

    def forget_room(self, room_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM rooms WHERE room_id = ?", (room_id,))
            self._db.commit()

    def set_pin(self, room_id: str, pinned: bool) -> None:
        with self._lock:
            if pinned:
                self._db.execute("INSERT OR IGNORE INTO pins (room_id) VALUES (?)", (room_id,))
            else:
                self._db.execute("DELETE FROM pins WHERE room_id = ?", (room_id,))
            self._db.commit()
