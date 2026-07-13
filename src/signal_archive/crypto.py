"""Decryption of Signal Desktop attachments, which are encrypted at rest.

Signal stores each attachment as an opaque blob under ``attachments.noindex/<path>``,
where ``path`` is a random blob id (not a content hash). The bytes are encrypted with a
per-attachment key held in ``message_attachments.localKey``.

Layout, confirmed against a live database:

* ``localKey`` is base64 (88 chars) decoding to exactly 64 bytes:
  ``cipher_key = raw[:32]``, ``mac_key = raw[32:]``.
* The file is ``IV (16 bytes) || ciphertext || HMAC-SHA256 (32 bytes)``.
* The MAC covers ``IV || ciphertext`` and is keyed with ``mac_key``.
* The plaintext is AES-256-CBC, then **truncated** to ``message_attachments.size``
  (the padding is not PKCS#7-stripped, it is truncated).
* ``version >= 2`` means encrypted. Every attachment with a blob on disk in the database
  this was checked against is version 2.

The MAC is verified before any plaintext is written, so a corrupt or wrongly-keyed blob
fails loudly rather than silently producing garbage bytes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

IV_LEN = 16
MAC_LEN = 32
KEY_LEN = 64


class DecryptError(RuntimeError):
    """Raised when an attachment blob cannot be decrypted or fails its MAC check."""


def decrypt_attachment(blob: bytes, local_key: str, size: int | None) -> bytes:
    """Decrypt one attachment blob.

    Args:
        blob: The raw bytes read from ``attachments.noindex/<path>``.
        local_key: The base64 ``localKey`` from ``message_attachments``.
        size: The plaintext length from ``message_attachments.size``. The AES output is
            truncated to this. If ``None``, the full decrypted output is returned, which
            may carry trailing padding.

    Returns:
        The decrypted plaintext bytes.

    Raises:
        DecryptError: If the key is malformed, the blob is too short, or the HMAC does
            not verify.
    """
    try:
        raw = base64.b64decode(local_key, validate=True)
    except (ValueError, TypeError) as exc:
        raise DecryptError(f"localKey is not valid base64: {exc}") from exc

    if len(raw) != KEY_LEN:
        raise DecryptError(f"localKey decoded to {len(raw)} bytes, expected {KEY_LEN}")

    cipher_key, mac_key = raw[:32], raw[32:]

    if len(blob) < IV_LEN + MAC_LEN:
        raise DecryptError(f"blob is {len(blob)} bytes, too short to hold an IV and MAC")

    iv, ciphertext, their_mac = (
        blob[:IV_LEN],
        blob[IV_LEN:-MAC_LEN],
        blob[-MAC_LEN:],
    )

    our_mac = hmac.new(mac_key, blob[:-MAC_LEN], hashlib.sha256).digest()
    if not hmac.compare_digest(our_mac, their_mac):
        raise DecryptError("HMAC mismatch: blob is corrupt or the key is wrong")

    if len(ciphertext) % 16 != 0:
        raise DecryptError(f"ciphertext is {len(ciphertext)} bytes, not an AES block multiple")

    decryptor = Cipher(algorithms.AES(cipher_key), modes.CBC(iv)).decryptor()
    plaintext = decryptor.update(ciphertext) + decryptor.finalize()

    # Signal truncates to the recorded size rather than stripping PKCS#7 padding.
    if size is not None:
        if size > len(plaintext):
            raise DecryptError(f"recorded size {size} exceeds plaintext length {len(plaintext)}")
        plaintext = plaintext[:size]

    return plaintext


def read_attachment(
    blob_path: Path, local_key: str | None, size: int | None, version: int | None
) -> bytes:
    """Read an attachment from Signal's blob store, decrypting if necessary.

    Args:
        blob_path: Absolute path to the blob under ``attachments.noindex``.
        local_key: The base64 ``localKey``, or ``None`` for a plaintext (v1) attachment.
        size: The plaintext length from ``message_attachments.size``.
        version: The attachment format version. ``>= 2`` means encrypted.

    Returns:
        The plaintext attachment bytes.

    Raises:
        DecryptError: If decryption fails or an encrypted attachment has no key.
        OSError: If the blob is missing or unreadable.
    """
    blob = blob_path.read_bytes()

    if version is not None and version >= 2:
        if not local_key:
            raise DecryptError(f"attachment is version {version} but has no localKey")
        return decrypt_attachment(blob, local_key, size)

    # Version 1 (or unversioned): stored as plaintext on disk.
    return blob[:size] if size is not None and size <= len(blob) else blob


def sha256_hex(data: bytes) -> str:
    """Return the hex sha256 of ``data``. This is the archive's content address."""
    return hashlib.sha256(data).hexdigest()
