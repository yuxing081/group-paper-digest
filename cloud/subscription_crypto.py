"""Authenticated envelopes for the public digest repository.

Only the production workflow can derive the recipient private key. The published
key is only for trusted maintainers to seal explicitly opted-in submissions.
"""
import base64
import binascii
import hashlib
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

CONTEXT = b"yuxing081/group-paper-digest/subscription/v1"
FIELDS = {"version", "key_id", "ephemeral", "nonce", "ciphertext"}


def encode(value):
    return base64.urlsafe_b64encode(value).decode("ascii")


def decode(value, low, high=None):
    if not isinstance(value, str) or len(value) > 4 * (((high or low) + 2) // 3):
        raise ValueError("invalid sealed subscription")
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("invalid sealed subscription") from None
    if not low <= len(raw) <= (high or low) or encode(raw) != value:
        raise ValueError("invalid sealed subscription")
    return raw


def private_key():
    key_path = os.environ.get("DIGEST_SEAL_KEY_FILE")
    if key_path:
        with open(key_path, "rb") as handle:
            raw = handle.read(33)
        if len(raw) != 32:
            raise ValueError("invalid runner subscription key")
        return X25519PrivateKey.from_private_bytes(raw)
    # Optional dedicated random key takes precedence. The existing credentials
    # permit zero-setup launch and are never individually exposed to a KDF oracle.
    dedicated = os.environ.get("DIGEST_SUBSCRIPTION_KEY", "")
    smtp = os.environ.get("DIGEST_SEAL_SMTP", "")
    api = os.environ.get("DIGEST_SEAL_OPENALEX", "")
    if dedicated:
        seed = decode(dedicated, 32)
    elif len(smtp) >= 12 and len(api) >= 16 and smtp != api:
        seed = json.dumps([smtp, api], ensure_ascii=False).encode()
    else:
        raise ValueError("subscription encryption credentials unavailable")
    return X25519PrivateKey.from_private_bytes(
        HKDF(algorithm=hashes.SHA256(), length=32, salt=CONTEXT,
             info=b"recipient").derive(seed))


def key_id(public):
    return hashlib.sha256(CONTEXT + public).hexdigest()


def public_record():
    public = private_key().public_key().public_bytes_raw()
    return {"version": 1, "key_id": key_id(public), "public_key": encode(public)}


def envelope(value):
    if not isinstance(value, dict) or set(value) != FIELDS or type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("invalid sealed subscription")
    identifier = value["key_id"]
    if not isinstance(identifier, str) or len(identifier) != 64 or any(c not in "0123456789abcdef" for c in identifier):
        raise ValueError("invalid key identifier")
    return (identifier, decode(value["ephemeral"], 32), decode(value["nonce"], 12),
            decode(value["ciphertext"], 17, 5300))


def associated(member, public, ephemeral):
    return CONTEXT + b"/" + member.encode("ascii") + b"/" + public + ephemeral


def cipher(shared, aad):
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=CONTEXT,
                      info=b"seal/" + aad).derive(shared))


def seal(member, raw, record):
    if set(record) != {"version", "key_id", "public_key"} or record["version"] != 1:
        raise ValueError("invalid subscription public key")
    public = decode(record["public_key"], 32)
    if key_id(public) != record["key_id"]:
        raise ValueError("subscription public-key ID mismatch")
    ephemeral = X25519PrivateKey.generate()
    sender = ephemeral.public_key().public_bytes_raw()
    aad = associated(member, public, sender)
    nonce = os.urandom(12)
    encrypted = cipher(ephemeral.exchange(X25519PublicKey.from_public_bytes(public)), aad).encrypt(nonce, raw, aad)
    result = dict(version=1, key_id=record["key_id"], ephemeral=encode(sender), nonce=encode(nonce), ciphertext=encode(encrypted))
    envelope(result)
    return result


def unseal(member, value):
    identifier, sender, nonce, encrypted = envelope(value)
    secret = private_key()
    public = secret.public_key().public_bytes_raw()
    if key_id(public) != identifier:
        raise ValueError("subscription key changed; re-seal before resuming")
    aad = associated(member, public, sender)
    try:
        return cipher(secret.exchange(X25519PublicKey.from_public_bytes(sender)), aad).decrypt(nonce, encrypted, aad)
    except (InvalidTag, ValueError):
        raise ValueError("sealed subscription failed authentication") from None
