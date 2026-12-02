import os
import json
import stat
import tempfile
import unittest
from unittest.mock import patch

from core.secure_storage import SecureStorageError, load_json, save_json


class TestSecureStorage(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temp_dir.name, "preferences.json")
        self.key_patch = patch(
            "core.secure_storage._get_encryption_key",
            return_value=b"\x01" * 32,
        )
        self.key_patch.start()

    def tearDown(self):
        self.key_patch.stop()
        self.temp_dir.cleanup()

    def test_plaintext_json_is_migrated_to_encrypted_owner_only_file(self):
        legacy_data = {"profile_email": "candidate@example.com"}
        with open(self.path, "w", encoding="utf-8") as data_file:
            json.dump(legacy_data, data_file)

        self.assertEqual(load_json(self.path), legacy_data)

        with open(self.path, "rb") as data_file:
            encrypted_contents = data_file.read()
        self.assertTrue(encrypted_contents.startswith(b"ITCJ1:"))
        self.assertNotIn(b"candidate@example.com", encrypted_contents)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(load_json(self.path), legacy_data)

    def test_modified_encrypted_data_fails_integrity_check(self):
        save_json(self.path, {"notes": "private text"})
        with open(self.path, "rb") as data_file:
            encrypted_contents = bytearray(data_file.read())
        marker = len(b"ITCJ1:")
        encrypted_contents[marker] = ord("A") if encrypted_contents[marker] != ord("A") else ord("B")
        with open(self.path, "wb") as data_file:
            data_file.write(encrypted_contents)

        with self.assertRaises(SecureStorageError):
            load_json(self.path)

    def test_keyring_failure_does_not_read_legacy_data_as_active_storage(self):
        legacy_contents = b'{"profile_email": "candidate@example.com"}'
        with open(self.path, "wb") as data_file:
            data_file.write(legacy_contents)

        with patch("core.secure_storage._get_encryption_key", side_effect=SecureStorageError("keyring unavailable")):
            with self.assertRaises(SecureStorageError):
                load_json(self.path)

        with open(self.path, "rb") as data_file:
            self.assertEqual(data_file.read(), legacy_contents)


if __name__ == "__main__":
    unittest.main()
