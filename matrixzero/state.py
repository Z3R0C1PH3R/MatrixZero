"""Shared UI state. The network thread and the screen thread both touch it."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from .parse import Line


@dataclass
class RoomRow:
    room_id: str
    name: str
    preview: str
    ts: int = 0
    unread: int = 0
    highlight: int = 0
    encrypted: bool = False
    invite: bool = False
    direct: bool = False
    pinned: bool = False


@dataclass
class State:
    phase: str = "boot"  # boot, login, rooms, chat, image, capture, people, info
    status: str = "Starting"
    toast: str = ""
    toast_until: float = 0.0
    me: str = ""
    device_id: str = ""
    busy: bool = False
    fields: list[str] = field(default_factory=lambda: ["matrix.org", "", ""])
    field_i: int = 0
    carets: list[int] = field(default_factory=lambda: [10, 0, 0])
    login_code: dict | None = None  # empty while the server is asked for a code
    rooms: list[RoomRow] = field(default_factory=list)
    cursor: int = 0
    filter: str = ""
    filtering: bool = False
    room_id: str = ""
    title: str = ""
    encrypted: bool = False
    lines: list[Line] = field(default_factory=list)
    selected: int = 0
    composer: str = ""
    composer_on: bool = False
    composer_i: int = 0
    reply_id: str | None = None
    reply_preview: str = ""
    edit_id: str | None = None
    typing: list[str] = field(default_factory=list)
    modal: dict | None = None
    image: object | None = None
    help: bool = False
    help_scroll: int = 0
    quit: bool = False
    syncing: bool = False
    verify_tx: str = ""
    people: list[tuple[str, str]] = field(default_factory=list)
    people_i: int = 0
    info_rows: list[str] = field(default_factory=list)
    info_i: int = 0
    read_marker: str = ""
    loading_history: bool = False
    capture: str = ""  # starting, photo, review, audio
    capture_since: float = 0.0
    capture_level: float = 0.0
    playing: str = ""

    def toast_msg(self, text: str, seconds: float = 3.5) -> None:
        self.toast = text
        self.toast_until = time.time() + seconds

    def filtered_rooms(self) -> list[RoomRow]:
        needle = self.filter.strip().lower()
        if not needle:
            return self.rooms
        return [room for room in self.rooms if needle in room.name.lower() or needle in room.preview.lower()]


class Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.data = State()

    def toast(self, text: str, seconds: float = 3.5) -> None:
        with self.lock:
            self.data.toast_msg(text, seconds)
