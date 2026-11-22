"""Battery and Wi-Fi readings for the status bar.

The Cardputer Zero reports the pack through the bq27220 supply and the
radio through wlan0. Readings are cached for a second so the frame loop
does not walk sysfs every paint.
"""

from __future__ import annotations

import os
import time

_CACHE: dict[str, object] = {"at": 0.0, "bars": -1, "percent": None, "charging": False}


def bars_from_level(level: int) -> int:
    """Map a dBm reading, or a positive quality percent, to 0–4 bars."""
    if level < 0:
        if level >= -55:
            return 4
        if level >= -67:
            return 3
        if level >= -75:
            return 2
        if level >= -85:
            return 1
        return 0
    if level >= 75:
        return 4
    if level >= 50:
        return 3
    if level >= 25:
        return 2
    if level > 0:
        return 1
    return 0


def level_from_wireless(text: str, iface: str = "wlan0") -> int | None:
    for line in text.splitlines():
        if ":" not in line or line.lstrip().startswith("Inter") or line.lstrip().startswith("face"):
            continue
        name, rest = line.split(":", 1)
        if name.strip() != iface:
            continue
        parts = rest.split()
        if len(parts) < 3:
            return None
        raw = parts[2].rstrip(".")
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def read_wifi(net: str = "/sys/class/net", wireless: str = "/proc/net/wireless") -> int:
    """Return 0–4 bars, or -1 when the radio is down."""
    state = _read(os.path.join(net, "wlan0", "operstate"))
    if state not in ("up", "dormant", "unknown"):
        return -1
    try:
        with open(wireless, encoding="utf-8", errors="replace") as handle:
            level = level_from_wireless(handle.read())
    except OSError:
        level = None
    if level is None:
        return 3 if state == "up" else -1
    return bars_from_level(level)


def read_battery(root: str = "/sys/class/power_supply") -> tuple[int | None, bool]:
    """Return capacity percent and whether the pack is charging."""
    try:
        names = os.listdir(root)
    except OSError:
        return None, False
    for name in names:
        base = os.path.join(root, name)
        if _read(os.path.join(base, "type")) != "Battery":
            continue
        raw = _read(os.path.join(base, "capacity"))
        try:
            percent = max(0, min(100, int(raw)))
        except ValueError:
            percent = None
        charging = _read(os.path.join(base, "status")) == "Charging"
        return percent, charging
    return None, False


def current() -> tuple[int, int | None, bool]:
    """Bars, percent, charging. Bars is -1 when Wi-Fi is down."""
    now = time.monotonic()
    if now - float(_CACHE["at"]) < 1.0:
        return _CACHE["bars"], _CACHE["percent"], _CACHE["charging"]  # type: ignore[return-value]
    bars = read_wifi()
    percent, charging = read_battery()
    _CACHE["at"] = now
    _CACHE["bars"] = bars
    _CACHE["percent"] = percent
    _CACHE["charging"] = charging
    return bars, percent, charging
