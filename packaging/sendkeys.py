#!/usr/bin/env python3
"""Inject keys through /dev/uinput. MatrixZero reads that virtual keyboard too."""

from __future__ import annotations

import os
import struct
import sys
import time

# Linux ioctl numbers for a 64-bit kernel.
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_CREATE = 0x5501
UI_DEV_SETUP = 0x405C5503
EV_KEY = 1
EV_SYN = 0

KEYS = {
    "esc": 1,
    "1": 2,
    "2": 3,
    "3": 4,
    "4": 5,
    "5": 6,
    "6": 7,
    "7": 8,
    "8": 9,
    "9": 10,
    "0": 11,
    "tab": 15,
    "q": 16,
    "w": 17,
    "e": 18,
    "r": 19,
    "t": 20,
    "y": 21,
    "u": 22,
    "i": 23,
    "o": 24,
    "p": 25,
    "enter": 28,
    "a": 30,
    "s": 31,
    "d": 32,
    "f": 33,
    "g": 34,
    "h": 35,
    "j": 36,
    "k": 37,
    "l": 38,
    "z": 44,
    "x": 45,
    "c": 46,
    "v": 47,
    "b": 48,
    "n": 49,
    "m": 50,
    "space": 57,
    "up": 103,
    "down": 108,
    "left": 105,
    "right": 106,
}


def emit(fd: int, etype: int, code: int, value: int) -> None:
    os.write(fd, struct.pack("llHHi", 0, 0, etype, code, value))


def tap(fd: int, code: int) -> None:
    emit(fd, EV_KEY, code, 1)
    emit(fd, EV_SYN, 0, 0)
    time.sleep(0.04)
    emit(fd, EV_KEY, code, 0)
    emit(fd, EV_SYN, 0, 0)
    time.sleep(0.12)


def main() -> int:
    names = sys.argv[1:]
    if not names:
        print("usage: sendkeys.py up down enter", file=sys.stderr)
        return 2
    fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    import fcntl

    fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
    wanted = {KEYS[name] for name in names}
    for code in wanted:
        fcntl.ioctl(fd, UI_SET_KEYBIT, code)
    setup = struct.pack("<HHHH", 3, 1, 1, 1) + b"MatrixZero Keys".ljust(80, b"\0") + struct.pack("<I", 0)
    fcntl.ioctl(fd, UI_DEV_SETUP, setup)
    fcntl.ioctl(fd, UI_DEV_CREATE)
    time.sleep(0.4)
    for name in names:
        tap(fd, KEYS[name])
    time.sleep(0.2)
    os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
