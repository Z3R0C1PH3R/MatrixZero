"""Keyboard decoding for the Cardputer Zero and a normal USB keyboard."""

from __future__ import annotations

import os
import select
import struct
import time

# Linux evdev codes. The Cardputer's sym layer emits the codes in SYM, not
# the characters printed in blue. The table matches
# /usr/share/keymaps/tca8418_keypad_m5stack_keymap.map on the device.
SYM = {
    26: "!",
    27: "@",
    39: "#",
    40: "$",
    41: "%",
    43: "^",
    51: "&",
    52: "*",
    53: "(",
    55: "~",
    69: "`",
    70: "_",
    71: "-",
    72: "+",
    73: "=",
    74: "[",
    75: "]",
    76: "{",
    77: "}",
    79: ";",
    80: ":",
    81: "'",
    82: '"',
    83: "<",
    85: ">",
    86: "\\",
    89: "|",
    90: ",",
    91: ".",
    92: "/",
    93: "?",
    94: ")",
}

LETTERS = {}
for code, ch in zip(range(16, 26), "qwertyuiop"):
    LETTERS[code] = ch
for code, ch in zip(range(30, 39), "asdfghjkl"):
    LETTERS[code] = ch
for code, ch in zip(range(44, 51), "zxcvbnm"):
    LETTERS[code] = ch

DIGITS = {code: str((code - 1) % 10) for code in range(2, 12)}

US_SHIFT_DIGIT = {
    "1": "!",
    "2": "@",
    "3": "#",
    "4": "$",
    "5": "%",
    "6": "^",
    "7": "&",
    "8": "*",
    "9": "(",
    "0": ")",
}

US_PUNCT = {
    12: ("-", "_"),
    13: ("=", "+"),
    26: ("[", "{"),
    27: ("]", "}"),
    39: (";", ":"),
    40: ("'", '"'),
    41: ("`", "~"),
    43: ("\\", "|"),
    51: (",", "<"),
    52: (".", ">"),
    53: ("/", "?"),
}

NAV = {
    14: "backspace",
    15: "tab",
    28: "enter",
    103: "up",
    108: "down",
    105: "left",
    106: "right",
    102: "home",
    107: "end",
    104: "pageup",
    109: "pagedown",
    111: "delete",
    138: "help",
}

# Fn+letter on the Cardputer is translated by the kernel into these.
# Plain f/x/z/c are also arrows when a screen is not editing text.
ARROW_LETTERS = {"f": "up", "x": "down", "z": "left", "c": "right"}

ESC_HOLD = 1.2

_EV_KEY = 1
_EVENT_FMT = "llHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)
_EVIOCGRAB = 0x40044590


def decode(code: int, shift: bool, caps: bool, cardputer: bool, nav_letters: bool):
    """Return an action string, ('char', ch), or None."""
    if code in NAV:
        return NAV[code]
    if cardputer and code in SYM:
        return ("char", SYM[code])
    if code in LETTERS:
        ch = LETTERS[code]
        if nav_letters and not shift and ch in ARROW_LETTERS:
            return ARROW_LETTERS[ch]
        if shift ^ caps:
            ch = ch.upper()
        return ("char", ch)
    if code in DIGITS:
        ch = DIGITS[code]
        # Keys 4-8 sit under the screen. Outside text entry they are actions.
        if nav_letters and ch in "45678":
            return "act" + ch
        if shift and not cardputer:
            ch = US_SHIFT_DIGIT[ch]
        return ("char", ch)
    if not cardputer and code in US_PUNCT:
        plain, shifted = US_PUNCT[code]
        return ("char", shifted if shift else plain)
    if code == 57:
        return ("char", " ")
    return None


class Keyboard:
    """Read the built-in keypad. Grabs it so the launcher does not see keys."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.environ.get(
            "MATRIXZERO_KBD", "/dev/input/cardputer-zero-internal"
        )
        self.cardputer = True
        self._fd = None
        self._grabbed = False
        self.shift = False
        self.ctrl = False
        self.fn = False
        self.caps = False
        self._esc_at = None
        self._esc_fired = False
        self._fds: list[tuple[int, bool]] = []
        self._known: set[str] = set()
        self._paths: dict[int, str] = {}
        self._open()
        self._scan()

    def _open(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            self._fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            self._fd = None
            return
        name = ""
        sysname = "/sys/class/input/" + os.path.basename(os.path.realpath(self.path)) + "/device/name"
        try:
            name = open(sysname, encoding="utf-8").read().strip().lower()
        except OSError:
            name = ""
        self.cardputer = "tca8418" in name or "cardputer" in self.path
        try:
            import fcntl

            fcntl.ioctl(self._fd, _EVIOCGRAB, 1)
            self._grabbed = True
        except OSError:
            self._grabbed = False

        self._fds.append((self._fd, self.cardputer))
        self._known.add(os.path.realpath(self.path))

    def _scan(self) -> None:
        folder = "/dev/input"
        if not os.path.isdir(folder):
            return
        for name in os.listdir(folder):
            if not name.startswith("event"):
                continue
            path = os.path.join(folder, name)
            real = os.path.realpath(path)
            if real in self._known or path in self._known:
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            sysname = f"/sys/class/input/{name}/device/name"
            try:
                label = open(sysname, encoding="utf-8").read().strip().lower()
            except OSError:
                label = ""
            if any(word in label for word in ("mouse", "hdmi", "headphone", "ir", "gpio", "audio", "sound")):
                os.close(fd)
                self._known.add(real)
                continue
            cardputer = "tca8418" in label
            self._fds.append((fd, cardputer))
            self._known.add(real)
            self._paths[fd] = real

    def _esc_held(self) -> list:
        if self._esc_at is not None and not self._esc_fired and time.monotonic() - self._esc_at >= ESC_HOLD:
            self._esc_fired = True
            return ["quit"]
        return []

    def poll(self, timeout: float, nav_letters: bool) -> list:
        self._scan()
        if not self._fds:
            return []
        fds = [fd for fd, _ in self._fds]
        try:
            ready, _, _ = select.select(fds, [], [], timeout)
        except OSError:
            self._fds = []
            self._known = set()
            self._fd = None
            self._open()
            return []
        if not ready:
            return self._esc_held()
        actions = self._esc_held()
        flags = {fd: cardputer for fd, cardputer in self._fds}
        for fd in ready:
            try:
                data = os.read(fd, _EVENT_SIZE * 64)
            except OSError:
                self._drop(fd)
                continue
            actions.extend(self._parse(data, flags.get(fd, False), nav_letters))
        return actions

    def _drop(self, fd: int) -> None:
        self._fds = [(open_fd, flag) for open_fd, flag in self._fds if open_fd != fd]
        # A keyboard plugged in again gets the same name.
        self._known.discard(self._paths.pop(fd, ""))
        try:
            os.close(fd)
        except OSError:
            pass

    def _parse(self, data: bytes, cardputer: bool, nav_letters: bool) -> list:
        actions = []
        for offset in range(0, len(data) - _EVENT_SIZE + 1, _EVENT_SIZE):
            _, _, etype, code, value = struct.unpack_from(_EVENT_FMT, data, offset)
            if etype != _EV_KEY:
                continue
            if code in (42, 54):
                self.shift = value != 0
                continue
            if code in (29, 97):
                self.ctrl = value != 0
                continue
            if code == 464:  # KEY_FN
                self.fn = value != 0
                continue
            if code == 58 and value == 1:
                self.caps = not self.caps
                continue
            if code == 1:
                actions.extend(self._esc(value))
                continue
            if value not in (1, 2):
                continue
            if self.fn and code == 35:
                actions.append("help")
                continue
            if self.ctrl and code == 46:  # ctrl+c
                actions.append("quit")
                continue
            action = decode(code, self.shift, self.caps, cardputer, nav_letters)
            if self.fn and action == "up":
                action = "pageup"
            elif self.fn and action == "down":
                action = "pagedown"
            if action:
                actions.append(action)
        return actions

    def _esc(self, value: int) -> list:
        """A tap is back. Holding Esc for over a second leaves the app.

        The keypad does not send key-repeat, so poll() also checks the timer
        while the key is down. A repeated press must not restart it.
        """
        now = time.monotonic()
        if value == 1:
            if self._esc_at is None:
                self._esc_at = now
                self._esc_fired = False
            return []
        if value == 2:
            return self._esc_held()
        if value == 0 and self._esc_at is not None:
            held = now - self._esc_at
            fired = self._esc_fired
            self._esc_at = None
            self._esc_fired = False
            if fired:
                return []
            return ["quit"] if held >= ESC_HOLD else ["esc"]
        return []

    def close(self) -> None:
        if self._grabbed and self._fd is not None:
            try:
                import fcntl

                fcntl.ioctl(self._fd, _EVIOCGRAB, 0)
            except OSError:
                pass
        for fd, _flag in self._fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._fds = []
        self._fd = None
        self._grabbed = False


def stdin_keys(timeout: float, nav_letters: bool) -> list:
    """Optional host fallback when stdin is a terminal. Unused on the device."""
    del timeout, nav_letters
    return []
