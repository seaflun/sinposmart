# -*- coding: utf-8 -*-
"""Windows DPAPI-backed saved-account persistence shared by both GUIs."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import tempfile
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
_DRIVE_FIXED = 3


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
