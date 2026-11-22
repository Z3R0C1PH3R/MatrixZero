"""Room titles from real names, never "and N others"."""

from __future__ import annotations


def room_title(
    explicit: str | None,
    alias: str | None,
    names: dict[str, str],
    my_id: str,
    room_id: str,
) -> str:
    title = (explicit or "").strip()
    if title:
        return title
    others = []
    for user_id, name in names.items():
        if user_id == my_id:
            continue
        label = (name or "").strip() or user_id
        if label:
            others.append(label)
    others.sort(key=str.lower)
    if others:
        return ", ".join(others)
    if alias:
        return alias
    return room_id
