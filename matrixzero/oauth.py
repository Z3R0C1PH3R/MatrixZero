"""Sign in by approving a short code on another device.

This is the OAuth 2.0 device authorization grant (RFC 8628) as the Matrix spec
uses it. Access tokens from it expire, so keep_fresh() renews them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import string
import time
from urllib.parse import urlsplit

from . import __version__

log = logging.getLogger("matrixzero")

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
CLIENT = {
    "client_name": "MatrixZero",
    "client_uri": "https://github.com/Z3R0C1PH3R/MatrixZero",
    "application_type": "native",
    "token_endpoint_auth_method": "none",
    "grant_types": [DEVICE_GRANT, "refresh_token"],
    "response_types": [],
}
METADATA = (
    ("/_matrix/client/v1/auth_metadata", "urn:matrix:client:"),
    ("/_matrix/client/unstable/org.matrix.msc2965/auth_metadata", "urn:matrix:org.matrix.msc2967.client:"),
)


class OAuthError(Exception):
    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class SessionEnded(OAuthError):
    """The server no longer accepts this session."""


def new_device_id() -> str:
    return "".join(secrets.choice(string.ascii_uppercase) for _ in range(10))


def _http():
    import aiohttp

    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20),
        headers={"User-Agent": f"MatrixZero/{__version__} (Cardputer Zero)"},
    )


async def _read(response) -> dict:
    try:
        data = await response.json(content_type=None)
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


async def _post(http, url: str, **request) -> dict:
    async with http.post(url, allow_redirects=False, **request) as response:
        data = await _read(response)
        if response.status in (200, 201):
            return data
        code = str(data.get("error") or "")
        if not code and response.status >= 500:
            code = "server_error"
        raise OAuthError(str(data.get("error_description") or code or f"Server error {response.status}"), code)


async def discover(http, homeserver: str) -> dict:
    """The server's OAuth endpoints, or an OAuthError if it cannot do this."""
    for path, scope in METADATA:
        async with http.get(homeserver + path) as response:
            data = await _read(response) if response.status == 200 else {}
        if data:
            break
    grants = data.get("grant_types_supported") or []
    needed = ("device_authorization_endpoint", "token_endpoint", "registration_endpoint")
    if DEVICE_GRANT not in grants or not all(isinstance(data.get(name), str) for name in needed):
        raise OAuthError("This server can't do that. Use a password.")
    for name in needed:
        # Plain http is only for a test server that is itself on plain http.
        if urlsplit(data[name]).scheme != "https" and not homeserver.startswith("http://"):
            raise OAuthError("The server's sign-in address is not secure")
    data["scope_prefix"] = scope
    return data


async def register(http, meta: dict) -> str:
    client_id = (await _post(http, meta["registration_endpoint"], json=CLIENT)).get("client_id")
    if not client_id:
        raise OAuthError("The server did not register this app")
    return str(client_id)


async def start(http, meta: dict, client_id: str, device_id: str) -> dict:
    prefix = meta["scope_prefix"]
    data = await _post(
        http,
        meta["device_authorization_endpoint"],
        data={"client_id": client_id, "scope": f"{prefix}api:* {prefix}device:{device_id}"},
    )
    if not all(data.get(name) for name in ("device_code", "user_code", "verification_uri")):
        raise OAuthError("The server did not send a code")
    return data


async def wait(http, meta: dict, client_id: str, code: dict) -> dict:
    """Poll until the code is approved, refused or too old."""
    import aiohttp

    interval = max(1.0, float(code.get("interval") or 5))
    deadline = time.monotonic() + float(code.get("expires_in") or 1200)
    form = {"grant_type": DEVICE_GRANT, "device_code": code["device_code"], "client_id": client_id}
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        try:
            token = await _post(http, meta["token_endpoint"], data=form)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            log.info("no answer while waiting for approval")
            continue
        except OAuthError as exc:
            if exc.code == "slow_down":
                interval += 5
            elif exc.code == "access_denied":
                raise OAuthError("Refused on the other device", exc.code) from None
            elif exc.code == "expired_token":
                break
            elif exc.code not in ("authorization_pending", "server_error"):
                raise
            continue
        if not token.get("access_token"):
            raise OAuthError("The server did not send a token")
        return token
    raise OAuthError("The code expired. Try again.", "expired_token")


def session_from(meta: dict, client_id: str, token: dict) -> dict:
    """What has to be saved to renew this session later."""
    auth = {
        "client_id": client_id,
        "token_endpoint": meta["token_endpoint"],
        "revocation_endpoint": meta.get("revocation_endpoint") or "",
    }
    _take_token(auth, token)
    return auth


def _take_token(auth: dict, token: dict) -> None:
    if token.get("refresh_token"):
        auth["refresh_token"] = token["refresh_token"]
    life = float(token.get("expires_in") or 0)
    # Renew a little early, so a request does not meet an expired token.
    auth["renew_at"] = time.time() + life - min(60.0, life / 5) if life else 0


async def revoke(auth: dict, access_token: str) -> None:
    url = auth.get("revocation_endpoint")
    if not url:
        return
    async with _http() as http:
        await _post(http, url, data={"token": access_token, "client_id": auth["client_id"]})


def keep_fresh(client, auth: dict, save, ended) -> None:
    """Renew the access token of a nio client before and after it expires.

    save() stores the session and runs before a new token is used: the server
    drops the old refresh token as soon as it sees the new access token.
    ended() runs once if the server has closed the session.
    """
    import aiohttp

    send = client.send
    lock = asyncio.Lock()
    client._mz_oauth = auth
    client._mz_renewal = None

    async def renew(used: str) -> None:
        async with lock:
            if client.access_token != used:
                return
            if auth.get("ended") or not auth.get("refresh_token"):
                await end()
            form = {
                "grant_type": "refresh_token",
                "refresh_token": auth["refresh_token"],
                "client_id": auth["client_id"],
            }
            try:
                async with _http() as http:
                    token = await _post(http, auth["token_endpoint"], data=form)
            except OAuthError as exc:
                if exc.code in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    log.warning("the server ended the session: %s", exc.code)
                    await end()
                raise
            if not token.get("access_token"):
                raise OAuthError("The server did not send a token")
            _take_token(auth, token)
            client.access_token = token["access_token"]
            save()
            log.info("access token renewed")

    async def end() -> None:
        if not auth.get("ended"):
            auth["ended"] = True
            ended()
        raise SessionEnded("Signed out by the server. Sign in again.")

    async def renew_safely(used: str) -> None:
        # Quitting in the middle must not lose the new token.
        client._mz_renewal = asyncio.ensure_future(renew(used))
        await asyncio.shield(client._mz_renewal)

    async def fresh_send(method, path, data=None, headers=None, trace_context=None, timeout=None):
        if auth.get("ended"):
            raise SessionEnded("Signed out by the server. Sign in again.")
        if auth.get("renew_at") and time.time() >= auth["renew_at"]:
            try:
                await renew_safely(client.access_token)
            except SessionEnded:
                raise
            except (OAuthError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                # The old token may still work for a moment.
                log.info("could not renew the access token yet: %s", exc)
        for last in (False, True):
            used = client.access_token
            response = await send(
                method, path, data, {**(headers or {}), "Authorization": f"Bearer {used}"}, trace_context, timeout
            )
            repeatable = data is None or isinstance(data, (str, bytes))
            if last or response.status != 401 or not repeatable:
                return response
            try:
                error = json.loads(await response.read())
            except ValueError:
                return response
            if not isinstance(error, dict) or error.get("errcode") != "M_UNKNOWN_TOKEN":
                return response
            await renew_safely(used)

    client.send = fresh_send


async def settle(client) -> None:
    """Let a renewal that is under way finish before the app closes."""
    renewal = getattr(client, "_mz_renewal", None)
    if renewal is not None and not renewal.done():
        await asyncio.wait([renewal], timeout=5)
