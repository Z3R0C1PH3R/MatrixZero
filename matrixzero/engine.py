"""Matrix network session. Runs on a background asyncio loop."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import queue
import re
import time
from pathlib import Path

from . import oauth
from .cache import MessageCache
from .names import room_title
from .parse import Line, apply_event, display_localpart, media_label, sorted_lines
from .sas import fix_nio_sas
from .state import RoomRow, Store

log = logging.getLogger("matrixzero")

# Uploads, downloads and key restores run beside other commands so
# scrolling and capture keys still respond.
SLOW_COMMANDS = {"capture_send", "file", "play", "image", "cross_recover", "backup_restore"}

SYNC_FILTER = {
    "presence": {"types": []},
    "room": {
        "timeline": {"limit": 20},
        "state": {"lazy_load_members": True},
        "ephemeral": {"types": ["m.typing", "m.receipt"]},
    },
}


async def _load_local(client) -> None:
    """Read rooms already stored on disk so the list does not wait on the network."""
    load = getattr(client, "load_store", None)
    if load is None:
        return
    try:
        loaded = load()
        if asyncio.iscoroutine(loaded):
            await loaded
    except Exception:
        log.exception("could not load the local store")


def data_dir() -> Path:
    root = os.environ.get("XDG_DATA_HOME")
    base = Path(root) if root else Path.home() / ".local" / "share"
    path = base / "matrixzero"
    path.mkdir(parents=True, exist_ok=True)
    return path


def run(store: Store, commands: queue.Queue) -> None:
    try:
        asyncio.run(_amain(store, commands))
    except Exception:
        log.exception("matrix loop stopped")
        with store.lock:
            store.data.busy = False
            store.data.status = "Matrix stopped"
            store.data.toast_msg("Matrix stopped. See the log.")


async def _amain(store: Store, commands: queue.Queue) -> None:
    session_path = data_dir() / "session.json"
    client = None
    if session_path.exists():
        try:
            saved = json.loads(session_path.read_text(encoding="utf-8"))
            client = await _connect(saved["homeserver"], saved["user_id"], saved.get("device_id"))
            client.restore_login(saved["user_id"], saved["device_id"], saved["access_token"])
            if saved.get("oauth"):
                _keep_fresh(client, saved["oauth"], store, session_path, saved["homeserver"])
            _attach_verify(client, store)
            await _load_local(client)
            with store.lock:
                store.data.me = saved["user_id"]
                store.data.device_id = saved["device_id"]
                store.data.phase = "rooms"
                store.data.status = ""
                store.data.syncing = False
            log.info("restored session for %s", saved["user_id"])
        except Exception:
            log.exception("could not restore session")
            client = None
    if client is None:
        with store.lock:
            store.data.phase = "login"
            store.data.status = ""
            store.data.busy = False

    back_tokens: dict[str, str] = {}
    live_tokens: dict[str, str] = {}
    verify = {"request": None, "sas": None}
    cache = MessageCache(data_dir() / "messages.sqlite")
    cached_rooms = cache.load_rooms()
    if cached_rooms:
        with store.lock:
            if not store.data.rooms:
                store.data.rooms = cached_rooms
            if client is not None:
                store.data.phase = "rooms"
                store.data.syncing = True
    if client is not None:
        # The nio store keeps the sync token but not room state. Syncing on
        # from that token only returns rooms with new events, and nio cannot
        # send to any room it has not seen in this run.
        client.next_batch = None
        if hasattr(client, "loaded_sync_token"):
            client.loaded_sync_token = None
        client._mz_full_sync = True
    if client is not None:
        _refresh_rooms(store, client, cache)
    member_budget = {"n": 0}

    async def sync_loop():
        first = True
        told_server = False
        while True:
            with store.lock:
                if store.data.quit:
                    return
                logged = client is not None and store.data.phase != "login"
            if not logged:
                await asyncio.sleep(0.2)
                continue
            try:
                if first:
                    with store.lock:
                        store.data.syncing = True
                # timeout=0 makes nio wait with no client deadline, so a slow
                # homeserver keeps the list on "Syncing" forever.
                resp = await client.sync(timeout=3000 if first else 20000, sync_filter=SYNC_FILTER)
                if _is_error(resp):
                    message = getattr(resp, "message", "") or resp.__class__.__name__
                    log.warning("sync failed: %s", message)
                    if not told_server:
                        told_server = True
                        with store.lock:
                            store.data.toast_msg("Server error. Showing saved rooms.")
                    await asyncio.sleep(8)
                    continue
                if told_server:
                    told_server = False
                    with store.lock:
                        store.data.toast_msg("Connected again")
                first = False
                _note_tokens(resp, back_tokens, live_tokens)
                changed = _ingest_sync(resp, client, store, cache)
                _refresh_rooms(store, client, cache)
                _refresh_open_room(store, client, cache)
                _refresh_typing(store, client)
                with store.lock:
                    open_room = store.data.room_id if store.data.phase == "chat" else ""
                if open_room in changed:
                    await _mark_read(client, store, open_room)
                _track_own_devices(client, resp)
                await _publish_keys(client, store)
                await _advance_verification(client, store)
                await _retry_locked(client, store, cache)
                if member_budget["n"] < 12:
                    await _fill_members(client, cache, member_budget)
                    _refresh_rooms(store, client, cache)
            except oauth.SessionEnded:
                await asyncio.sleep(0.2)
            except Exception as exc:
                log.warning("sync failed: %s", exc)
                with store.lock:
                    store.data.toast_msg(str(exc)[:70])
                await asyncio.sleep(3)
            finally:
                with store.lock:
                    store.data.syncing = False
                if client is not None:
                    _refresh_rooms(store, client, cache)

    sync_task = asyncio.create_task(sync_loop())
    background: set[asyncio.Task] = set()
    code_task: asyncio.Task | None = None

    async def in_background(name, payload, current):
        try:
            await _handle(name, payload, current, store, session_path, back_tokens, live_tokens, verify, cache)
        except Exception as exc:
            log.exception("command %s failed", name)
            with store.lock:
                store.data.toast_msg(str(exc)[:70])

    try:
        while True:
            with store.lock:
                if store.data.quit:
                    break
            try:
                item = await asyncio.to_thread(commands.get, True, 0.2)
            except queue.Empty:
                continue
            name, payload = item
            if name in ("login_code", "login_code_cancel"):
                # Waits for minutes, so it cannot hold up the other commands.
                if code_task is not None:
                    code_task.cancel()
                code_task = None
                if name == "login_code":
                    code_task = asyncio.create_task(_login_code(payload, store, session_path, commands))
                continue
            if name == "login_code_done":
                if client is not None:
                    await client.close()
                client = payload["client"]
                continue
            if name in SLOW_COMMANDS and client is not None:
                task = asyncio.create_task(in_background(name, payload, client))
                background.add(task)
                task.add_done_callback(background.discard)
                continue
            try:
                before = client
                client = await _handle(
                    name, payload, client, store, session_path, back_tokens, live_tokens, verify, cache
                )
                if name == "login" and before is not None:
                    await before.close()
            except Exception as exc:
                log.exception("command %s failed", name)
                with store.lock:
                    store.data.busy = False
                    store.data.status = str(exc)[:80]
                    store.data.toast_msg(str(exc)[:70])
    finally:
        sync_task.cancel()
        if code_task is not None:
            code_task.cancel()
        for task in background:
            task.cancel()
        await _stop_capture()
        await _end_process(_player.get("proc"), 1.0)
        if client is not None:
            try:
                await oauth.settle(client)
                await client.close()
            except Exception:
                log.debug("close failed", exc_info=True)


def _note_tokens(resp, back_tokens: dict[str, str], live_tokens: dict[str, str]) -> None:
    rooms = getattr(getattr(resp, "rooms", None), "join", None) or {}
    for room_id, info in rooms.items():
        timeline = getattr(info, "timeline", None)
        token = getattr(timeline, "prev_batch", None)
        if token:
            live_tokens[room_id] = token
            back_tokens.setdefault(room_id, token)


def _names_for(room) -> dict[str, str]:
    users = getattr(room, "users", {}) or {}
    names = {}
    for user_id, user in users.items():
        display = (getattr(user, "display_name", None) or "").strip()
        names[user_id] = display or display_localpart(user_id)
    return names


def _room_name(room, my_id: str, cache: MessageCache | None) -> str:
    names = _names_for(room)
    if cache is not None:
        for user_id, name in cache.load_members(room.room_id).items():
            names.setdefault(user_id, name)
            if name and names.get(user_id) in ("", display_localpart(user_id)):
                names[user_id] = name
    title = room_title(
        getattr(room, "name", None),
        getattr(room, "canonical_alias", None),
        names,
        my_id,
        room.room_id,
    )
    if title != room.room_id:
        return title
    display = getattr(room, "display_name", None)
    if callable(display):
        try:
            display = display()
        except Exception:
            display = None
    text = str(display or "")
    if text and " other" not in text and not text.startswith(" and"):
        return text
    return title


def _has_session(client, event, room_id: str) -> bool:
    olm = getattr(client, "olm", None)
    store = getattr(olm, "inbound_group_store", None)
    if store is None:
        return True
    try:
        return store.get(room_id, event.sender_key, event.session_id) is not None
    except Exception:
        return True


def _decrypt(client, event, room_id: str = ""):
    if client is None or event is None or type(event).__name__ != "MegolmEvent":
        return event
    olm = getattr(client, "olm", None)
    if olm is None:
        return event
    room_id = room_id or getattr(event, "room_id", "") or ""
    if not room_id:
        return event
    if not getattr(event, "room_id", None):
        event.room_id = room_id
    # nio logs a warning for every miss. The room list asks about each
    # event on every sync, so check for the key first.
    if not _has_session(client, event, room_id):
        return event
    try:
        decrypted = olm.decrypt_megolm_event(event, room_id)
    except Exception:
        log.debug("decrypt failed", exc_info=True)
        return event
    return decrypted or event


def _event_dict(event) -> dict | None:
    if isinstance(event, dict):
        return event
    source = getattr(event, "source", None)
    if isinstance(source, dict) and source.get("type") not in ("", "m.room.encrypted"):
        return source
    body = getattr(event, "body", None)
    if isinstance(body, str) and type(event).__name__ != "MegolmEvent":
        msgtype = {
            "RoomMessageEmote": "m.emote",
            "RoomMessageNotice": "m.notice",
            "RoomMessageImage": "m.image",
            "RoomMessageFile": "m.file",
            "RoomMessageAudio": "m.audio",
            "RoomMessageVideo": "m.video",
        }.get(type(event).__name__, "m.text")
        content = {"msgtype": msgtype, "body": body}
        url = getattr(event, "url", None)
        if isinstance(url, str):
            content["url"] = url
        return {
            "type": "m.room.message",
            "event_id": getattr(event, "event_id", "") or "",
            "sender": getattr(event, "sender", "") or "",
            "origin_server_ts": int(getattr(event, "server_timestamp", 0) or 0),
            "content": content,
        }
    if isinstance(source, dict):
        return source
    return None


def _consume(lines: list[Line], client, event, my_id: str, names: dict[str, str], room_id: str = ""):
    event = _decrypt(client, event, room_id)
    source = _event_dict(event)
    if source:
        apply_event(lines, source, my_id, names)
    return event


def _note_locked(cache: MessageCache | None, room_id: str, original, result) -> None:
    if cache is None:
        return
    source = getattr(original, "source", None)
    event_id = ""
    if isinstance(source, dict):
        event_id = source.get("event_id") or ""
    if type(result).__name__ == "MegolmEvent" and isinstance(source, dict) and source.get("type") == "m.room.encrypted":
        cache.save_locked(room_id, source)
    elif event_id:
        cache.drop_locked(room_id, event_id)


def _merge(base: list[Line], extra: list[Line]) -> list[Line]:
    by_id = {line.event_id: line for line in base if line.event_id}
    for line in extra:
        if line.event_id:
            by_id[line.event_id] = line
    return sorted_lines(list(by_id.values()))[-500:]


_previews: dict[str, tuple[str, int]] = {}


def _preview_of(lines: list[Line]) -> tuple[str, int] | None:
    for line in reversed(lines):
        if line.local or line.kind == "redacted":
            continue
        who = "you" if line.mine else line.sender
        body = "encrypted message" if line.kind == "encrypted" else line.body
        return f"{who}: {body}".replace("\n", " ")[:120], line.ts
    return None


def _preview(room_id: str, cache: MessageCache | None) -> tuple[str, int]:
    if room_id not in _previews and cache is not None:
        found = _preview_of(cache.load_tail(room_id, 6))
        if found:
            _previews[room_id] = found
    return _previews.get(room_id, ("", 0))


def _copy_lines(lines: list[Line]) -> list[Line]:
    from dataclasses import replace

    return [replace(line, reactions=dict(line.reactions), seen=list(line.seen)) for line in lines]


def _ingest_sync(resp, client, store: Store, cache: MessageCache) -> set[str]:
    """Fold each sync's timeline into the saved history.

    nio does not keep timeline events on its room objects, so this is the
    only place new messages arrive. Returns the rooms that changed.
    """
    joined = getattr(getattr(resp, "rooms", None), "join", None) or {}
    my_id = getattr(client, "user_id", "") or ""
    with store.lock:
        open_room = store.data.room_id if store.data.phase != "rooms" else ""
        open_lines = _copy_lines(store.data.lines) if open_room in joined else []
    changed = set()
    for room_id, info in joined.items():
        events = list(getattr(getattr(info, "timeline", None), "events", None) or [])
        if not events:
            continue
        room = (getattr(client, "rooms", {}) or {}).get(room_id)
        names = cache.load_members(room_id)
        if room is not None:
            names.update({k: v for k, v in _names_for(room).items() if v})
        lines = [line for line in open_lines if not line.local] if room_id == open_room else cache.load(room_id)
        before = len(lines)
        for event in events:
            result = _consume(lines, client, event, my_id, names, room_id)
            _note_locked(cache, room_id, event, result)
        lines = sorted_lines(lines)[-500:]
        cache.save(room_id, lines)
        found = _preview_of(lines)
        if found:
            _previews[room_id] = found
        changed.add(room_id)
        if room_id != open_room:
            continue
        with store.lock:
            if store.data.room_id != room_id:
                continue
            current = store.data.lines
            at_end = not current or store.data.selected >= len(current) - 1
            selected_id = current[store.data.selected].event_id if current else ""
            mine = {line.body for line in lines if line.mine and line.ts > time.time() * 1000 - 120000}
            pending = [line for line in current if line.local and not (line.body in mine and not line.failed)]
            store.data.lines = sorted_lines(lines + pending)
            if at_end or len(lines) > before and not selected_id:
                store.data.selected = max(0, len(store.data.lines) - 1)
            else:
                for index, line in enumerate(store.data.lines):
                    if line.event_id == selected_id:
                        store.data.selected = index
                        break
    return changed


def _refresh_rooms(store: Store, client, cache: MessageCache | None = None) -> None:
    my_id = getattr(client, "user_id", "") or ""
    pinned = cache.pins() if cache is not None else set()
    rows: list[RoomRow] = []
    invited = getattr(client, "invited_rooms", {}) or {}
    for room_id, room in invited.items():
        rows.append(
            RoomRow(
                room_id=room_id,
                name=_room_name(room, my_id, cache),
                preview="invitation",
                invite=True,
                encrypted=bool(getattr(room, "encrypted", False)),
                pinned=room_id in pinned,
            )
        )
    joined = getattr(client, "rooms", {}) or {}
    for room_id, room in joined.items():
        preview, ts = _preview(room_id, cache)
        rows.append(
            RoomRow(
                room_id=room_id,
                name=_room_name(room, my_id, cache),
                preview=preview,
                ts=ts,
                unread=int(getattr(room, "unread_notifications", 0) or 0),
                highlight=int(getattr(room, "unread_highlights", 0) or 0),
                encrypted=bool(getattr(room, "encrypted", False)),
                pinned=room_id in pinned,
            )
        )
    rows.sort(key=lambda row: (not row.pinned, not row.invite, -row.ts, row.name.lower()))
    full = bool(getattr(client, "_mz_full_sync", False))
    with store.lock:
        existing = list(store.data.rooms)
        previous = {row.room_id: row for row in existing}
        for row in rows:
            old = previous.get(row.room_id)
            if old is not None and not row.preview:
                row.preview, row.ts = old.preview, old.ts
        if rows and (full or not existing):
            merged = rows
            client._mz_full_sync = False
        elif rows:
            by_id = {row.room_id: row for row in existing}
            for row in rows:
                by_id[row.room_id] = row
            merged = list(by_id.values())
            merged.sort(key=lambda row: (not row.pinned, not row.invite, -row.ts, row.name.lower()))
        else:
            merged = existing
        current = store.data.room_id
        store.data.rooms = merged
        rows = merged
        if store.data.cursor >= len(store.data.filtered_rooms()):
            store.data.cursor = max(0, len(store.data.filtered_rooms()) - 1)
        store.data.me = my_id or store.data.me
        store.data.device_id = getattr(client, "device_id", "") or store.data.device_id
        if current and store.data.phase == "chat":
            for row in rows:
                if row.room_id == current:
                    store.data.title = row.name
                    store.data.encrypted = row.encrypted
    if cache is not None and rows:
        cache.save_rooms(rows)


def _stamp_receipts(lines: list[Line], room, names: dict[str, str]) -> None:
    receipts = getattr(room, "read_receipts", {}) or {}
    mine = getattr(room, "own_user_id", "")
    seen: dict[str, list[str]] = {}
    for user_id, receipt in receipts.items():
        if user_id == mine:
            continue
        kind = getattr(receipt, "receipt_type", "m.read")
        kind = getattr(kind, "value", kind)
        if kind not in (None, "m.read"):
            continue
        event_id = getattr(receipt, "event_id", "")
        if not event_id:
            continue
        label = names.get(user_id) or display_localpart(user_id)
        seen.setdefault(event_id, []).append(label)
    for line in lines:
        line.seen = seen.get(line.event_id, [])


def _refresh_open_room(store: Store, client, cache: MessageCache) -> None:
    with store.lock:
        if store.data.phase == "rooms" or not store.data.room_id:
            return
        room_id = store.data.room_id
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    if room is None:
        return
    names = cache.load_members(room_id) | _names_for(room)
    with store.lock:
        if store.data.room_id == room_id:
            _stamp_receipts(store.data.lines, room, names)


def _refresh_typing(store: Store, client) -> None:
    with store.lock:
        room_id = store.data.room_id if store.data.phase == "chat" else ""
    if not room_id:
        return
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    typing = []
    users = getattr(room, "typing_users", None) or []
    my_id = getattr(client, "user_id", "")
    for user in users:
        if user != my_id:
            typing.append(display_localpart(user))
    with store.lock:
        store.data.typing = typing


async def _connect(homeserver: str, user: str = "", device_id: str | None = None):
    from nio import AsyncClient, AsyncClientConfig

    fix_nio_sas()
    config = AsyncClientConfig(store_sync_tokens=True, encryption_enabled=True)
    store = str(data_dir() / "store")
    os.makedirs(store, exist_ok=True)
    return AsyncClient(
        homeserver,
        user or "",
        device_id=device_id,
        store_path=store,
        config=config,
    )


async def _resolve_homeserver(raw: str, username: str) -> str:
    import aiohttp

    host = (raw or "").strip()
    if host.startswith("http://") or host.startswith("https://"):
        return host.rstrip("/")
    if not host and ":" in username:
        host = username.split(":", 1)[1]
    host = host or "matrix.org"
    host = host.removeprefix("https://").removeprefix("http://").strip("/")
    url = f"https://{host}/.well-known/matrix/client"
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status == 200:
                    data = await response.json(content_type=None)
                    base = (data.get("m.homeserver") or {}).get("base_url")
                    if isinstance(base, str) and base.startswith("http"):
                        return base.rstrip("/")
    except Exception:
        log.info("no well-known for %s", host)
    return f"https://{host}"


def _save_session(path: Path, homeserver: str, client) -> None:
    payload = {
        "homeserver": homeserver,
        "user_id": client.user_id,
        "device_id": client.device_id,
        "access_token": client.access_token,
    }
    auth = getattr(client, "_mz_oauth", None)
    if auth:
        payload["oauth"] = auth
    # Never leave half a file: the only copy of a renewed token is in here.
    part = path.with_suffix(".part")
    part.unlink(missing_ok=True)
    with open(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, path)


def _keep_fresh(client, auth: dict, store: Store, session_path: Path, homeserver: str) -> None:
    def ended() -> None:
        session_path.unlink(missing_ok=True)
        _show_login(store, "Signed out by the server")

    oauth.keep_fresh(client, auth, lambda: _save_session(session_path, homeserver, client), ended)


def _show_login(store: Store, status: str) -> None:
    with store.lock:
        store.data.phase = "login"
        store.data.busy = False
        store.data.modal = None
        store.data.help = False
        store.data.me = ""
        store.data.room_id = ""
        store.data.rooms = []
        store.data.lines = []
        store.data.status = status
        store.data.fields[2] = ""
        store.data.carets[2] = 0


def _is_error(resp) -> bool:
    return resp.__class__.__name__.endswith("Error")


def _track_own_devices(client, resp) -> None:
    """Keep our own other sessions known.

    nio only looks up people in encrypted rooms it has seen, so a new account
    would have nothing to verify against.
    """
    olm = getattr(client, "olm", None)
    if olm is None:
        return
    changed = getattr(getattr(resp, "device_list", None), "changed", None) or []
    if client.user_id in changed or not getattr(olm, "_mz_own_devices", False):
        olm._mz_own_devices = True
        olm.users_for_key_query.add(client.user_id)


async def _publish_keys(client, store: Store) -> None:
    """Upload this device's identity keys.

    nio only does that inside sync_forever(). A plain sync leaves the device
    visible in the session list with no encryption keys, so FluffyChat draws
    it gray and hides Verify.
    """
    olm = getattr(client, "olm", None)
    if olm is None:
        return
    identity = not getattr(getattr(olm, "account", None), "shared", True)
    try:
        if getattr(olm, "should_upload_keys", False):
            uploaded = await client.keys_upload()
            if _is_error(uploaded):
                log.warning("key upload failed: %s", getattr(uploaded, "message", uploaded))
            elif identity:
                log.info("device identity keys uploaded")
                with store.lock:
                    store.data.toast_msg("This device can be verified now")
        if getattr(olm, "should_query_keys", False):
            queried = await client.keys_query()
            if _is_error(queried):
                log.warning("key query failed: %s", getattr(queried, "message", queried))
    except Exception:
        log.warning("key publish failed", exc_info=True)


async def _handle(name, payload, client, store, session_path, back_tokens, live_tokens, verify, cache):
    if name == "login":
        return await _login(payload, store, session_path)
    if client is None:
        with store.lock:
            store.data.toast_msg("Not signed in")
        return client
    if name == "open":
        await _open(client, store, payload["room_id"], cache, back_tokens)
    elif name == "send":
        await _send(client, store, payload)
        cache.save_draft(payload["room_id"], "")
        _persist_open(store, cache)
    elif name == "older":
        await _older(client, store, payload["room_id"], back_tokens, cache, replace=False)
    elif name == "refresh":
        room_id = payload["room_id"]
        cache.clear_room(room_id)
        if room_id in live_tokens:
            back_tokens[room_id] = live_tokens[room_id]
        with store.lock:
            if store.data.room_id == room_id:
                store.data.lines = []
        await _older(client, store, room_id, back_tokens, cache, replace=True)
    elif name == "join":
        await _join(client, store, payload.get("room") or "")
    elif name == "leave":
        await _call(client.room_leave(payload["room_id"]), store, "Left the room")
        cache.forget_room(payload["room_id"])
        with store.lock:
            store.data.rooms = [row for row in store.data.rooms if row.room_id != payload["room_id"]]
            if store.data.room_id == payload["room_id"]:
                store.data.phase = "rooms"
                store.data.room_id = ""
    elif name == "dm":
        await _dm(client, store, payload["user"])
    elif name == "create":
        await _create(client, store, payload["name"], payload["mode"])
    elif name == "invite":
        await _call(client.room_invite(payload["room_id"], payload["user"]), store, "Invited")
    elif name == "redact":
        await _call(
            client.room_redact(payload["room_id"], payload["event_id"]),
            store,
            "Deleted",
        )
    elif name == "react":
        await _react(client, store, payload)
    elif name == "typing":
        try:
            await client.room_typing(payload["room_id"], typing_state=bool(payload["on"]), timeout=4000)
        except Exception:
            log.debug("typing failed", exc_info=True)
    elif name == "members":
        await _show_members(client, store, payload["room_id"], cache)
    elif name == "save_draft":
        cache.save_draft(payload["room_id"], payload.get("text") or "")
    elif name == "pin":
        cache.set_pin(payload["room_id"], bool(payload.get("pinned")))
        _refresh_rooms(store, client, cache)
        with store.lock:
            store.data.toast_msg("Pinned" if payload.get("pinned") else "Unpinned")
    elif name == "photo":
        await _capture_photo_ready(store)
    elif name == "capture_shoot":
        await _capture_shoot(store)
    elif name == "capture_send":
        await _capture_send(client, store)
    elif name == "capture_cancel":
        await _capture_cancel(store)
    elif name == "play":
        await _play(client, store, payload["event_id"])
    elif name == "voice":
        await _voice(client, store, payload["room_id"])
    elif name == "info":
        await _show_info(client, store, payload["room_id"], cache)
    elif name == "unread":
        _jump_unread(store, payload["room_id"])
    elif name == "cross_check":
        await _cross_check(client, store)
    elif name == "cross_recover":
        await _cross_recover(client, store, cache, payload.get("key") or "")
    elif name == "backup_restore":
        if await _backup_ready(client):
            await _restore_backup(client, store, cache)
        else:
            await _cross_check(client, store)
    elif name == "cross_create":
        await _cross_create(client, store, payload.get("password") or "")
    elif name == "encrypt":
        await _encrypt(client, store, payload["room_id"])
    elif name == "nick":
        await _call(client.set_displayname(payload["name"]), store, "Name updated")
    elif name == "file":
        await _send_file(client, store, payload["room_id"], payload["path"])
    elif name == "image":
        await _show_image(client, store, payload["room_id"], payload["event_id"])
    elif name == "logout":
        auth = getattr(client, "_mz_oauth", None)
        if auth:
            # The sync still running must not try to renew a revoked token.
            await oauth.settle(client)
            auth["ended"] = True
        session_path.unlink(missing_ok=True)
        _show_login(store, "Signed out")
        try:
            if auth:
                await oauth.revoke(auth, client.access_token)
            else:
                await client.logout()
        except Exception:
            log.info("logout request failed", exc_info=True)
        await client.close()
        return None
    elif name == "verify_self":
        await _verify_self(client, store)
    elif name == "verify_device":
        await _verify_device(client, store, payload.get("device_id") or "")
    elif name == "verify_user":
        await _verify_user(client, store, verify, payload["user"])
    elif name == "verify_accept":
        await _verify_accept(client, store, verify)
    elif name == "verify_confirm":
        await _verify_done(client, store, verify, True)
    elif name == "verify_reject":
        await _verify_done(client, store, verify, False)
    elif name == "verify_cancel":
        await _verify_done(client, store, verify, False)
    return client


async def _login(payload, store, session_path):
    homeserver = await _resolve_homeserver(payload.get("homeserver") or "", payload.get("user") or "")
    user = (payload.get("user") or "").strip()
    password = payload.get("password") or ""
    client = await _connect(homeserver, user)
    resp = await client.login(password, device_name="MatrixZero")
    if _is_error(resp):
        message = getattr(resp, "message", None) or str(resp)
        no_password = not await _takes_password(client)
        await client.close()
        if no_password:
            message = "No passwords here. Use another device."
        with store.lock:
            store.data.busy = False
            if no_password:
                store.data.field_i = 3
            store.data.status = message[:80]
            store.data.toast_msg(message[:70])
        return None
    _save_session(session_path, homeserver, client)
    _attach_verify(client, store)
    with store.lock:
        store.data.me = client.user_id or user
        store.data.device_id = client.device_id or ""
        store.data.phase = "rooms"
        store.data.busy = False
        store.data.status = "Syncing"
        store.data.fields[2] = ""
        store.data.carets[2] = 0
        store.data.toast_msg("Signed in")
    return client


async def _takes_password(client) -> bool:
    try:
        info = await client.login_info()
        return _is_error(info) or "m.login.password" in info.flows
    except Exception:
        return True


async def _login_code(payload, store: Store, session_path: Path, commands: queue.Queue) -> None:
    """Show a code, wait until it is approved elsewhere, then hand over a client."""

    def show(**code) -> None:
        with store.lock:
            if store.data.login_code is not None:
                store.data.login_code = code

    client = token = None
    try:
        homeserver = await _resolve_homeserver(payload.get("homeserver") or "", payload.get("user") or "")
        device_id = oauth.new_device_id()
        async with oauth._http() as http:
            meta = await oauth.discover(http, homeserver)
            client_id = await oauth.register(http, meta)
            code = await oauth.start(http, meta, client_id, device_id)
            link = code.get("verification_uri_complete") or code["verification_uri"]
            show(
                uri=code["verification_uri"],
                user_code=code["user_code"],
                qr=_qr_rows(link),
                until=time.monotonic() + float(code.get("expires_in") or 1200),
            )
            log.info("waiting for approval on another device")
            token = await oauth.wait(http, meta, client_id, code)
        show()
        auth = oauth.session_from(meta, client_id, token)
        user_id = await _whoami(homeserver, token["access_token"])
        client = await _connect(homeserver, user_id, device_id)
        client.restore_login(user_id, device_id, token["access_token"])
        _keep_fresh(client, auth, store, session_path, homeserver)
        _attach_verify(client, store)
        with store.lock:
            if store.data.login_code is None:
                raise asyncio.CancelledError
            _save_session(session_path, homeserver, client)
            store.data.login_code = None
            store.data.me = user_id
            store.data.device_id = device_id
            store.data.phase = "rooms"
            store.data.busy = False
            store.data.syncing = True
            store.data.status = "Syncing"
            store.data.toast_msg("Signed in")
            commands.put(("login_code_done", {"client": client}))
    except asyncio.CancelledError:
        # Approved at the moment it was cancelled: do not leave a session behind.
        if token:
            await asyncio.shield(_drop_login(client, oauth.session_from(meta, client_id, token), token))
        raise
    except Exception as exc:
        log.warning("sign-in with another device failed: %s", exc)
        if token:
            await _drop_login(client, oauth.session_from(meta, client_id, token), token)
        message = str(exc) if isinstance(exc, oauth.OAuthError) else "Could not reach the server"
        with store.lock:
            if store.data.login_code is not None:
                store.data.login_code = None
                store.data.busy = False
                store.data.status = message[:80]
        return
    log.info("signed in with another device")
    try:
        await client.update_device(device_id, {"display_name": "MatrixZero"})
    except Exception:
        log.info("could not name the device", exc_info=True)


async def _drop_login(client, auth: dict, token: dict) -> None:
    try:
        await oauth.revoke(auth, token["access_token"])
        if client is not None:
            await client.close()
    except Exception:
        log.info("could not revoke the unused sign-in", exc_info=True)


async def _whoami(homeserver: str, access_token: str) -> str:
    async with oauth._http() as http:
        for last in (False, False, True):
            try:
                async with http.get(
                    homeserver + "/_matrix/client/v3/account/whoami",
                    headers={"Authorization": f"Bearer {access_token}"},
                ) as response:
                    user_id = (await oauth._read(response)).get("user_id")
                if user_id:
                    return str(user_id)
            except Exception:
                if last:
                    raise
            await asyncio.sleep(2)
    raise oauth.OAuthError("The server did not accept the sign-in")


def _qr_rows(text: str) -> list[bytes]:
    try:
        import segno

        return [bytes(row) for row in segno.make(text, error="l", micro=False).matrix]
    except Exception:
        log.warning("could not make a QR code", exc_info=True)
        return []


# Requests aimed at this device. FluffyChat sends them inside Olm,
# and nio drops those as unsupported before any to-device callback.
_incoming: dict[str, dict] = {}
_olm_verify: list[tuple[str, dict]] = []


def _event_content(event) -> tuple[str, dict, str]:
    source = getattr(event, "source", None) or {}
    content = source.get("content") or {}
    kind = source.get("type") or getattr(event, "type", "") or ""
    tx = content.get("transaction_id") or getattr(event, "transaction_id", "") or ""
    return kind, content, tx


def _show_verify_ask(store: Store, tx: str, device: str) -> None:
    lines = [
        "Your other session wants",
        "to verify this device.",
        "Accept only if you asked it to.",
    ]
    if device:
        lines.append(device)
    with store.lock:
        store.data.verify_tx = tx
        store.data.modal = {
            "type": "verify",
            "title": "Verify this device",
            "stage": "ask",
            "lines": lines,
        }


def _attach_verify(client, store: Store) -> None:
    try:
        from nio import KeyVerificationCancel, KeyVerificationStart
        from nio.events.to_device import UnknownToDeviceEvent
    except Exception:
        log.warning("verification events unavailable", exc_info=True)
        return

    def on_event(event):
        kind, content, tx = _event_content(event)
        if isinstance(event, UnknownToDeviceEvent) and kind == "m.key.verification.request":
            methods = content.get("methods") or []
            if "m.sas.v1" not in methods or not tx:
                log.info("ignoring verification request methods=%s", methods)
                return
            device = content.get("from_device") or ""
            _incoming[tx] = {"sender": event.sender, "device": device, "accepted": False}
            log.info("verification request %s from %s device %s", tx, event.sender, device)
            _show_verify_ask(store, tx, device)
            return
        if (
            isinstance(event, KeyVerificationStart)
            and tx
            and _known_device(client, event.sender, event.from_device) is None
        ):
            # nio has just dropped it. Handle it once we have the keys.
            _olm_verify.append((event.sender, {"type": "m.key.verification.start", "content": content}))
            return
        if isinstance(event, KeyVerificationStart) and tx and tx not in _incoming:
            device = getattr(event, "from_device", "") or ""
            _incoming[tx] = {
                "sender": event.sender,
                "device": device,
                "accepted": False,
                "legacy": True,
            }
            log.info("verification start %s from %s", tx, event.sender)
            _show_verify_ask(store, tx, device)
            return
        if isinstance(event, KeyVerificationCancel) or kind == "m.key.verification.cancel":
            _incoming.pop(tx, None)
            log.info("verification cancelled %s", tx)
            with store.lock:
                if store.data.verify_tx == tx:
                    store.data.modal = None
                    store.data.verify_tx = ""
                    store.data.toast_msg("Verification cancelled")

    if hasattr(client, "add_to_device_callback"):
        client.add_to_device_callback(on_event, (UnknownToDeviceEvent, KeyVerificationStart, KeyVerificationCancel))
    _hook_olm_verification(client)


def _hook_olm_verification(client) -> None:
    olm = getattr(client, "olm", None)
    if olm is None or getattr(olm, "_mz_verify_hook", False):
        return
    original = olm._handle_olm_event

    def wrapped(sender, sender_key, payload):
        kind = payload.get("type") if isinstance(payload, dict) else None
        if isinstance(kind, str) and kind.startswith("m.key.verification."):
            _olm_verify.append((sender, payload))
            log.info("queued encrypted verification event %s from %s", kind, sender)
        return original(sender, sender_key, payload)

    olm._handle_olm_event = wrapped
    olm._mz_verify_hook = True


def _trimmed_event(sender: str, payload: dict) -> dict:
    return {"sender": payload.get("sender") or sender, "content": payload.get("content") or {}}


def _known_device(client, user: str, device_id: str):
    try:
        return client.olm.device_store[user][device_id]
    except Exception:
        return None


async def _learn_device(client, user: str, device_id: str) -> None:
    if _known_device(client, user, device_id) is not None:
        return
    client.olm.users_for_key_query.add(user)
    resp = await client.keys_query()
    if _is_error(resp):
        log.warning("key query failed: %s", getattr(resp, "message", resp))


async def _consume_olm_verification(client, store: Store) -> None:
    if not _olm_verify:
        return
    batch = list(_olm_verify)
    _olm_verify.clear()
    for sender, payload in batch:
        try:
            if payload.get("type") == "m.key.verification.start":
                await _learn_device(client, sender, (payload.get("content") or {}).get("from_device") or "")
            _apply_olm_verification(client, store, sender, payload)
        except Exception:
            log.warning("verification event failed", exc_info=True)


def _apply_olm_verification(client, store: Store, sender: str, payload: dict) -> None:
    kind = payload.get("type") or ""
    content = payload.get("content") or {}
    tx = content.get("transaction_id") or ""
    device = content.get("from_device") or ""
    if kind == "m.key.verification.request":
        methods = content.get("methods") or []
        if "m.sas.v1" not in methods or not tx or tx in _incoming:
            log.info("ignoring encrypted verification request methods=%s", methods)
            return
        _incoming[tx] = {"sender": sender, "device": device, "accepted": False}
        log.info("verification request %s from %s device %s", tx, sender, device)
        _show_verify_ask(store, tx, device)
        return
    if kind == "m.key.verification.cancel":
        _incoming.pop(tx, None)
        log.info("verification cancelled %s", tx)
        with store.lock:
            if store.data.verify_tx == tx:
                store.data.modal = None
                store.data.verify_tx = ""
                store.data.toast_msg("Verification cancelled")
        return
    if kind == "m.key.verification.start":
        _begin_sas(client, store, sender, payload)
        return
    if kind == "m.key.verification.key":
        _receive_sas_key(client, sender, payload)
        return
    if kind == "m.key.verification.mac":
        _receive_sas_mac(client, sender, payload)


def _sas_for(client, tx: str):
    return (getattr(client, "key_verifications", None) or {}).get(tx)


def _begin_sas(client, store: Store, sender: str, payload: dict) -> None:
    from nio import KeyVerificationStart
    from nio.crypto.sas import Sas

    content = payload.get("content") or {}
    tx = content.get("transaction_id") or ""
    device_id = content.get("from_device") or ""
    olm = client.olm
    device = _known_device(client, sender, device_id)
    if device is None:
        log.warning("verification start from an unknown device %s %s", sender, device_id)
        with store.lock:
            store.data.toast_msg("That device has no keys yet")
        return
    event = KeyVerificationStart.from_dict(_trimmed_event(sender, payload))
    if not isinstance(event, KeyVerificationStart):
        log.warning("could not read verification start: %s", event)
        return
    sas = Sas.from_key_verification_start(
        client.user_id,
        client.device_id,
        olm.account.identity_keys["ed25519"],
        device,
        event,
    )
    if sas.canceled:
        log.warning("verification start was rejected: %s", sas.cancel_reason)
        client.outgoing_to_device_messages.append(sas.get_cancellation())
        return
    olm.key_verifications[tx] = sas
    pending = _incoming.get(tx)
    if pending and pending.get("accepted") and not pending.get("start_ok"):
        client.outgoing_to_device_messages.append(sas.accept_verification())
        pending["start_ok"] = True
        log.info("queued verification accept %s, mac %s", tx, sas.chosen_mac_method)
    elif pending is None:
        _incoming[tx] = {"sender": sender, "device": device_id, "accepted": False, "legacy": True}
        _show_verify_ask(store, tx, device_id)


def _receive_sas_key(client, sender: str, payload: dict) -> None:
    from nio import KeyVerificationKey

    content = payload.get("content") or {}
    tx = content.get("transaction_id") or ""
    sas = _sas_for(client, tx)
    if sas is None:
        log.warning("verification key for an unknown transaction %s", tx)
        return
    event = KeyVerificationKey.from_dict(_trimmed_event(sender, payload))
    if not isinstance(event, KeyVerificationKey):
        log.warning("could not read verification key: %s", event)
        return
    sas.receive_key_event(event)
    if sas.canceled:
        client.outgoing_to_device_messages.append(sas.get_cancellation())
        log.warning("verification key rejected: %s", sas.cancel_reason)
        return
    if not sas.we_started_it:
        client.outgoing_to_device_messages.append(sas.share_key())
        log.info("queued our verification key %s", tx)


def _receive_sas_mac(client, sender: str, payload: dict) -> None:
    from nio import KeyVerificationMac

    content = payload.get("content") or {}
    tx = content.get("transaction_id") or ""
    sas = _sas_for(client, tx)
    if sas is None:
        log.warning("verification mac for an unknown transaction %s", tx)
        return
    event = KeyVerificationMac.from_dict(_trimmed_event(sender, payload))
    if not isinstance(event, KeyVerificationMac):
        log.warning("could not read verification mac: %s", event)
        return
    log.info("verification mac from %s for keys %s", sender, sorted((getattr(event, "mac", None) or {}).keys()))
    sas.receive_mac_event(event)
    if sas.canceled:
        client.outgoing_to_device_messages.append(sas.get_cancellation())
        log.warning("verification mac rejected: %s", sas.cancel_reason)
        return
    if sas.verified:
        try:
            client.olm.verify_device(sas.other_olm_device)
        except Exception:
            log.warning("could not mark the device verified", exc_info=True)


def _finish_verified(client, store: Store) -> None:
    """Send "done" once both sides have confirmed, whichever was first.

    nio never sends it, and the other client waits for it.
    """
    from nio import ToDeviceMessage

    for tx, sas in list((getattr(client, "key_verifications", None) or {}).items()):
        if not sas.verified or getattr(sas, "_mz_done", False):
            continue
        sas._mz_done = True
        client.outgoing_to_device_messages.append(
            ToDeviceMessage(
                "m.key.verification.done",
                sas.other_olm_device.user_id,
                sas.other_olm_device.id,
                {"transaction_id": tx},
            )
        )
        with store.lock:
            store.data.toast_msg("This device is verified")
        log.info("verification succeeded %s", tx)


def _emoji_lines(sas) -> list[str]:
    """Seven emoji, using vodozemac's indices.

    nio's get_emoji() splits those indices again as if they were raw bytes,
    so the symbols do not match FluffyChat.
    """
    from nio.crypto.sas import Sas

    try:
        raw = sas.established_sas.bytes(sas._extra_info).emoji_indices
        indices = list(bytes(raw))
    except Exception:
        log.warning("could not read the verification emoji", exc_info=True)
        return []
    symbols = []
    for index in indices:
        if 0 <= index < len(Sas.emoji):
            symbols.append(Sas.emoji[index][0])
    return symbols


async def _flush_to_device(client) -> None:
    queued = list(getattr(client, "outgoing_to_device_messages", []) or [])
    if not queued:
        return
    client.outgoing_to_device_messages.clear()
    for message in queued:
        try:
            resp = await client.to_device(message)
        except Exception:
            log.warning("to-device send failed", exc_info=True)
            continue
        if _is_error(resp):
            log.warning("to-device failed: %s", getattr(resp, "message", resp))


async def _advance_verification(client, store: Store) -> None:
    """Accept a start we already agreed to, then show the emoji."""
    await _consume_olm_verification(client, store)
    await _flush_to_device(client)
    sas_map = getattr(client, "key_verifications", None) or {}
    for tx, sas in list(sas_map.items()):
        pending = _incoming.get(tx)
        state = getattr(getattr(sas, "state", None), "name", "")
        if (
            pending
            and pending.get("accepted")
            and not getattr(sas, "we_started_it", True)
            and state == "started"
            and not pending.get("start_ok")
        ):
            pending["start_ok"] = True
            try:
                resp = await client.accept_key_verification(tx)
            except Exception:
                pending["start_ok"] = False
                log.warning("accepting verification failed", exc_info=True)
            else:
                if _is_error(resp):
                    pending["start_ok"] = False
                    log.warning("accepting verification failed: %s", getattr(resp, "message", resp))
                else:
                    log.info("accepted verification start %s", tx)
        if state == "key_received" and not getattr(sas, "sas_accepted", False):
            if getattr(sas, "_mz_shown", False):
                continue
            lines = _emoji_lines(sas)
            with store.lock:
                store.data.verify_tx = tx
                store.data.modal = {
                    "type": "verify",
                    "title": "Do these match?",
                    "stage": "emoji",
                    "lines": lines or ["Compare the words on both devices."],
                }
            sas._mz_shown = True
            log.info("showing verification emoji for %s", tx)
    _finish_verified(client, store)
    await _flush_to_device(client)


async def _fill_members(client, cache: MessageCache, budget: dict) -> None:
    my_id = getattr(client, "user_id", "") or ""
    fetched = 0
    for room_id, room in list((getattr(client, "rooms", {}) or {}).items()):
        known = cache.load_members(room_id)
        known.update(_names_for(room))
        others = [user_id for user_id in known if user_id != my_id]
        if getattr(room, "name", None) and others:
            cache.save_members(room_id, known)
            continue
        if fetched >= 4:
            continue
        try:
            resp = await client.joined_members(room_id)
        except Exception:
            log.debug("members failed for %s", room_id, exc_info=True)
            continue
        if _is_error(resp):
            continue
        members = getattr(resp, "members", None) or []
        if isinstance(members, dict):
            pairs = []
            for user_id, member in members.items():
                display = member if isinstance(member, str) else (getattr(member, "display_name", None) or "")
                pairs.append((user_id, (display or "").strip() or user_id))
        else:
            pairs = []
            for member in members:
                user_id = getattr(member, "user_id", "") or ""
                display = (getattr(member, "display_name", None) or "").strip()
                if user_id:
                    pairs.append((user_id, display or user_id))
        for user_id, name in pairs:
            known[user_id] = name
        cache.save_members(room_id, known)
        fetched += 1
    budget["n"] = budget.get("n", 0) + fetched


async def _request_key(client, event) -> None:
    if type(event).__name__ != "MegolmEvent" or not hasattr(client, "request_room_key"):
        return
    try:
        await client.request_room_key(event)
    except Exception:
        log.debug("key request skipped", exc_info=True)


async def _back_token_for(client, room_id: str, oldest: str) -> str | None:
    """Pagination token just before the oldest saved event."""
    from urllib.parse import quote

    path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/context/{quote(oldest, safe='')}?limit=0"
    status, data = await _matrix_json(client, "GET", path)
    token = data.get("start") if status == 200 and isinstance(data, dict) else None
    return token if isinstance(token, str) and token else None


async def _open(client, store, room_id: str, cache: MessageCache, back_tokens: dict[str, str]) -> None:
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    my_id = getattr(client, "user_id", "") or ""
    lines = cache.load(room_id)
    if room is not None:
        _stamp_receipts(lines, room, cache.load_members(room_id) | _names_for(room))
    draft = cache.load_draft(room_id)
    with store.lock:
        row = next((item for item in store.data.rooms if item.room_id == room_id), None)
        store.data.phase = "chat"
        store.data.room_id = room_id
        if room is not None:
            store.data.title = _room_name(room, my_id, cache)
            store.data.encrypted = bool(getattr(room, "encrypted", False))
            store.data.read_marker = getattr(room, "fully_read_marker", None) or ""
        else:
            store.data.title = row.name if row else room_id
            store.data.encrypted = bool(row and row.encrypted)
            store.data.read_marker = ""
        store.data.lines = lines
        store.data.selected = max(0, len(lines) - 1)
        store.data.composer = draft
        store.data.composer_on = False
        store.data.composer_i = len(draft)
        store.data.reply_id = None
        store.data.edit_id = None
        store.data.typing = []
        if row and row.unread and store.data.read_marker:
            store.data.selected = _unread_index(lines, store.data.read_marker)
    if lines and not lines[0].event_id.startswith("~"):
        # The sync token only reaches back to this run's first sync. Saved
        # history can be older, so page from the oldest saved event.
        token = await _back_token_for(client, room_id, lines[0].event_id)
        if token:
            back_tokens[room_id] = token
    if not lines:
        if room_id in back_tokens:
            await _older(client, store, room_id, back_tokens, cache, replace=False)
        else:
            with store.lock:
                store.data.toast_msg("No messages saved yet. Up loads history.")
    await _retry_locked(client, store, cache)
    await _mark_read(client, store, room_id)
    _name_media_later(client, store, cache, room_id)


async def _mark_read(client, store: Store, room_id: str) -> None:
    with store.lock:
        last = next((line.event_id for line in reversed(store.data.lines) if not line.local), "")
    if not last or room_id not in (getattr(client, "rooms", {}) or {}):
        return
    try:
        await client.room_read_markers(room_id, last, last)
    except Exception:
        log.debug("read marker failed", exc_info=True)


def _persist_open(store: Store, cache: MessageCache) -> None:
    with store.lock:
        room_id = store.data.room_id
        lines = list(store.data.lines)
    if room_id:
        cache.save(room_id, lines)


async def _send(client, store, payload) -> None:
    room_id = payload["room_id"]
    text = payload["text"]
    if not _room_ready(client, store, room_id):
        with store.lock:
            if store.data.room_id == room_id and not store.data.composer:
                store.data.composer = text
                store.data.composer_i = len(text)
        return
    content = {"msgtype": "m.emote" if payload.get("emote") else "m.text", "body": text}
    if payload.get("reply"):
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": payload["reply"]}}
        content["body"] = text
    if payload.get("edit"):
        content = {
            "msgtype": "m.text",
            "body": "* " + text,
            "m.new_content": {"msgtype": "m.text", "body": text},
            "m.relates_to": {"rel_type": "m.replace", "event_id": payload["edit"]},
        }
    local_id = f"~local-{time.time_ns()}"
    with store.lock:
        store.data.lines.append(
            Line(
                event_id=local_id,
                sender="you",
                sender_id=store.data.me,
                body=text,
                ts=int(time.time() * 1000),
                kind="emote" if payload.get("emote") else "text",
                mine=True,
                reply_to=payload.get("reply"),
                local=True,
            )
        )
        store.data.selected = len(store.data.lines) - 1
    try:
        resp = await client.room_send(
            room_id,
            "m.room.message",
            content,
            ignore_unverified_devices=True,
        )
    except TypeError:
        resp = await client.room_send(room_id, "m.room.message", content)
    if _is_error(resp):
        message = getattr(resp, "message", None) or "Send failed"
        with store.lock:
            for line in store.data.lines:
                if line.event_id == local_id:
                    line.failed = True
                    line.body = text + " (not sent)"
            store.data.toast_msg(message[:70])
        return
    event_id = getattr(resp, "event_id", local_id)
    with store.lock:
        for line in store.data.lines:
            if line.event_id == local_id:
                line.event_id = event_id
                line.local = False


async def _older(client, store, room_id: str, back_tokens, cache: MessageCache, replace: bool) -> None:
    from nio import MessageDirection

    token = back_tokens.get(room_id)
    if not token:
        with store.lock:
            store.data.loading_history = False
            store.data.toast_msg("No earlier messages")
        return
    resp = await client.room_messages(room_id, token, direction=MessageDirection.back, limit=10)
    if _is_error(resp):
        with store.lock:
            store.data.loading_history = False
            store.data.toast_msg(getattr(resp, "message", "History failed")[:70])
        return
    end = getattr(resp, "end", None)
    if end:
        back_tokens[room_id] = end
    chunk = list(getattr(resp, "chunk", []) or [])
    chunk.reverse()
    my_id = getattr(client, "user_id", "") or ""
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    room_names = _names_for(room) if room else {}
    room_names.update(cache.load_members(room_id))
    older: list[Line] = []
    locked = 0
    for event in chunk:
        before = type(event).__name__
        result = _consume(older, client, event, my_id, room_names, room_id)
        _note_locked(cache, room_id, event, result)
        if type(result).__name__ == "MegolmEvent" and before == "MegolmEvent":
            locked += 1
            await _request_key(client, result)
    with store.lock:
        base = [] if replace else list(store.data.lines)
        known = {line.event_id for line in base}
        added = sum(1 for line in older if line.event_id not in known)
        store.data.lines = _merge(base, older)
        if replace:
            store.data.selected = max(0, len(store.data.lines) - 1)
        else:
            store.data.selected = min(max(added - 1, 0), max(0, len(store.data.lines) - 1))
        store.data.loading_history = False
        if replace:
            note = "Refreshed"
            if locked:
                note += f", {locked} still locked"
            store.data.toast_msg(note)
        elif not older:
            store.data.toast_msg("No earlier messages")
    cache.save(room_id, store.data.lines)


async def _join(client, store, room: str) -> None:
    if not room:
        return
    resp = await client.join(room)
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Join failed")[:70])
        return
    with store.lock:
        store.data.toast_msg("Joined")
        store.data.phase = "rooms"


async def _dm(client, store, user: str) -> None:
    from nio import RoomPreset, RoomVisibility

    resp = await client.room_create(
        visibility=RoomVisibility.private,
        name=None,
        invite=[user],
        is_direct=True,
        preset=RoomPreset.trusted_private_chat,
        initial_state=[
            {
                "type": "m.room.encryption",
                "state_key": "",
                "content": {"algorithm": "m.megolm.v1.aes-sha2"},
            }
        ],
    )
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Could not start chat")[:70])
        return
    with store.lock:
        store.data.toast_msg("Conversation started")


async def _create(client, store, name: str, mode: str) -> None:
    from nio import RoomPreset, RoomVisibility

    private = mode != "public"
    state = []
    if mode == "encrypted":
        state.append(
            {
                "type": "m.room.encryption",
                "state_key": "",
                "content": {"algorithm": "m.megolm.v1.aes-sha2"},
            }
        )
    resp = await client.room_create(
        visibility=RoomVisibility.private if private else RoomVisibility.public,
        name=name,
        preset=RoomPreset.private_chat if private else RoomPreset.public_chat,
        initial_state=state,
    )
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Could not create room")[:70])
        return
    with store.lock:
        store.data.toast_msg("Room created")


async def _react(client, store, payload) -> None:
    if not _room_ready(client, store, payload["room_id"]):
        return
    content = {
        "m.relates_to": {
            "rel_type": "m.annotation",
            "event_id": payload["event_id"],
            "key": payload["key"],
        }
    }
    try:
        resp = await client.room_send(
            payload["room_id"], "m.reaction", content, ignore_unverified_devices=True
        )
    except TypeError:
        resp = await client.room_send(payload["room_id"], "m.reaction", content)
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Reaction failed")[:70])


async def _encrypt(client, store, room_id: str) -> None:
    resp = await client.room_put_state(
        room_id,
        "m.room.encryption",
        {"algorithm": "m.megolm.v1.aes-sha2"},
        "",
    )
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Could not encrypt")[:70])
        return
    with store.lock:
        store.data.encrypted = True
        store.data.toast_msg("Encryption is on")


async def _show_members(client, store, room_id: str, cache: MessageCache) -> None:
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    names = cache.load_members(room_id)
    if room is not None:
        names.update({k: v for k, v in _names_for(room).items() if v})
    if len(names) <= 1:
        try:
            resp = await client.joined_members(room_id)
        except Exception:
            resp = None
        if resp is not None and not _is_error(resp):
            for member in getattr(resp, "members", []) or []:
                user_id = getattr(member, "user_id", "") or ""
                display = (getattr(member, "display_name", None) or "").strip()
                if user_id:
                    names[user_id] = display or user_id
            cache.save_members(room_id, names)
    people = sorted(((name or user_id, user_id) for user_id, name in names.items()), key=lambda item: item[0].lower())
    with store.lock:
        store.data.people = people
        store.data.people_i = 0
        store.data.phase = "people"
        store.data.help = False
        store.data.modal = None


_recorder: dict = {}
_player: dict = {}

# 16 kHz mono S16_LE, as arecord writes it below.
VOICE_RATE = 16000


async def _end_process(proc, wait: float = 2.0) -> None:
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), wait)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()


async def _stop_capture() -> Path | None:
    """Stop the microphone or the viewfinder. Return the recording, if any."""
    task = _recorder.get("task")
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    proc = _recorder.get("proc")
    encoder = _recorder.get("encoder")
    wav = _recorder.get("wav")
    path = _recorder.get("path")
    _recorder.clear()
    if wav is not None:
        wav.close()
    await _end_process(proc)
    if encoder is not None:
        await _end_process(encoder, 1.0)
    return path if isinstance(path, Path) else None


def _leave_capture(store: Store, message: str = "") -> None:
    with store.lock:
        if store.data.phase == "capture":
            store.data.phase = "chat"
        store.data.capture = ""
        store.data.image = None
        store.data.capture_level = 0.0
        if message:
            store.data.toast_msg(message)


def meter_level(rms: float) -> float:
    """Map RMS to 0..1 on a decibel scale: a quiet room near 0, speech mid-bar."""
    import math

    return max(0.0, min(1.0, (20 * math.log10(max(rms, 1.0)) - 30) / 50))


def waveform_from(levels: list[float], points: int = 60) -> list[int]:
    if not levels:
        return []
    step = max(1, -(-len(levels) // points))
    groups = [levels[i : i + step] for i in range(0, len(levels), step)]
    values = [sum(group) / len(group) for group in groups]
    peak = max(values) or 1.0
    return [int(round(value / peak * 1024)) for value in values]


# The codec clicks for about 0.2 s when the microphone opens.
VOICE_SKIP = VOICE_RATE * 2 // 5

# The built-in mic records speech near -50 dB. dynaudnorm lifts speech to
# about -20 dB without raising the hiss in pauses.
VOICE_FILTER = "highpass=f=80,dynaudnorm=f=150:g=15:p=0.9:m=60,alimiter=limit=0.95"


async def _pump_voice(store: Store, arecord, encoder, wav) -> None:
    """Feed microphone PCM to the Opus encoder while recording."""
    import numpy as np

    skip = VOICE_SKIP
    carry = b""
    try:
        while True:
            chunk = await arecord.stdout.read(3200)
            if not chunk:
                break
            chunk = carry + chunk
            if len(chunk) % 2:
                carry, chunk = chunk[-1:], chunk[:-1]
            else:
                carry = b""
            if skip:
                drop = min(skip, len(chunk))
                skip -= drop
                chunk = chunk[drop:]
                if not chunk:
                    continue
            samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32)
            rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
            _recorder.setdefault("levels", []).append(rms)
            _recorder["bytes"] = _recorder.get("bytes", 0) + len(chunk)
            with store.lock:
                store.data.capture_level = meter_level(rms)
            if encoder is not None:
                encoder.stdin.write(chunk)
                if encoder.stdin.transport.get_write_buffer_size() > 256_000:
                    await encoder.stdin.drain()
            else:
                wav.writeframes(chunk)
    except asyncio.CancelledError:
        return
    except (BrokenPipeError, ConnectionResetError):
        log.warning("voice encoder closed early")
    if _recorder.get("proc") is arecord and not _recorder.get("stopping"):
        await _stop_capture()
        _leave_capture(store, "Microphone stopped")


async def _capture_audio_begin(store: Store) -> None:
    await _stop_capture()
    folder = data_dir()
    for old in folder.glob("voice.*"):
        old.unlink(missing_ok=True)
    try:
        arecord = await asyncio.create_subprocess_exec(
            "arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(VOICE_RATE), "-c", "1", "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        with store.lock:
            store.data.toast_msg("Microphone tool is missing")
        return
    encoder = None
    wav = None
    path = folder / "voice.ogg"
    try:
        encoder = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(VOICE_RATE), "-ac", "1", "-i", "pipe:0",
            "-af", VOICE_FILTER,
            "-c:a", "libopus", "-b:a", "24k", "-application", "voip", "-y", str(path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        import wave

        log.warning("ffmpeg is missing, recording WAV")
        path = folder / "voice.wav"
        wav = wave.open(str(path), "wb")
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(VOICE_RATE)
    _recorder.update(proc=arecord, encoder=encoder, wav=wav, path=path, kind="audio", levels=[], bytes=0)
    _recorder["task"] = asyncio.create_task(_pump_voice(store, arecord, encoder, wav))
    with store.lock:
        store.data.phase = "capture"
        store.data.capture = "audio"
        store.data.capture_since = time.time()
        store.data.capture_level = 0.0
        store.data.image = None


async def _finish_voice() -> tuple[Path | None, int, list[int]]:
    """Stop recording and wait for the encoder to write the last page."""
    if _recorder.get("kind") != "audio":
        return None, 0, []
    _recorder["stopping"] = True
    arecord, encoder, wav = _recorder.get("proc"), _recorder.get("encoder"), _recorder.get("wav")
    task, path = _recorder.get("task"), _recorder.get("path")
    await _end_process(arecord)
    if task is not None:
        try:
            await asyncio.wait_for(task, 3)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
    levels = list(_recorder.get("levels") or [])
    duration = int(_recorder.get("bytes", 0) * 1000 / (VOICE_RATE * 2))
    _recorder.clear()
    if encoder is not None:
        try:
            encoder.stdin.close()
            await asyncio.wait_for(encoder.wait(), 15)
        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
            await _end_process(encoder, 1.0)
        if encoder.returncode != 0:
            log.warning("voice encoder failed with %s", encoder.returncode)
            return None, duration, []
    if wav is not None:
        wav.close()
    return path, duration, waveform_from(levels)


def _jpeg_frames(buf: bytearray):
    """Pop whole JPEG frames off an MJPEG byte stream."""
    while True:
        start = buf.find(b"\xff\xd8")
        if start < 0:
            del buf[:-1]
            return
        end = buf.find(b"\xff\xd9", start + 2)
        if end < 0:
            if start:
                del buf[:start]
            return
        frame = bytes(buf[start : end + 2])
        del buf[: end + 2]
        yield frame


def _preview_frame(jpeg: bytes):
    from io import BytesIO

    from PIL import Image

    image = Image.open(BytesIO(jpeg))
    image.draft("RGB", (320, 180))
    image = image.convert("RGB")
    image.thumbnail((320, 180))
    return image


async def _viewfinder(store: Store, proc) -> None:
    buf = bytearray()
    shown = 0.0
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(65536), 20)
            except asyncio.TimeoutError:
                chunk = None
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > 4_000_000:
                buf.clear()
            latest = None
            for frame in _jpeg_frames(buf):
                latest = frame
            if latest is None:
                continue
            _recorder["frame"] = latest
            now = time.monotonic()
            if now - shown < 0.12:
                continue
            shown = now
            try:
                preview = _preview_frame(latest)
            except Exception:
                continue
            with store.lock:
                if store.data.capture in ("starting", "photo"):
                    store.data.image = preview
                    store.data.capture = "photo"
    except asyncio.CancelledError:
        return
    if _recorder.get("proc") is proc:
        _recorder.clear()
        await _end_process(proc)
        _leave_capture(store, "Camera stopped" if shown else "Camera did not start")


async def _capture_photo_ready(store: Store) -> None:
    await _stop_capture()
    (data_dir() / "camera.jpg").unlink(missing_ok=True)
    with store.lock:
        store.data.phase = "capture"
        store.data.capture = "starting"
        store.data.capture_since = time.time()
        store.data.image = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "rpicam-vid",
            "-n",
            "--codec",
            "mjpeg",
            "--quality",
            "90",
            "--width",
            "1280",
            "--height",
            "720",
            "--framerate",
            "10",
            # The sensor is mounted upside down.
            "--rotation",
            "180",
            "-t",
            "0",
            "-o",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        _leave_capture(store, "Camera tool is missing")
        return
    _recorder.update(proc=proc, kind="photo")
    _recorder["task"] = asyncio.create_task(_viewfinder(store, proc))


async def _capture_shoot(store: Store) -> None:
    frame = _recorder.get("frame")
    if not frame:
        with store.lock:
            store.data.toast_msg("Camera is still starting", 2)
        return
    await _stop_capture()
    path = data_dir() / "camera.jpg"
    path.write_bytes(frame)
    try:
        preview = await asyncio.to_thread(_preview_frame, frame)
    except Exception:
        path.unlink(missing_ok=True)
        _leave_capture(store, "Could not read the photo")
        return
    with store.lock:
        store.data.capture = "review"
        store.data.image = preview


async def _capture_send(client, store: Store) -> None:
    with store.lock:
        kind = store.data.capture
        room_id = store.data.room_id
    if kind in ("starting", "photo"):
        await _capture_shoot(store)
        return
    _leave_capture(store)
    if kind == "audio":
        path, duration, waveform = await _finish_voice()
        if path and path.is_file() and duration >= 500:
            await _send_file(
                client, store, room_id, str(path), "m.audio", voice=True, duration=duration, waveform=waveform
            )
        else:
            if path:
                path.unlink(missing_ok=True)
            with store.lock:
                store.data.toast_msg("Recording was too short")
        return
    path = data_dir() / "camera.jpg"
    if path.is_file():
        await _send_file(client, store, room_id, str(path), "m.image")


async def _capture_cancel(store: Store) -> None:
    path = await _stop_capture()
    if path:
        path.unlink(missing_ok=True)
    (data_dir() / "camera.jpg").unlink(missing_ok=True)
    _leave_capture(store, "Discarded")


def _as_megolm(source: dict, room_id: str):
    try:
        from nio import MegolmEvent

        event = MegolmEvent.from_dict({**source, "room_id": source.get("room_id") or room_id})
    except Exception:
        log.debug("could not read a stored encrypted event", exc_info=True)
        return None
    if type(event).__name__ != "MegolmEvent":
        return None
    if not getattr(event, "room_id", None):
        event.room_id = room_id
    return event


_retry_seen: dict[str, int] = {}
_fetched_events: set[str] = set()
_asked_sessions: set[str] = set()


def _session_count(client) -> int:
    store = getattr(getattr(client, "olm", None), "inbound_group_store", None)
    entries = getattr(store, "_entries", None)
    if not isinstance(entries, dict):
        return 0
    try:
        return sum(len(sessions) for senders in entries.values() for sessions in senders.values())
    except Exception:
        return 0


async def _fetch_stale(client, cache: MessageCache, room_id: str, sources: list[dict]) -> bool:
    """Lines cached before raw events were kept need the event again."""
    from urllib.parse import quote

    known = {source.get("event_id") for source in sources}
    stale = [
        line.event_id
        for line in cache.load(room_id)
        if line.kind == "encrypted" and line.event_id not in known and line.event_id not in _fetched_events
    ]
    for event_id in stale[:20]:
        _fetched_events.add(event_id)
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/event/{quote(event_id, safe='')}"
        status, data = await _matrix_json(client, "GET", path)
        if status == 200 and isinstance(data, dict) and data.get("type") == "m.room.encrypted":
            cache.save_locked(room_id, data)
            sources.append(data)
    return bool(stale)


_BARE_MEDIA = re.compile(r"^<(image|file|video|audio( \d+:\d\d)?)>\s*$")
_named_events: set[str] = set()
_name_tasks: set[asyncio.Task] = set()


def _name_media_later(client, store: Store, cache: MessageCache, room_id: str) -> None:
    task = asyncio.create_task(_name_media(client, store, cache, room_id))
    _name_tasks.add(task)
    task.add_done_callback(_name_tasks.discard)


async def _name_media(client, store: Store, cache: MessageCache, room_id: str) -> None:
    """Media lines cached before file names were shown need the event again."""
    from urllib.parse import quote

    bare = [
        line
        for line in cache.load(room_id)
        if line.kind in ("image", "audio", "file")
        and line.event_id.startswith("$")
        and line.event_id not in _named_events
        and _BARE_MEDIA.match(line.body or "")
    ]
    if not bare:
        return
    my_id = getattr(client, "user_id", "") or ""
    names = cache.load_members(room_id)
    fixed: list[Line] = []
    for line in bare[-30:]:
        _named_events.add(line.event_id)
        path = f"/_matrix/client/v3/rooms/{quote(room_id, safe='')}/event/{quote(line.event_id, safe='')}"
        try:
            status, data = await _matrix_json(client, "GET", path)
        except Exception:
            log.debug("could not fetch %s", line.event_id, exc_info=True)
            continue
        if status != 200 or not isinstance(data, dict):
            continue
        parsed: list[Line] = []
        if data.get("type") == "m.room.encrypted":
            event = _as_megolm(data, room_id)
            if event is None:
                continue
            _consume(parsed, client, event, my_id, names, room_id)
        else:
            apply_event(parsed, data, my_id, names)
        fresh = next((item for item in parsed if item.event_id == line.event_id), None)
        if fresh is not None and fresh.kind == line.kind and fresh.body != line.body:
            line.body = fresh.body
            fixed.append(line)
    if not fixed:
        return
    bodies = {line.event_id: line.body for line in fixed}
    with store.lock:
        if store.data.room_id == room_id:
            for line in store.data.lines:
                if line.event_id in bodies:
                    line.body = bodies[line.event_id]
    cache.save(room_id, fixed)
    log.info("named %d media messages in %s", len(fixed), room_id)


async def _retry_room(client, store: Store, cache: MessageCache, room_id: str, my_id: str, force: bool) -> int:
    sources = cache.load_locked(room_id)
    fetched = await _fetch_stale(client, cache, room_id, sources)
    if not sources:
        return 0
    count = _session_count(client)
    if not force and not fetched and _retry_seen.get(room_id) == count:
        return 0
    if await _backup_fill(client, room_id, sources):
        count = _session_count(client)
    _retry_seen[room_id] = count
    names = cache.load_members(room_id)
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    if room is not None:
        names.update(_names_for(room))
    fresh: list[Line] = []
    for source in sources:
        event = _as_megolm(source, room_id)
        if event is None:
            continue
        result = _consume(fresh, client, event, my_id, names, room_id)
        event_id = source.get("event_id") or ""
        if type(result).__name__ == "MegolmEvent":
            session = getattr(result, "session_id", "") or ""
            if session and session not in _asked_sessions:
                _asked_sessions.add(session)
                await _request_key(client, result)
            continue
        if event_id:
            cache.drop_locked(room_id, event_id)
    fresh = [line for line in fresh if line.kind != "encrypted"]
    if not fresh:
        return 0
    with store.lock:
        if store.data.room_id == room_id and store.data.phase != "rooms":
            selected = store.data.lines[store.data.selected].event_id if store.data.lines else ""
            store.data.lines = _merge(store.data.lines, fresh)
            for index, line in enumerate(store.data.lines):
                if line.event_id == selected:
                    store.data.selected = index
                    break
            lines = list(store.data.lines)
        else:
            lines = _merge(cache.load(room_id), fresh)
    cache.save(room_id, lines)
    log.info("unlocked %d messages in %s", len(fresh), room_id)
    return len(fresh)


async def _retry_locked(client, store: Store, cache: MessageCache, room_ids: list[str] | None = None) -> int:
    """Decrypt history again after room keys arrive."""
    with store.lock:
        open_room = store.data.room_id if store.data.phase != "rooms" else ""
        my_id = store.data.me
    targets = room_ids if room_ids is not None else ([open_room] if open_room else [])
    unlocked = 0
    for room_id in targets:
        try:
            unlocked += await _retry_room(client, store, cache, room_id, my_id, room_ids is not None)
        except Exception:
            log.warning("retry failed for %s", room_id, exc_info=True)
    return unlocked


_backup: dict = {}


def _backup_key_path() -> Path:
    return data_dir() / "backup-key"


async def _backup_info(client) -> dict | None:
    status, data = await _matrix_json(client, "GET", "/_matrix/client/v3/room_keys/version")
    if status != 200 or not isinstance(data, dict):
        return None
    if data.get("algorithm") != "m.megolm_backup.v1.curve25519-aes-sha2":
        return None
    return data


async def _backup_ready(client) -> bool:
    """Load the saved backup key once it has been unlocked with the recovery key."""
    from .crosssign import b64decode, backup_public_key

    if _backup.get("private"):
        return True
    if time.time() - _backup.get("checked", 0) < 600:
        return False
    _backup["checked"] = time.time()
    path = _backup_key_path()
    if not path.is_file():
        return False
    info = await _backup_info(client)
    if not info:
        return False
    try:
        private = b64decode(path.read_text(encoding="utf-8").strip())
    except Exception:
        return False
    if len(private) != 32 or backup_public_key(private) != (info.get("auth_data") or {}).get("public_key"):
        log.info("saved backup key does not match the current backup")
        return False
    _backup.update(private=private, version=str(info.get("version") or ""))
    return True


def _import_backup_session(client, room_id: str, session_id: str, entry: dict) -> bool:
    from .crosssign import decrypt_backup_session

    data = decrypt_backup_session(_backup["private"], entry.get("session_data") or {})
    if data.get("algorithm") != "m.megolm.v1.aes-sha2":
        return False
    olm = client.olm
    sender_key = data.get("sender_key") or ""
    existing = olm.inbound_group_store.get(room_id, sender_key, session_id)
    if existing is not None:
        return False
    session = type(olm)._import_group_session(
        data["session_key"],
        (data.get("sender_claimed_keys") or {}).get("ed25519", ""),
        sender_key,
        room_id,
        data.get("forwarding_curve25519_key_chain") or [],
    )
    if session is None:
        return False
    if olm.inbound_group_store.add(session):
        olm.save_inbound_group_session(session)
        return True
    return False


async def _backup_fill(client, room_id: str, sources: list[dict]) -> int:
    """Pull just the missing room keys for these events from the backup."""
    from urllib.parse import quote

    missing = []
    for source in sources:
        content = source.get("content") or {}
        session_id = content.get("session_id") or ""
        sender_key = content.get("sender_key") or ""
        if not session_id or session_id in _asked_sessions or session_id in missing:
            continue
        if client.olm.inbound_group_store.get(room_id, sender_key, session_id) is None:
            missing.append(session_id)
    if not missing or not await _backup_ready(client):
        return 0
    imported = 0
    for session_id in missing[:10]:
        path = (
            f"/_matrix/client/v3/room_keys/keys/{quote(room_id, safe='')}/{quote(session_id, safe='')}"
            f"?version={quote(_backup['version'])}"
        )
        status, entry = await _matrix_json(client, "GET", path)
        if status != 200 or not isinstance(entry, dict):
            _asked_sessions.add(session_id)
            continue
        try:
            if _import_backup_session(client, room_id, session_id, entry):
                imported += 1
        except Exception:
            log.warning("backup key %s did not open", session_id, exc_info=True)
            _asked_sessions.add(session_id)
    if imported:
        log.info("imported %d room keys from the backup", imported)
    return imported


async def _restore_backup(client, store: Store, cache: MessageCache, private: bytes | None = None) -> None:
    """Import every room key in the server backup, then unlock saved history."""
    from .crosssign import b64encode, backup_public_key

    info = await _backup_info(client)
    if not info:
        with store.lock:
            store.data.toast_msg("This account has no key backup")
        return
    public = (info.get("auth_data") or {}).get("public_key")
    if private is not None:
        if backup_public_key(private) != public:
            with store.lock:
                store.data.toast_msg("Backup key does not match the server")
            return
        path = _backup_key_path()
        path.write_text(b64encode(private), encoding="utf-8")
        os.chmod(path, 0o600)
        _backup.update(private=private, version=str(info.get("version") or ""))
    elif not await _backup_ready(client):
        with store.lock:
            store.data.toast_msg("Enter the recovery key first")
        return
    with store.lock:
        store.data.toast_msg("Restoring room keys", 30)
    from urllib.parse import quote

    status, data = await _matrix_json(
        client, "GET", f"/_matrix/client/v3/room_keys/keys?version={quote(_backup['version'])}"
    )
    if status != 200 or not isinstance(data, dict):
        with store.lock:
            store.data.toast_msg(str((data or {}).get("error") or "Could not load the backup")[:70])
        return
    imported = 0
    failed = 0
    for room_id, room in (data.get("rooms") or {}).items():
        for session_id, entry in ((room or {}).get("sessions") or {}).items():
            try:
                if _import_backup_session(client, room_id, session_id, entry):
                    imported += 1
            except Exception:
                failed += 1
                log.warning("backup key %s did not open", session_id, exc_info=True)
    log.info("backup restore: %d imported, %d failed", imported, failed)
    _asked_sessions.clear()
    _retry_seen.clear()
    unlocked = await _retry_locked(client, store, cache, cache.rooms_needing_keys())
    _refresh_rooms(store, client, cache)
    with store.lock:
        note = f"Restored {imported} keys"
        if unlocked:
            note += f", unlocked {unlocked} messages"
        store.data.toast_msg(note, 5)


def _unread_index(lines: list[Line], marker: str) -> int:
    if not lines:
        return 0
    if not marker:
        return 0
    for index, line in enumerate(lines):
        if line.event_id == marker:
            return min(index + 1, len(lines) - 1)
    return 0


def _jump_unread(store: Store, room_id: str) -> None:
    with store.lock:
        if store.data.room_id != room_id:
            return
        store.data.selected = _unread_index(store.data.lines, store.data.read_marker)
        store.data.phase = "chat"
        store.data.toast_msg("Jumped to the first unread")


async def _voice(client, store, room_id: str) -> None:
    del client, room_id
    await _capture_audio_begin(store)


async def _show_info(client, store, room_id: str, cache: MessageCache) -> None:
    room = (getattr(client, "rooms", {}) or {}).get(room_id)
    if room is None:
        with store.lock:
            store.data.toast_msg("Room not loaded yet")
        return
    my_id = getattr(client, "user_id", "") or ""
    names = cache.load_members(room_id)
    names.update(_names_for(room))
    if len([uid for uid in names if uid != my_id]) < 2:
        try:
            resp = await client.joined_members(room_id)
        except Exception:
            resp = None
        if resp is not None and not _is_error(resp):
            for member in getattr(resp, "members", []) or []:
                user_id = getattr(member, "user_id", "") or ""
                display = (getattr(member, "display_name", None) or "").strip()
                if user_id:
                    names[user_id] = display or user_id
            cache.save_members(room_id, names)
    title = _room_name(room, my_id, cache)
    topic = (getattr(room, "topic", None) or "").strip() or "No topic"
    alias = getattr(room, "canonical_alias", None) or ""
    encrypted = "Encrypted" if getattr(room, "encrypted", False) else "Not encrypted"
    rule = getattr(room, "join_rule", None) or ""
    people = sorted(
        ((name or user_id, user_id) for user_id, name in names.items()),
        key=lambda item: item[0].lower(),
    )
    rows = [
        title,
        topic,
        encrypted,
        f"Join: {rule}" if rule else "",
        alias,
        room_id,
        f"{len(people)} people",
        "",
    ]
    for name, user_id in people:
        rows.append(name)
        rows.append(user_id)
    rows = [row for row in rows if row is not None]
    with store.lock:
        store.data.info_rows = rows
        store.data.info_i = 0
        store.data.people = people
        store.data.phase = "info"
        store.data.help = False
        store.data.modal = None
        store.data.read_marker = getattr(room, "fully_read_marker", None) or store.data.read_marker


async def _matrix_json(client, method: str, path: str, body: dict | None = None):
    headers = {
        "Authorization": f"Bearer {client.access_token}",
        "Content-Type": "application/json",
    }
    response = await client.send(method, path, None if body is None else json.dumps(body), headers)
    async with response:
        try:
            data = await response.json(content_type=None)
        except Exception:
            data = {"error": await response.text()}
        return response.status, data


async def _cross_check(client, store) -> None:
    status, data = await _matrix_json(
        client,
        "POST",
        "/_matrix/client/v3/keys/query",
        {"device_keys": {client.user_id: []}},
    )
    if status != 200:
        with store.lock:
            store.data.toast_msg(str(data.get("error") or "Could not check keys")[:70])
        return
    has_master = bool((data.get("master_keys") or {}).get(client.user_id))
    with store.lock:
        if has_master:
            store.data.modal = {
                "type": "prompt",
                "title": "Recovery key",
                "purpose": "cross_recover",
                "text": "",
                "i": 0,
                "secret": True,
                "hint": "Signs this device and unlocks older messages.",
            }
        elif getattr(client, "_mz_oauth", None):
            store.data.modal = {
                "type": "confirm",
                "title": "Set up verification?",
                "body": "Creates cross-signing. Only if no other device has it.",
                "purpose": "cross_create",
            }
        else:
            store.data.modal = {
                "type": "prompt",
                "title": "Account password",
                "purpose": "cross_create",
                "text": "",
                "i": 0,
                "secret": True,
                "hint": "Creates cross-signing. Only if no other device has it.",
            }


async def _read_secret(client, storage_key: bytes, key_id: str, name: str) -> bytes | None:
    """Fetch one secret-storage entry and return its raw 32-byte key."""
    from urllib.parse import quote

    from .crosssign import b64decode, decrypt_secret

    user = quote(client.user_id, safe="")
    status, secret = await _matrix_json(client, "GET", f"/_matrix/client/v3/user/{user}/account_data/{name}")
    if status != 200 or not isinstance(secret, dict):
        return None
    encrypted = (secret.get("encrypted") or {}).get(key_id) or {}
    if not encrypted:
        return None
    private = decrypt_secret(storage_key, encrypted, name)
    raw = b64decode(private.decode("utf-8", "replace").strip().strip('"'))
    return raw if len(raw) == 32 else None


async def _cross_recover(client, store, cache: MessageCache, recovery_key: str) -> None:
    from urllib.parse import quote

    from .crosssign import decode_recovery_key, public_key

    try:
        storage_key = decode_recovery_key(recovery_key)
    except ValueError as exc:
        with store.lock:
            store.data.toast_msg(str(exc)[:70])
        return
    user = quote(client.user_id, safe="")
    status, default = await _matrix_json(
        client, "GET", f"/_matrix/client/v3/user/{user}/account_data/m.secret_storage.default_key"
    )
    key_id = (default or {}).get("key") if status == 200 else None
    if not key_id:
        with store.lock:
            store.data.toast_msg("No recovery key is stored on the account")
        return
    with store.lock:
        store.data.toast_msg("Checking the recovery key", 20)
    try:
        seed = await _read_secret(client, storage_key, key_id, "m.cross_signing.self_signing")
    except ValueError:
        with store.lock:
            store.data.toast_msg("That recovery key is wrong")
        return
    if seed is not None:
        await _sign_own_device(client, store, seed, public_key(seed))
    try:
        backup = await _read_secret(client, storage_key, key_id, "m.megolm_backup.v1")
    except ValueError:
        backup = None
    if backup is None:
        if seed is None:
            with store.lock:
                store.data.toast_msg("Nothing to unlock with that key")
        return
    await _restore_backup(client, store, cache, backup)


async def _cross_create(client, store, password: str) -> None:
    import os

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from .crosssign import b64encode, canonical_json, public_key, sign_json

    seeds = {
        "master": os.urandom(32),
        "self": os.urandom(32),
        "user": os.urandom(32),
    }
    user = client.user_id
    master_pub = public_key(seeds["master"])
    self_pub = public_key(seeds["self"])
    user_pub = public_key(seeds["user"])
    self_doc = {
        "user_id": user,
        "usage": ["self_signing"],
        "keys": {f"ed25519:{self_pub}": self_pub},
    }
    user_doc = {
        "user_id": user,
        "usage": ["user_signing"],
        "keys": {f"ed25519:{user_pub}": user_pub},
    }
    body = {
        "master_key": {
            "user_id": user,
            "usage": ["master"],
            "keys": {f"ed25519:{master_pub}": master_pub},
        },
        "self_signing_key": {
            **self_doc,
            "signatures": {user: {f"ed25519:{master_pub}": sign_json(seeds["master"], self_doc)}},
        },
        "user_signing_key": {
            **user_doc,
            "signatures": {user: {f"ed25519:{master_pub}": sign_json(seeds["master"], user_doc)}},
        },
    }
    # Touch the objects so unused imports stay honest if signing changes.
    del canonical_json, Ed25519PrivateKey, b64encode
    status, data = await _matrix_json(client, "POST", "/_matrix/client/v3/keys/device_signing/upload", body)
    if status == 401:
        session = (data.get("session") if isinstance(data, dict) else None)
        body["auth"] = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user},
            "password": password,
            "session": session,
        }
        status, data = await _matrix_json(client, "POST", "/_matrix/client/v3/keys/device_signing/upload", body)
    if status not in (200, 201):
        with store.lock:
            store.data.toast_msg(str((data or {}).get("error") or "Could not create keys")[:70])
        return
    path = data_dir() / "cross-signing-seeds"
    path.write_bytes(b"".join(seeds[name] for name in ("master", "self", "user")))
    os.chmod(path, 0o600)
    await _sign_own_device(client, store, seeds["self"], self_pub)


async def _sign_own_device(client, store, self_seed: bytes, self_pub: str) -> None:
    from .crosssign import sign_json

    status, data = await _matrix_json(
        client,
        "POST",
        "/_matrix/client/v3/keys/query",
        {"device_keys": {client.user_id: [client.device_id]}},
    )
    if status != 200:
        with store.lock:
            store.data.toast_msg("Could not load this device key")
        return
    device = (((data.get("device_keys") or {}).get(client.user_id) or {}).get(client.device_id))
    if not device:
        with store.lock:
            store.data.toast_msg("This device key is not on the server yet")
        return
    signed = {key: value for key, value in device.items() if key != "unsigned"}
    signatures = dict(signed.get("signatures") or {})
    user_sigs = dict(signatures.get(client.user_id) or {})
    unsigned_doc = {key: value for key, value in signed.items() if key != "signatures"}
    user_sigs[f"ed25519:{self_pub}"] = sign_json(self_seed, unsigned_doc)
    signatures[client.user_id] = user_sigs
    signed["signatures"] = signatures
    payload = {client.user_id: {client.device_id: signed}}
    status, result = await _matrix_json(client, "POST", "/_matrix/client/v3/keys/signatures/upload", payload)
    with store.lock:
        if status in (200, 201):
            store.data.toast_msg("This device is cross-signed")
        else:
            store.data.toast_msg(str((result or {}).get("error") or "Signature upload failed")[:70])


async def _call(awaitable, store, ok: str) -> None:
    resp = await awaitable
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Request failed")[:70])
        return
    with store.lock:
        store.data.toast_msg(ok)


def _room_ready(client, store: Store, room_id: str) -> bool:
    """nio can only send to rooms it has synced during this run."""
    if room_id and room_id in (getattr(client, "rooms", {}) or {}):
        return True
    with store.lock:
        store.data.toast_msg("Still loading this room. Try again in a moment.")
    return False


def _wav_meta(path: Path) -> tuple[int, list[int]]:
    """Duration in ms and a 0-1024 waveform for the voice message bubble."""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as handle:
        rate = handle.getframerate() or VOICE_RATE
        frames = handle.getnframes()
        raw = handle.readframes(frames)
    samples = np.abs(np.frombuffer(raw, dtype=np.int16).astype(np.float32))
    duration = int(len(samples) * 1000 / rate)
    if samples.size == 0:
        return duration, []
    chunks = np.array_split(samples, min(60, samples.size))
    levels = np.array([float(np.sqrt(np.mean(chunk * chunk))) for chunk in chunks])
    peak = float(levels.max()) or 1.0
    return duration, [int(round(level / peak * 1024)) for level in levels]


async def _to_opus(wav: Path) -> Path | None:
    """FluffyChat and Element expect Ogg Opus voice messages, not WAV."""
    out = wav.with_suffix(".ogg")
    out.unlink(missing_ok=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(wav),
            "-af",
            VOICE_FILTER,
            "-c:a",
            "libopus",
            "-b:a",
            "24k",
            "-application",
            "voip",
            str(out),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
    except FileNotFoundError:
        log.warning("ffmpeg is missing, sending WAV")
        return None
    if proc.returncode != 0 or not out.is_file():
        log.warning("opus encode failed: %s", (err or b"").decode("utf-8", "replace")[-200:])
        return None
    return out


def _image_meta(path: Path) -> tuple[dict, str | None]:
    from PIL import Image

    with Image.open(path) as image:
        info = {"w": image.width, "h": image.height}
        kind = Image.MIME.get(image.format or "")
    return info, kind


async def _upload_encrypted(client, data: bytes, ctype: str, name: str):
    """Upload with encryption. Returns (response, file dict) with the url set."""
    sent = {"done": False}

    def provider(_wrote, _total):
        if sent["done"]:
            return b""
        sent["done"] = True
        return data

    resp = await client.upload(provider, content_type=ctype, filename=name, encrypt=True, filesize=len(data))
    keys = None
    if isinstance(resp, tuple):
        resp, keys = resp[0], (resp[1] if len(resp) > 1 else None)
    if _is_error(resp):
        return resp, None
    if not isinstance(keys, dict):
        return resp, None
    # nio leaves the url out of the decryption info. Without it other
    # clients show "no attachment" for the message.
    keys = {**keys, "url": resp.content_uri}
    return resp, keys


async def _send_file(
    client,
    store,
    room_id: str,
    path: str,
    msgtype: str | None = None,
    voice: bool = False,
    duration: int = 0,
    waveform: list[int] | None = None,
) -> None:
    file_path = Path(os.path.expanduser(path))
    if not file_path.is_file():
        with store.lock:
            store.data.toast_msg("File not found")
        return
    if not _room_ready(client, store, room_id):
        return
    ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    if msgtype is None:
        if ctype.startswith("image/"):
            msgtype = "m.image"
        elif ctype.startswith("audio/"):
            msgtype = "m.audio"
        elif ctype.startswith("video/"):
            msgtype = "m.video"
        else:
            msgtype = "m.file"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = file_path.name
    info: dict = {}
    extra: dict = {}
    upload_path = file_path
    if msgtype == "m.image":
        try:
            dims, kind = await asyncio.to_thread(_image_meta, file_path)
            info.update(dims)
            ctype = kind or ctype
        except Exception:
            log.info("could not read image size", exc_info=True)
        if file_path.name == "camera.jpg":
            name = f"photo-{stamp}.jpg"
    elif msgtype == "m.audio":
        waveform = list(waveform or [])
        if file_path.suffix.lower() == ".ogg":
            ctype = "audio/ogg"
        if file_path.suffix.lower() == ".wav" and not voice:
            with store.lock:
                store.data.toast_msg("Converting audio", 15)
            try:
                duration, waveform = await asyncio.to_thread(_wav_meta, file_path)
            except Exception:
                log.info("could not read the recording", exc_info=True)
            encoded = await _to_opus(file_path)
            if encoded is not None:
                upload_path = encoded
                ctype = "audio/ogg"
        if voice:
            name = f"voice-{stamp}{upload_path.suffix}"
            extra["org.matrix.msc3245.voice"] = {}
        if duration:
            info["duration"] = duration
            extra["org.matrix.msc1767.audio"] = {"duration": duration, "waveform": waveform}
    tag = {"m.image": "image", "m.audio": "audio", "m.video": "video"}.get(msgtype, "file")
    label = media_label(tag, name, duration)
    data = upload_path.read_bytes()
    info["mimetype"] = ctype
    info["size"] = len(data)
    local_id = f"~local-{time.time_ns()}"
    kind = {"m.image": "image", "m.audio": "audio"}.get(msgtype, "file")
    with store.lock:
        store.data.toast_msg("Sending " + ("photo" if kind == "image" else "voice message" if voice else name), 60)
        if store.data.room_id == room_id:
            store.data.lines.append(
                Line(
                    event_id=local_id,
                    sender="you",
                    sender_id=store.data.me,
                    body=label,
                    ts=int(time.time() * 1000),
                    kind=kind,
                    mine=True,
                    local=True,
                )
            )
            store.data.selected = len(store.data.lines) - 1
    resp, file_info = await _upload_encrypted(client, data, ctype, name)
    if file_info is None:
        message = getattr(resp, "message", "") or "Could not encrypt the file"
        _mark_failed(store, local_id, label)
        with store.lock:
            store.data.toast_msg(("Upload failed: " + message)[:70])
        return
    content = {
        "msgtype": msgtype,
        "body": name,
        "filename": name,
        "info": info,
        "file": file_info,
        **extra,
    }
    send = await client.room_send(room_id, "m.room.message", content, ignore_unverified_devices=True)
    if _is_error(send):
        _mark_failed(store, local_id, label)
        with store.lock:
            store.data.toast_msg(getattr(send, "message", "Send failed")[:70])
        return
    with store.lock:
        for line in store.data.lines:
            if line.event_id == local_id:
                line.event_id = getattr(send, "event_id", local_id)
                line.local = False
                line.media = file_info
                line.mxc = file_info["url"]
        store.data.toast_msg("Sent " + ("photo" if kind == "image" else "voice message" if voice else name))
    if upload_path != file_path:
        upload_path.unlink(missing_ok=True)
    if voice:
        file_path.unlink(missing_ok=True)


def _mark_failed(store: Store, local_id: str, label: str) -> None:
    with store.lock:
        for line in store.data.lines:
            if line.event_id == local_id:
                line.failed = True
                line.body = label + " (not sent)"


def _find_line(store: Store, event_id: str):
    with store.lock:
        for line in store.data.lines:
            if line.event_id == event_id:
                return line
    return None


def _sniff_suffix(body: bytes) -> str:
    if body[:4] == b"OggS":
        return ".ogg"
    if body[:4] == b"RIFF":
        return ".wav"
    if body[:3] == b"ID3" or body[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    if body[4:8] == b"ftyp":
        return ".m4a"
    if body[:4] == b"\x1aE\xdf\xa3":
        return ".webm"
    return ".bin"


async def _stop_playback(store: Store) -> None:
    proc = _player.get("proc")
    _player.clear()
    await _end_process(proc, 1.0)
    with store.lock:
        store.data.playing = ""


async def _watch_player(store: Store, proc, event_id: str) -> None:
    await proc.wait()
    if _player.get("proc") is proc:
        _player.clear()
        with store.lock:
            if store.data.playing == event_id:
                store.data.playing = ""


async def _play(client, store, event_id: str) -> None:
    if _player.get("id") == event_id and _player.get("proc") is not None:
        await _stop_playback(store)
        with store.lock:
            store.data.toast_msg("Stopped")
        return
    await _stop_playback(store)
    source = _find_line(store, event_id)
    if source is None or not _line_mxc(source):
        with store.lock:
            store.data.toast_msg("No audio on this message")
        return
    with store.lock:
        store.data.toast_msg("Loading audio", 20)
    try:
        body = await _download_bytes(client, source)
    except Exception as exc:
        with store.lock:
            store.data.toast_msg(str(exc)[:70])
        return
    if not body:
        with store.lock:
            store.data.toast_msg("Empty audio")
        return
    for old in data_dir().glob("play.*"):
        old.unlink(missing_ok=True)
    path = data_dir() / ("play" + _sniff_suffix(body))
    path.write_bytes(body)
    players = [
        # Messages recorded before the filter existed are very quiet.
        ["mpv", "--no-video", "--really-quiet", "--no-terminal", f"--af=lavfi=[{VOICE_FILTER}]", str(path)],
        ["pw-play", str(path)],
    ]
    if path.suffix == ".wav":
        players.append(["aplay", "-q", str(path)])
    proc = None
    for argv in players:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            break
        except FileNotFoundError:
            continue
    if proc is None:
        with store.lock:
            store.data.toast_msg("No audio player found")
        return
    _player.update(proc=proc, id=event_id)
    _player["task"] = asyncio.create_task(_watch_player(store, proc, event_id))
    with store.lock:
        store.data.playing = event_id
        store.data.toast_msg("Playing. Enter stops.")


def _line_mxc(line) -> str:
    media = line.media or {}
    url = media.get("url") if isinstance(media, dict) else None
    if isinstance(url, str) and url:
        return url
    return line.mxc or ""


def _media_cache(mxc: str) -> Path:
    import hashlib

    folder = data_dir() / "media"
    folder.mkdir(exist_ok=True)
    return folder / hashlib.sha256(mxc.encode()).hexdigest()[:32]


def _prune_media(keep: int = 40) -> None:
    folder = data_dir() / "media"
    try:
        files = sorted(folder.iterdir(), key=lambda item: item.stat().st_mtime)
    except OSError:
        return
    for item in files[:-keep]:
        item.unlink(missing_ok=True)


async def _download_bytes(client, line) -> bytes | None:
    mxc = _line_mxc(line)
    if not mxc:
        return None
    cached = _media_cache(mxc)
    if cached.is_file():
        cached.touch()
        return cached.read_bytes()
    resp = await client.download(mxc=mxc)
    if _is_error(resp):
        raise RuntimeError(getattr(resp, "message", "Download failed"))
    body = getattr(resp, "body", None)
    if not isinstance(body, (bytes, bytearray)):
        return None
    media = line.media or {}
    key = (media.get("key") or {}).get("k") if isinstance(media, dict) else None
    if key:
        from nio.crypto.attachments import decrypt_attachment

        body = decrypt_attachment(bytes(body), key, (media.get("hashes") or {}).get("sha256"), media.get("iv"))
    body = bytes(body)
    cached.write_bytes(body)
    _prune_media()
    return body


def _fit_image(body: bytes):
    from io import BytesIO

    from PIL import Image, ImageOps

    image = Image.open(BytesIO(body))
    image.draft("RGB", (640, 340))
    image = ImageOps.exif_transpose(image).convert("RGB")
    image.thumbnail((320, 170), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (320, 170), (0, 0, 0))
    canvas.paste(image, ((320 - image.width) // 2, (170 - image.height) // 2))
    return canvas


async def _show_image(client, store, room_id: str, event_id: str) -> None:
    del room_id
    source = _find_line(store, event_id)
    if source is None or not _line_mxc(source):
        with store.lock:
            store.data.toast_msg("No image on this message")
        return
    with store.lock:
        store.data.toast_msg("Loading image", 20)
    try:
        body = await _download_bytes(client, source)
    except Exception as exc:
        with store.lock:
            store.data.toast_msg(str(exc)[:70])
        return
    if not body:
        with store.lock:
            store.data.toast_msg("Empty download")
        return
    try:
        canvas = await asyncio.to_thread(_fit_image, body)
    except Exception:
        log.info("image decode failed", exc_info=True)
        with store.lock:
            store.data.toast_msg("Could not decode image")
        return
    with store.lock:
        store.data.image = canvas
        store.data.phase = "image"
        store.data.toast = ""


def _own_devices(client) -> dict:
    user = getattr(client, "user_id", "") or ""
    mine = getattr(client, "device_id", "") or ""
    found = {}
    for owner in (getattr(client, "device_store", None), getattr(getattr(client, "olm", None), "device_store", None)):
        if owner is None or not hasattr(owner, "active_user_devices"):
            continue
        try:
            found = owner.active_user_devices(user) or {}
        except Exception:
            log.debug("device list failed", exc_info=True)
            continue
        if found:
            break
    if not isinstance(found, dict):
        found = {getattr(dev, "device_id", ""): dev for dev in found}
    devices = {}
    for device_id, dev in found.items():
        if not device_id or device_id == mine or getattr(dev, "deleted", False):
            continue
        devices[str(device_id)] = dev
    return devices


async def _verify_self(client, store) -> None:
    devices = _own_devices(client)
    items = []
    for device_id, dev in devices.items():
        name = (getattr(dev, "display_name", None) or "").strip() or device_id
        trust = getattr(getattr(dev, "trust_state", None), "name", "")
        if trust == "verified":
            name = f"{name} · verified"
        items.append((name[:42], "verify_device\t" + device_id))
    items.append(("Another user", "verify_other"))
    with store.lock:
        if not devices:
            store.data.toast_msg("No other devices yet")
        store.data.modal = {"type": "menu", "title": "Verify", "i": 0, "items": items}


async def _verify_device(client, store, device_id: str) -> None:
    dev = _own_devices(client).get(device_id)
    if dev is None or not hasattr(client, "start_key_verification"):
        with store.lock:
            store.data.toast_msg("That device is not available")
        return
    try:
        resp = await client.start_key_verification(dev)
    except Exception as exc:
        with store.lock:
            store.data.toast_msg(str(exc)[:70])
        return
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Verify failed")[:70])
        return
    with store.lock:
        store.data.toast_msg("Verification requested")


async def _verify_user(client, store, verify, user: str) -> None:
    device = None
    olm = getattr(client, "device_store", None) or getattr(getattr(client, "olm", None), "device_store", None)
    if olm is not None and hasattr(olm, "active_user_devices"):
        try:
            devices = olm.active_user_devices(user) or {}
            if isinstance(devices, dict):
                device = next(iter(devices.values()), None)
            else:
                device = next(iter(devices), None)
        except Exception:
            log.debug("device lookup failed", exc_info=True)
    if device is None:
        with store.lock:
            store.data.toast_msg("No device for that user yet. Open a shared room first.")
        return
    if hasattr(client, "start_key_verification"):
        try:
            resp = await client.start_key_verification(device)
        except Exception as exc:
            with store.lock:
                store.data.toast_msg(str(exc)[:70])
            return
        if _is_error(resp):
            with store.lock:
                store.data.toast_msg(getattr(resp, "message", "Verify failed")[:70])
            return
        with store.lock:
            store.data.toast_msg("Verification requested")
        return
    with store.lock:
        store.data.toast_msg("Start verification from your other client")


async def _verify_accept(client, store, verify) -> None:
    del verify
    with store.lock:
        tx = store.data.verify_tx
    pending = _incoming.get(tx) if tx else None
    if pending and pending.get("accepted") and not pending.get("legacy"):
        with store.lock:
            store.data.toast_msg("Waiting for the other device")
        return
    if pending and not pending.get("legacy"):
        from nio import ToDeviceMessage

        message = ToDeviceMessage(
            "m.key.verification.ready",
            pending["sender"],
            pending["device"],
            {
                "from_device": client.device_id,
                "methods": ["m.sas.v1"],
                "transaction_id": tx,
            },
        )
        try:
            resp = await client.to_device(message)
        except Exception as exc:
            with store.lock:
                store.data.toast_msg(str(exc)[:70])
            return
        if _is_error(resp):
            with store.lock:
                store.data.toast_msg(getattr(resp, "message", "Accept failed")[:70])
            return
        pending["accepted"] = True
        log.info("sent verification ready %s", tx)
        with store.lock:
            store.data.toast_msg("Accepted. Waiting for the check.")
        return
    if not tx or not hasattr(client, "accept_key_verification"):
        with store.lock:
            store.data.toast_msg("Nothing to verify")
        return
    try:
        resp = await client.accept_key_verification(tx)
    except Exception as exc:
        with store.lock:
            store.data.toast_msg(str(exc)[:70])
        return
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Accept failed")[:70])
        return
    if pending:
        pending["accepted"] = True
        pending["start_ok"] = True
    log.info("accepted legacy verification %s", tx)
    await _flush_to_device(client)


async def _verify_done(client, store, verify, confirm: bool) -> None:
    del verify
    with store.lock:
        tx = store.data.verify_tx
    sas_map = getattr(client, "key_verifications", {}) or {}
    if not tx and sas_map:
        tx = next(reversed(list(sas_map)))
    pending = _incoming.get(tx) if tx else None
    if not confirm and pending and tx not in sas_map:
        from nio import ToDeviceMessage

        _incoming.pop(tx, None)
        try:
            await client.to_device(
                ToDeviceMessage(
                    "m.key.verification.cancel",
                    pending.get("sender") or "",
                    pending.get("device") or "",
                    {"transaction_id": tx, "code": "m.user", "reason": "Canceled by user"},
                )
            )
        except Exception:
            log.warning("verification cancel failed", exc_info=True)
        with store.lock:
            store.data.toast_msg("Verification cancelled")
        return
    if not tx:
        return
    method = "confirm_short_auth_string" if confirm else "cancel_key_verification"
    func = getattr(client, method, None)
    if func is None:
        return
    if confirm:
        resp = await func(tx)
    else:
        try:
            resp = await func(tx, reject=True)
        except TypeError:
            resp = await func(tx)
    if _is_error(resp):
        with store.lock:
            store.data.toast_msg(getattr(resp, "message", "Verification failed")[:70])
        return
    with store.lock:
        store.data.toast_msg("Waiting for the other device" if confirm else "Verification cancelled")
    if confirm:
        _finish_verified(client, store)
        await _flush_to_device(client)
