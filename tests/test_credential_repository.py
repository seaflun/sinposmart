# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = PROJECT_ROOT / "WinPython_公務電腦使用包"
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))


class FakeDpapi:
    @staticmethod
    def CryptProtectData(data: bytes, *_args) -> bytes:
        return b"protected:" + data[::-1]

    @staticmethod
    def CryptUnprotectData(data: bytes, *_args) -> tuple[None, bytes]:
        prefix = b"protected:"
        if not data.startswith(prefix):
            raise ValueError("invalid protected payload")
        return None, data[len(prefix) :][::-1]


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class OaTotpRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        from app_core import credential_repository as store, notice_collection_service

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "shared"
        self.shared.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.root), "SINPOSMART_SHARED_CREDENTIALS_DIR": str(self.shared),
        }))
        self.guard = self.enterContext(patch.object(store, "_validate_shared_storage"))
        self.raw = os.urandom(20)
        self.key = base64.b32encode(self.raw).decode("ascii")
        self.account = "tyfd00000"
        self.enterContext(patch.object(notice_collection_service, "FIXED_NOTICE_ACCOUNT", self.account))

    def test_machine_dpapi_and_guarded_shared_storage_for_fixed_notice_account_only(self):
        import win32crypt
        from app_core import credential_repository as store

        formatted = " ".join(self.key[i:i + 4].lower() for i in range(0, len(self.key), 4))
        with patch.object(win32crypt, "CryptProtectData", wraps=win32crypt.CryptProtectData) as protect:
            self.assertTrue(store.save_oa_totp_secret(self.account.upper(), formatted))
            self.assertEqual(protect.call_args.args[-1] & 4, 4)
            self.assertTrue(protect.call_args.args[2])
        files = [path for path in self.root.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent, self.shared)
        self.guard.assert_any_call(self.shared, files[0])
        self.assertNotIn(self.account, files[0].name.lower())
        self.assertNotIn(self.raw, files[0].read_bytes())
        self.assertNotIn(self.key.encode(), files[0].read_bytes())
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "next-profile")}):
            self.assertEqual(store.load_oa_totp_secret(self.account), self.raw)

    def test_wrong_account_and_corruption_are_rejected_and_disable_writes_a_tombstone(self):
        from app_core import credential_repository as store

        other = "tyfd00001"
        self.assertIsNone(store.load_oa_totp_secret(self.account))
        self.assertTrue(store.save_oa_totp_secret(self.account, self.key))
        first = next(path for path in self.root.rglob("*") if path.is_file())
        self.assertIsNone(store.load_oa_totp_secret(other))
        self.assertFalse(store.save_oa_totp_secret(other, self.key))
        self.assertFalse(store.disable_oa_totp_secret(other))
        original = first.read_bytes()
        for damaged in (original[:-1], original + b"x", b"x" * 4097):
            first.write_bytes(damaged)
            self.assertIsNone(store.load_oa_totp_secret(self.account))
        first.write_bytes(original)
        self.assertTrue(store.disable_oa_totp_secret(self.account))
        self.assertEqual(first.read_bytes(), b"")
        self.assertIsNone(store.load_oa_totp_secret(self.account))
        self.assertTrue(store.disable_oa_totp_secret(self.account))

    def test_invalid_inputs_and_failed_writes_preserve_the_last_good_key(self):
        from app_core import credential_repository as store

        raw = os.urandom(16)
        padded = base64.b32encode(raw).decode("ascii")
        for text in (padded, padded.rstrip("=")):
            self.assertTrue(store.save_oa_totp_secret(self.account, text))
            self.assertEqual(store.load_oa_totp_secret(self.account), raw)
        for text in ("", "123456", "A" * 8, "A" * 112, self.key + "=", self.key + "\n",
                     "otpauth://totp/test", "0" + self.key[1:], padded[:-1], "Ａ" * 16, None):
            self.assertFalse(store.save_oa_totp_secret(self.account, text))
        for account in ("", "../other", "test", "tyfd", "tyfd00/1", "tyfd１２", None):
            self.assertFalse(store.save_oa_totp_secret(account, self.key))
            self.assertIsNone(store.load_oa_totp_secret(account))
            self.assertFalse(store.disable_oa_totp_secret(account))
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertFalse(store.save_oa_totp_secret(self.account, self.key))
            self.assertFalse(store.disable_oa_totp_secret(self.account))
        self.assertEqual(store.load_oa_totp_secret(self.account), raw)

    def test_no_fallback_for_missing_dpapi_denied_acl_or_remote_storage(self):
        import win32crypt
        from app_core import credential_repository as store

        self.assertTrue(store.save_oa_totp_secret(self.account, self.key))
        with patch.object(win32crypt, "CryptUnprotectData", side_effect=PermissionError(self.key)):
            self.assertIsNone(store.load_oa_totp_secret(self.account))
        for blocked in (patch.dict(sys.modules, {"win32crypt": None}),
                        patch.dict(os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": r"\\example.invalid\share"}),
                        patch.object(store, "_validate_shared_storage", side_effect=PermissionError)):
            with blocked:
                self.assertFalse(store.save_oa_totp_secret(self.account, self.key))
                self.assertIsNone(store.load_oa_totp_secret(self.account))
        self.assertEqual(store.load_oa_totp_secret(self.account), self.raw)

    def _fixture_uri(self, *, name=None, options=b"\x20\x01\x28\x01\x30\x02", copies=1,
                     batch=b"\x10\x01\x18\x01\x20\x00", extra=b""):
        label = (name or self.account).encode()
        record = b"\x0a" + bytes([len(self.raw)]) + self.raw + b"\x12" + bytes([len(label)]) + label + options
        payload = (b"\x0a" + bytes([len(record)]) + record) * copies + batch + extra
        return "otpauth-migration://offline?data=" + quote(base64.b64encode(payload), safe="")

    def test_ems_grant_requires_saved_factor_and_expires_on_reimport(self):
        from app_core import credential_repository as store
        uid = "tyfd99998"
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"LOCALAPPDATA": folder}):
            self.assertFalse(store.set_ems_consent(uid, True))
            self.assertTrue(store._write_personal_totp(uid, self.raw))
            self.assertFalse(store.ems_consent(uid))
            self.assertTrue(store.set_ems_consent(uid, True))
            self.assertTrue(store.ems_consent(uid))
            self.assertFalse(store.ems_consent("tyfd99997"))
            self.assertTrue(store._write_personal_totp(uid, self.raw))
            self.assertFalse(store.ems_consent(uid))
            self.assertTrue(store.set_ems_consent(uid, True))
            self.assertTrue(store.set_ems_consent(uid, False))
            self.assertFalse(store.ems_consent(uid))

    def test_personal_consent_is_independent_from_station_and_bound_to_user(self):
        from app_core import credential_repository as store
        uid = "tyfd99998"
        record = store.personal_totp_record
        self.assertEqual(record(uid)[0], "new")
        self.assertTrue(store.decline_personal_totp(uid))
        self.assertEqual(record(uid)[0], "declined")
        self.assertFalse(store.decline_personal_totp(self.account))
        self.assertFalse(store.decline_personal_totp("../invalid"))
        self.assertEqual(record("tyfd99997")[0], "new")
        official = b"\x1a\x08TYFD_GOV\x20\x01\x28\x01\x30\x02"
        image = self.root / "fixture.png"
        correct = self._fixture_uri(name=uid + "@Portal", options=official, batch=b"\x10\x02\x18\x01")
        with patch.object(store, "_read_notice_qr", return_value=correct):
            self.assertTrue(store.import_personal_totp_qr(uid.upper(), image))
            self.assertFalse(store.import_notice_totp_qr(image))
        self.assertEqual(record(uid), ("saved", self.raw))
        for value in (self._fixture_uri(name=uid, copies=2), self._fixture_uri(name=uid + "0"),
                      self._fixture_uri(name=uid, options=official.replace(b"TYFD_GOV", b"NOT_TYFD")),
                      self._fixture_uri(name=self.account)):
            with patch.object(store, "_read_notice_qr", return_value=value):
                self.assertFalse(store.import_personal_totp_qr(uid, image))
            self.assertEqual(record(uid), ("saved", self.raw))
        path, _ = store._personal_totp_location(uid)
        self.assertEqual(path.parent, self.shared)
        self.assertNotIn(self.raw, path.read_bytes())
        with patch("win32crypt.CryptUnprotectData", side_effect=OSError):
            self.assertEqual(record(uid), ("locked", None))
            self.assertFalse(store.decline_personal_totp(uid))
        self.assertEqual(record(uid), ("saved", self.raw))
        self.assertTrue(store.decline_personal_totp(uid))
        self.assertEqual(record(uid), ("declined", None))
        self.assertIsNone(store.load_oa_totp_secret(uid))

    def test_import_errors_are_specific_local_to_context_and_never_expose_inputs(self):
        from contextvars import Context
        from app_core import credential_repository as store

        path = self.root / "private_filename.png"
        for uri, reason in (
            ("", "辨識"), ("https://example.invalid", "移轉"),
            (self._fixture_uri(copies=2), "單一帳號"),
            (self._fixture_uri(batch=b"\x10\x01\x18\x02"), "分批"),
            (self._fixture_uri(name="tyfd00001"), "帳號不符"),
            (self._fixture_uri(options=b"\x20\x02\x28\x01\x30\x02"), "SHA1"),
        ):
            with patch.object(store, "_read_notice_qr", return_value=uri):
                self.assertFalse(store.import_notice_totp_qr(path))
            message = store.notice_totp_error_message()
            self.assertIn(reason, message)
            self.assertNotIn(path.name, message)
            self.assertNotIn("tyfd", message)
            self.assertNotIn(self.key, message)
            self.assertNotIn("otpauth", message)
            self.assertEqual(Context().run(store.notice_totp_error_message), "")
        with patch.object(store, "_read_notice_qr", return_value=self._fixture_uri()):
            self.assertTrue(store.import_notice_totp_qr(path))
        self.assertEqual(store.notice_totp_error_message(), "")

    def test_import_distinguishes_files_permissions_encryption_and_components(self):
        import win32crypt
        from app_core import credential_repository as store

        path = self.root / "private_filename.png"
        with patch.object(store, "_read_notice_qr", side_effect=FileNotFoundError(str(path))):
            self.assertFalse(store.import_notice_totp_qr(path))
            self.assertIn("檔案", store.notice_totp_error_message())
            self.assertNotIn(path.name, store.notice_totp_error_message())
        with patch.object(store, "_read_notice_qr", return_value=self._fixture_uri()):
            for blocked, reason in (
                (patch.dict(sys.modules, {"win32crypt": None}), "元件"),
                (patch.object(store, "_validate_shared_storage", side_effect=PermissionError(self.key)), "權限"),
                (patch.object(win32crypt, "CryptProtectData", side_effect=OSError(self.key)), "加密"),
                (patch.object(Path, "replace", side_effect=PermissionError(self.key)), "權限"),
            ):
                with blocked:
                    self.assertFalse(store.import_notice_totp_qr(path))
                self.assertIn(reason, store.notice_totp_error_message())
                self.assertNotIn(self.key, store.notice_totp_error_message())
        self.assertFalse(list(self.shared.iterdir()))

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV unavailable")
    def test_single_notice_transfer_from_a_local_photo(self):
        import cv2
        from PIL import Image
        from app_core import credential_repository as store, notice_collection_service

        qr = cv2.QRCodeEncoder_create().encode(self._fixture_uri())
        square = Image.fromarray(qr).resize((700, 700), Image.Resampling.NEAREST)
        photo = Image.new("L", (1200, 2100), 255)
        photo.paste(square, (250, 700))
        path = self.root / "測試照片.jpg"
        photo.save(path)
        with patch.object(notice_collection_service, "FIXED_NOTICE_ACCOUNT", self.account):
            self.assertTrue(store.import_notice_totp_qr(path))
        self.assertEqual(store.load_oa_totp_secret(self.account), self.raw)

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV unavailable")
    def test_v2_single_transfer_photo_ignores_length_delimited_field_eight(self):
        import cv2
        from PIL import Image
        from app_core import credential_repository as store

        uri = self._fixture_uri(batch=b"\x10\x02\x18\x01\x20\x00",
                                options=b"\x20\x01\x28\x01\x30\x02\x42\x04\x00\xff\x01\x02")
        qr = cv2.QRCodeEncoder_create().encode(uri)
        photo = Image.new("L", (1000, 1000), 255)
        photo.paste(Image.fromarray(qr).resize((800, 800), Image.Resampling.NEAREST), (100, 100))
        path = self.root / "v2.png"
        photo.save(path)
        self.assertTrue(store.import_notice_totp_qr(path))
        self.assertEqual(store.load_oa_totp_secret(self.account), self.raw)

    def test_v2_portal_label_requires_exact_account_and_official_issuer(self):
        from app_core import credential_repository as store

        path = self.root / "v2.png"
        metadata = b"\x20\x01\x28\x01\x30\x02\x42\x02\x01\x02"
        for name, issuer, expected in (
            (self.account + "@Station01", b"TYFD_GOV", True),
            (self.account + "@Station01", b"unrelated", False),
            ("other@Station01", b"TYFD_GOV", False),
            (self.account + "1@Station01", b"TYFD_GOV", False),
            (self.account + "@Station01@other", b"TYFD_GOV", False),
            (self.account + "@other.example", b"TYFD_GOV", False),
            (self.account + "@tyfd00000", b"TYFD_GOV", False),
            (self.account + "@", b"TYFD_GOV", False),
        ):
            options = b"\x1a" + bytes([len(issuer)]) + issuer + metadata
            uri = self._fixture_uri(name=name, batch=b"\x10\x02\x18\x01", options=options)
            with patch.object(store, "_read_notice_qr", return_value=uri), \
                    patch.object(store, "save_oa_totp_secret", return_value=True) as save:
                self.assertIs(store.import_notice_totp_qr(path), expected)
                self.assertEqual(save.call_count, int(expected))

    def test_v2_rejects_unknown_duplicate_mistyped_fields_and_unrelated_accounts(self):
        from app_core import credential_repository as store

        batch = b"\x10\x02\x18\x01\x20\x00"
        standard = b"\x20\x01\x28\x01\x30\x02"
        metadata = b"\x42\x02\x01\x02"
        for uri in (
            self._fixture_uri(options=standard + metadata),
            self._fixture_uri(batch=b"\x10\x03\x18\x01"),
            self._fixture_uri(batch=batch, copies=2, options=standard + metadata),
            self._fixture_uri(batch=b"\x10\x02\x18\x02", options=standard + metadata),
            self._fixture_uri(batch=batch, options=standard + metadata, name="tyfd00001"),
            self._fixture_uri(batch=batch, options=standard + metadata + metadata),
            self._fixture_uri(batch=batch, options=standard + b"\x40\x01"),
            self._fixture_uri(batch=batch, options=standard + b"\x4a\x01\x01"),
            self._fixture_uri(batch=batch, options=standard + b"\x42\x10\x01"),
            self._fixture_uri(batch=batch, extra=metadata),
        ):
            with patch.object(store, "_read_notice_qr", return_value=uri):
                self.assertFalse(store.import_notice_totp_qr(self.root / "v2.png"))
        self.assertFalse(list(self.shared.iterdir()))

    @unittest.skipUnless(importlib.util.find_spec("cv2"), "OpenCV unavailable")
    def test_reject_multiple_codes_or_disallowed_images_before_writing(self):
        import cv2
        from PIL import Image
        from app_core import credential_repository as store

        photo = Image.new("L", (1600, 800), 255)
        for offset in (50, 850):
            qr = cv2.QRCodeEncoder_create().encode(self._fixture_uri())
            photo.paste(Image.fromarray(qr).resize((700, 700), Image.Resampling.NEAREST), (offset, 50))
        path = self.root / "pair.png"
        photo.save(path)
        self.assertFalse(store.import_notice_totp_qr(path))
        self.assertIn("多個", store.notice_totp_error_message())
        self.assertFalse(store.import_notice_totp_qr(Path(r"\\example.invalid\share\image.png")))
        self.assertIn("本機", store.notice_totp_error_message())
        with patch.dict(sys.modules, {"cv2": None}):
            self.assertFalse(store.import_notice_totp_qr(path))
            self.assertIn("元件", store.notice_totp_error_message())
        with path.open("wb") as output:
            output.truncate(12 * 1024 * 1024 + 1)
        self.assertFalse(store.import_notice_totp_qr(path))
        self.assertIn("12", store.notice_totp_error_message())
        self.assertFalse(list(self.shared.iterdir()))

    def test_transfer_rejects_wrong_account_batch_or_unsupported_parameters(self):
        from app_core import credential_repository as store, notice_collection_service

        invalid = (
            self._fixture_uri(name="tyfd00001"), self._fixture_uri(name=self.account + "1"),
            self._fixture_uri(copies=2), self._fixture_uri(batch=b"\x10\x01\x18\x02"),
            self._fixture_uri(batch=b"\x10\x01\x18\x01\x20\x01"),
            self._fixture_uri(options=b"\x20\x02\x28\x01\x30\x02"),
            self._fixture_uri(options=b"\x20\x01\x28\x02\x30\x02"),
            self._fixture_uri(options=b"\x20\x01\x28\x01\x30\x01"),
            self._fixture_uri(extra=b"\x18\x01"), self._fixture_uri(extra=b"\x80" * 11),
            self._fixture_uri() + "&data=1", "otpauth://totp/test", "https://example.invalid",
        )
        with patch.object(notice_collection_service, "FIXED_NOTICE_ACCOUNT", self.account):
            for uri in invalid:
                with patch.object(store, "_read_notice_qr", return_value=uri):
                    self.assertFalse(store.import_notice_totp_qr(self.root / "test.png"))
        self.assertIsNone(store.load_oa_totp_secret(self.account))


class CredentialRepositoryTests(unittest.TestCase):
    def repository(self, path: Path):
        from app_core.credential_repository import CredentialRepository

        return CredentialRepository(path=path, app_name="SinpoSmart", dpapi=FakeDpapi)

    def test_round_trip_preserves_fields_and_never_writes_plaintext_password(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            accounts = [
                {
                    "actor_no": "10",
                    "user_id": "user10",
                    "password": "top-secret-password",
                    "display_name": "10番 測試員",
                    "name": "測試員",
                    "id_number": "A123456789",
                }
            ]

            self.assertTrue(repository.save(accounts, "user10"))
            raw = path.read_text(encoding="utf-8")
            snapshot = repository.load()

            self.assertNotIn("top-secret-password", raw)
            self.assertEqual(snapshot.last_selected, "user10")
            self.assertEqual(snapshot.accounts, accounts)
            self.assertTrue(snapshot.can_persist)

    @unittest.skipUnless(sys.platform == "win32", "Windows filesystem security contract")
    def test_shared_setup_uses_current_user_permissions_and_reopens_encrypted_accounts(self):
        import ctypes
        import win32api
        import win32con
        import win32crypt
        import win32file

        from app_core.credential_repository import SharedCredentialRepository

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "DutyPackage"
            package.mkdir()
            setup = package / "setup_shared_credentials.ps1"
            shutil.copyfile(PACKAGE_ROOT / setup.name, setup)
            command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(setup)]
            configured = subprocess.run(command, capture_output=True, timeout=20)
            self.assertEqual(configured.returncode, 0, configured.stderr.decode(errors="replace"))

            data = root / "local_data" / "DutyAutomation"
            duty_file = data / "saved_login.json"
            store = SharedCredentialRepository(duty_file, "SinpoSmart", win32crypt)
            self.assertTrue(store.load().can_persist)
            account = {"user_id": "fixture-user", "password": "fixture-protected-password"}
            self.assertTrue(store.save([account], account["user_id"]), store.last_error)
            self.assertNotIn(account["password"], duty_file.read_text(encoding="utf-8"))
            reopened = SharedCredentialRepository(duty_file, "SinpoSmart", win32crypt)
            self.assertEqual(reopened.load().accounts[0]["password"], account["password"])
            from app_core import credential_repository as store, notice_collection_service

            original_duty_file = duty_file.read_bytes()
            raw = os.urandom(20)
            with patch.dict(os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": str(data)}), patch.object(
                notice_collection_service, "FIXED_NOTICE_ACCOUNT", "tyfd00000",
            ):
                self.assertTrue(store.save_oa_totp_secret("tyfd00000", base64.b32encode(raw).decode("ascii")))
                self.assertEqual(store.load_oa_totp_secret("tyfd00000"), raw)
                self.assertTrue(store.disable_oa_totp_secret("tyfd00000"))
                self.assertIsNone(store.load_oa_totp_secret("tyfd00000"))
                self.assertEqual(duty_file.read_bytes(), original_duty_file)
            configured_again = subprocess.run(command, capture_output=True, timeout=20)
            self.assertEqual(configured_again.returncode, 0, configured_again.stderr.decode(errors="replace"))

            if not ctypes.windll.shell32.IsUserAnAdmin():
                for entry in (data, duty_file):
                    with self.subTest(entry=entry.name), self.assertRaises(win32api.error) as caught:
                        win32file.CreateFile(
                            str(entry), win32con.WRITE_DAC,
                            win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                            None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None,
                        )
                    self.assertEqual(caught.exception.winerror, 5)

    def test_configured_shared_directory_keeps_duty_and_notice_across_windows_profiles(self):
        from app_core import credential_repository as credentials

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            shared = root / "shared"
            shared.mkdir()
            with patch.dict(os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": str(shared)}), patch.dict(
                sys.modules, {"win32crypt": FakeDpapi},
            ), patch.object(credentials, "_validate_shared_storage", create=True):
                with patch.dict(os.environ, {"LOCALAPPDATA": str(root / "old-profile")}):
                    first = credentials.create_default_credential_repository()
                    notice = first.notice_repository()
                    self.assertEqual(first.path, shared / "saved_login.json")
                    self.assertEqual(notice.path, shared / "notice_login.json")
                    with patch.object(FakeDpapi, "CryptProtectData", wraps=FakeDpapi.CryptProtectData) as encrypt:
                        self.assertTrue(first.save([{"user_id": "duty-fixture", "password": "test-duty-pass"}]))
                        self.assertTrue(notice.save([{"user_id": "notice-fixture", "password": "test-notice-pass"}]))
                        self.assertEqual([call.args[-1] for call in encrypt.call_args_list], [4, 4])
                with patch.dict(os.environ, {"LOCALAPPDATA": str(root / "new-profile")}):
                    second = credentials.create_default_credential_repository()
                    self.assertEqual(second.load().accounts[0]["password"], "test-duty-pass")
                    self.assertEqual(second.notice_repository().load().accounts[0]["password"], "test-notice-pass")
                self.assertNotIn("test-duty-pass", first.path.read_text(encoding="utf-8"))
                self.assertNotIn("test-notice-pass", notice.path.read_text(encoding="utf-8"))

    def test_personal_notice_is_promoted_once_and_available_after_switching_profiles(self):
        from app_core import credential_repository as credentials
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_profile = root / "old-profile"
            new_profile = root / "new-profile"
            shared = root / "shared"
            shared.mkdir()
            row = {"user_id": FIXED_NOTICE_ACCOUNT, "password": "old-profile-fixture"}
            local = self.repository(old_profile / "DutyAutomation" / "saved_login.json").notice_repository()
            self.assertTrue(local.save([row], FIXED_NOTICE_ACCOUNT))
            original = local.path.read_bytes()
            with (
                patch.dict(os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": str(shared)}),
                patch.dict(sys.modules, {"win32crypt": FakeDpapi}),
                patch.object(credentials, "_validate_shared_storage"),
            ):
                with patch.dict(os.environ, {"LOCALAPPDATA": str(old_profile)}), patch.object(
                    FakeDpapi, "CryptProtectData", wraps=FakeDpapi.CryptProtectData,
                ) as encrypt:
                    notice = credentials.create_default_credential_repository().notice_repository()
                    self.assertEqual(notice.load().accounts[0]["password"], row["password"])
                    self.assertEqual(encrypt.call_args.args[-1], 4)
                with patch.dict(os.environ, {"LOCALAPPDATA": str(new_profile)}):
                    notice = credentials.create_default_credential_repository().notice_repository()
                    self.assertEqual(notice.load().accounts[0]["password"], row["password"])
                    self.assertTrue(notice.save([dict(row, password="updated-shared-fixture")], FIXED_NOTICE_ACCOUNT))
                with patch.dict(os.environ, {"LOCALAPPDATA": str(old_profile)}):
                    notice = credentials.create_default_credential_repository().notice_repository()
                    self.assertEqual(notice.load().accounts[0]["password"], "updated-shared-fixture")
            self.assertEqual(local.path.read_bytes(), original)
            self.assertFalse((shared / "saved_login.json").exists())

    def test_unavailable_shared_storage_cannot_fall_back_or_overwrite(self):
        from app_core import credential_repository as credentials

        with tempfile.TemporaryDirectory() as temp_dir:
            shared = Path(temp_dir) / "shared"
            shared.mkdir()
            path = shared / "saved_login.json"
            path.write_bytes(b"fixture")
            with patch.dict(os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": str(shared), "LOCALAPPDATA": temp_dir}), patch.dict(
                sys.modules, {"win32crypt": FakeDpapi},
            ), patch.object(credentials, "_validate_shared_storage", create=True, side_effect=PermissionError):
                repository = credentials.create_default_credential_repository()
                self.assertEqual(repository.path, path)
                self.assertFalse(repository.load().can_persist)
                repository.enable_persistence()
                self.assertFalse(repository.save([{"user_id": "duty-fixture", "password": "test-pass"}]))
                self.assertEqual(path.read_bytes(), b"fixture")

    def test_stale_shared_session_cannot_overwrite_another_sessions_update(self):
        from app_core import credential_repository as credentials

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(
            os.environ, {"SINPOSMART_SHARED_CREDENTIALS_DIR": temp_dir, "LOCALAPPDATA": temp_dir},
        ), patch.dict(sys.modules, {"win32crypt": FakeDpapi}), patch.object(
            credentials, "_validate_shared_storage", create=True,
        ):
            first = credentials.create_default_credential_repository()
            stale = credentials.create_default_credential_repository()
            self.assertEqual(first.path, Path(temp_dir) / "saved_login.json")
            stale.load()
            self.assertTrue(first.save([{"user_id": "first", "password": "test-pass"}]))
            self.assertFalse(stale.save([{"user_id": "second", "password": "test-pass"}]))
            self.assertEqual(stale.load().accounts[0]["user_id"], "first")

    def test_load_accepts_legacy_single_account_plaintext_format(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            path.write_text(
                json.dumps({"actor_no": "7", "user_id": "legacy7", "password": "legacy-password"}),
                encoding="utf-8",
            )
            repository = self.repository(path)

            snapshot = repository.load()

            self.assertEqual(snapshot.last_selected, "legacy7")
            self.assertEqual(snapshot.accounts[0]["actor_no"], "7")
            self.assertEqual(snapshot.accounts[0]["user_id"], "legacy7")
            self.assertEqual(snapshot.accounts[0]["password"], "legacy-password")
            self.assertTrue(snapshot.needs_rewrite)

    def test_invalid_file_is_backed_up_before_next_successful_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            path.write_text("{invalid-json", encoding="utf-8")
            repository = self.repository(path)

            snapshot = repository.load()
            self.assertTrue(snapshot.invalid_file)
            self.assertTrue(repository.needs_backup)

            self.assertTrue(repository.save([], ""))

            backups = list(path.parent.glob("saved_login.invalid-*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), "{invalid-json")
            self.assertFalse(repository.needs_backup)

    def test_non_object_json_is_preserved_as_invalid_account_file(self) -> None:
        for payload in ([], None, "invalid account file", 123):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "saved_login.json"
                original = json.dumps(payload)
                path.write_text(original, encoding="utf-8")
                repository = self.repository(path)

                snapshot = repository.load()

                self.assertTrue(snapshot.invalid_file)
                self.assertEqual(snapshot.accounts, [])
                self.assertEqual(path.read_text(encoding="utf-8"), original)
                self.assertTrue(repository.needs_backup)

    def test_missing_dpapi_refuses_to_persist(self) -> None:
        from app_core.credential_repository import CredentialRepository

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = CredentialRepository(path=path, app_name="SinpoSmart", dpapi=None)

            self.assertFalse(repository.save([], ""))
            self.assertFalse(path.exists())
            self.assertIn("DPAPI", repository.last_error)

    def test_encryption_failure_preserves_original_file_and_hides_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            self.assertTrue(repository.save([], ""))
            original = path.read_bytes()
            with patch.object(FakeDpapi, "CryptProtectData", side_effect=RuntimeError("secret-value")):
                saved = repository.save([{"user_id": "new-user", "password": "secret-value"}], "new-user")
            self.assertFalse(saved)
            self.assertEqual(path.read_bytes(), original)
            self.assertIn("加密", repository.last_error)
            self.assertNotIn("secret-value", repository.last_error)

    def test_replace_failure_preserves_original_file_and_cleans_owned_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            self.assertTrue(repository.save([], ""))
            original = path.read_bytes()
            with patch.object(Path, "replace", side_effect=PermissionError("secret-value")):
                saved = repository.save([{"user_id": "new-user", "password": "secret-value"}], "new-user")
            self.assertFalse(saved)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertIn("權限", repository.last_error)
            self.assertNotIn("secret-value", repository.last_error)

    def test_partial_write_failure_preserves_original_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            self.assertTrue(repository.save([], ""))
            original = path.read_bytes()

            def interrupted_dump(_payload, stream, **_kwargs):
                stream.write("{partial")
                raise OSError("synthetic disk full")

            with patch("app_core.credential_repository.json.dump", side_effect=interrupted_dump):
                self.assertFalse(repository.save([], ""))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_unreadable_saved_password_cannot_be_overwritten_by_enabling_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            self.assertTrue(repository.save([{"user_id": "old-user", "password": "old-secret"}], "old-user"))
            original = path.read_bytes()
            with patch.object(FakeDpapi, "CryptUnprotectData", side_effect=RuntimeError("synthetic decrypt failure")):
                snapshot = repository.load()
            self.assertFalse(snapshot.can_persist)
            repository.enable_persistence()
            self.assertFalse(repository.save([{"user_id": "new-user", "password": "new-secret"}], "new-user"))
            self.assertEqual(path.read_bytes(), original)
            self.assertIn("無法解密", repository.last_error)

    def test_successful_retry_clears_previous_save_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            repository = self.repository(path)
            with patch.object(Path, "replace", side_effect=PermissionError("synthetic denied")):
                self.assertFalse(repository.save([], ""))
            self.assertTrue(repository.save([], ""))
            self.assertEqual(repository.last_error, "")

    def test_notice_repository_reuses_encryption_and_keeps_duty_accounts_separate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            duty = self.repository(path)
            self.assertTrue(duty.save([{"user_id": "duty-user", "password": "duty-test-secret"}], "duty-user"))
            original = path.read_bytes()
            notice = duty.notice_repository()
            self.assertEqual(notice.path, path.with_name("notice_login.json"))
            self.assertEqual(notice.app_name, duty.app_name)
            self.assertIs(notice.dpapi, duty.dpapi)
            self.assertFalse(notice.path.exists())
            self.assertTrue(notice.save([{"user_id": "tyfd01214", "password": "notice-test-secret"}], "tyfd01214"))
            raw = notice.path.read_text(encoding="utf-8")
            self.assertNotIn("notice-test-secret", raw)
            self.assertIn("password_dpapi", raw)
            loaded = duty.notice_repository().load()
            self.assertEqual(loaded.accounts[0]["user_id"], "tyfd01214")
            self.assertEqual(loaded.accounts[0]["password"], "notice-test-secret")
            self.assertEqual(loaded.accounts[0]["actor_no"], "")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(duty.load().accounts[0]["user_id"], "duty-user")

    def test_notice_repository_without_dpapi_does_not_create_either_credential_file(self) -> None:
        from app_core.credential_repository import CredentialRepository

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            duty = CredentialRepository(path=path, app_name="SinpoSmart", dpapi=None)
            notice = duty.notice_repository()
            self.assertFalse(notice.save([{"user_id": "tyfd01214", "password": "notice-test-secret"}]))
            self.assertIn("DPAPI", notice.last_error)
            self.assertFalse(notice.path.exists())
            self.assertFalse(path.exists())

    def test_notice_repository_with_unreadable_password_preserves_original_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "saved_login.json"
            duty = self.repository(path)
            self.assertTrue(duty.save([], ""))
            duty_original = path.read_bytes()
            notice = duty.notice_repository()
            self.assertTrue(notice.save([{"user_id": "tyfd01214", "password": "notice-test-secret"}], "tyfd01214"))
            notice_original = notice.path.read_bytes()
            with patch.object(FakeDpapi, "CryptUnprotectData", side_effect=RuntimeError("synthetic decrypt failure")):
                snapshot = notice.load()
            self.assertFalse(snapshot.can_persist)
            notice.enable_persistence()
            self.assertFalse(notice.save([{"user_id": "tyfd01214", "password": "replacement-test-secret"}]))
            self.assertIn("無法解密", notice.last_error)
            self.assertEqual(notice.path.read_bytes(), notice_original)
            self.assertEqual(path.read_bytes(), duty_original)


if __name__ == "__main__":
    unittest.main()
