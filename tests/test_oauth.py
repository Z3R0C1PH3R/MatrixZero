"""Signing in with another device, against a small stand-in for the server."""
import asyncio
import json
import os
import queue
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import vodozemac  # noqa: F401
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from nio import AsyncClient
except ImportError:
    raise unittest.SkipTest("needs matrix-nio 0.26 with vodozemac")

from matrixzero import engine, oauth
from matrixzero.state import State, Store
from matrixzero.ui import on_key

USER = "@me:example.org"


class Server:
    """Homeserver and auth server in one. Refresh tokens work once."""

    def __init__(self):
        self.polls = []  # errors to answer with before approving
        self.life = 300
        self.access = self.refresh = None
        self.count = 0
        self.registered = []
        self.scope = ""
        self.revoked = []
        self.refreshes = 0
        self.refresh_error = None
        self.requests = []
        self.offer = True
        self.names = {}
        app = web.Application()
        app.add_routes([
            web.get("/_matrix/client/v1/auth_metadata", self.metadata),
            web.post("/register", self.register),
            web.post("/device", self.device),
            web.post("/token", self.token),
            web.post("/revoke", self.revoke),
            web.get("/_matrix/client/v3/account/whoami", self.whoami),
            web.put("/_matrix/client/v3/devices/{id}", self.name_device),
            web.get("/_matrix/client/v3/login", self.flows),
            web.post("/_matrix/client/v3/login", self.password),
            web.route("*", "/_matrix/client/v3/echo", self.echo),
        ])
        self.http = TestServer(app)

    async def start(self):
        await self.http.start_server()
        self.url = str(self.http.make_url("")).rstrip("/")

    def issue(self):
        self.count += 1
        self.access, self.refresh = f"access{self.count}", f"refresh{self.count}"
        return web.json_response(
            {"access_token": self.access, "refresh_token": self.refresh, "expires_in": self.life, "token_type": "Bearer"}
        )

    async def metadata(self, request):
        if not self.offer:
            return web.json_response({"errcode": "M_UNRECOGNIZED"}, status=404)
        return web.json_response({
            "issuer": self.url,
            "device_authorization_endpoint": self.url + "/device",
            "token_endpoint": self.url + "/token",
            "registration_endpoint": self.url + "/register",
            "revocation_endpoint": self.url + "/revoke",
            "grant_types_supported": ["authorization_code", "refresh_token", oauth.DEVICE_GRANT],
        })

    async def register(self, request):
        self.registered.append(await request.json())
        return web.json_response({"client_id": "app"}, status=201)

    async def device(self, request):
        self.scope = (await request.post())["scope"]
        return web.json_response({
            "device_code": "long-secret", "user_code": "ABC123", "verification_uri": self.url + "/link",
            "verification_uri_complete": self.url + "/link?code=ABC123", "expires_in": 1200, "interval": 5,
        })

    async def token(self, request):
        form = await request.post()
        if form["grant_type"] == "refresh_token":
            self.refreshes += 1
            if self.refresh_error:
                return web.json_response({"error": self.refresh_error[0]}, status=self.refresh_error[1])
            if form["refresh_token"] != self.refresh:
                return web.json_response({"error": "invalid_grant"}, status=400)
            return self.issue()
        assert form["device_code"] == "long-secret" and form["client_id"] == "app"
        if self.polls:
            return web.json_response({"error": self.polls.pop(0)}, status=400)
        return self.issue()

    async def revoke(self, request):
        self.revoked.append((await request.post())["token"])
        return web.Response()

    def allowed(self, request):
        return request.headers.get("Authorization") == f"Bearer {self.access}"

    async def whoami(self, request):
        return web.json_response({"user_id": USER} if self.allowed(request) else {}, status=200)

    async def name_device(self, request):
        self.names[request.match_info["id"]] = (await request.json())["display_name"]
        return web.json_response({})

    async def flows(self, request):
        return web.json_response({"flows": [{"type": "m.login.sso"}]})

    async def password(self, request):
        return web.json_response({"errcode": "M_UNRECOGNIZED", "error": "Unknown login type"}, status=400)

    async def echo(self, request):
        self.requests.append(request.headers.get("Authorization"))
        if not self.allowed(request):
            return web.json_response({"errcode": "M_UNKNOWN_TOKEN", "error": "expired"}, status=401)
        return web.json_response({"body": await request.text()})


class OAuthCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Server()
        await self.server.start()
        self.addAsyncCleanup(self.server.http.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        env = mock.patch.dict(os.environ, {"XDG_DATA_HOME": folder.name})
        env.start()
        self.addCleanup(env.stop)
        self.slept = []
        sleep = asyncio.sleep

        async def quick(seconds, *rest):
            self.slept.append(seconds)
            await sleep(0)

        clock = mock.patch.object(oauth.asyncio, "sleep", quick)
        clock.start()
        self.addCleanup(clock.stop)


class SignInTests(OAuthCase):
    async def sign_in(self):
        self.store = Store()
        self.store.data.phase = "login"
        self.store.data.login_code = {}
        self.commands = queue.Queue()
        self.path = self.folder / "session.json"
        await engine._login_code({"homeserver": self.server.url}, self.store, self.path, self.commands)
        return self.store.data

    async def test_approved(self):
        self.server.polls = ["authorization_pending", "slow_down", "authorization_pending"]
        data = await self.sign_in()
        name, payload = self.commands.get_nowait()
        client = payload["client"]
        self.addAsyncCleanup(client.close)
        self.assertEqual(name, "login_code_done")
        self.assertEqual((data.phase, data.me, data.login_code, data.busy), ("rooms", USER, None, False))
        self.assertEqual([s for s in self.slept if s >= 5], [5.0, 5.0, 10.0, 10.0])
        self.assertEqual(
            self.server.scope, f"urn:matrix:client:api:* urn:matrix:client:device:{client.device_id}"
        )
        self.assertGreaterEqual(len(client.device_id), 10)
        self.assertNotIn("client_secret", self.server.registered[0])
        self.assertEqual(self.server.names, {client.device_id: "MatrixZero"})
        saved = json.loads(self.path.read_text())
        self.assertEqual(saved["access_token"], "access1")
        self.assertEqual(saved["oauth"]["refresh_token"], "refresh1")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    async def test_failures_go_back_to_the_form(self):
        for error, words in (("access_denied", "Refused"), ("expired_token", "expired")):
            with self.subTest(error):
                self.server.polls = ["authorization_pending", error]
                data = await self.sign_in()
                self.assertIn(words, data.status)
                self.assertEqual((data.phase, data.login_code, data.busy), ("login", None, False))
                self.assertFalse(self.path.exists())
                self.assertTrue(self.commands.empty())

    async def test_server_without_it(self):
        self.server.offer = False
        data = await self.sign_in()
        self.assertIn("password", data.status)
        self.assertEqual(self.server.registered, [])

    async def test_cancelled_as_it_is_approved(self):
        whoami = engine._whoami

        async def cancelled(*args):
            self.store.data.login_code = None
            return await whoami(*args)

        with mock.patch.object(engine, "_whoami", cancelled), self.assertRaises(asyncio.CancelledError):
            await self.sign_in()
        self.assertEqual(self.server.revoked, ["access1"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.store.data.phase, "login")

    async def test_password_refused_everywhere_points_to_it(self):
        store = Store()
        result = await engine._login(
            {"homeserver": self.server.url, "user": "me", "password": "x"}, store, self.folder / "session.json"
        )
        self.assertIsNone(result)
        self.assertEqual(store.data.field_i, 3)


class RenewalTests(OAuthCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.server.issue()
        self.auth = {
            "client_id": "app", "token_endpoint": self.server.url + "/token",
            "revocation_endpoint": self.server.url + "/revoke", "refresh_token": "refresh1",
            "renew_at": time.time() + 240,
        }
        self.saved, self.ended = [], []
        self.client = AsyncClient(self.server.url, USER)
        self.client.access_token = "access1"
        self.addAsyncCleanup(self.client.close)
        oauth.keep_fresh(
            self.client, self.auth,
            lambda: self.saved.append((self.client.access_token, self.auth["refresh_token"], len(self.server.requests))),
            lambda: self.ended.append(True),
        )

    async def ask(self, body=None):
        return await engine._matrix_json(self.client, "POST", "/_matrix/client/v3/echo", body)

    async def test_fresh_token_is_left_alone(self):
        self.assertEqual((await self.ask({"a": 1})), (200, {"body": '{"a": 1}'}))
        self.assertEqual(self.server.refreshes, 0)

    async def test_renewed_early_and_saved_before_use(self):
        self.auth["renew_at"] = time.time() - 1
        self.assertEqual((await self.ask())[0], 200)
        self.assertEqual(self.saved, [("access2", "refresh2", 0)])
        self.assertEqual(self.server.requests, ["Bearer access2"])
        self.assertGreater(self.auth["renew_at"], time.time() + 200)

    async def test_renewed_when_the_clock_was_wrong(self):
        self.server.access = "gone"
        self.assertEqual(await self.ask({"a": 1}), (200, {"body": '{"a": 1}'}))
        self.assertEqual(self.server.requests, ["Bearer access1", "Bearer access2"])

    async def test_many_requests_renew_once(self):
        self.server.access = "gone"
        answers = await asyncio.gather(*(self.ask() for _ in range(8)))
        self.assertEqual({status for status, _ in answers}, {200})
        self.assertEqual(self.server.refreshes, 1)

    async def test_trouble_does_not_sign_out(self):
        self.server.refresh_error = ("server_error", 503)
        self.auth["renew_at"] = time.time() - 1
        self.assertEqual((await self.ask())[0], 200)
        self.assertEqual((self.ended, self.saved), ([], []))
        self.server.access = "gone"
        with self.assertRaises(oauth.OAuthError):
            await self.ask()
        self.assertEqual(self.ended, [])
        self.server.refresh_error = None
        self.assertEqual((await self.ask())[0], 200)

    async def test_closed_session_signs_out_once(self):
        self.server.access = "gone"
        self.server.refresh = "gone"
        for _ in range(2):
            with self.assertRaises(oauth.SessionEnded):
                await self.ask()
        self.assertEqual(self.ended, [True])
        self.assertEqual(self.server.refreshes, 1)

    async def test_logout_during_a_sync(self):
        store = Store()
        path = self.folder / "session.json"
        path.write_text("{}")
        result = await engine._handle("logout", {}, self.client, store, path, {}, {}, {}, None)
        self.assertIsNone(result)
        self.assertEqual(self.server.revoked, ["access1"])
        with self.assertRaises(oauth.SessionEnded):
            await self.ask()
        self.assertEqual((self.ended, self.server.refreshes), ([], 0))
        self.assertEqual((store.data.phase, store.data.status, path.exists()), ("login", "Signed out", False))

    async def test_quitting_does_not_lose_the_new_token(self):
        self.auth["renew_at"] = time.time() - 1
        task = asyncio.ensure_future(self.ask())
        while self.client._mz_renewal is None:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await oauth.settle(self.client)
        self.assertEqual(self.saved, [("access2", "refresh2", 0)])


class FormTests(unittest.TestCase):
    def test_keys(self):
        st, commands = State(phase="login"), queue.Queue()
        on_key(st, "up", commands)
        self.assertEqual(st.field_i, 3)
        on_key(st, ("char", "x"), commands)
        self.assertEqual(st.fields, ["matrix.org", "", ""])
        on_key(st, "enter", commands)
        self.assertEqual(commands.get_nowait()[0], "login_code")
        self.assertEqual(st.login_code, {})
        on_key(st, "esc", commands)
        self.assertEqual(commands.get_nowait()[0], "login_code_cancel")
        self.assertEqual((st.login_code, st.busy), (None, False))


if __name__ == "__main__":
    unittest.main()
