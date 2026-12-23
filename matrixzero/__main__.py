"""Run Matrix Zero on the Cardputer Zero panel."""

from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .engine import data_dir, run as run_matrix
from .keys import Keyboard
from .parse import Line
from .screen import Screen
from .state import RoomRow, State, Store
from .ui import on_key, render, wants_nav_letters


def _configure_log() -> None:
    from logging.handlers import RotatingFileHandler

    path = data_dir() / "matrixzero.log"
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # nio writes a line for every timeline event it sees.
    logging.getLogger("nio.rooms").setLevel(logging.WARNING)


def _demo(which: str) -> State:
    now = int(time.time() * 1000)
    st = State()
    st.me = "@ada:matrix.org"
    st.device_id = "CARDPUTER"
    st.rooms = [
        RoomRow("!a:matrix.org", "General", "bob: keypad map is in the image", now, 3, 1, False),
        RoomRow("!b:matrix.org", "Ada", "see you at the dock", now - 60000, 0, 0, True, direct=True),
        RoomRow("!c:matrix.org", "News", "weekly: the radio build", now - 3600000, 12, 0, False),
        RoomRow("!d:matrix.org", "Bob", "invitation", now - 7200000, 0, 0, True, invite=True),
        RoomRow("!e:matrix.org", "Ops", "deploy finished", now - 9000000, 0, 0, True),
    ]
    if which == "login":
        st.phase = "login"
        st.status = ""
        st.fields = ["matrix.org", "@ada:matrix.org", "secret"]
        st.carets = [10, 16, 6]
        st.field_i = 1
        return st
    if which == "code":
        from .engine import _qr_rows

        uri = "https://account.matrix.org/link"
        st.phase = "login"
        st.login_code = {"uri": uri, "user_code": "H7KQ2M", "qr": _qr_rows(uri), "until": time.monotonic() + 1200}
        return st
    if which == "chat":
        st.phase = "chat"
        st.title = "General"
        st.room_id = "!a:matrix.org"
        st.lines = [
            Line("$0", "bob", "@bob:matrix.org", "yesterday's note", now - 90000000),
            Line("$1", "bob", "@bob:matrix.org", "keypad map is in the image", now - 120000),
            Line("$2", "you", "@ada:matrix.org", "got it, wiring the client now", now - 60000, mine=True, reply_to="$1"),
            Line("$3", "bob", "@bob:matrix.org", "photo from the bench", now - 30000, kind="image", mxc="mxc://matrix.org/abc", seen=["Ada"]),
        ]
        st.lines[2].reactions = {"👍": 2}
        st.selected = 1
        st.composer_on = True
        st.composer = "on my way"
        st.composer_i = len(st.composer)
        return st
    st.phase = "rooms"
    st.syncing = True
    st.cursor = 0
    return st


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Matrix client for the Cardputer Zero")
    parser.add_argument("--demo", choices=("login", "code", "rooms", "chat"), help="draw a sample screen and exit")
    parser.add_argument("--shot", type=Path, help="also write a PNG of the first frame")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    screen = Screen()
    if args.demo:
        st = _demo(args.demo)
        img = render(st, screen)
        screen.show(img)
        if args.shot:
            args.shot.parent.mkdir(parents=True, exist_ok=True)
            img.save(args.shot)
        screen.close()
        return 0

    _configure_log()
    logging.info("Matrix Zero %s", __version__)
    store = Store()
    commands: queue.Queue = queue.Queue()
    worker = threading.Thread(target=run_matrix, args=(store, commands), name="matrix", daemon=True)
    worker.start()
    keyboard = Keyboard()
    try:
        while True:
            try:
                with store.lock:
                    nav = wants_nav_letters(store.data)
                actions = keyboard.poll(0.05, nav)
                if actions and screen.asleep():
                    screen.wake()
                    actions = []
                with store.lock:
                    if store.data.quit:
                        break
                    for action in actions:
                        on_key(store.data, action, commands)
                    img = render(store.data, screen)
                screen.show(img)
            except Exception:
                logging.exception("frame failed")
                screen.reopen()
                time.sleep(0.2)
                continue
            if args.shot and not getattr(main, "_shot", False):
                args.shot.parent.mkdir(parents=True, exist_ok=True)
                img.save(args.shot)
                main._shot = True  # type: ignore[attr-defined]
    finally:
        with store.lock:
            store.data.quit = True
        commands.put(("noop", {}))
        keyboard.close()
        screen.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
