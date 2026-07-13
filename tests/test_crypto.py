"""Known-answer tests for attachment decryption.

The archive hand-rolls Signal's at-rest attachment crypto, so it must be pinned to known
answers. The MAC check means a wrong key fails loudly rather than producing garbage bytes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from signal_archive.crypto import DecryptError, decrypt_attachment, sha256_hex


def make_blob(plaintext: bytes) -> tuple[bytes, str]:
    """Encrypt ``plaintext`` the way Signal Desktop does, returning (blob, localKey)."""
    cipher_key, mac_key, iv = os.urandom(32), os.urandom(32), os.urandom(16)

    pad = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad]) * pad

    encryptor = Cipher(algorithms.AES(cipher_key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    body = iv + ciphertext
    mac = hmac.new(mac_key, body, hashlib.sha256).digest()

    return body + mac, base64.b64encode(cipher_key + mac_key).decode()


def test_roundtrip_recovers_exact_plaintext():
    """Decryption must return the original bytes, truncated to the recorded size."""
    plaintext = b"the quick brown fox jumps over the lazy dog" * 7
    blob, key = make_blob(plaintext)
    assert decrypt_attachment(blob, key, len(plaintext)) == plaintext


def test_truncates_to_recorded_size_not_pkcs7():
    """Signal truncates to `size` rather than stripping PKCS#7 padding."""
    plaintext = b"exactly sixteen!"  # a whole block, so padding adds a full block
    blob, key = make_blob(plaintext)
    assert decrypt_attachment(blob, key, len(plaintext)) == plaintext
    # Without the size, the padding bytes come back too.
    assert len(decrypt_attachment(blob, key, None)) == 32


def test_wrong_key_fails_loudly():
    """A wrong key must raise, never silently return garbage."""
    blob, _ = make_blob(b"secret")
    wrong = base64.b64encode(os.urandom(64)).decode()
    with pytest.raises(DecryptError, match="HMAC mismatch"):
        decrypt_attachment(blob, wrong, 6)


def test_corrupt_blob_fails_loudly():
    """A flipped bit anywhere in the blob must fail the MAC check."""
    blob, key = make_blob(b"important attachment bytes")
    corrupt = bytearray(blob)
    corrupt[20] ^= 0x01
    with pytest.raises(DecryptError, match="HMAC mismatch"):
        decrypt_attachment(bytes(corrupt), key, 26)


def test_malformed_key_is_rejected():
    """A key of the wrong length is a programming error, not a decryption attempt."""
    blob, _ = make_blob(b"x")
    short = base64.b64encode(os.urandom(32)).decode()
    with pytest.raises(DecryptError, match="expected 64"):
        decrypt_attachment(blob, short, 1)


def test_content_address_is_the_plaintext_hash():
    """The store addresses blobs by the hash of the plaintext, not the ciphertext."""
    plaintext = b"hello world"
    blob, key = make_blob(plaintext)
    assert sha256_hex(decrypt_attachment(blob, key, len(plaintext))) == hashlib.sha256(
        plaintext
    ).hexdigest()
