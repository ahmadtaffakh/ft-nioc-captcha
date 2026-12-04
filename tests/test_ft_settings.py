import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from ft_settings import (
    APP_VERSION,
    AppSettings,
    CREDENTIALS_FILENAME,
    OFFICE_VERSION,
    PARGAR_CREDENTIALS_FILENAME,
    delete_credentials,
    load_credentials,
    load_pargar_credentials,
    load_settings,
    save_credentials,
    save_pargar_credentials,
    save_settings,
)


class SettingsTest(unittest.TestCase):
    def test_release_versions_match_current_build(self):
        self.assertEqual(APP_VERSION, "0.7.4")
        self.assertEqual(OFFICE_VERSION, "0.7.7")

    def test_missing_settings_use_documented_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = load_settings(Path(temporary))

        self.assertEqual(settings.reload_delay_seconds, 1.0)
        self.assertEqual(settings.batch_count, 1000)
        self.assertEqual(settings.minimum_confidence, 0.30)
        self.assertEqual(settings.login_attempts, 5)
        self.assertTrue(settings.auto_upload_enabled)
        self.assertEqual(settings.upload_interval_seconds, 10)
        self.assertFalse(settings.auto_download_enabled)
        self.assertEqual(settings.download_interval_seconds, 10)
        self.assertEqual(settings.pargar_message_max_pages, 3)

    def test_settings_round_trip_and_ignore_future_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            expected = AppSettings(
                selector="img.captcha",
                sequence_length=5,
                batch_count=25,
                reload_delay_seconds=2.5,
                epochs=12,
                minimum_confidence=0.8,
                login_attempts=7,
                upload_interval_seconds=45,
                auto_download_enabled=True,
                download_interval_seconds=30,
                pargar_message_max_pages=8,
            )
            path = save_settings(base_dir, expected)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["future_option"] = True
            path.write_text(json.dumps(payload), encoding="utf-8")

            actual = load_settings(base_dir)

        self.assertEqual(actual, expected)

    def test_legacy_settings_without_upload_interval_keep_ten_second_default(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            (base_dir / "settings.json").write_text(
                json.dumps({"auto_upload_enabled": False}), encoding="utf-8"
            )

            settings = load_settings(base_dir)

        self.assertFalse(settings.auto_upload_enabled)
        self.assertEqual(settings.upload_interval_seconds, 10)

    def test_invalid_settings_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            path = save_settings(base_dir, AppSettings())
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["reload_delay_seconds"] = 61
            path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "مقادیر"):
                load_settings(base_dir)

    def test_upload_interval_outside_allowed_range_is_rejected(self):
        for seconds in (4, 3601):
            with self.subTest(seconds=seconds), self.assertRaisesRegex(ValueError, "بازه آپلود"):
                AppSettings(upload_interval_seconds=seconds).validate()

    def test_pargar_message_page_limit_outside_allowed_range_is_rejected(self):
        for pages in (True, 0, 101, 3.5):
            with self.subTest(pages=pages), self.assertRaisesRegex(ValueError, "سقف متن پیام پرگار"):
                AppSettings(pargar_message_max_pages=pages).validate()


@unittest.skipUnless(os.name == "nt", "Windows DPAPI is required")
class CredentialStoreTest(unittest.TestCase):
    def test_credentials_round_trip_without_plaintext_on_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            username = "کاربر-آزمایشی"
            password = "not-a-real-password-123"

            path = save_credentials(base_dir, username, password)
            stored = path.read_bytes()
            protected = base64.b64decode(stored, validate=True)

            self.assertNotIn(username.encode("utf-8"), stored)
            self.assertNotIn(password.encode("utf-8"), stored)
            self.assertNotIn(username.encode("utf-8"), protected)
            self.assertNotIn(password.encode("utf-8"), protected)
            self.assertEqual(load_credentials(base_dir), (username, password))

    def test_delete_credentials_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            save_credentials(base_dir, "user", "password")

            self.assertTrue(delete_credentials(base_dir))
            self.assertFalse((base_dir / CREDENTIALS_FILENAME).exists())
            self.assertFalse(delete_credentials(base_dir))

    def test_pargar_credentials_round_trip_without_plaintext_on_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_dir = Path(temporary)
            username = "pargar-user"
            token = "not-a-real-pargar-token"

            path = save_pargar_credentials(base_dir, username, token)
            stored = path.read_bytes()
            protected = base64.b64decode(stored, validate=True)

            self.assertEqual(path.name, PARGAR_CREDENTIALS_FILENAME)
            self.assertNotIn(username.encode("utf-8"), stored)
            self.assertNotIn(token.encode("utf-8"), stored)
            self.assertNotIn(username.encode("utf-8"), protected)
            self.assertNotIn(token.encode("utf-8"), protected)
            self.assertEqual(load_pargar_credentials(base_dir), (username, token))


if __name__ == "__main__":
    unittest.main()
