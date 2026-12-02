"""Authenticated encryption for local JSON data using the desktop keyring."""

import base64
import json
import os
import secrets
import tempfile
import threading
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


_MAGIC = b"ITCJ1:"
_KEYRING_SERVICE = "AI Interview Copilot"
_KEYRING_USERNAME = "local-data-encryption-key-v1"
_KEY_SIZE = 32
_NONCE_SIZE = 12
_cached_key: bytes | None = None
_key_lock = threading.Lock()


class SecureStorageError(RuntimeError):
    """Raised when encrypted local data cannot be read or safely written."""


def _get_encryption_key() -> bytes:
    global _cached_key
    with _key_lock:
        if _cached_key is not None:
            return _cached_key

        try:
            from keyring.backends.SecretService import Keyring

            keyring = Keyring()
            encoded_key = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
            if encoded_key is None:
                encoded_key = base64.urlsafe_b64encode(secrets.token_bytes(_KEY_SIZE)).decode("ascii")
                keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, encoded_key)
            key = base64.b64decode(encoded_key.encode("ascii"), altchars=b"-_", validate=True)
        except Exception as exc:
            raise SecureStorageError(
                "The desktop keyring is unavailable or locked. Unlock your desktop keyring and restart the app."
            ) from exc

        if len(key) != _KEY_SIZE:
            raise SecureStorageError("The desktop keyring contains an invalid local-data encryption key.")
        _cached_key = key
        return key


def _encrypt(data: Any) -> bytes:
    plaintext = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    nonce = secrets.token_bytes(_NONCE_SIZE)
    ciphertext = AESGCM(_get_encryption_key()).encrypt(nonce, plaintext, _MAGIC)
    return _MAGIC + base64.b64encode(nonce + ciphertext)


def _decrypt(contents: bytes) -> Any:
    encoded_payload = contents[len(_MAGIC):]
    try:
        payload = base64.b64decode(encoded_payload, validate=True)
        if len(payload) < _NONCE_SIZE + 16:
            raise ValueError("Encrypted payload is too short.")
        plaintext = AESGCM(_get_encryption_key()).decrypt(
            payload[:_NONCE_SIZE],
            payload[_NONCE_SIZE:],
            _MAGIC,
        )
        return json.loads(plaintext.decode("utf-8"))
    except InvalidTag as exc:
        raise SecureStorageError("Encrypted local data failed its integrity check.") from exc
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecureStorageError("Encrypted local data is malformed or corrupted.") from exc


def load_json(path: str) -> Any:
    """Load encrypted JSON, migrating a valid legacy plaintext JSON file."""
    try:
        with open(path, "rb") as data_file:
            contents = data_file.read()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise SecureStorageError(f"Unable to read local data file: {os.path.basename(path)}") from exc

    if contents.startswith(_MAGIC):
        return _decrypt(contents)

    try:
        data = json.loads(contents.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SecureStorageError(
            f"Local data file is neither valid legacy JSON nor encrypted data: {os.path.basename(path)}"
        ) from exc

    save_json(path, data)
    return data


def save_json(path: str, data: Any) -> None:
    """Encrypt and atomically persist JSON with owner-only file permissions."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    contents = _encrypt(data)
    fd, temporary_path = tempfile.mkstemp(prefix=".interview-tool-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as data_file:
            data_file.write(contents)
            data_file.flush()
            os.fsync(data_file.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise SecureStorageError(f"Unable to securely write local data file: {os.path.basename(path)}") from exc
