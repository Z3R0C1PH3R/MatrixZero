"""Emoji verification against a client that follows the spec.

nio agrees with itself even when it is wrong, so the other side here is written
from the spec with vodozemac and hashlib, without nio's Sas.
"""
import base64
import hashlib
import json
import tempfile
import types
import unittest

try:
    import vodozemac
    from nio import AsyncClient, AsyncClientConfig, ToDeviceEvent
    from nio.crypto import OlmDevice
except ImportError:
    raise unittest.SkipTest("needs matrix-nio 0.26 with vodozemac")

from matrixzero import engine
from matrixzero.sas import MAC_OLD, MAC_V2, fix_nio_sas, sas_commitment
from matrixzero.state import Store

USER = "@me:example.org"
MINE = "CARDPUTER"
THEIRS = "ELEMENT"


def commitment(pubkey, content):
    text = json.dumps(content, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return base64.b64encode(hashlib.sha256((pubkey + text).encode()).digest()).decode().rstrip("=")


class Peer:
    """The other client."""

    def __init__(self, macs=(MAC_V2, MAC_OLD)):
        account = vodozemac.Account()
        self.fingerprint = account.ed25519_key.to_base64()
        self.device = OlmDevice(
            USER, THEIRS, {"ed25519": self.fingerprint, "curve25519": account.curve25519_key.to_base64()}
        )
        self.macs = list(macs)
        self.sas = vodozemac.Sas()
        self.pubkey = self.sas.public_key.to_base64()
        self.tx = "tx1"

    def start(self):
        self.start_content = {
            "from_device": THEIRS,
            "transaction_id": self.tx,
            "method": "m.sas.v1",
            "key_agreement_protocols": ["curve25519-hkdf-sha256", "curve25519"],
            "hashes": ["sha256"],
            "message_authentication_codes": self.macs,
            "short_authentication_string": ["emoji", "decimal"],
        }
        return self.start_content

    def accept(self, start):
        self.start_content, self.tx = start, start["transaction_id"]
        self.mac = next(name for name in self.macs if name in start["message_authentication_codes"])
        return {
            "transaction_id": self.tx,
            "method": "m.sas.v1",
            "key_agreement_protocol": "curve25519-hkdf-sha256",
            "hash": "sha256",
            "message_authentication_code": self.mac,
            "short_authentication_string": ["emoji"],
            "commitment": commitment(self.pubkey, start),
        }

    def key(self):
        return {"transaction_id": self.tx, "key": self.pubkey}

    def agree(self, their_key, we_started):
        self.established = self.sas.diffie_hellman(vodozemac.Curve25519PublicKey.from_base64(their_key))
        me = f"{USER}|{THEIRS}|{self.pubkey}"
        them = f"{USER}|{MINE}|{their_key}"
        first, second = (me, them) if we_started else (them, me)
        info = f"MATRIX_KEY_VERIFICATION_SAS|{first}|{second}|{self.tx}"
        return list(self.established.bytes(info).emoji_indices)

    def _calculate(self, value, info):
        if self.mac == MAC_V2:
            return self.established.calculate_mac(value, info)
        return self.established.calculate_mac_invalid_base64(value, info)

    def mac_content(self):
        info = f"MATRIX_KEY_VERIFICATION_MAC{USER}{THEIRS}{USER}{MINE}{self.tx}"
        name = f"ed25519:{THEIRS}"
        return {
            "transaction_id": self.tx,
            "mac": {name: self._calculate(self.fingerprint, info + name)},
            "keys": self._calculate(name, info + "KEY_IDS"),
        }

    def mac_is_good(self, content, fingerprint):
        info = f"MATRIX_KEY_VERIFICATION_MAC{USER}{MINE}{USER}{THEIRS}{self.tx}"
        name = f"ed25519:{MINE}"
        return (
            content["keys"] == self._calculate(name, info + "KEY_IDS")
            and content["mac"] == {name: self._calculate(fingerprint, info + name)}
        )


class PlainVerificationTests(unittest.IsolatedAsyncioTestCase):
    """Verification messages outside Olm, which go through nio itself."""

    async def asyncSetUp(self):
        fix_nio_sas()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.client = AsyncClient(
            "https://example.org", USER, MINE, folder.name, AsyncClientConfig(encryption_enabled=True)
        )
        self.client.restore_login(USER, MINE, "token")
        self.addAsyncCleanup(self.client.close)
        self.store = Store()
        self.sent = []

        async def to_device(message, tx_id=None):
            self.sent.append((message.type.removeprefix("m.key.verification."), message.content))
            return types.SimpleNamespace()

        self.client.to_device = to_device
        engine._incoming.clear()
        engine._olm_verify.clear()
        engine._attach_verify(self.client, self.store)

    def use(self, peer):
        self.peer = peer
        self.client.olm.device_store.add(peer.device)

    async def receive(self, kind, content):
        event = ToDeviceEvent.parse_event(
            {"sender": USER, "type": "m.key.verification." + kind, "content": content}
        )
        self.client.olm.handle_to_device_event(event)
        for callback in self.client.to_device_callbacks:
            if callback.filter is None or isinstance(event, callback.filter):
                callback.func(event)
        await engine._advance_verification(self.client, self.store)

    def take(self, kind):
        self.assertTrue(self.sent, f"nothing sent, expected {kind}")
        name, content = self.sent.pop(0)
        self.assertEqual(name, kind, content)
        return content

    async def they_start(self):
        """Request, ready, start, accept and keys. Returns the emoji they show."""
        peer = self.peer
        await self.receive(
            "request",
            {"from_device": THEIRS, "methods": ["m.sas.v1"], "transaction_id": peer.tx, "timestamp": 1},
        )
        await engine._verify_accept(self.client, self.store, {})
        self.take("ready")
        start = peer.start()
        await self.receive("start", start)
        accept = self.take("accept")
        peer.mac = accept["message_authentication_code"]
        self.assertIn(peer.mac, peer.macs)
        await self.receive("key", peer.key())
        their_key = self.take("key")["key"]
        self.assertEqual(accept["commitment"], commitment(their_key, start))
        return peer.agree(their_key, we_started=True)

    def shown(self):
        return engine._emoji_lines(self.client.key_verifications[self.peer.tx])

    async def finish(self, we_confirm_first):
        fingerprint = self.client.olm.account.identity_keys["ed25519"]
        if we_confirm_first:
            await engine._verify_done(self.client, self.store, {}, True)
            mac = self.take("mac")
            self.assertEqual(self.sent, [])
            await self.receive("mac", self.peer.mac_content())
        else:
            await self.receive("mac", self.peer.mac_content())
            self.assertEqual(self.sent, [])
            await engine._verify_done(self.client, self.store, {}, True)
            mac = self.take("mac")
        self.assertTrue(self.peer.mac_is_good(mac, fingerprint))
        self.take("done")
        self.assertEqual(self.sent, [])
        self.assertTrue(self.client.olm.is_device_verified(self.peer.device))
        # Later syncs must not repeat it.
        await engine._advance_verification(self.client, self.store)
        self.assertEqual(self.sent, [])

    def expected(self, indices):
        from nio.crypto.sas import Sas

        return [Sas.emoji[index][0] for index in indices]

    async def test_they_start(self):
        for macs in ([MAC_V2, MAC_OLD], [MAC_V2], [MAC_OLD]):
            for we_confirm_first in (True, False):
                with self.subTest(macs=macs, we_confirm_first=we_confirm_first):
                    await self.asyncSetUp()
                    self.use(Peer(macs))
                    indices = await self.they_start()
                    self.assertEqual(self.peer.mac, macs[0])
                    self.assertEqual(self.shown(), self.expected(indices))
                    await self.finish(we_confirm_first)

    async def test_they_start_before_we_know_them(self):
        self.peer = Peer()
        queries = []

        async def keys_query():
            queries.append(set(self.client.users_for_key_query))
            self.client.olm.users_for_key_query.clear()
            self.client.olm.device_store.add(self.peer.device)
            return types.SimpleNamespace()

        self.client.keys_query = keys_query
        indices = await self.they_start()
        self.assertEqual(queries, [{USER}])
        self.assertEqual(self.shown(), self.expected(indices))
        await self.finish(True)

    async def test_we_start(self):
        for macs in ([MAC_V2, MAC_OLD], [MAC_OLD]):
            with self.subTest(macs=macs):
                await self.asyncSetUp()
                self.use(Peer(macs))
                await self.client.start_key_verification(self.peer.device)
                start = self.take("start")
                await self.receive("accept", self.peer.accept(start))
                their_key = self.take("key")["key"]
                await self.receive("key", self.peer.key())
                self.assertEqual(self.shown(), self.expected(self.peer.agree(their_key, we_started=False)))
                with self.store.lock:
                    self.store.data.verify_tx = self.peer.tx
                await self.finish(True)

    async def test_wrong_commitment_is_refused(self):
        self.use(Peer())
        await self.client.start_key_verification(self.peer.device)
        accept = self.peer.accept(self.take("start"))
        accept["commitment"] = commitment("another key", self.peer.start_content)
        await self.receive("accept", accept)
        self.take("key")
        await self.receive("key", self.peer.key())
        self.assertEqual(self.take("cancel")["code"], "m.mismatched_commitment")

    async def test_wrong_mac_is_refused(self):
        self.use(Peer())
        await self.they_start()
        await engine._verify_done(self.client, self.store, {}, True)
        self.take("mac")
        content = self.peer.mac_content()
        content["mac"] = {f"ed25519:{THEIRS}": "AAAA"}
        await self.receive("mac", content)
        self.assertEqual(self.take("cancel")["code"], "m.key_mismatch")
        self.assertFalse(self.client.olm.is_device_verified(self.peer.device))


class EncryptedVerificationTests(PlainVerificationTests):
    """The same inside Olm, as FluffyChat sends it, which the engine handles."""

    async def receive(self, kind, content):
        engine._olm_verify.append(
            (USER, {"sender": USER, "type": "m.key.verification." + kind, "content": content})
        )
        await engine._advance_verification(self.client, self.store)

    # Encrypted answers to our own start are not handled by the engine.
    test_we_start = None
    test_wrong_commitment_is_refused = None


class OwnDevicesTests(unittest.TestCase):
    def test_queried_once_then_on_change(self):
        olm = types.SimpleNamespace(users_for_key_query=set())
        client = types.SimpleNamespace(olm=olm, user_id=USER)

        def queried(*changed):
            olm.users_for_key_query.clear()
            resp = types.SimpleNamespace(device_list=types.SimpleNamespace(changed=list(changed)))
            engine._track_own_devices(client, resp)
            return olm.users_for_key_query == {USER}

        self.assertTrue(queried())
        self.assertFalse(queried())
        self.assertFalse(queried("@other:example.org"))
        self.assertTrue(queried(USER))


class CommitmentTests(unittest.TestCase):
    def test_known_value(self):
        content = {"transaction_id": "1", "method": "m.sas.v1"}
        self.assertEqual(sas_commitment("abc", content), commitment("abc", content))
        self.assertEqual(len(sas_commitment("abc", content)), 43)


if __name__ == "__main__":
    unittest.main()
