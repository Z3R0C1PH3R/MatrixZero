"""Draw the 320x170 screens and apply key actions."""

from __future__ import annotations

import time

from PIL import ImageDraw

from .screen import (
    ACCENT,
    BAR,
    BG,
    BLUE,
    DANGER,
    DIM,
    FG,
    FIELD,
    H,
    LINE,
    SELECT,
    W,
    WARN,
    draw_text,
    ellipsize,
    emoji_glyph,
    fit_cursor,
    text_width,
    wrap,
)
from .state import State
from .status import current as system_status

HELP = [
    "MatrixZero",
    "",
    "4 5 6 7 8 sit under the screen.",
    "Menu, Pin, Find, Help, Settings.",
    "In a room, 5 reacts and 6 replies.",
    "",
    "f up, z left, x down, c right.",
    "fn does the same.",
    "Hold esc to leave.",
    "fn+h opens this page.",
    "",
    "Enter opens a room or sends.",
    "Esc goes back.",
    "Up at the top loads older messages.",
    "Down past the last one starts typing.",
    "fn+up and fn+down page through.",
    "r reply, e edit, d delete, a react.",
    "Enter on <image> shows it.",
    "Enter on <audio> plays it, again stops.",
    "",
    "Menu has Take a photo and Voice",
    "message. Enter takes or sends,",
    "esc discards.",
    "",
    "While typing, 4-8 are numbers.",
    "Sym types the blue symbols.",
    "",
    "A lock is an encrypted room.",
    "If old messages stay locked, use",
    "Settings, Recovery key once.",
]

def _text(draw, xy, text, font=None, fill=None) -> None:
    draw_text(draw, xy, text, font=font, fill=fill)


STATUS = 22
ACTION_X = (49, 105, 161, 217, 273)
FOOTER = 146


def wants_nav_letters(st: State) -> bool:
    if st.filtering or st.composer_on or st.phase == "login":
        return False
    if st.modal and st.modal.get("type") in ("prompt", "verify"):
        return False
    return st.phase in ("rooms", "chat", "image", "people", "info") or st.help


def _wifi_icon(draw, x: int, bottom: int, bars: int) -> None:
    for i, height in enumerate((3, 6, 9, 12)):
        color = ACCENT if bars > i else (48, 60, 70)
        left = x + i * 3
        draw.rectangle((left, bottom - height + 1, left + 1, bottom), fill=color)
    if bars < 0:
        draw.line((x, bottom - 10, x + 10, bottom), fill=DANGER)


def _battery_icon(draw, x: int, y: int, percent: int | None, charging: bool) -> None:
    draw.rectangle((x, y, x + 12, y + 8), outline=FG)
    draw.rectangle((x + 13, y + 2, x + 15, y + 6), fill=FG)
    if percent is None or percent <= 0:
        return
    if charging:
        color = ACCENT
    elif percent <= 15:
        color = DANGER
    elif percent <= 30:
        color = WARN
    else:
        color = FG
    cells = max(1, min(10, int(round(percent / 10))))
    draw.rectangle((x + 1, y + 1, x + cells, y + 7), fill=color)


def _status_cluster(draw, small) -> int:
    """Draw signal, clock, and battery. Return the cluster's left edge."""
    bars, percent, charging = system_status()
    cursor = W - 2
    cursor -= 16
    _battery_icon(draw, cursor, 6, percent, charging)
    if percent is not None:
        if charging:
            color = ACCENT
        elif percent <= 15:
            color = DANGER
        elif percent <= 30:
            color = WARN
        else:
            color = FG
        label = f"{percent}%"
        cursor -= text_width(draw, label, small) + 3
        _text(draw, (cursor, 3), label, font=small, fill=color)
    clock = time.strftime("%H:%M")
    cursor -= text_width(draw, clock, small) + 5
    _text(draw, (cursor, 3), clock, font=small, fill=FG)
    cursor -= 11 + 5
    _wifi_icon(draw, cursor, 16, bars)
    return cursor


def _bar(draw: ImageDraw.ImageDraw, font, small, left: str) -> None:
    draw.rectangle((0, 0, W, STATUS), fill=BAR)
    draw.line((0, STATUS, W, STATUS), fill=LINE)
    edge = _status_cluster(draw, small)
    _text(draw, (4, 2), ellipsize(draw, left, font, max(40, edge - 8)), font=font, fill=ACCENT)


def _hint(draw, font, text: str, color=DIM) -> None:
    draw.rectangle((0, FOOTER, W, 170), fill=BAR)
    draw.line((0, FOOTER, W, FOOTER), fill=LINE)
    _text(draw, (4, FOOTER + 6), ellipsize(draw, text, font, 312), font=font, fill=color)


def _actions(draw, font, labels: list[tuple[str, str]]) -> None:
    """Five labels lined up with physical keys 4 through 8."""
    draw.rectangle((0, FOOTER, W, 170), fill=BAR)
    draw.line((0, FOOTER, W, FOOTER), fill=LINE)
    for (num, label), cx in zip(labels, ACTION_X):
        shown = ellipsize(draw, label, font, 64)
        tw = text_width(draw, shown, font)
        _text(draw, (cx - tw // 2, FOOTER + 2), shown, font=font, fill=FG)
        draw.line((cx, 166, cx, 169), fill=ACCENT)


def _modal_hint(modal: dict) -> str:
    kind = modal.get("type")
    if kind == "menu":
        return "enter choose    esc back"
    if kind == "prompt":
        return "enter ok    esc cancel"
    if kind == "confirm":
        return "enter yes    esc no"
    if kind == "verify":
        if modal.get("stage") == "emoji":
            return "enter match    n no    esc cancel"
        return "enter accept    esc cancel"
    return "esc close"


def _footer(draw, font, st: State) -> None:
    if st.modal:
        _hint(draw, font, _modal_hint(st.modal))
        return
    if st.help:
        _hint(draw, font, "esc back")
        return
    labels = _action_labels(st)
    if labels:
        _actions(draw, font, labels)
    elif st.phase == "login" and st.login_code is not None:
        left = int(max(0, st.login_code.get("until", 0) - time.monotonic()))
        _hint(draw, font, f"waiting {left // 60}:{left % 60:02d}    esc cancel" if left else "esc cancel")
    elif st.phase == "login":
        _hint(draw, font, st.status or "tab next    enter sign in", WARN if st.status else DIM)
    elif st.composer_on:
        _hint(draw, font, "enter send    esc cancel")
    elif st.filtering:
        _hint(draw, font, "type to filter    enter done    esc clear")
    elif st.phase == "people":
        _hint(draw, font, "esc back")
    elif st.phase == "info":
        _hint(draw, font, "enter actions    esc back")
    elif st.phase == "image":
        _hint(draw, font, "esc back")
    elif st.phase == "capture":
        if st.capture == "starting":
            _hint(draw, font, "esc cancel")
        elif st.capture == "photo":
            _hint(draw, font, "enter take photo    esc cancel")
        else:
            _hint(draw, font, "enter send    esc discard")
    else:
        _hint(draw, font, "enter open    / find    hold esc to leave")


def _action_labels(st: State) -> list[tuple[str, str]]:
    if st.help or st.modal or st.filtering or st.composer_on:
        return []
    if st.phase == "rooms":
        return [("4", "Menu"), ("5", "Pin"), ("6", "Find"), ("7", "Help"), ("8", "Settings")]
    if st.phase == "chat":
        return [("4", "Menu"), ("5", "React"), ("6", "Reply"), ("7", "Help"), ("8", "Settings")]
    return []


def _lock(draw, x: int, y: int, color) -> None:
    draw.rounded_rectangle((x + 3, y + 5, x + 11, y + 13), radius=1, outline=color)
    draw.arc((x + 4, y, x + 10, y + 8), 200, 340, fill=color)


def _toast(draw, font, st: State) -> None:
    if not st.toast or time.time() > st.toast_until:
        return
    msg = ellipsize(draw, st.toast, font, 280)
    tw = text_width(draw, msg, font)
    x = max(4, (W - tw) // 2 - 6)
    top = FOOTER - 22
    draw.rectangle((x, top, x + tw + 12, top + 18), fill=(40, 32, 16))
    _text(draw, (x + 6, top + 1), msg, font=font, fill=WARN)


def _field(draw, font, small, y: int, label: str, value: str, secret: bool, active: bool, caret: int) -> None:
    _text(draw, (8, y + 4), label, font=small, fill=DIM if not active else ACCENT)
    draw.rectangle((94, y, 312, y + 22), fill=FIELD, outline=ACCENT if active else LINE)
    shown_src = "•" * len(value) if secret else value
    # caret index is in real chars; bullets are 1:1
    shown, cx = fit_cursor(draw, shown_src, caret if active else len(shown_src), font, 206)
    _text(draw, (98, y + 2), shown, font=font, fill=FG)
    if active and int(time.time() * 2) % 2 == 0:
        draw.line((98 + cx, y + 4, 98 + cx, y + 18), fill=ACCENT)


def render(st: State, screen) -> object:
    img = screen.canvas()
    draw = ImageDraw.Draw(img)
    font = screen.font
    small = screen.small
    if st.phase == "boot":
        _bar(draw, font, small, "MatrixZero")
        _text(draw, (8, 70), st.status, font=font, fill=FG)
    elif st.phase == "login":
        _draw_login(draw, font, small, st)
    elif st.phase == "rooms":
        _draw_rooms(draw, font, small, st)
    elif st.phase == "chat":
        _draw_chat(draw, font, small, st)
    elif st.phase == "people":
        _draw_people(draw, font, small, st)
    elif st.phase == "info":
        _draw_info(draw, font, small, st)
    elif st.phase == "capture":
        _draw_capture(draw, font, small, st)
    elif st.phase == "image":
        if st.image is not None:
            frame = st.image if st.image.size == (W, H) else st.image.resize((W, H))
            img.paste(frame)
        _toast(draw, small, st)
        return img
    if st.help:
        _draw_help(draw, font, small, st)
    if st.modal:
        _draw_modal(draw, font, small, st)
    _footer(draw, font, st)
    _toast(draw, small, st)
    return img


def _draw_capture(draw, font, small, st: State) -> None:
    title = {"audio": "Voice message", "review": "Send this photo?"}.get(st.capture, "Camera")
    _bar(draw, font, small, title)
    area_top, area_bottom = STATUS + 1, FOOTER - 1
    if st.capture == "audio":
        elapsed = max(0, int(time.time() - st.capture_since)) if st.capture_since else 0
        clock = f"{elapsed // 60}:{elapsed % 60:02d}"
        on = int(time.time() * 2) % 2 == 0
        draw.ellipse((112, 64, 126, 78), fill=DANGER if on else (90, 40, 40))
        _text(draw, (136, 60), clock, font=_large_font(), fill=FG)
        level = max(0.0, min(1.0, st.capture_level))
        draw.rectangle((40, 100, W - 40, 110), outline=LINE)
        filled = int((W - 82) * level)
        if filled > 0:
            draw.rectangle((41, 101, 41 + filled, 109), fill=ACCENT if level < 0.85 else WARN)
        _text(draw, (40, 118), "Speak now. Enter sends, esc discards.", font=small, fill=DIM)
        return
    if st.image is not None:
        room_w, room_h = W, area_bottom - area_top
        scale = min(room_w / st.image.width, room_h / st.image.height)
        size = (max(1, int(st.image.width * scale)), max(1, int(st.image.height * scale)))
        frame = st.image if st.image.size == size else st.image.resize(size)
        draw._image.paste(frame, ((W - size[0]) // 2, area_top + (room_h - size[1]) // 2))
        return
    _spinner(draw, W // 2 - 6, 64)
    _text(draw, (W // 2 - text_width(draw, "Starting camera", font) // 2, 88), "Starting camera", font=font, fill=DIM)


_LARGE = None


def _large_font():
    global _LARGE
    if _LARGE is None:
        from .screen import load_font

        _LARGE = load_font(22, bold=True)
    return _LARGE


def _draw_login(draw, font, small, st: State) -> None:
    if st.login_code is not None:
        _draw_login_code(draw, font, small, st.login_code)
        return
    _bar(draw, font, small, "MatrixZero")
    labels = ("homeserver", "username", "password")
    secrets = (False, False, True)
    y = 29
    for i, label in enumerate(labels):
        _field(
            draw,
            font,
            small,
            y,
            label,
            st.fields[i],
            secrets[i],
            st.field_i == i,
            st.carets[i],
        )
        y += 27
    active = st.field_i == 3
    draw.rectangle((8, y + 4, 312, y + 28), fill=SELECT if active else BG, outline=ACCENT if active else LINE)
    label = "Sign in with another device"
    _text(draw, ((W - text_width(draw, label, font)) // 2, y + 7), label, font=font, fill=FG if active else DIM)


def _draw_login_code(draw, font, small, code: dict) -> None:
    _bar(draw, font, small, "Sign in")
    if not code.get("user_code"):
        _spinner(draw, W // 2 - 6, 64)
        label = "Asking the server"
        _text(draw, ((W - text_width(draw, label, font)) // 2, 88), label, font=font, fill=DIM)
        return
    x = 10
    rows = code.get("qr") or []
    if rows:
        x += _draw_qr(draw, rows, 0, STATUS + 1, FOOTER - STATUS - 1)
    width = W - x - 6
    _text(draw, (x, 28), "Scan this, or open" if x > 10 else "On another device, open", font=small, fill=DIM)
    y = 45
    for line in _break(draw, code["uri"].removeprefix("https://"), small, width)[:3]:
        _text(draw, (x, y), line, font=small, fill=ACCENT)
        y += 15
    _text(draw, (x, y + 4), "and enter this code", font=small, fill=DIM)
    big = _large_font()
    _text(draw, (x, y + 20), code["user_code"], font=big if text_width(draw, code["user_code"], big) <= width else font, fill=FG)


def _draw_qr(draw, rows: list[bytes], x: int, y: int, size: int) -> int:
    """Draw a QR code with its white margin. Returns the width used."""
    cells = len(rows) + 8
    scale = size // cells
    if scale < 2:
        return 0
    side = cells * scale
    y += (size - side) // 2
    draw.rectangle((x, y, x + side - 1, y + side - 1), fill=(255, 255, 255))
    for row, line in enumerate(rows, 4):
        for column, dark in enumerate(line, 4):
            if dark:
                left, top = x + column * scale, y + row * scale
                draw.rectangle((left, top, left + scale - 1, top + scale - 1), fill=(0, 0, 0))
    return side


def _break(draw, text: str, font, width: int) -> list[str]:
    """Split an address anywhere it has to be split."""
    lines = [""]
    for char in text:
        if text_width(draw, lines[-1] + char, font) > width:
            lines.append("")
        lines[-1] += char
    return lines


def _spinner(draw, x: int, y: int) -> None:
    start = int(time.monotonic() * 280) % 360
    try:
        draw.arc((x, y, x + 12, y + 12), start, start + 110, fill=ACCENT, width=2)
    except TypeError:
        draw.arc((x, y, x + 12, y + 12), start, start + 110, fill=ACCENT)


def _draw_rooms(draw, font, small, st: State) -> None:
    _bar(draw, font, small, "MatrixZero")
    if st.syncing:
        _spinner(draw, 8 + text_width(draw, "MatrixZero", font), 4)
    rooms = st.filtered_rooms()
    top = STATUS + 2
    row_h = 40
    visible = 3
    if st.cursor >= len(rooms):
        st.cursor = max(0, len(rooms) - 1)
    start = 0
    if st.cursor >= visible:
        start = st.cursor - visible + 1
    if not rooms:
        msg = "Syncing your rooms." if st.syncing else ("No rooms match." if st.filter else "No rooms yet. 4 joins one.")
        _text(draw, (8, 70), msg, font=font, fill=DIM)
    for i, room in enumerate(rooms[start : start + visible]):
        y = top + i * row_h
        selected = (start + i) == st.cursor
        if selected:
            draw.rectangle((0, y, W, y + row_h - 1), fill=SELECT)
        if room.pinned:
            draw.rectangle((0, y, 4, y + row_h - 1), fill=WARN)
        badge = ""
        if room.highlight:
            badge = str(room.highlight)
        elif room.unread:
            badge = str(room.unread)
        badge_w = text_width(draw, badge, font) + 8 if badge else 0
        text_x = 18 if room.encrypted else 6
        name_w = W - text_x - 8 - badge_w
        if room.encrypted:
            _lock(draw, 4, y + 4, ACCENT)
        name = ("Invite: " if room.invite else "") + room.name
        wrapped = wrap(draw, name, font, name_w)[:2]
        _text(draw, (text_x, y + 1), wrapped[0] if wrapped else "", font=font, fill=FG)
        second = wrapped[1] if len(wrapped) > 1 else (room.preview or "")
        if second:
            _text(draw, (text_x, y + 18), ellipsize(draw, second, small, name_w), font=small, fill=DIM if len(wrapped) < 2 else FG)
        if badge:
            color = WARN if room.highlight else ACCENT
            _text(draw, (W - 4 - badge_w, y + 2), badge, font=font, fill=color)


def _draw_people(draw, font, small, st: State) -> None:
    title = "People" if not st.people else f"People {len(st.people)}"
    _bar(draw, font, small, title)
    top = STATUS + 2
    row_h = 40
    visible = 3
    if st.people and st.people_i >= len(st.people):
        st.people_i = len(st.people) - 1
    start = 0
    if st.people_i >= visible:
        start = st.people_i - visible + 1
    if not st.people:
        _text(draw, (8, 70), "No one loaded yet.", font=font, fill=DIM)
        return
    for i, (name, mxid) in enumerate(st.people[start : start + visible]):
        y = top + i * row_h
        if start + i == st.people_i:
            draw.rectangle((0, y, W, y + row_h - 1), fill=SELECT)
        _text(draw, (6, y + 2), ellipsize(draw, name, font, 306), font=font, fill=FG)
        _text(draw, (6, y + 20), ellipsize(draw, mxid, small, 306), font=small, fill=DIM)


def _draw_info(draw, font, small, st: State) -> None:
    _bar(draw, font, small, "Room")
    top = STATUS + 2
    row_h = 20
    visible = 5
    rows = st.info_rows
    if rows and st.info_i >= len(rows):
        st.info_i = len(rows) - 1
    start = 0
    if st.info_i >= visible:
        start = st.info_i - visible + 1
    if not rows:
        _text(draw, (8, 70), "No room details yet.", font=font, fill=DIM)
        return
    for i, text in enumerate(rows[start : start + visible]):
        y = top + i * row_h
        if start + i == st.info_i:
            draw.rectangle((0, y, W, y + row_h - 1), fill=SELECT)
        color = ACCENT if text.startswith("Encrypted") or text.startswith("Not encrypted") else FG
        _text(draw, (6, y + 1), ellipsize(draw, text, small, 306), font=small, fill=color)


def _clock(ts: int) -> str:
    if not ts:
        return ""
    local = time.localtime(ts / 1000)
    return time.strftime("%H:%M", local)


def _day(ts: int) -> str:
    if not ts:
        return ""
    moment = time.localtime(ts / 1000)
    today = time.localtime()
    if moment[:3] == today[:3]:
        return "Today"
    yesterday = time.localtime(time.time() - 86400)
    if moment[:3] == yesterday[:3]:
        return "Yesterday"
    return time.strftime("%a %d %b", moment)


AUDIO_NAMES = (".wav", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".flac")


def _is_audio(line) -> bool:
    return line.kind == "audio" or (line.kind == "file" and (line.body or "").lower().endswith(AUDIO_NAMES))


def _squeeze(draw, text: str, font, width: int) -> str:
    """Cut from the middle so a file's extension stays visible."""
    text = text.replace("\n", " ")
    if text_width(draw, text, font) <= width:
        return text
    tail = text[-8:]
    head = text[:-8]
    while head and text_width(draw, head + "…" + tail, font) > width:
        head = head[:-1]
    return head + "…" + tail


def _has_media(line) -> bool:
    return bool(line.mxc or (line.media or {}).get("url"))


def _chat_blocks(draw, font, small, st: State, width: int) -> list[tuple[int, list[tuple[str, object, tuple]]]]:
    blocks = []
    previous_sender = None
    previous_day = None
    for line in st.lines:
        rows = []
        day = _day(line.ts)
        if day and day != previous_day:
            rows.append((day, small, WARN))
        grouped = (
            previous_sender == line.sender_id
            and previous_day == day
            and line.kind not in ("notice", "emote")
        )
        if not grouped:
            who = "you" if line.mine else line.sender
            meta = who + (" edited" if line.edited else "")
            clock = _clock(line.ts)
            if clock:
                meta = f"{meta}  {clock}"
            color = ACCENT if line.mine else BLUE
            if line.kind == "notice":
                color = DIM
            rows.append((meta, font, color))
        body = line.body or ""
        if line.kind == "image" and not body.startswith("<image"):
            body = "<image>"
        elif _is_audio(line) and not body.startswith("<audio"):
            body = "<audio>" + body.removeprefix("<file>")
        status = ""
        if line.event_id and line.event_id == st.playing:
            status = "  playing"
        elif line.local and line.kind in ("image", "audio", "file") and not line.failed:
            status = "  sending"
        media = line.kind in ("image", "audio", "file") and body.startswith("<")
        if media:
            body = _squeeze(draw, body, font, width - text_width(draw, status, font)) + status
        else:
            body += status
        if line.kind == "emote":
            body = f"* {line.sender} {body}"
        if line.failed:
            body_color = DANGER
        elif line.kind == "encrypted":
            body_color = WARN
        elif line.kind == "image" or _is_audio(line):
            body_color = BLUE
        elif line.kind == "redacted":
            body_color = DIM
        else:
            body_color = FG
        if line.reply_to:
            prev = ""
            for other in st.lines:
                if other.event_id == line.reply_to:
                    prev = f"{other.sender}: {other.body}"
                    break
            if prev:
                rows.append(("reply " + prev, small, DIM))
        for part in [body] if media else wrap(draw, body, font, width):
            rows.append((part, font, body_color))
        if line.reactions:
            bits = [key if count == 1 else f"{key} {count}" for key, count in line.reactions.items()]
            rows.append(("  ".join(bits), small, WARN))
        if line.seen:
            rows.append(("Seen by " + ", ".join(line.seen), small, DIM))
        blocks.append((len(rows), rows))
        previous_sender = line.sender_id
        previous_day = day
    return blocks


def _draw_chat(draw, font, small, st: State) -> None:
    if st.lines:
        st.selected = max(0, min(st.selected, len(st.lines) - 1))
    _bar(draw, font, small, st.title or "Room")
    bottom = FOOTER if not st.composer_on else FOOTER - 20
    if st.typing and not st.composer_on:
        bottom -= 12
    top = STATUS + 3
    height = bottom - top
    blocks = _chat_blocks(draw, font, small, st, 304)
    heights = [sum(16 if font_ is small else 18 for _, font_, _ in rows) + 4 for _, rows in blocks]
    if st.lines:
        st.selected = max(0, min(st.selected, len(st.lines) - 1))
    sel = st.selected
    # find a window of blocks that includes sel and fits
    if not blocks:
        _text(draw, (8, 70), "No messages yet", font=font, fill=DIM)
    else:
        start = sel
        used = heights[sel]
        while start > 0 and used + heights[start - 1] <= height:
            start -= 1
            used += heights[start]
        y = top
        for i in range(start, len(blocks)):
            if y >= bottom:
                break
            if i == sel:
                draw.rectangle((0, y, 3, min(bottom, y + heights[i])), fill=ACCENT)
            for text, font_, color in blocks[i][1]:
                if y + 18 > bottom:
                    break
                _text(draw, (6, y), ellipsize(draw, text, font_, 308), font=font_, fill=color)
                y += 16 if font_ is small else 18
            y += 2
    if st.typing and not st.composer_on:
        who = ", ".join(st.typing[:2])
        _text(draw, (6, bottom), ellipsize(draw, who + " typing", small, 308), font=small, fill=DIM)
    if st.composer_on:
        label = "edit" if st.edit_id else ("reply" if st.reply_id else "")
        draw.rectangle((0, FOOTER - 20, W, FOOTER), fill=FIELD)
        shown, cx = fit_cursor(draw, st.composer, st.composer_i, font, 250)
        _text(draw, (6, FOOTER - 17), shown, font=font, fill=FG)
        if label:
            _text(draw, (258, FOOTER - 16), label, font=small, fill=DIM)
        if int(time.time() * 2) % 2 == 0:
            draw.line((6 + cx, FOOTER - 16, 6 + cx, FOOTER - 4), fill=ACCENT)


def _draw_help(draw, font, small, st: State) -> None:
    del font
    left, top, right, bottom = 4, STATUS + 2, W - 4, FOOTER - 2
    draw.rectangle((left, top, right, bottom), fill=BG, outline=ACCENT)
    inner_w = right - left - 22
    rows = []
    for raw in HELP:
        rows.extend(wrap(draw, raw, small, inner_w) if raw else [""])
    visible = max(1, (bottom - top - 8) // 16)
    st.help_scroll = max(0, min(st.help_scroll, len(rows) - visible))
    y = top + 4
    for line in rows[st.help_scroll : st.help_scroll + visible]:
        _text(draw, (left + 8, y), line, font=small, fill=ACCENT if line == "MatrixZero" else FG)
        y += 16
    if len(rows) > visible:
        track_h = bottom - top - 8
        thumb_h = max(12, int(track_h * visible / len(rows)))
        thumb_y = top + 4 + int((track_h - thumb_h) * st.help_scroll / max(1, len(rows) - visible))
        draw.rectangle((right - 9, top + 4, right - 5, top + 4 + track_h), fill=LINE)
        draw.rectangle((right - 9, thumb_y, right - 5, thumb_y + thumb_h), fill=ACCENT)


def _menu_geometry(title: str, count: int) -> tuple[int, int, int]:
    """Same row size as the main menu. Extra entries scroll."""
    top = 50 if title else 34
    room = (FOOTER - 6) - top
    if count <= 0:
        return top, 26, 1
    visible = max(1, room // 26)
    if count < visible:
        return top, min(26, max(20, room // count)), count
    return top, 26, visible


def _draw_modal(draw, font, small, st: State) -> None:
    modal = st.modal or {}
    kind = modal.get("type")
    draw.rectangle((4, STATUS + 2, W - 4, FOOTER - 1), fill=(12, 16, 20), outline=ACCENT)
    title = modal.get("title") or ""
    if title:
        _text(draw, (12, 30), ellipsize(draw, title, font, 290), font=font, fill=ACCENT)
    if kind == "prompt":
        secret = bool(modal.get("secret"))
        value = modal.get("text") or ""
        shown_src = "•" * len(value) if secret else value
        draw.rectangle((12, 54, W - 12, 76), fill=FIELD, outline=LINE)
        shown, cx = fit_cursor(draw, shown_src, modal.get("i", 0), font, 284)
        _text(draw, (16, 56), shown, font=font, fill=FG)
        if int(time.time() * 2) % 2 == 0:
            draw.line((16 + cx, 58, 16 + cx, 72), fill=ACCENT)
        _text(draw, (12, 84), ellipsize(draw, modal.get("hint") or "", small, 290), font=small, fill=DIM)
    elif kind == "menu":
        items = modal.get("items") or []
        index = modal.get("i", 0)
        if index >= len(items):
            index = max(0, len(items) - 1)
        top, row, visible = _menu_geometry(title, len(items))
        start = 0
        scrolling = len(items) > visible
        if scrolling:
            start = min(max(0, index - visible + 1), len(items) - visible)
        text_right = W - 28 if scrolling else W - 16
        for n, item in enumerate(items[start : start + visible]):
            y = top + n * row
            label = item[0] if isinstance(item, tuple) else str(item)
            if start + n == index:
                draw.rectangle((10, y, text_right, y + row - 4), fill=SELECT)
            _text(draw, 
                (16, y + max(0, (row - 18) // 2)),
                ellipsize(draw, label, font, text_right - 22),
                font=font,
                fill=FG,
            )
        if scrolling:
            track_top = top
            track_h = visible * row - 4
            thumb_h = max(12, int(track_h * visible / len(items)))
            span = max(1, len(items) - visible)
            thumb_y = track_top + int((track_h - thumb_h) * start / span)
            draw.rectangle((W - 16, track_top, W - 12, track_top + track_h), fill=LINE)
            draw.rectangle((W - 16, thumb_y, W - 12, thumb_y + thumb_h), fill=ACCENT)
    elif kind == "confirm":
        body = modal.get("body") or ""
        y = 54
        for part in wrap(draw, body, small, 290)[:5]:
            _text(draw, (12, y), part, font=small, fill=FG)
            y += 16
    elif kind == "text":
        y = 52
        for part in (modal.get("body") or "").split("\n"):
            for line in wrap(draw, part, small, 290):
                if y > FOOTER - 20:
                    break
                _text(draw, (12, y), line, font=small, fill=FG)
                y += 16
    elif kind == "verify" and modal.get("stage") == "emoji":
        glyphs = [line for line in (modal.get("lines") or []) if line]
        size = 36
        gap = 6
        row_w = len(glyphs) * size + max(0, len(glyphs) - 1) * gap
        x = max(8, (W - row_w) // 2)
        y = 64
        for char in glyphs:
            glyph = emoji_glyph(char, size)
            if glyph is None:
                _text(draw, (x, y + 8), char, font=font, fill=FG)
            else:
                draw._image.paste(glyph, (x, y), glyph)
            x += size + gap
    elif kind == "verify":
        y = 52
        for line in modal.get("lines") or []:
            if y > FOOTER - 18:
                break
            _text(draw, (12, y), ellipsize(draw, line, small, 290), font=small, fill=FG)
            y += 16


def _edit(text: str, index: int, action) -> tuple[str, int]:
    if action == "backspace":
        if index > 0:
            return text[: index - 1] + text[index:], index - 1
    elif action == "delete":
        return text[:index] + text[index + 1 :], index
    elif action == "left":
        return text, max(0, index - 1)
    elif action == "right":
        return text, min(len(text), index + 1)
    elif action == "home":
        return text, 0
    elif action == "end":
        return text, len(text)
    elif isinstance(action, tuple) and action[0] == "char":
        ch = action[1]
        return text[:index] + ch + text[index:], index + 1
    return text, index


def _char(action) -> str | None:
    if isinstance(action, tuple) and action[0] == "char":
        return action[1]
    return None


def on_key(st: State, action, commands) -> None:
    if action == "quit":
        st.quit = True
        return
    if action == "help":
        st.help = not st.help
        if st.help:
            st.help_scroll = 0
        return
    if st.help and not st.modal:
        if action in ("esc", "enter") or _char(action) in ("h", "?"):
            st.help = False
        elif action in ("up", "left"):
            st.help_scroll = max(0, st.help_scroll - 1)
        elif action in ("down", "right"):
            st.help_scroll += 1
        elif action == "pageup":
            st.help_scroll = max(0, st.help_scroll - 6)
        elif action == "pagedown":
            st.help_scroll += 6
        return
    if st.phase == "image":
        if action in ("esc", "enter", "i", "backspace"):
            st.phase = "chat"
            st.image = None
        return
    if st.modal:
        _on_modal(st, action, commands)
        return
    if isinstance(action, str) and action.startswith("act"):
        _on_action(st, action[-1], commands)
        return
    if st.phase == "login":
        _on_login(st, action, commands)
    elif st.phase == "rooms":
        _on_rooms(st, action, commands)
    elif st.phase == "people":
        _on_people(st, action)
    elif st.phase == "info":
        _on_info(st, action, commands)
    elif st.phase == "capture":
        _on_capture(st, action, commands)
    elif st.phase == "chat":
        _on_chat(st, action, commands)


def _on_action(st: State, number: str, commands) -> None:
    if st.phase not in ("rooms", "chat"):
        return
    if number == "4":
        if st.phase == "chat":
            _chat_menu(st)
        else:
            _rooms_menu(st)
    elif number == "5":
        if st.phase == "chat":
            _react_menu(st)
        else:
            _toggle_pin(st, commands)
    elif number == "6":
        if st.phase == "chat":
            _begin_reply(st)
        else:
            st.filtering = True
            st.filter = ""
            st.cursor = 0
    elif number == "7":
        st.help = True
        st.help_scroll = 0
    elif number == "8":
        _open_settings(st)


def _on_login(st: State, action, commands) -> None:
    if st.login_code is not None:
        if action == "esc":
            st.login_code = None
            st.busy = False
            st.status = ""
            commands.put(("login_code_cancel", {}))
        return
    if action == "esc":
        st.toast_msg("Hold esc to leave")
        return
    if action == "tab" or action == "down":
        st.field_i = (st.field_i + 1) % 4
        return
    if action == "up":
        st.field_i = (st.field_i - 1) % 4
        return
    if action == "enter":
        if st.field_i < 2:
            st.field_i += 1
            return
        if st.busy:
            return
        st.busy = True
        if st.field_i == 3:
            st.status = ""
            st.login_code = {}
            commands.put(("login_code", {"homeserver": st.fields[0], "user": st.fields[1]}))
            return
        st.status = "Signing in"
        commands.put(("login", {"homeserver": st.fields[0], "user": st.fields[1], "password": st.fields[2]}))
        return
    if st.field_i == 3:
        return
    text, index = _edit(st.fields[st.field_i], st.carets[st.field_i], action)
    st.fields[st.field_i] = text
    st.carets[st.field_i] = index


def _on_rooms(st: State, action, commands) -> None:
    rooms = st.filtered_rooms()
    if st.filtering:
        if action == "esc":
            st.filtering = False
            st.filter = ""
            return
        if action == "enter":
            st.filtering = False
            return
        st.filter, _ = _edit(st.filter, len(st.filter), action)
        st.cursor = 0
        return
    ch = _char(action)
    if action == "esc":
        if st.filter:
            st.filter = ""
            return
        st.toast_msg("Hold esc to leave")
        return
    if action in ("up", "left"):
        st.cursor = max(0, st.cursor - 1)
        return
    if action in ("down", "right"):
        st.cursor = min(max(0, len(rooms) - 1), st.cursor + 1)
        return
    if action == "enter" and rooms:
        room = rooms[st.cursor]
        if room.invite:
            st.modal = {
                "type": "confirm",
                "title": "Invitation",
                "body": f"Join {room.name}?",
                "purpose": "accept",
                "room_id": room.room_id,
            }
        else:
            commands.put(("open", {"room_id": room.room_id}))
        return
    if action == "tab":
        _rooms_menu(st)
        return
    if ch == "/":
        st.filtering = True
        st.filter = ""
        return
    if ch in ("h", "?"):
        st.help = True
        st.help_scroll = 0
        return
    if ch == "j":
        _prompt(st, "Join room", "join", "#room:server or !id")
        return
    if ch == "n":
        _prompt(st, "Direct message", "dm", "@user:server")


def _open_settings(st: State) -> None:
    st.modal = {
        "type": "menu",
        "title": "Settings",
        "i": 0,
        "items": [
            ("Display name", "nick"),
            ("This device", "device"),
            ("Verify", "verify"),
            ("Recovery key", "cross"),
            ("Unlock old messages", "backup"),
            ("About the app", "about"),
            ("Log out", "logout"),
        ],
    }


def _toggle_pin(st: State, commands) -> None:
    room_id = st.room_id
    pinned = False
    if not room_id:
        rooms = st.filtered_rooms()
        if rooms:
            room = rooms[min(st.cursor, len(rooms) - 1)]
            room_id = room.room_id
            pinned = room.pinned
    else:
        pinned = any(room.room_id == room_id and room.pinned for room in st.rooms)
    if room_id:
        commands.put(("pin", {"room_id": room_id, "pinned": not pinned}))
    else:
        st.toast_msg("No room to pin")


def _rooms_menu(st: State) -> None:
    st.modal = {
        "type": "menu",
        "title": "",
        "i": 0,
        "items": [
            ("Join a room", "join"),
            ("New direct message", "dm"),
            ("Create a room", "create"),
            ("Quit", "quit"),
        ],
    }


def _chat_menu(st: State) -> None:
    st.modal = {
        "type": "menu",
        "title": st.title or "Room",
        "i": 0,
        "items": [
            ("Invite someone", "invite"),
            ("People", "members"),
            ("Take a photo", "photo"),
            ("Voice message", "voice"),
            ("First unread", "unread"),
            ("Search", "search"),
            ("Send a file", "file"),
            ("Refresh messages", "refresh"),
            ("Turn on encryption", "encrypt") if not st.encrypted else ("Encryption is on", "noop"),
            ("Leave room", "leave"),
        ],
    }


def _prompt(st: State, title: str, purpose: str, hint: str, secret: bool = False) -> None:
    st.modal = {
        "type": "prompt",
        "title": title,
        "purpose": purpose,
        "text": "",
        "i": 0,
        "secret": secret,
        "hint": hint,
    }


def _on_people(st: State, action) -> None:
    if action in ("esc", "backspace"):
        st.phase = "chat" if st.room_id else "rooms"
        return
    count = len(st.people)
    if not count:
        return
    if action in ("up", "left"):
        st.people_i = max(0, st.people_i - 1)
    elif action in ("down", "right"):
        st.people_i = min(count - 1, st.people_i + 1)


def _on_info(st: State, action, commands) -> None:
    if action in ("esc", "backspace"):
        st.phase = "chat" if st.room_id else "rooms"
        return
    count = len(st.info_rows)
    if action in ("up", "left"):
        st.info_i = max(0, st.info_i - 1)
    elif action in ("down", "right") and count:
        st.info_i = min(count - 1, st.info_i + 1)
    elif action == "enter":
        _chat_menu(st)


def _on_capture(st: State, action, commands) -> None:
    if action == "esc":
        commands.put(("capture_cancel", {}))
    elif action == "enter":
        if st.capture == "photo":
            commands.put(("capture_shoot", {}))
        else:
            commands.put(("capture_send", {}))


def _load_older(st: State, commands) -> None:
    if st.loading_history or not st.room_id:
        return
    st.loading_history = True
    commands.put(("older", {"room_id": st.room_id}))


def _open_composer(st: State) -> None:
    st.composer_on = True
    st.composer_i = len(st.composer)


def _on_chat(st: State, action, commands) -> None:
    if st.composer_on:
        if action == "esc":
            st.composer_on = False
            st.edit_id = None
            st.reply_id = None
            st.reply_preview = ""
            commands.put(("typing", {"room_id": st.room_id, "on": False}))
            return
        if action == "enter":
            text = st.composer.strip()
            st.composer = ""
            st.composer_i = 0
            st.composer_on = False
            commands.put(("typing", {"room_id": st.room_id, "on": False}))
            if text:
                _send_or_command(st, text, commands)
            return
        before = st.composer
        st.composer, st.composer_i = _edit(st.composer, st.composer_i, action)
        if st.composer != before:
            commands.put(("typing", {"room_id": st.room_id, "on": bool(st.composer)}))
        return
    ch = _char(action)
    if action == "esc":
        commands.put(("save_draft", {"room_id": st.room_id, "text": st.composer}))
        st.phase = "rooms"
        st.room_id = ""
        return
    if action in ("up", "left"):
        if st.selected <= 0:
            _load_older(st, commands)
        else:
            st.selected -= 1
        return
    if action in ("down", "right"):
        if not st.lines or st.selected >= len(st.lines) - 1:
            _open_composer(st)
        else:
            st.selected += 1
        return
    if action == "pageup":
        if st.selected <= 0:
            _load_older(st, commands)
        else:
            st.selected = max(0, st.selected - 3)
        return
    if action == "pagedown":
        if not st.lines or st.selected >= len(st.lines) - 1:
            _open_composer(st)
        else:
            st.selected = min(len(st.lines) - 1, st.selected + 3)
        return
    if action == "enter":
        line = _selected(st)
        if line and line.local and line.kind in ("image", "audio", "file"):
            st.toast_msg("Still sending")
        elif line and line.kind == "image" and _has_media(line):
            commands.put(("image", {"room_id": st.room_id, "event_id": line.event_id}))
        elif line and _is_audio(line) and _has_media(line):
            commands.put(("play", {"room_id": st.room_id, "event_id": line.event_id}))
        else:
            _open_composer(st)
        return
    if ch == "r":
        _begin_reply(st)
        return
    if ch == "e":
        _begin_edit(st)
        return
    if ch == "d":
        line = _selected(st)
        if line and line.mine and not line.local:
            st.modal = {
                "type": "confirm",
                "title": "Delete message",
                "body": line.body[:80],
                "purpose": "redact",
                "event_id": line.event_id,
            }
        return
    if ch == "a":
        _react_menu(st)
        return
    if ch == "i":
        line = _selected(st)
        if line and line.kind == "image" and _has_media(line):
            commands.put(("image", {"room_id": st.room_id, "event_id": line.event_id}))
        else:
            st.toast_msg("No image on this message")
        return
    if ch == "p":
        line = _selected(st)
        if line and _is_audio(line) and _has_media(line):
            commands.put(("play", {"room_id": st.room_id, "event_id": line.event_id}))
        else:
            st.toast_msg("No audio on this message")
        return
    if ch == "m":
        commands.put(("members", {"room_id": st.room_id}))
        return
    if ch == "o":
        commands.put(("info", {"room_id": st.room_id}))
        return
    if ch in ("h", "?"):
        st.help = True
        st.help_scroll = 0


def _selected(st: State):
    if not st.lines:
        return None
    st.selected = max(0, min(st.selected, len(st.lines) - 1))
    return st.lines[st.selected]


def _react_menu(st: State) -> None:
    line = _selected(st)
    if not line or line.local or not line.event_id or line.kind == "redacted":
        st.toast_msg("Nothing to react to")
        return
    st.modal = {
        "type": "menu",
        "title": "React",
        "i": 0,
        "items": [(f"{emoji}  {label}", "react:" + emoji) for label, emoji in (
            ("Like", "👍"),
            ("Love", "❤️"),
            ("Haha", "😂"),
            ("Party", "🎉"),
            ("Looking", "👀"),
            ("Dislike", "👎"),
        )],
    }


def _begin_reply(st: State) -> None:
    line = _selected(st)
    if not line:
        return
    st.reply_id = line.event_id
    st.reply_preview = f"{line.sender}: {line.body}"[:40]
    st.edit_id = None
    st.composer_on = True
    st.composer_i = len(st.composer)
    st.toast_msg("Replying")


def _begin_edit(st: State) -> None:
    line = _selected(st)
    if not line or not line.mine or line.kind in ("redacted", "encrypted"):
        st.toast_msg("Can only edit your own messages")
        return
    st.edit_id = line.event_id
    st.reply_id = None
    st.composer = line.body
    st.composer_i = len(st.composer)
    st.composer_on = True


def _send_or_command(st: State, text: str, commands) -> None:
    if text.startswith("/me "):
        commands.put(("send", {"room_id": st.room_id, "text": text[4:], "emote": True, "reply": st.reply_id, "edit": st.edit_id}))
    elif text.startswith("/join "):
        commands.put(("join", {"room": text.split(maxsplit=1)[1]}))
    elif text.startswith("/invite "):
        commands.put(("invite", {"room_id": st.room_id, "user": text.split(maxsplit=1)[1]}))
    elif text.startswith("/nick "):
        commands.put(("nick", {"name": text.split(maxsplit=1)[1]}))
    elif text == "/leave":
        commands.put(("leave", {"room_id": st.room_id}))
    else:
        commands.put(
            (
                "send",
                {
                    "room_id": st.room_id,
                    "text": text,
                    "emote": False,
                    "reply": st.reply_id,
                    "edit": st.edit_id,
                },
            )
        )
    st.reply_id = None
    st.reply_preview = ""
    st.edit_id = None


def _on_modal(st: State, action, commands) -> None:
    modal = st.modal or {}
    kind = modal.get("type")
    if kind == "prompt":
        if action == "esc":
            st.modal = None
            return
        if action == "enter":
            text = (modal.get("text") or "").strip()
            purpose = modal.get("purpose")
            st.modal = None
            _finish_prompt(st, purpose, text, commands)
            return
        modal["text"], modal["i"] = _edit(modal.get("text") or "", modal.get("i") or 0, action)
        return
    if kind == "menu":
        items = modal.get("items") or []
        if action == "esc":
            st.modal = None
            return
        if action in ("up", "left"):
            modal["i"] = max(0, modal.get("i", 0) - 1)
            return
        if action in ("down", "right"):
            modal["i"] = min(max(0, len(items) - 1), modal.get("i", 0) + 1)
            return
        if action == "enter" and items:
            choice = items[modal.get("i", 0)]
            ident = choice[1] if isinstance(choice, tuple) else choice
            st.modal = None
            _finish_menu(st, ident, commands)
        return
    if kind == "confirm":
        if action == "enter" or _char(action) == "y":
            purpose = modal.get("purpose")
            st.modal = None
            if purpose == "accept":
                commands.put(("join", {"room": modal.get("room_id")}))
            elif purpose == "decline":
                commands.put(("leave", {"room_id": modal.get("room_id")}))
            elif purpose == "redact":
                commands.put(("redact", {"room_id": st.room_id, "event_id": modal.get("event_id")}))
            elif purpose == "leave":
                commands.put(("leave", {"room_id": st.room_id}))
            elif purpose == "logout":
                commands.put(("logout", {}))
            elif purpose == "cross_create":
                commands.put(("cross_create", {}))
            elif purpose == "encrypt":
                commands.put(("encrypt", {"room_id": st.room_id}))
            return
        if action == "esc" or _char(action) == "n":
            if modal.get("purpose") == "accept":
                room_id = modal.get("room_id")
                st.modal = {
                    "type": "confirm",
                    "title": "Decline invitation?",
                    "body": "This dismisses the invite.",
                    "purpose": "decline",
                    "room_id": room_id,
                }
                return
            st.modal = None
        return
    if kind == "text":
        if action in ("esc", "enter"):
            st.modal = None
        return
    if kind == "verify":
        if action == "enter":
            stage = modal.get("stage")
            st.modal = None
            if stage == "emoji":
                commands.put(("verify_confirm", {}))
            else:
                commands.put(("verify_accept", {}))
            return
        if _char(action) == "n" and modal.get("stage") == "emoji":
            st.modal = None
            commands.put(("verify_reject", {}))
            return
        if action == "esc":
            st.modal = None
            commands.put(("verify_cancel", {}))


def _finish_prompt(st: State, purpose: str, text: str, commands) -> None:
    if not text:
        return
    if purpose == "join":
        commands.put(("join", {"room": text}))
    elif purpose == "dm":
        commands.put(("dm", {"user": text}))
    elif purpose == "invite":
        commands.put(("invite", {"room_id": st.room_id, "user": text}))
    elif purpose == "nick":
        commands.put(("nick", {"name": text}))
    elif purpose == "search":
        needle = text.lower()
        hits = [i for i, line in enumerate(st.lines) if needle in line.body.lower() or needle in line.sender.lower()]
        if hits:
            st.selected = hits[-1]
            st.toast_msg(f"{len(hits)} match" + ("es" if len(hits) != 1 else ""))
        else:
            st.toast_msg("No match in loaded messages")
    elif purpose == "file":
        commands.put(("file", {"room_id": st.room_id, "path": text}))
    elif purpose == "verify_user":
        commands.put(("verify_user", {"user": text}))
    elif purpose == "cross_recover":
        commands.put(("cross_recover", {"key": text}))
    elif purpose == "cross_create":
        commands.put(("cross_create", {"password": text}))
    elif purpose == "create_name":
        st.modal = {
            "type": "menu",
            "title": text,
            "i": 0,
            "items": [
                ("Private, encrypted", "create:encrypted:" + text),
                ("Private", "create:private:" + text),
                ("Public", "create:public:" + text),
            ],
        }


def _finish_menu(st: State, ident: str, commands) -> None:
    if ident == "join":
        _prompt(st, "Join room", "join", "#room:server or !id")
    elif ident == "dm":
        _prompt(st, "Direct message", "dm", "@user:server")
    elif ident == "create":
        _prompt(st, "Room name", "create_name", "name")
    elif ident == "settings":
        _open_settings(st)
    elif ident == "verify":
        st.modal = {
            "type": "text",
            "title": "Verify",
            "body": "On your other client, open Devices and verify Cardputer Zero. Accept the check on this screen.",
        }
    elif ident == "about":
        from . import __version__

        st.modal = {
            "type": "text",
            "title": "About",
            "body": (
                "MatrixZero\n"
                "A Matrix client for the Cardputer Zero.\n\n"
                "Made by z3r0c1ph3r\n"
                f"Version {__version__}"
            ),
        }
    elif ident == "help":
        st.help = True
        st.help_scroll = 0
    elif ident == "quit":
        st.quit = True
    elif ident == "nick":
        _prompt(st, "Display name", "nick", "name shown to others")
    elif ident == "device":
        st.modal = {
            "type": "text",
            "title": "This device",
            "body": f"{st.me}\n{st.device_id}\n\nIn your other client, open sessions and verify MatrixZero.",
        }
    elif ident == "verify_user":
        _prompt(st, "Verify user", "verify_user", "@user:server")
    elif ident == "logout":
        st.modal = {
            "type": "confirm",
            "title": "Log out",
            "body": "This device will forget the session.",
            "purpose": "logout",
        }
    elif ident == "invite":
        _prompt(st, "Invite", "invite", "@user:server")
    elif ident == "members":
        commands.put(("members", {"room_id": st.room_id}))
    elif ident == "older":
        commands.put(("older", {"room_id": st.room_id}))
    elif ident == "refresh":
        commands.put(("refresh", {"room_id": st.room_id}))
    elif ident == "photo":
        commands.put(("photo", {"room_id": st.room_id}))
    elif ident == "voice":
        commands.put(("voice", {"room_id": st.room_id}))
    elif ident == "unread":
        commands.put(("unread", {"room_id": st.room_id}))
    elif ident == "cross":
        commands.put(("cross_check", {}))
    elif ident == "backup":
        commands.put(("backup_restore", {}))
    elif ident == "pin":
        _toggle_pin(st, commands)
    elif ident == "search":
        _prompt(st, "Search loaded messages", "search", "text")
    elif ident == "file":
        _prompt(st, "Send file", "file", "/home/pi/file.png")
    elif ident == "encrypt":
        st.modal = {
            "type": "confirm",
            "title": "Encrypt this room?",
            "body": "New messages will be end-to-end encrypted. This cannot be undone.",
            "purpose": "encrypt",
        }
    elif ident == "leave":
        st.modal = {
            "type": "confirm",
            "title": "Leave room?",
            "body": st.title,
            "purpose": "leave",
        }
    elif ident.startswith("react:"):
        line = _selected(st)
        if line:
            commands.put(("react", {"room_id": st.room_id, "event_id": line.event_id, "key": ident.split(":", 1)[1]}))
    elif ident.startswith("create:"):
        _kind, mode, name = ident.split(":", 2)
        commands.put(("create", {"name": name, "mode": mode}))
    elif ident == "noop":
        return
