"""Turn raw Matrix events into lines the 320x170 UI can draw."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Line:
    event_id: str
    sender: str
    sender_id: str
    body: str
    ts: int
    kind: str = "text"  # text, emote, notice, image, file, redacted, encrypted
    mine: bool = False
    reply_to: str | None = None
    edited: bool = False
    reactions: dict[str, int] = field(default_factory=dict)
    mxc: str | None = None
    media: dict | None = None
    local: bool = False
    failed: bool = False
    seen: list[str] = field(default_factory=list)


def strip_reply_fallback(body: str) -> str:
    """Drop the quoted fallback Matrix clients prepend to replies."""
    lines = body.split("\n")
    if not lines or not lines[0].startswith("> "):
        return body.strip()
    for i, line in enumerate(lines):
        if line == "" and i + 1 < len(lines):
            return "\n".join(lines[i + 1 :]).strip()
    return body.strip()


def display_localpart(user_id: str) -> str:
    if user_id.startswith("@") and ":" in user_id:
        return user_id[1:].split(":", 1)[0]
    return user_id or "?"


def _msgtype_kind(msgtype: str) -> str:
    return {
        "m.text": "text",
        "m.emote": "emote",
        "m.notice": "notice",
        "m.image": "image",
        "m.file": "file",
        "m.audio": "audio",
        "m.video": "file",
        "m.location": "text",
    }.get(msgtype, "text")


def apply_event(lines: list[Line], source: dict, my_id: str, names: dict[str, str]) -> None:
    """Merge one raw event into ``lines`` (edits, reactions, redactions)."""
    if not isinstance(source, dict):
        return
    etype = source.get("type", "")
    content = source.get("content") or {}
    event_id = source.get("event_id") or ""
    sender = source.get("sender") or ""
    ts = int(source.get("origin_server_ts") or 0)
    if etype == "m.room.redaction":
        target = content.get("redacts") or source.get("redacts") or ""
        for line in lines:
            if line.event_id == target:
                line.kind = "redacted"
                line.body = "message deleted"
                line.mxc = None
                line.reactions.clear()
        return
    if etype == "m.reaction":
        rel = content.get("m.relates_to") or {}
        target = rel.get("event_id") or ""
        key = rel.get("key") or ""
        if target and key:
            for line in lines:
                if line.event_id == target:
                    line.reactions[key] = line.reactions.get(key, 0) + 1
        return
    if etype == "m.room.encrypted":
        if not event_id or any(line.event_id == event_id for line in lines):
            return
        lines.append(
            Line(
                event_id=event_id,
                sender=names.get(sender, display_localpart(sender)),
                sender_id=sender,
                body="encrypted message",
                ts=ts,
                kind="encrypted",
                mine=sender == my_id,
            )
        )
        return
    if etype != "m.room.message":
        return
    rel = content.get("m.relates_to") or {}
    rel_type = rel.get("rel_type")
    if rel_type == "m.replace":
        target = rel.get("event_id") or ""
        new = content.get("m.new_content") or content
        body = strip_reply_fallback(str(new.get("body") or ""))
        for line in lines:
            if line.event_id == target:
                line.body = body
                line.edited = True
                line.kind = _msgtype_kind(new.get("msgtype") or "m.text")
        return
    if rel_type == "m.annotation":
        return
    if not event_id or any(line.event_id == event_id for line in lines):
        return
    msgtype = content.get("msgtype") or "m.text"
    body = strip_reply_fallback(str(content.get("body") or ""))
    reply = None
    in_reply = rel.get("m.in_reply_to") or {}
    if isinstance(in_reply, dict) and in_reply.get("event_id"):
        reply = in_reply["event_id"]
    info = content.get("info") or {}
    if not isinstance(info, dict):
        info = {}
    mxc = content.get("url")
    file_obj = content.get("file") or {}
    if not mxc and isinstance(file_obj, dict):
        mxc = file_obj.get("url")
    kind = _msgtype_kind(msgtype)
    filename = content.get("filename")
    # When filename is set, body is a caption.
    name = filename if isinstance(filename, str) and filename.strip() else body
    if kind == "image":
        body = media_label("image", name)
    elif kind == "audio":
        audio = content.get("org.matrix.msc1767.audio") or {}
        duration = info.get("duration") or (audio.get("duration") if isinstance(audio, dict) else 0)
        body = media_label("audio", name, duration if isinstance(duration, (int, float)) else 0)
    elif kind == "file":
        body = media_label("video" if msgtype == "m.video" else "file", name)
    media = file_obj if isinstance(file_obj, dict) and file_obj.get("key") else None
    lines.append(
        Line(
            event_id=event_id,
            sender=names.get(sender, display_localpart(sender)),
            sender_id=sender,
            body=body,
            ts=ts,
            kind=kind,
            mine=sender == my_id,
            reply_to=reply,
            mxc=mxc if isinstance(mxc, str) else None,
            media=media,
        )
    )


def media_label(kind: str, name: str = "", duration_ms: float = 0) -> str:
    tag = audio_label(duration_ms) if kind == "audio" else f"<{kind}>"
    name = " ".join(str(name or "").split())
    return f"{tag} {name}" if name else tag


def audio_label(duration_ms: float) -> str:
    if not duration_ms or duration_ms <= 0:
        return "<audio>"
    seconds = int(round(duration_ms / 1000))
    return f"<audio {seconds // 60}:{seconds % 60:02d}>"


def reply_preview(lines: list[Line], event_id: str | None) -> str:
    if not event_id:
        return ""
    for line in lines:
        if line.event_id == event_id:
            text = line.body.replace("\n", " ")
            return f"{line.sender}: {text}"[:48]
    return ""


def sorted_lines(lines: list[Line]) -> list[Line]:
    return sorted(lines, key=lambda line: (line.ts, line.event_id))
