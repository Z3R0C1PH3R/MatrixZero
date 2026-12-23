import unittest

from matrixzero.crosssign import decode_recovery_key, encode_recovery_key
from matrixzero.status import bars_from_level, level_from_wireless
from matrixzero.keys import decode
from matrixzero.names import room_title
from matrixzero.parse import Line, apply_event, strip_reply_fallback


class ParseTests(unittest.TestCase):
    def test_reply_fallback(self):
        body = "> <@bob:matrix.org> hi\n\nthanks"
        self.assertEqual(strip_reply_fallback(body), "thanks")

    def test_edit_and_reaction(self):
        lines: list[Line] = []
        names = {"@ada:matrix.org": "Ada"}
        apply_event(
            lines,
            {
                "type": "m.room.message",
                "event_id": "$1",
                "sender": "@ada:matrix.org",
                "origin_server_ts": 10,
                "content": {"msgtype": "m.text", "body": "hello"},
            },
            "@me:matrix.org",
            names,
        )
        apply_event(
            lines,
            {
                "type": "m.room.message",
                "event_id": "$2",
                "sender": "@ada:matrix.org",
                "origin_server_ts": 20,
                "content": {
                    "msgtype": "m.text",
                    "body": "* hello there",
                    "m.new_content": {"msgtype": "m.text", "body": "hello there"},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$1"},
                },
            },
            "@me:matrix.org",
            names,
        )
        apply_event(
            lines,
            {
                "type": "m.reaction",
                "event_id": "$3",
                "sender": "@me:matrix.org",
                "origin_server_ts": 30,
                "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$1", "key": "👍"}},
            },
            "@me:matrix.org",
            names,
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].body, "hello there")
        self.assertTrue(lines[0].edited)
        self.assertEqual(lines[0].reactions["👍"], 1)

    def test_redaction(self):
        lines: list[Line] = []
        apply_event(
            lines,
            {
                "type": "m.room.message",
                "event_id": "$1",
                "sender": "@a:b",
                "origin_server_ts": 1,
                "content": {"msgtype": "m.text", "body": "secret"},
            },
            "",
            {},
        )
        apply_event(
            lines,
            {"type": "m.room.redaction", "event_id": "$2", "sender": "@a:b", "content": {"redacts": "$1"}},
            "",
            {},
        )
        self.assertEqual(lines[0].kind, "redacted")


class RecoveryTests(unittest.TestCase):
    def test_roundtrip(self):
        key = bytes(range(32))
        self.assertEqual(decode_recovery_key(encode_recovery_key(key)), key)


class NameTests(unittest.TestCase):
    def test_lists_every_person(self):
        title = room_title(
            None,
            None,
            {"@me:a": "Me", "@a:b": "Alexis", "@c:d": "Dragon", "@e:f": "Sam"},
            "@me:a",
            "!room:a",
        )
        self.assertEqual(title, "Alexis, Dragon, Sam")

    def test_keeps_a_real_room_name(self):
        self.assertEqual(room_title("Admin Room", None, {}, "@me:a", "!r"), "Admin Room")


class BackupTests(unittest.TestCase):
    def test_opens_a_backed_up_room_key(self):
        import hashlib
        import hmac
        import json
        import os

        from Crypto.Cipher import AES
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

        from matrixzero.crosssign import b64decode, b64encode, backup_public_key, decrypt_backup_session, hkdf_sha256

        private = os.urandom(32)
        public = X25519PublicKey.from_public_bytes(b64decode(backup_public_key(private)))
        ephemeral = X25519PrivateKey.generate()
        keys = hkdf_sha256(ephemeral.exchange(public), b"", 80)
        plain = json.dumps({"algorithm": "m.megolm.v1.aes-sha2", "session_key": "abc"}).encode()
        pad = 16 - len(plain) % 16
        ciphertext = AES.new(keys[:32], AES.MODE_CBC, keys[64:80]).encrypt(plain + bytes([pad]) * pad)
        raw_ephemeral = ephemeral.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        data = {
            "ephemeral": b64encode(raw_ephemeral),
            "ciphertext": b64encode(ciphertext),
            "mac": b64encode(hmac.new(keys[32:64], b"", hashlib.sha256).digest()[:8]),
        }
        self.assertEqual(decrypt_backup_session(private, data)["session_key"], "abc")
        data["mac"] = b64encode(b"\x00" * 8)
        with self.assertRaises(ValueError):
            decrypt_backup_session(private, data)


class MediaTests(unittest.TestCase):
    def test_encrypted_voice_message(self):
        lines: list[Line] = []
        apply_event(
            lines,
            {
                "type": "m.room.message",
                "event_id": "$v",
                "sender": "@a:b",
                "origin_server_ts": 1,
                "content": {
                    "msgtype": "m.audio",
                    "body": "voice.ogg",
                    "info": {"duration": 7300, "mimetype": "audio/ogg"},
                    "file": {"url": "mxc://b/x", "key": {"k": "k"}, "iv": "i", "hashes": {"sha256": "h"}},
                },
            },
            "",
            {},
        )
        self.assertEqual(lines[0].body, "<audio 0:07> voice.ogg")
        self.assertEqual(lines[0].mxc, "mxc://b/x")
        self.assertEqual(lines[0].media["url"], "mxc://b/x")

    def test_media_names(self):
        lines: list[Line] = []
        for event_id, content in (
            ("$i", {"msgtype": "m.image", "body": "cat.jpg", "url": "mxc://b/i"}),
            ("$f", {"msgtype": "m.file", "body": "see this", "filename": "report.pdf", "url": "mxc://b/f"}),
            ("$v", {"msgtype": "m.video", "body": "clip.mp4", "url": "mxc://b/v"}),
            ("$n", {"msgtype": "m.image", "body": "", "url": "mxc://b/n"}),
        ):
            apply_event(
                lines,
                {"type": "m.room.message", "event_id": event_id, "sender": "@a:b", "origin_server_ts": 1, "content": content},
                "",
                {},
            )
        self.assertEqual([line.body for line in lines], ["<image> cat.jpg", "<file> report.pdf", "<video> clip.mp4", "<image>"])

    def test_mjpeg_frames(self):
        from matrixzero.engine import _jpeg_frames

        buf = bytearray(b"junk\xff\xd8one\xff\xd9\xff\xd8two\xff\xd9\xff\xd8par")
        self.assertEqual(list(_jpeg_frames(buf)), [b"\xff\xd8one\xff\xd9", b"\xff\xd8two\xff\xd9"])
        self.assertEqual(bytes(buf), b"\xff\xd8par")

    def test_meter_and_live_waveform(self):
        from matrixzero.engine import meter_level, waveform_from

        self.assertEqual(meter_level(10), 0.0)
        self.assertGreater(meter_level(2000), 0.5)
        self.assertEqual(meter_level(1e9), 1.0)
        wave = waveform_from([float(i) for i in range(1, 301)])
        self.assertLessEqual(len(wave), 60)
        self.assertEqual(max(wave), 1024)
        self.assertEqual(waveform_from([]), [])

    def test_voice_waveform(self):
        import os
        import struct
        import tempfile
        import wave
        from pathlib import Path

        from matrixzero.engine import _wav_meta

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v.wav"
            with wave.open(str(path), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(b"".join(struct.pack("<h", (i % 200) * 100) for i in range(32000)))
            duration, waveform = _wav_meta(path)
            os.remove(path)
        self.assertEqual(duration, 2000)
        self.assertEqual(len(waveform), 60)
        self.assertEqual(max(waveform), 1024)


class EmojiTests(unittest.TestCase):
    def test_splits_names_and_clusters(self):
        from matrixzero.screen import split_emoji

        self.assertEqual(split_emoji("alexis 💕"), [(False, "alexis "), (True, "💕")])
        self.assertEqual(split_emoji("ok"), [(False, "ok")])
        self.assertEqual(split_emoji("❤️x"), [(True, "❤️"), (False, "x")])
        self.assertEqual(split_emoji("👩‍💻!"), [(True, "👩‍💻"), (False, "!")])
        self.assertEqual(split_emoji("🇮🇳"), [(True, "🇮🇳")])


class StatusTests(unittest.TestCase):
    def test_signal_bars(self):
        sample = "wlan0: 0000   70.  -40.  -256        0\n"
        self.assertEqual(level_from_wireless(sample), -40)
        self.assertEqual(bars_from_level(-40), 4)
        self.assertEqual(bars_from_level(-70), 2)
        self.assertEqual(bars_from_level(-90), 0)
        self.assertEqual(bars_from_level(80), 4)


class KeyTests(unittest.TestCase):
    def test_cardputer_symbol_layer(self):
        self.assertEqual(decode(26, False, False, True, False), ("char", "!"))
        self.assertEqual(decode(90, False, False, True, False), ("char", ","))
        self.assertEqual(decode(92, False, False, True, False), ("char", "/"))

    def test_nav_letters_only_when_asked(self):
        self.assertEqual(decode(33, False, False, True, True), "up")  # f
        self.assertEqual(decode(45, False, False, True, True), "down")  # x
        self.assertEqual(decode(33, False, False, True, False), ("char", "f"))

    def test_action_keys_outside_text(self):
        self.assertEqual(decode(5, False, False, True, True), "act4")
        self.assertEqual(decode(5, False, False, True, False), ("char", "4"))
        self.assertEqual(decode(30, True, False, True, False), ("char", "A"))

    def test_usb_punctuation(self):
        self.assertEqual(decode(51, False, False, False, False), ("char", ","))
        self.assertEqual(decode(2, True, False, False, False), ("char", "!"))


class KeyboardTests(unittest.TestCase):
    def test_keyboard_plugged_in_again_is_read(self):
        import os
        from unittest import mock

        from matrixzero.keys import Keyboard

        null = os.open("/dev/null", os.O_RDONLY)
        self.addCleanup(os.close, null)
        with (
            mock.patch("matrixzero.keys.os.path.isdir", return_value=True),
            mock.patch("matrixzero.keys.os.listdir", return_value=["event99"]),
            mock.patch("matrixzero.keys.os.open", side_effect=lambda *_: os.dup(null)),
        ):
            keyboard = Keyboard("/nonexistent")
            self.addCleanup(keyboard.close)
            self.assertEqual(len(keyboard._fds), 1)
            keyboard._scan()
            self.assertEqual(len(keyboard._fds), 1)
            keyboard._drop(keyboard._fds[0][0])
            self.assertEqual(keyboard._fds, [])
            keyboard._scan()
            self.assertEqual(len(keyboard._fds), 1)


if __name__ == "__main__":
    unittest.main()
