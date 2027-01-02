# -*- coding: utf-8 -*-
"""Windows DPAPI-backed saved-account persistence shared by both GUIs."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import tempfile
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class SavedAccountsSnapshot:
    accounts: list[dict[str, str]]
    last_selected: str
    can_persist: bool
    needs_rewrite: bool = False
    invalid_file: bool = False


class CredentialRepository:
    """Read and write the existing saved_login.json contract without UI state."""

    uses_shared_storage = False

    def __init__(self, path: Path, app_name: str, dpapi: Any | None, *, dpapi_flags: int = 0) -> None:
        self.path = Path(path)
        self.app_name = app_name
        self.dpapi = dpapi
        self._dpapi_flags = dpapi_flags
        self.can_persist = dpapi is not None
        self.needs_backup = False
        self._decryption_failed = False
        self.last_error = ""

    @staticmethod
    def account_identity(account: dict[str, str]) -> str:
        return str(account.get("user_id", "") or account.get("actor_no", "") or "").strip()

    def notice_repository(self) -> CredentialRepository:
        """Keep the notice login separate while reusing the same DPAPI contract."""
        return CredentialRepository(
            path=self.path.with_name("notice_login.json"), app_name=self.app_name, dpapi=self.dpapi,
        )

    def protect_password(self, password: str) -> str:
        if not password or self.dpapi is None:
            return ""
        encrypted = self.dpapi.CryptProtectData(
            password.encode("utf-8"),
            self.app_name,
            None,
            None,
            None,
            self._dpapi_flags,
        )
        return base64.b64encode(encrypted).decode("ascii")

    def unprotect_password(self, encrypted_password: str) -> str:
        if not encrypted_password or self.dpapi is None:
            return ""
        try:
            _, decrypted = self.dpapi.CryptUnprotectData(
                base64.b64decode(encrypted_password),
                None,
                None,
                None,
                0,
            )
            return decrypted.decode("utf-8")
        except Exception:
            return ""

    def password_from_payload(self, account: dict[str, Any]) -> str:
        encrypted_password = str(account.get("password_dpapi", "") or "")
        if encrypted_password:
            password = self.unprotect_password(encrypted_password)
            if not password:
                self.can_persist = False
                self._decryption_failed = True
            return password
        return str(account.get("password", "") or "")

    def account_payload(self, account: dict[str, str]) -> dict[str, str]:
        return {
            "actor_no": str(account.get("actor_no", "") or ""),
            "user_id": str(account.get("user_id", "") or ""),
            "password_dpapi": self.protect_password(str(account.get("password", "") or "")),
            "display_name": str(account.get("display_name", "") or ""),
            "name": str(account.get("name", "") or ""),
            "id_number": str(account.get("id_number", "") or ""),
        }

    def _read_payload(self) -> Any:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def load(self) -> SavedAccountsSnapshot:
        self._decryption_failed = False
        self.can_persist = self.dpapi is not None
        if not self.path.exists():
            return SavedAccountsSnapshot([], "", self.can_persist)
        try:
            payload = self._read_payload()
            if not isinstance(payload, dict):
                raise ValueError("Saved account file must contain an object.")
        except Exception:
            self.needs_backup = True
            return SavedAccountsSnapshot([], "", self.can_persist, invalid_file=True)

        accounts = payload.get("accounts")
        legacy_format = not isinstance(accounts, list)
        if legacy_format:
            legacy_account = {
                "actor_no": str(payload.get("actor_no", "") or ""),
                "user_id": str(payload.get("user_id", "") or ""),
                "password": str(payload.get("password", "") or ""),
                "display_name": "",
            }
            accounts = [legacy_account] if legacy_account["user_id"] or legacy_account["actor_no"] else []
            payload = {
                "last_selected": legacy_account["user_id"] or legacy_account["actor_no"],
                "accounts": accounts,
            }

        normalized: list[dict[str, str]] = []
        for account in accounts:
            if not isinstance(account, dict):
                continue
            actor_no = str(account.get("actor_no", "") or "").strip()
            user_id = str(account.get("user_id", "") or "").strip()
            if not actor_no and not user_id:
                continue
            normalized.append(
                {
                    "actor_no": actor_no,
                    "user_id": user_id,
                    "password": self.password_from_payload(account),
                    "display_name": str(account.get("display_name", "") or ""),
                    "name": str(account.get("name", "") or account.get("person_name", "") or ""),
                    "id_number": str(account.get("id_number", "") or account.get("national_id", "") or ""),
                }
            )

        last_selected = str(payload.get("last_selected", "") or "")
        if not last_selected and normalized:
            last_selected = self.account_identity(normalized[0])
        needs_rewrite = legacy_format or "accounts" not in payload or payload.get("accounts") != normalized
        return SavedAccountsSnapshot(
            accounts=normalized,
            last_selected=last_selected,
            can_persist=self.can_persist,
            needs_rewrite=needs_rewrite,
        )

    def enable_persistence(self) -> None:
        if self.dpapi is not None and not self._decryption_failed:
            self.can_persist = True

    def backup_invalid_file(self) -> None:
        if not self.needs_backup or not self.path.exists():
            return
        backup_path = self.path.with_name(f"{self.path.stem}.invalid-{datetime.now():%Y%m%d-%H%M%S}.bak")
        backup_path.write_text(
            self.path.read_text(encoding="utf-8", errors="replace"),
            encoding="utf-8",
        )
        self.needs_backup = False

    def save(self, accounts: list[dict[str, str]], last_selected: str = "") -> bool:
        self.last_error = ""
        if self.dpapi is None:
            self.last_error = "Windows DPAPI 不可用。"
            return False
        if not self.can_persist:
            self.last_error = "既有帳密無法解密，原帳號檔已保留。"
            return False
        try:
            payload = {
                "last_selected": last_selected,
                "accounts": [self.account_payload(account) for account in accounts],
            }
            if self.uses_shared_storage:
                payload["protection"] = "machine"
        except Exception:
            self.last_error = "帳密加密失敗，原帳號檔已保留。"
            return False
        temporary: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.backup_invalid_file()
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.path)
        except PermissionError:
            self.last_error = "無法寫入帳號檔，請檢查檔案權限。"
            return False
        except OSError:
            self.last_error = "無法寫入帳號檔，請檢查磁碟與檔案狀態。"
            return False
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        return True


_WINDOWS_INTERACTIVE = "S-1-5-4"
_WINDOWS_ADMINS = "S-1-5-32-544"
_WINDOWS_SYSTEM = "S-1-5-18"
_WINDOWS_OWNER_RIGHTS = "S-1-3-4"
_CRYPTPROTECT_LOCAL_MACHINE = 0x4
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_DRIVE_FIXED = 3
_NOTICE_TOTP_ERROR = ContextVar("notice_totp_error", default="")
_NOTICE_TOTP_MESSAGES = {
    "file": "無法讀取圖片檔案。請確認檔案可開啟，並選擇本機的 JPG 或 PNG 圖片。",
    "size": "圖片超過限制。請使用單張、12 MB 以下且不超過 2,400 萬畫素的圖片。",
    "component": "缺少圖片辨識元件。請用完整的公務機執行包重新啟動。",
    "decode": "無法辨識 QR 碼。請使用清晰、正面且保留四周白邊的圖片。",
    "multiple": "圖片中有多個 QR 碼。請只保留分隊通報的單一移轉碼。",
    "format": "移轉格式不符或資料不完整。請從 Google Authenticator 重新匯出移轉碼。",
    "accounts": "移轉碼需為單一帳號。請只勾選分隊通報帳號重新匯出。",
    "batch": "不支援分批移轉。請只勾選分隊通報帳號，產生一張完整的移轉碼。",
    "profile": "動態碼規格不符。請確認為六位數、SHA1 的 TOTP。",
    "account": "分隊通報帳號不符。請確認選取的是分隊通報帳號。",
    "key": "設定金鑰格式不符。請使用完整 Base32 金鑰，勿輸入六位數動態碼。",
    "dpapi": "無法載入 Windows 加密元件。請用完整的公務機執行包重新啟動。",
    "encryption": "Windows 加密失敗。請確認本機加密服務正常後再試。",
    "storage": "無法寫入本機共用目錄。請確認帳密共用設定、存取權限與磁碟空間。",
}


def notice_totp_error_message() -> str:
    """Only predefined messages may reach the UI. No paths, exceptions or QR data."""
    return _NOTICE_TOTP_MESSAGES.get(_NOTICE_TOTP_ERROR.get(), "")


def _notice_totp_failure(reason: str) -> bool:
    _NOTICE_TOTP_ERROR.set(reason)
    return False


class _NoticeTotpError(ValueError):
    def __init__(self, reason: str) -> None:
        self.reason = reason


def _oa_totp_location(user_id: str) -> tuple[Path, bytes]:
    """Restrict machine-scoped TOTP to the one shared OA notice account."""
    from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

    account = user_id.strip().lower()
    if account != FIXED_NOTICE_ACCOUNT:
        raise _NoticeTotpError("account")
    store = create_default_credential_repository()
    if not store.uses_shared_storage or store.dpapi is None:
        raise PermissionError
    path = store.path.with_name("notice_totp.dpapi")
    if not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise PermissionError
    _validate_shared_storage(path.parent, path)
    if path.exists() and path.lstat().st_nlink != 1:
        raise PermissionError
    binding = hashlib.sha256(b"SinpoSmart/https://oa.tyfd.gov.tw/TOTP/v1\0" + account.encode("ascii")).digest()
    return path, binding


def _write_oa_totp(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as output:
        pending = Path(output.name)
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
        output.close()
        _validate_shared_storage(path.parent, pending, path)
        pending.replace(path)


def save_oa_totp_secret(user_id: str, secret: str) -> bool:
    """Persist the fixed notice account's Base32 key on this workstation only."""
    _NOTICE_TOTP_ERROR.set("")
    stage = "dpapi"
    try:
        import win32crypt

        stage = "key"
        if not isinstance(secret, str) or not secret.isascii() or len(secret) > 256:
            return _notice_totp_failure(stage)
        text = secret.replace(" ", "").upper()
        unpadded = text.rstrip("=")
        raw = base64.b32decode(unpadded + "=" * (-len(unpadded) % 8))
        canonical = base64.b32encode(raw).decode("ascii")
        if not 10 <= len(raw) <= 64 or text not in (canonical, canonical.rstrip("=")):
            return _notice_totp_failure(stage)
        stage = "storage"
        path, binding = _oa_totp_location(user_id)
        stage = "encryption"
        payload = hashlib.sha256(binding + raw).digest() + raw
        protected = win32crypt.CryptProtectData(
            payload, "SinpoSmart OA TOTP", binding, None, None,
            _CRYPTPROTECT_LOCAL_MACHINE | _CRYPTPROTECT_UI_FORBIDDEN,
        )
        if not protected:
            return _notice_totp_failure(stage)
        # DPAPI can accept a valid blob with trailing data. Check the complete file too.
        stage = "storage"
        _write_oa_totp(path, hashlib.sha256(protected).digest() + protected)
        return True
    except _NoticeTotpError as exc:
        return _notice_totp_failure(exc.reason)
    except Exception:
        return _notice_totp_failure(stage)


def load_oa_totp_secret(user_id: str) -> bytes | None:
    """Missing, disabled, inaccessible or invalid keys never authorize a login."""
    try:
        import win32crypt

        path, binding = _oa_totp_location(user_id)
        with path.open("rb") as source:
            data = source.read(4097)
        protected = data[32:]
        if not protected or len(data) > 4096 or data[:32] != hashlib.sha256(protected).digest():
            return None
        _, payload = win32crypt.CryptUnprotectData(
            protected, binding, None, None, _CRYPTPROTECT_UI_FORBIDDEN,
        )
        raw = payload[32:]
        if 10 <= len(raw) <= 64 and payload[:32] == hashlib.sha256(binding + raw).digest():
            return raw
    except Exception:
        return None
    return None


def disable_oa_totp_secret(user_id: str) -> bool:
    """Replace only this account's protected key with an empty tombstone."""
    _NOTICE_TOTP_ERROR.set("")
    try:
        path, _ = _oa_totp_location(user_id)
        _write_oa_totp(path, b"")
        return True
    except _NoticeTotpError as exc:
        return _notice_totp_failure(exc.reason)
    except Exception:
        return _notice_totp_failure("storage")


def _read_notice_qr(path: Path) -> str:
    """Read only the operator-selected local photo. Never follow links or save crops."""
    import io
    import cv2
    import numpy as np
    import win32file
    from PIL import Image

    if (path.suffix.lower() not in {".png", ".jpeg", ".jpg"} or not path.is_absolute()
            or ".." in path.parts or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or win32file.GetDriveType(path.anchor) != _DRIVE_FIXED):
        raise _NoticeTotpError("file")
    for entry in (*reversed(path.parents), path):
        if entry.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise _NoticeTotpError("file")
    limit = 12 * 1024 * 1024
    if not path.is_file():
        raise _NoticeTotpError("file")
    if path.stat().st_size > limit:
        raise _NoticeTotpError("size")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise _NoticeTotpError("size")
    with Image.open(io.BytesIO(data), formats=("JPEG", "PNG")) as photo:
        if photo.width * photo.height > 24_000_000 or getattr(photo, "n_frames", 1) != 1:
            raise _NoticeTotpError("size")
        photo.thumbnail((1800, 1800))
        gray = photo.convert("L")
    side = min(gray.size)
    x, y = (gray.width - side) // 2, (gray.height - side) // 2
    detector = cv2.QRCodeDetector()
    if not hasattr(detector, "detectAndDecodeMulti"):
        raise _NoticeTotpError("component")
    for frame in (gray, gray.crop((x, y, x + side, y + side)).resize((900, 900))):
        pixels = np.asarray(frame)
        _, labels, points, _ = detector.detectAndDecodeMulti(pixels)
        if len(labels) > 1 or (points is not None and len(points) > 1):
            raise _NoticeTotpError("multiple")
        label = labels[0] if labels else detector.detectAndDecode(pixels)[0]
        if label:
            return label
    return ""


def _notice_migration_fields(data: bytes, strings: set[int], numbers: set[int]) -> dict:
    """Only the two single-record migration messages. Reject repeats and unknown fields."""
    offset = 0

    def varint() -> int:
        nonlocal offset
        value = 0
        for shift in range(0, 64, 7):
            if offset >= len(data):
                raise ValueError
            part = data[offset]
            offset += 1
            if shift == 63 and part > 1:
                raise ValueError
            value |= (part & 127) << shift
            if part < 128:
                return value
        raise ValueError

    fields = {}
    while offset < len(data):
        field, wire = divmod(varint(), 8)
        if field in fields:
            if field == 1 and strings == {1}:
                raise _NoticeTotpError("accounts")
            raise ValueError
        if wire == 0 and field in numbers:
            fields[field] = varint()
        elif wire == 2 and field in strings:
            size = varint()
            if size > len(data) - offset:
                raise ValueError
            fields[field] = data[offset:offset + size]
            offset += size
        else:
            raise ValueError
    return fields


def import_notice_totp_qr(path: Path) -> bool:
    """Accept one complete Google Authenticator transfer for the fixed OA notice account."""
    from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

    return _import_oa_transfer(path, FIXED_NOTICE_ACCOUNT, personal=False)


def _import_oa_transfer(path: Path, expected: str, *, personal: bool) -> bool:
    _NOTICE_TOTP_ERROR.set("")
    try:
        uri = _read_notice_qr(path)
    except _NoticeTotpError as exc:
        return _notice_totp_failure(exc.reason)
    except ImportError:
        return _notice_totp_failure("component")
    except OSError:
        return _notice_totp_failure("file")
    except Exception:
        return _notice_totp_failure("decode")
    if not uri:
        return _notice_totp_failure("decode")
    try:
        from urllib.parse import unquote_to_bytes
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        prefix = "otpauth-migration://offline?data="
        if not uri.startswith(prefix) or len(uri) > 4096:
            return _notice_totp_failure("format")
        data = base64.b64decode(unquote_to_bytes(uri[len(prefix):]), validate=True)
        transfer = _notice_migration_fields(data, {1}, {2, 3, 4, 5})
        version = transfer.get(2)
        if version not in (1, 2):
            return _notice_totp_failure("format")
        if transfer.get(3) != 1 or transfer.get(4, 0) != 0:
            return _notice_totp_failure("batch")
        # Version 2 may include one opaque length-delimited field 8. Never use it for identification.
        strings = {1, 2, 3, 8} if version == 2 else {1, 2, 3}
        entry = _notice_migration_fields(transfer[1], strings, {4, 5, 6, 7})
        # Algorithm SHA1, six digits, time-based, no HOTP counter.
        if (entry.get(4), entry.get(5), entry.get(6), entry.get(7, 0)) != (1, 1, 2, 0):
            return _notice_totp_failure("profile")
        issuer = entry.get(3, b"").decode("utf-8").strip()
        name = entry[2].decode("utf-8").strip()
        if issuer and name.startswith(issuer + ":"):
            name = name[len(issuer) + 1:].strip()
        # The portal's v2 export can append an alphanumeric service tag.
        # Match the entire account, never a substring or an arbitrary email address.
        if version == 2 and issuer.lower() == "tyfd_gov" and "@" in name:
            account, _, tag = name.partition("@")
            if not re.fullmatch(r"[a-zA-Z0-9]{1,64}", tag) or re.search(r"tyfd[0-9]", tag.lower()):
                return _notice_totp_failure("account")
            name = account
        if name.lower() != expected:
            return _notice_totp_failure("account")
        if personal:
            if issuer.casefold() != "tyfd_gov" or not 10 <= len(entry[1]) <= 64:
                return _notice_totp_failure("profile")
            return _write_personal_totp(expected, entry[1])
        return save_oa_totp_secret(FIXED_NOTICE_ACCOUNT, base64.b32encode(entry[1]).decode("ascii"))
    except _NoticeTotpError as exc:
        return _notice_totp_failure(exc.reason)
    except Exception:
        return _notice_totp_failure("format")


def personal_account_id(user_id: str) -> str:
    from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

    account = user_id.strip().lower()
    if account != FIXED_NOTICE_ACCOUNT and re.fullmatch(r"tyfd[0-9]{5,8}", account):
        return account
    return ""


def _personal_totp_location(user_id: str) -> tuple[Path, bytes]:
    account = personal_account_id(user_id)
    if not account:
        raise _NoticeTotpError("account")
    store = create_default_credential_repository()
    if not store.uses_shared_storage or store.dpapi is None:
        raise PermissionError
    binding = hashlib.sha256(b"SinpoSmart/PersonalOA/v1\0" + account.encode("ascii")).digest()
    path = store.path.with_name("personal_oa_" + binding.hex() + ".dpapi")
    if not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise PermissionError
    _validate_shared_storage(path.parent, path)
    if path.exists() and path.lstat().st_nlink != 1:
        raise PermissionError
    return path, binding


def personal_totp_record(user_id: str) -> tuple[str, bytes | None]:
    """Shared decision, user-protected material. Never fall back to the station account."""
    try:
        import win32crypt

        path, binding = _personal_totp_location(user_id)
        try:
            with path.open("rb") as source:
                data = source.read(4097)
        except FileNotFoundError:
            return "new", None
        if data == b"declined":
            return "declined", None
        protected = data[32:]
        if not protected or len(data) > 4096 or data[:32] != hashlib.sha256(binding + protected).digest():
            return "unknown", None
        try:
            _, key = win32crypt.CryptUnprotectData(protected, binding, None, None, _CRYPTPROTECT_UI_FORBIDDEN)
        except Exception:
            return "locked", None
        if 10 <= len(key) <= 64:
            return "saved", key
    except Exception:
        pass
    return "unknown", None


def _ems_record(user_id: str):
    path, binding = _personal_totp_location(user_id)
    data = path.read_bytes()
    if personal_totp_record(user_id)[0] != "saved" or path.read_bytes() != data:
        raise PermissionError
    folder = Path(os.environ["LOCALAPPDATA"]) / "SinpoSmart" / "EmsCivilpower"
    if not re.fullmatch(r"[A-Za-z]:", folder.drive):
        raise PermissionError
    payload = hashlib.sha256(data).digest() + str(path).encode("utf8")
    return folder / (binding.hex() + ".dpapi"), b"EMS-Civilpower-v1:" + binding, payload


def ems_consent(user_id: str) -> bool:
    try:
        import win32crypt

        grant, entropy, expected = _ems_record(user_id)
        return win32crypt.CryptUnprotectData(grant.read_bytes(), entropy, None, None, 1)[1] == expected
    except Exception:
        return False


def set_ems_consent(user_id: str, enabled: bool) -> bool:
    try:
        import win32crypt
        import uuid

        grant, entropy, payload = _ems_record(user_id)
        grant.parent.mkdir(parents=True, exist_ok=True)
        data = win32crypt.CryptProtectData(payload, "EMS Civilpower", entropy, None, None, 1) if enabled else b"revoked"
        pending = grant.with_suffix("." + uuid.uuid4().hex)
        pending.write_bytes(data)
        os.replace(pending, grant)
        return grant.read_bytes() == data and (not enabled or ems_consent(user_id))
    except Exception:
        return False


def _write_personal_totp(user_id: str, key: bytes | None) -> bool:
    try:
        import win32crypt

        path, binding = _personal_totp_location(user_id)
        state, _ = personal_totp_record(user_id)
        if state not in ("new", "declined", "saved"):
            return _notice_totp_failure("storage")
        data = b"declined"
        if key is not None:
            # Current-user DPAPI only, never the station's machine-wide flag.
            protected = win32crypt.CryptProtectData(key, "SinpoSmart Personal OA", binding, None,
                                                   None, _CRYPTPROTECT_UI_FORBIDDEN)
            if not protected:
                return _notice_totp_failure("encryption")
            data = hashlib.sha256(binding + protected).digest() + protected
        _write_oa_totp(path, data)
        if personal_totp_record(user_id) == (("saved", key) if key else ("declined", None)):
            return True
    except Exception:
        pass
    return _notice_totp_failure("storage")


def decline_personal_totp(user_id: str) -> bool:
    return _write_personal_totp(user_id, None)


def import_personal_totp_qr(user_id: str, path: Path) -> bool:
    account = personal_account_id(user_id)
    if not account:
        return _notice_totp_failure("account")
    return _import_oa_transfer(path, account, personal=True)


def personal_totp_error_message() -> str:
    reason = _NOTICE_TOTP_ERROR.get()
    if reason == "profile":
        return "請只選取官方入口網的個人 Google Authenticator 移轉碼。"
    return notice_totp_error_message().replace("分隊通報", "本人入口網")


def _validate_shared_storage(directory: Path, *files: Path) -> None:
    import win32con
    import win32file
    import win32security

    if not directory.is_absolute() or ".." in directory.parts or win32file.GetDriveType(directory.anchor) != _DRIVE_FIXED:
        raise PermissionError
    for ancestor in (directory, *directory.parents):
        if ancestor.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError

    required = {_WINDOWS_ADMINS, _WINDOWS_SYSTEM, _WINDOWS_INTERACTIVE}
    permissions_change = win32con.WRITE_DAC | win32con.WRITE_OWNER | win32con.GENERIC_ALL
    guarded_directory = False
    information = win32security.DACL_SECURITY_INFORMATION | win32security.OWNER_SECURITY_INFORMATION
    for target in (directory, *files):
        is_directory = target == directory
        try:
            entry = target.lstat()
        except FileNotFoundError:
            if is_directory:
                raise
            continue
        if entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError
        if not (stat.S_ISDIR(entry.st_mode) if is_directory else stat.S_ISREG(entry.st_mode)):
            raise PermissionError
        security = win32security.GetNamedSecurityInfo(str(target), win32security.SE_FILE_OBJECT, information)
        acl = security.GetSecurityDescriptorDacl()
        if acl is None:
            raise PermissionError
        members = set()
        for index in range(acl.GetAceCount()):
            (ace_type, flags), mask, sid = acl.GetAce(index)
            principal = win32security.ConvertSidToStringSid(sid)
            if ace_type != win32security.ACCESS_ALLOWED_ACE_TYPE:
                raise PermissionError
            if principal == _WINDOWS_OWNER_RIGHTS:
                inherited = win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE
                if (mask not in {win32con.READ_CONTROL, win32con.READ_CONTROL | win32con.SYNCHRONIZE}
                        or flags & win32security.INHERIT_ONLY_ACE
                        or (is_directory and flags & inherited != inherited)):
                    raise PermissionError
            elif principal not in required or (principal == _WINDOWS_INTERACTIVE and mask & permissions_change):
                raise PermissionError
            members.add(principal)
        if members - {_WINDOWS_OWNER_RIGHTS} != required:
            raise PermissionError
        if is_directory:
            guarded_directory = _WINDOWS_OWNER_RIGHTS in members
            owner = win32security.ConvertSidToStringSid(security.GetSecurityDescriptorOwner())
            if (not security.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
                    or (not guarded_directory and owner not in {_WINDOWS_ADMINS, _WINDOWS_SYSTEM})):
                raise PermissionError
        elif guarded_directory and _WINDOWS_OWNER_RIGHTS not in members:
            raise PermissionError


class SharedCredentialRepository(CredentialRepository):
    uses_shared_storage = True

    def __init__(
        self, path: Path, app_name: str, dpapi: Any | None, *, legacy_notice_path: Path | None = None,
    ) -> None:
        super().__init__(path, app_name, dpapi, dpapi_flags=_CRYPTPROTECT_LOCAL_MACHINE)
        self._revision: bytes | None = None
        self._legacy_notice_path = legacy_notice_path

    def notice_repository(self) -> CredentialRepository:
        store = SharedCredentialRepository(self.path.with_name("notice_login.json"), self.app_name, self.dpapi)
        source = self._legacy_notice_path
        if source is None or source == store.path or store.path.exists() or not source.is_file():
            return store

        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        local = CredentialRepository(source, self.app_name, self.dpapi).load()
        accounts = [
            row for row in local.accounts
            if row.get("user_id") == FIXED_NOTICE_ACCOUNT and row.get("password")
        ]
        if (local.can_persist and not local.invalid_file and len(accounts) == 1
                and store.load().can_persist and not store.path.exists()):
            store.save(accounts, FIXED_NOTICE_ACCOUNT)
        return store

    def _read_payload(self) -> Any:
        raw = self.path.read_bytes()
        self._revision = hashlib.sha256(raw).digest()
        payload = json.loads(raw.decode("utf-8"))
        accounts = payload.get("accounts") if isinstance(payload, dict) else None
        if (not isinstance(accounts, list) or payload.get("protection") != "machine"
                or any(not isinstance(row, dict) or "password" in row
                       or not isinstance(row.get("password_dpapi"), str) for row in accounts)):
            raise ValueError("Invalid shared credential format.")
        return payload

    def load(self) -> SavedAccountsSnapshot:
        self.last_error = ""
        self._revision = None
        try:
            _validate_shared_storage(self.path.parent, self.path)
        except Exception:
            self.last_error = "\u7121\u6cd5\u4f7f\u7528\u5171\u7528\u5e33\u5bc6\u8cc7\u6599\u593e\uff0c\u8acb\u6aa2\u67e5\u8a2d\u5b9a\u53ca Windows \u6388\u6b0a\u3002"
            self.can_persist = False
            return SavedAccountsSnapshot([], "", False)
        snapshot = super().load()
        if snapshot.invalid_file:
            self.can_persist = False
            return replace(snapshot, can_persist=False)
        return replace(snapshot, needs_rewrite=False)

    def save(self, accounts: list[dict[str, str]], last_selected: str = "") -> bool:
        import msvcrt

        self.last_error = ""
        lock_path = self.path.with_suffix(".lock")
        try:
            _validate_shared_storage(self.path.parent, self.path, lock_path)
            with lock_path.open("a+b") as lock:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    current = self.path.read_bytes()
                except FileNotFoundError:
                    current = None
                revision = hashlib.sha256(current).digest() if current is not None else None
                if revision != self._revision:
                    self.last_error = "\u5171\u7528\u5e33\u5bc6\u5df2\u7531\u5176\u4ed6\u5de5\u4f5c\u968e\u6bb5\u66f4\u65b0\uff0c\u8acb\u91cd\u65b0\u958b\u555f\u7a0b\u5f0f\u3002"
                    return False
                if self.needs_backup or not super().save(accounts, last_selected):
                    return False
                self._revision = hashlib.sha256(self.path.read_bytes()).digest()
        except Exception:
            self.last_error = "\u7121\u6cd5\u5b58\u53d6\u5171\u7528\u5e33\u5bc6\uff0c\u8acb\u6aa2\u67e5\u8a2d\u5b9a\u3001Windows \u6388\u6b0a\u6216\u5176\u4ed6\u5de5\u4f5c\u968e\u6bb5\u3002"
            return False
        return True


def create_default_credential_repository(app_name: str = "SinpoSmart") -> CredentialRepository:
    try:
        import win32crypt
    except ImportError:
        win32crypt = None
    shared_directory = os.environ.get("SINPOSMART_SHARED_CREDENTIALS_DIR", "").strip()
    prepared = Path(__file__).resolve().parents[2] / "local_data" / "DutyAutomation"
    personal = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "DutyAutomation"
    if shared_directory or prepared.exists():
        directory = Path(shared_directory) if shared_directory else prepared
        return SharedCredentialRepository(
            directory / "saved_login.json", app_name, win32crypt,
            legacy_notice_path=personal / "notice_login.json",
        )
    return CredentialRepository(path=personal / "saved_login.json", app_name=app_name, dpapi=win32crypt)
