"""Cross-sign this device so other Matrix apps will share room keys with it."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import operator

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def b64decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.b64decode(text + pad)


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def b58decode(text: str) -> bytes:
    number = 0
    for char in text:
        number = number * 58 + _B58.index(char)
    size = (number.bit_length() + 7) // 8
    raw = number.to_bytes(size, "big") if number else b""
    pad = 0
    for char in text:
        if char != "1":
            break
        pad += 1
    return b"\x00" * pad + raw


def b58encode(data: bytes) -> str:
    number = int.from_bytes(data, "big")
    chars = []
    while number:
        number, rem = divmod(number, 58)
        chars.append(_B58[rem])
    pad = 0
    for byte in data:
        if byte != 0:
            break
        pad += 1
    return "1" * pad + "".join(reversed(chars or ["1"]))


def encode_recovery_key(key: bytes) -> str:
    if len(key) != 32:
        raise ValueError("recovery key must be 32 bytes")
    body = bytes((0x8B, 0x01)) + key
    parity = functools.reduce(operator.xor, body, 0)
    return b58encode(body + bytes((parity,)))


def decode_recovery_key(text: str) -> bytes:
    raw = b58decode("".join(text.split()))
    if len(raw) != 35 or raw[0] != 0x8B or raw[1] != 0x01:
        raise ValueError("That is not a Matrix recovery key")
    parity = functools.reduce(operator.xor, raw[:-1], 0)
    if parity != raw[-1]:
        raise ValueError("Recovery key check failed")
    return raw[2:-1]


def hkdf_sha256(key: bytes, info: bytes, length: int, salt: bytes = b"\x00" * 32) -> bytes:
    prk = hmac.new(salt, key, hashlib.sha256).digest()
    output = b""
    block = b""
    counter = 1
    while len(output) < length:
        block = hmac.new(prk, block + info + bytes((counter,)), hashlib.sha256).digest()
        output += block
        counter += 1
    return output[:length]


def derive_secret_keys(storage_key: bytes, name: str = "") -> tuple[bytes, bytes]:
    """HKDF-SHA256 as used by m.secret_storage.v1.aes-hmac-sha2."""
    output = hkdf_sha256(storage_key, name.encode("utf-8"), 64)
    return output[:32], output[32:64]


def decrypt_secret(storage_key: bytes, payload: dict, name: str = "") -> bytes:
    from Crypto.Cipher import AES
    from Crypto.Util import Counter

    aes_key, hmac_key = derive_secret_keys(storage_key, name)
    iv = b64decode(payload["iv"])
    ciphertext = b64decode(payload["ciphertext"])
    mac = b64decode(payload["mac"])
    expect = hmac.new(hmac_key, ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expect, mac):
        raise ValueError("Secret check failed")
    counter = Counter.new(128, initial_value=int.from_bytes(iv, "big"))
    return AES.new(aes_key, AES.MODE_CTR, counter=counter).decrypt(ciphertext)


def sign_json(seed: bytes, document: dict) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private = Ed25519PrivateKey.from_private_bytes(seed)
    return b64encode(private.sign(canonical_json(document)))


def public_key(seed: bytes) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization

    private = Ed25519PrivateKey.from_private_bytes(seed)
    raw = private.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return b64encode(raw)


def backup_public_key(private: bytes) -> str:
    """Curve25519 public key that matches the key backup's auth_data."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    raw = X25519PrivateKey.from_private_bytes(private).public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return b64encode(raw)


def decrypt_backup_session(private: bytes, session_data: dict) -> dict:
    """Open one m.megolm_backup.v1.curve25519-aes-sha2 room key."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from Crypto.Cipher import AES

    ephemeral = X25519PublicKey.from_public_bytes(b64decode(session_data["ephemeral"]))
    shared = X25519PrivateKey.from_private_bytes(private).exchange(ephemeral)
    keys = hkdf_sha256(shared, b"", 80)
    aes_key, mac_key, iv = keys[:32], keys[32:64], keys[64:80]
    ciphertext = b64decode(session_data["ciphertext"])
    mac = b64decode(session_data.get("mac") or "")
    # libolm MACs an empty buffer instead of the ciphertext; clients accept both.
    expected = (
        hmac.new(mac_key, b"", hashlib.sha256).digest()[:8],
        hmac.new(mac_key, ciphertext, hashlib.sha256).digest()[:8],
    )
    if mac and mac not in expected:
        raise ValueError("Backup key check failed")
    plain = AES.new(aes_key, AES.MODE_CBC, iv).decrypt(ciphertext)
    pad = plain[-1] if plain else 0
    if not 1 <= pad <= 16:
        raise ValueError("Backup key padding is wrong")
    return json.loads(plain[:-pad].decode("utf-8"))
