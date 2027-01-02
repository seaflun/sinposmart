# -*- coding: utf-8 -*-
"""QML-facing session state and Qt login-worker coordination."""

from __future__ import annotations

import ctypes
from functools import partial
import time
import re
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Property, QThread, QThreadPool, QTimer, QUrl, Signal, Slot

from app_core.credential_repository import (
    CredentialRepository,
    create_default_credential_repository,
)
from app_core.credential_sync_service import CredentialSyncService
from app_core.login_verifier import LoginResult, LoginVerifier, capture_login_diagnostic
from app_core.session import LoginSession, SessionState
from qt_app.models.saved_account_model import SavedAccountListModel
from qt_app.workers.credential_sync_worker import CredentialSyncWorker
from qt_app.workers.login_worker import LoginWorker


DEFAULT_LOGIN_TIMEOUT_MS = 120_000


class SessionController(QObject):
    sessionChanged = Signal()
    statusChanged = Signal()
    savedAccountSelected = Signal(str, str, str)
    errorOccurred = Signal(str)
    loginAttemptFailed = Signal(str, str, str, str)
    credentialSyncConfirmationRequested = Signal()
    noticeSettingsChanged = Signal()
    noticePasswordSaved = Signal()
    personalVerificationChanged = Signal()

    def __init__(
        self,
        state: SessionState | None = None,
        *,
        repository: CredentialRepository | None = None,
        verifier: LoginVerifier | Any | None = None,
        credential_sync_service: CredentialSyncService | None = None,
        login_timeout_ms: int = DEFAULT_LOGIN_TIMEOUT_MS,
        read_only_acceptance: bool = False,
        offline_fixture_acceptance: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = state or SessionState()
        self._repository = repository or create_default_credential_repository()
        self._verifier = verifier or LoginVerifier(defer_actor_resolution=True)
        self._credential_sync_service = credential_sync_service or CredentialSyncService()
        self._login_timeout_ms = max(1, int(login_timeout_ms))
        self._read_only_acceptance = bool(read_only_acceptance)
        self._offline_fixture_acceptance = bool(offline_fixture_acceptance)
        self._login_status = "未登入"
        self._login_status_tone = "neutral"
        self._status_base_message = "未登入"
        self._status_base_tone = "neutral"
        self._local_save_warning = ""
        self._credential_sync_warning = ""
        self._credential_sync_result = ""
        self._display_name = ""
        self._notice_settings_status = "固定帳號 tyfd01214，密碼僅供通報收取使用。"
        self._notice_password_configured = False
        self._notice_settings_state = "unconfigured"
        self._notice_settings_error_kind = ""
        self._notice_totp_import_error = ""
        self._personal_prompt_generation = -1
        self._personal_import_error = ""
        self._accounts: list[dict[str, str]] = []
        self._last_selected_identity = ""
        self._saved_accounts_model = SavedAccountListModel(self)
        self._pending_credentials: dict[int, tuple[str, str, bool, str]] = {}
        self._login_workers: dict[int, tuple[QThread, LoginWorker]] = {}
        self._login_failure_diagnostic: dict = {}
        self._credential_sync_request_id = 0
        self._credential_sync_workers: dict[int, tuple[QThread, CredentialSyncWorker]] = {}
        self._credential_sync_contexts: dict[int, tuple[int, str]] = {}
        self._shutdown_admission = False
        self._reload_accounts()

    @Property(str, notify=sessionChanged)
    def actorNo(self) -> str:
        return self._state.session.actor_no if self._state.session else ""

    @Property(str, notify=sessionChanged)
    def userId(self) -> str:
        return self._state.session.user_id if self._state.session else ""

    @Property(str, notify=sessionChanged)
    def displayName(self) -> str:
        return self._display_name

    @Property(str, notify=statusChanged)
    def loginStatus(self) -> str:
        return self._login_status

    @Property(str, notify=statusChanged)
    def loginStatusTone(self) -> str:
        """Return the semantic color category for the login-status message."""

        return self._login_status_tone

    @Property(bool, notify=sessionChanged)
    def isLoggedIn(self) -> bool:
        return bool(self._state.session and self._state.session.verified)

    @Property(bool, notify=sessionChanged)
    def isBusy(self) -> bool:
        return self._state.login_running

    @Property(bool, notify=sessionChanged)
    def hasRunningLoginWorkers(self) -> bool:
        return bool(self._login_workers)

    @Property(bool, notify=sessionChanged)
    def hasRunningWorkers(self) -> bool:
        return bool(self._login_workers or self._credential_sync_workers)

    @Property(QObject, constant=True)
    def savedAccountsModel(self) -> SavedAccountListModel:
        return self._saved_accounts_model

    def saved_account_for_automation(self, user_id: str) -> dict[str, str] | None:
        """Return one exact saved identity without changing the login selection."""

        user_id = str(user_id or "").strip()
        if user_id == "tyfd01214":
            factory = getattr(self._repository, "notice_repository", None)
            if callable(factory):
                store = factory()
                if getattr(store, "uses_shared_storage", False) or store.path.exists():
                    snapshot = store.load()
                    matches = [account for account in snapshot.accounts if account.get("user_id") == user_id]
                    return dict(matches[0]) if len(matches) == 1 and not snapshot.invalid_file else None
        matches = [
            account for account in self._accounts
            if user_id and str(account.get("user_id", "") or "").strip() == user_id
        ]
        return dict(matches[0]) if len(matches) == 1 else None

    @Property(int, notify=sessionChanged)
    def personalAccountGeneration(self) -> int:
        return self._state.generation

    @Property(bool, notify=sessionChanged)
    def personalAccountAllowed(self) -> bool:
        from app_core.credential_repository import personal_account_id

        return bool(self.isLoggedIn and not self._shutdown_admission and not self.isBusy
                    and self._state.session.login_method == "manual"
                    and self.noticeTotpAllowed and personal_account_id(self.userId))

    @Slot(result=str)
    def personalVerificationState(self) -> str:
        from app_core.credential_repository import personal_totp_record

        return personal_totp_record(self.userId)[0] if self.personalAccountAllowed else "unknown"

    @Slot(result=bool)
    def takePersonalPrompt(self) -> bool:
        if not self.personalAccountAllowed or self._personal_prompt_generation == self._state.generation:
            return False
        self._personal_prompt_generation = self._state.generation
        return self.personalVerificationState() == "new"

    @Property(bool, notify=personalVerificationChanged)
    def personalOperatorConfirmed(self) -> bool:
        return bool(self.personalAccountAllowed and self._state.session.operator_confirmed)

    @Slot(int, result=bool)
    def confirmPersonalOperator(self, generation: int) -> bool:
        if not self._personal_account_current(generation):
            return False
        self._state.session.operator_confirmed = True
        self.personalVerificationChanged.emit()
        return True

    def _personal_account_current(self, generation: int) -> bool:
        from qt_app.controllers.alarm_controller import is_active_windows_console

        return (self.personalAccountAllowed and generation == self._state.generation
                and is_active_windows_console())

    @Slot(int, result=bool)
    def emsConsent(self, generation: int) -> bool:
        from app_core.credential_repository import ems_consent

        return (self.personalOperatorConfirmed and self._personal_account_current(generation)
                and ems_consent(self.userId))

    @Slot(int, bool, result=bool)
    def setEmsConsent(self, generation: int, enabled: bool) -> bool:
        from app_core.credential_repository import set_ems_consent

        return (self.personalOperatorConfirmed and self._personal_account_current(generation)
                and set_ems_consent(self.userId, enabled))

    @Slot(int, result=bool)
    def declinePersonalTotp(self, generation: int) -> bool:
        from app_core.credential_repository import decline_personal_totp

        if (not self.personalOperatorConfirmed or not self._personal_account_current(generation)
                or not decline_personal_totp(self.userId)):
            return False
        self.personalVerificationChanged.emit()
        self._report_personal_verification()
        return True

    @Slot(int, QUrl, result=bool)
    def importPersonalTotpQr(self, generation: int, image: QUrl) -> bool:
        from app_core.credential_repository import import_personal_totp_qr, personal_totp_error_message

        self._personal_import_error = ""
        if not self.personalOperatorConfirmed or not self._personal_account_current(generation):
            return False
        path = Path(image.toLocalFile())
        if not image.isLocalFile() or image.host() or not path.is_absolute() or not re.fullmatch("[A-Za-z]:", path.drive):
            self._personal_import_error = "請選取本機磁碟上的單張圖片。"
            return False
        if not import_personal_totp_qr(self.userId, path):
            self._personal_import_error = personal_totp_error_message()
            return False
        self.personalVerificationChanged.emit()
        self._report_personal_verification()
        return True

    @Slot(result=str)
    def takePersonalImportError(self) -> str:
        message, self._personal_import_error = self._personal_import_error, ""
        return message

    def _report_personal_verification(self) -> None:
        session = self._state.session
        report = getattr(self._credential_sync_service, "report_verification", None)
        if (not self.personalAccountAllowed or not session.actor_no or not callable(report)
                or not self._credential_sync_service.enabled):
            return
        name = session.actor_name or (self._account_by_user_id(session.user_id) or {}).get("name", "")
        if not name:
            return
        status = {"saved": "saved", "declined": "not_saved", "new": "not_saved",
                  "locked": "locked"}.get(self.personalVerificationState(), "unknown")
        # Metadata only. A late login report cannot undo a more recent change.
        try:
            QThreadPool.globalInstance().start(partial(report, session.actor_no, name, status, time.time_ns()))
        except RuntimeError:
            # A status update must not interrupt the regular account sync.
            return

    @Property(bool, constant=True)
    def noticeTotpAllowed(self) -> bool:
        return not (self._read_only_acceptance or self._offline_fixture_acceptance)

    @Slot(result=bool)
    def hasNoticeTotp(self) -> bool:
        if not self.noticeTotpAllowed or self._shutdown_admission:
            return False
        from app_core.credential_repository import load_oa_totp_secret
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        return bool(load_oa_totp_secret(FIXED_NOTICE_ACCOUNT))

    @Slot(str, result=bool)
    def saveNoticeTotp(self, secret: str) -> bool:
        if not self.noticeTotpAllowed or self._shutdown_admission or not secret.strip():
            return False
        from app_core.credential_repository import save_oa_totp_secret
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        return save_oa_totp_secret(FIXED_NOTICE_ACCOUNT, secret)

    @Slot(result=bool)
    def disableNoticeTotp(self) -> bool:
        if not self.noticeTotpAllowed or self._shutdown_admission:
            return False
        from app_core.credential_repository import disable_oa_totp_secret
        from app_core.notice_collection_service import FIXED_NOTICE_ACCOUNT

        return disable_oa_totp_secret(FIXED_NOTICE_ACCOUNT)

    @Slot(QUrl, result=bool)
    def importNoticeTotpQr(self, image: QUrl) -> bool:
        self._notice_totp_import_error = ""
        if not self.noticeTotpAllowed or self._shutdown_admission:
            return False
        try:
            from app_core.credential_repository import import_notice_totp_qr

            path = Path(image.toLocalFile())
            if not image.isLocalFile() or image.host() or not path.is_absolute() or path.drive.startswith("\\\\"):
                self._notice_totp_import_error = "請從這台電腦的本機磁碟選取 QR 圖片。"
                return False
            if import_notice_totp_qr(path):
                return True
            from app_core.credential_repository import notice_totp_error_message

            self._notice_totp_import_error = notice_totp_error_message().strip()
        except Exception:
            # Keep file names and decoder errors out of Qt diagnostics.
            self._notice_totp_import_error = ""
        if not self._notice_totp_import_error:
            self._notice_totp_import_error = "匯入失敗。請確認只匯出分隊單一通報帳號，圖片清晰、完整且未分割。"
        return False

    @Slot(result=str)
    def takeNoticeTotpImportError(self) -> str:
        message, self._notice_totp_import_error = self._notice_totp_import_error, ""
        return message

    @Property(str, notify=noticeSettingsChanged)
    def noticeSettingsStatus(self) -> str:
        return self._notice_settings_status

    @Property(bool, notify=noticeSettingsChanged)
    def noticePasswordConfigured(self) -> bool:
        return self._notice_password_configured

    @Property(str, notify=noticeSettingsChanged)
    def noticeSettingsState(self) -> str:
        return self._notice_settings_state

    @Property(str, notify=noticeSettingsChanged)
    def noticeSettingsErrorKind(self) -> str:
        return self._notice_settings_error_kind

    @Slot()
    def refreshNoticeSettings(self) -> None:
        account = self.saved_account_for_automation("tyfd01214")
        configured = bool(account and account.get("password"))
        preserve_result = (
            self._notice_password_configured and configured
            and self._notice_settings_state in {"waiting", "verifying", "verified", "error"}
        )
        self._notice_password_configured = configured
        if not preserve_result:
            self._notice_settings_state = "configured" if configured else "unconfigured"
            self._notice_settings_error_kind = ""
            self._notice_settings_status = (
                "通報密碼已加密儲存，可測試登入或變更密碼。"
                if configured else "尚未設定通報密碼，請輸入後加密儲存。"
            )
        self.noticeSettingsChanged.emit()

    def set_notice_verification_status(self, message: str, state: str = "configured") -> None:
        self._notice_settings_status = str(message or "")
        self._notice_settings_state = state if state in {
            "unconfigured", "configured", "saved", "waiting", "verifying", "verified", "error"
        } else "configured"
        self._notice_settings_error_kind = "verification" if self._notice_settings_state == "error" else ""
        self.noticeSettingsChanged.emit()

    @Slot(str, result=bool)
    def saveNoticePassword(self, password: str, *, verify: bool = True) -> bool:
        if self._read_only_acceptance or self._shutdown_admission:
            return False
        factory = getattr(self._repository, "notice_repository", None)
        if not str(password or "").strip() or not callable(factory):
            self._notice_settings_status = "請輸入通報密碼；空白不會覆蓋已儲存設定。"
            self._notice_settings_state = "error"
            self._notice_settings_error_kind = "storage"
            self.noticeSettingsChanged.emit()
            return False
        store = factory()
        snapshot = store.load()
        if snapshot.invalid_file or not snapshot.can_persist:
            self._notice_settings_status = "通報密碼無法安全儲存，原有設定已保留。"
            self._notice_settings_state = "error"
            self._notice_settings_error_kind = "storage"
            self.noticeSettingsChanged.emit()
            return False
        saved = store.save([{"user_id": "tyfd01214", "password": password,
                             "display_name": "通報收取專用"}], "tyfd01214")
        self._notice_settings_status = (
            "通報密碼已加密儲存，準備驗證背景登入。"
            if saved else "通報密碼儲存失敗，原有設定已保留。"
        )
        self._notice_settings_state = "saved" if saved else "error"
        self._notice_settings_error_kind = "" if saved else "storage"
        if saved:
            self._notice_password_configured = True
        self.noticeSettingsChanged.emit()
        if saved and verify:
            self.noticePasswordSaved.emit()
        return saved

    @Slot(result="QVariantMap")
    def passwordKeyboardState(self) -> dict[str, bool]:
        """Read only keyboard modifiers; never inspect or transform password text."""

        try:
            get_key_state = ctypes.windll.user32.GetKeyState
            caps_lock = bool(get_key_state(0x14) & 1)  # VK_CAPITAL toggle bit
            shift = bool(get_key_state(0x10) & 0x8000)  # VK_SHIFT pressed bit
        except (AttributeError, OSError):
            return {"available": False}
        return {"available": True, "capsLock": caps_lock, "shift": shift, "uppercase": caps_lock != shift}

    @Slot(str, str, bool)
    def login(self, user_id: str, password: str, remember: bool = False, *, login_method: str = "manual") -> None:
        if self._offline_fixture_acceptance:
            self._set_status("離線審核 fixture 不提供登入。", tone="info")
            return
        if self._shutdown_admission or self._state.login_running:
            return
        user_id = str(user_id or "").strip()
        account = self._account_by_user_id(user_id)
        if not password and account:
            password = str(account.get("password", "") or "")
        if not user_id or not password:
            self._set_status("請輸入帳號、密碼。", error=True)
            return

        attempt_id = self._state.begin_login()
        if attempt_id is None:
            return
        self._local_save_warning = ""
        self._credential_sync_warning = ""
        self._credential_sync_result = ""
        method = "automatic" if login_method == "automatic" else "manual"
        self._pending_credentials[attempt_id] = (
            user_id, password, bool(remember) and not self._read_only_acceptance, method
        )
        self._set_status("登入中…", tone="info")

        worker = LoginWorker(
            attempt_id=attempt_id,
            verifier=self._verifier,
            actor_no="",
            user_id=user_id,
            password=password,
            actor_no_from_user_id=self._actor_no_from_user_id,
            actor_no_from_name=self._actor_no_from_name,
            staff={},
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._login_succeeded)
        worker.failed.connect(self._login_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._worker_finished)
        self._login_workers[attempt_id] = (thread, worker)
        thread.start()
        QTimer.singleShot(
            self._login_timeout_ms,
            lambda attempt=attempt_id: self._login_timed_out(attempt),
        )

    @Slot()
    def loadSavedAccounts(self) -> None:
        self._reload_accounts()

    @Slot()
    def restoreSavedAccountSelection(self) -> None:
        """Restore the released GUI's last saved account after QML binds signals."""

        account = self._account_by_identity(self._last_selected_identity)
        if account is None and self._accounts:
            account = self._accounts[0]
        if account is not None:
            self.savedAccountSelected.emit(
                str(account.get("actor_no", "") or ""),
                str(account.get("user_id", "") or ""),
                str(account.get("password", "") or ""),
            )

    @Slot(str)
    def selectSavedAccount(self, identity: str) -> None:
        account = self._account_by_identity(identity)
        if account:
            self.savedAccountSelected.emit(
                str(account.get("actor_no", "") or ""),
                str(account.get("user_id", "") or ""),
                str(account.get("password", "") or ""),
            )

    @Slot(str)
    def deleteSavedAccount(self, identity: str) -> None:
        if self._read_only_acceptance:
            self._set_status("唯讀驗收模式，不變更已儲存帳號。", error=True)
            return
        account = self._account_by_identity(identity)
        if not account:
            return
        remaining_accounts = self._sorted_accounts(
            [item for item in self._accounts if item is not account]
        )
        next_account = remaining_accounts[0] if remaining_accounts else None
        next_identity = (
            self._repository.account_identity(next_account)
            if next_account is not None
            else ""
        )
        if not self._repository.save(remaining_accounts, next_identity):
            self._set_status("無法儲存帳號：Windows DPAPI 不可用。", error=True)
            return
        self._accounts = remaining_accounts
        self._saved_accounts_model.replace_accounts(self._accounts)
        if next_account is None:
            self.savedAccountSelected.emit("", "", "")
            return
        self.savedAccountSelected.emit(
            str(next_account.get("actor_no", "") or ""),
            str(next_account.get("user_id", "") or ""),
            str(next_account.get("password", "") or ""),
        )

    @Slot()
    def prepareCredentialSync(self) -> None:
        if self._read_only_acceptance:
            self._set_status("唯讀驗收模式，不同步帳密。", error=True)
            return
        if not self.isLoggedIn:
            self._set_status("請先登入後再同步帳密。", error=True)
            return
        self.credentialSyncConfirmationRequested.emit()

    @Slot()
    def syncSavedAccounts(self) -> None:
        if self._read_only_acceptance:
            self._set_status("唯讀驗收模式，不同步帳密。", error=True)
            return
        if self._shutdown_admission:
            return
        self._start_credential_sync(notify_user=True)

    def resolve_actor_no(self, actor_no: str, actor_name: str = "") -> bool:
        """Apply the duty number resolved from the existing schedule capture."""

        if self._shutdown_admission:
            return False
        session = self._state.session
        actor_no = str(actor_no or "").strip()
        actor_name = str(actor_name or session.actor_name if session else actor_name or "").strip()
        if session is None or not session.verified or not actor_no:
            return False
        session.actor_no = actor_no
        session.actor_name = actor_name
        self._display_name = f"{actor_no}番 {actor_name}" if actor_name else f"{actor_no}番"

        self._reload_accounts()
        account = self._account_by_user_id(session.user_id)
        if session.remember or account:
            self._save_successful_account(
                actor_no=actor_no,
                user_id=session.user_id,
                password=session.password,
                display_name=self._display_name,
                actor_name=actor_name,
            )
        self._start_credential_sync(
            extra_account={
                "actor_no": actor_no,
                "user_id": session.user_id,
                "password": session.password,
                "display_name": self._display_name,
                "name": actor_name,
                "id_number": str(account.get("id_number", "") or "") if account else "",
            },
            notify_user=False,
        )
        self.set_logged_in_status()
        return True

    def set_logged_in_status(self, identity: str = "", shift_label: str = "") -> None:
        """Match the finalized legacy GUI login-status wording."""

        session = self._state.session
        if session is None or not session.verified:
            return
        identity = str(identity or "").strip() or self._login_identity()
        shift_label = str(shift_label or "").strip()
        if not shift_label:
            self._set_status(f"已登入：{identity}，正在查詢今日勤務表。")
        elif shift_label == "今日無值班時段":
            self._set_status(f"已登入：{identity}，今日無值班時段。")
        else:
            self._set_status(f"已登入：{identity}，今日值班時段：{shift_label}。")

    @Slot(str, str)
    def setOperationalStatus(self, message: str, tone: str = "warning") -> None:
        """Show a duty-operation result in the existing logged-in status row."""

        normalized = str(message or "").strip()
        if not self.isLoggedIn or not normalized:
            return
        self._status_base_message = normalized
        self._status_base_tone = str(tone or "warning")
        self._refresh_status(notify_session=False)

    @Slot()
    def logout(self) -> None:
        if self._offline_fixture_acceptance:
            self._set_status("離線審核 fixture 僅供查看。", tone="info")
            return
        self._state.clear_session()
        self._display_name = ""
        self._local_save_warning = ""
        self._credential_sync_warning = ""
        self._credential_sync_result = ""
        self._set_status("未登入", tone="neutral")

    def systemLogout(self, message: str = "系統已登出") -> None:
        """End a session initiated by an automatic system condition."""

        self._state.clear_session()
        self._display_name = ""
        self._local_save_warning = ""
        self._credential_sync_warning = ""
        self._credential_sync_result = ""
        self._set_status(str(message or "系統已登出"), tone="warning")

    @Slot()
    def prepare_shutdown_admission(self) -> None:
        self._shutdown_admission = True
        self._pending_credentials.clear()
        if self._state.timeout_login(self._state.attempt_id):
            self._display_name = ""
            self.sessionChanged.emit()

    @Slot()
    def shutdown(self) -> None:
        self.prepare_shutdown_admission()
        for attempt_id, (thread, _worker) in tuple(self._login_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(60_000):
                thread.wait()
            self._finalize_login_thread(attempt_id)
        for request_id, (thread, _worker) in tuple(self._credential_sync_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(60_000):
                thread.wait()
            self._finalize_credential_sync_thread(request_id)

    def _reload_accounts(self) -> None:
        self._local_save_warning = ""
        snapshot = self._repository.load()
        if snapshot.invalid_file:
            self._accounts = []
            self._saved_accounts_model.replace_accounts([])
            self._set_status("已儲存帳號檔無法讀取，尚未覆寫原檔。", error=True)
            return
        self._accounts = self._sorted_accounts(snapshot.accounts)
        self._last_selected_identity = str(snapshot.last_selected or "")
        self._saved_accounts_model.replace_accounts(self._accounts)
        if not self._read_only_acceptance and snapshot.can_persist and snapshot.needs_rewrite:
            if not self._repository.save(self._accounts, snapshot.last_selected):
                self._local_save_warning = self._save_failure_message()
        elif not snapshot.can_persist and getattr(self._repository, "last_error", ""):
            self._local_save_warning = self._save_failure_message()
        elif snapshot.accounts and not snapshot.can_persist:
            self._local_save_warning = "本機帳密無法解密，原帳號檔已保留。"
        if self._local_save_warning:
            self._set_status(self._status_base_message, tone="warning")

    def _account_by_identity(self, identity: str) -> dict[str, str] | None:
        identity = str(identity or "").strip()
        return next(
            (
                account
                for account in self._accounts
                if self._repository.account_identity(account) == identity
            ),
            None,
        )

    def _sorted_accounts(
        self,
        accounts: list[dict[str, str]],
    ) -> list[dict[str, str]]:
        def account_sort_key(account: dict[str, str]) -> tuple[int, str]:
            actor_no = str(account.get("actor_no", "") or "").strip()
            identity = self._repository.account_identity(account)
            return (int(actor_no), identity) if actor_no.isdigit() else (9999, identity)

        return sorted(accounts, key=account_sort_key)

    def _account_by_user_id(self, user_id: str) -> dict[str, str] | None:
        user_id = str(user_id or "").strip()
        return next(
            (
                account
                for account in self._accounts
                if str(account.get("user_id", "") or "").strip() == user_id
            ),
            None,
        )

    def _actor_no_from_user_id(self, user_id: str) -> str:
        account = self._account_by_user_id(user_id)
        return str(account.get("actor_no", "") or "").strip() if account else ""

    def saved_actor_no(self, user_id: str) -> str:
        """Return a saved duty number for provisional local-cache projection only."""

        return self._actor_no_from_user_id(user_id)

    def saved_credentials_for_actor(self, actor_no: str) -> tuple[str, str] | None:
        """Return one complete saved credential pair for an identified duty number."""

        actor_no = str(actor_no or "").strip()
        if not actor_no:
            return None
        candidates = [
            (
                str(account.get("user_id", "") or "").strip(),
                str(account.get("password", "") or ""),
            )
            for account in self._accounts
            if str(account.get("actor_no", "") or "").strip() == actor_no
            and str(account.get("user_id", "") or "").strip()
            and str(account.get("password", "") or "")
        ]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _saved_person_name(account: dict) -> str:
        name = str(account.get("name", "") or "").strip()
        if not name:
            name = re.sub(r"^\s*\d{1,2}\s*番\s*", "", str(account.get("display_name", "") or "")).strip()
            name = re.sub(r"^(?:分隊長|副分隊長|小隊長|隊員)\s+", "", name)
        return "".join(name.split())

    def saved_credentials_for_person(self, actor_no: str, actor_name: str) -> tuple[str, str] | None:
        """Match a person independently of duty numbers that change at 08:00."""

        expected_name = "".join(str(actor_name or "").split())
        if not str(actor_no or "").strip() or not expected_name:
            return None
        candidates = []
        for account in self._accounts:
            if self._saved_person_name(account) != expected_name:
                continue
            user_id = str(account.get("user_id", "") or "").strip()
            password = str(account.get("password", "") or "")
            if user_id and password:
                candidates.append((user_id, password))
        return candidates[0] if len(candidates) == 1 else None

    def _actor_no_from_name(self, name: str) -> str:
        expected = "".join(str(name or "").split())
        matches = [account for account in self._accounts if expected and self._saved_person_name(account) == expected]
        return str(matches[0].get("actor_no") or "").strip() if len(matches) == 1 else ""

    @Slot(int, object)
    def _login_succeeded(self, attempt_id: int, result: LoginResult) -> None:
        pending = self._pending_credentials.pop(attempt_id, None)
        if self._shutdown_admission or pending is None:
            return
        user_id, password, remember, login_method = pending
        session = LoginSession(
            actor_no=result.actor_no,
            user_id=result.user_id,
            password=password,
            verified=True,
            actor_name=str(result.actor_name or "").strip(),
            remember=remember,
            login_method=login_method,
            login_evidence=getattr(result, "login_evidence", None),
        )
        if not self._state.complete_login(attempt_id, session):
            return

        self._reload_accounts()
        account = self._account_by_user_id(user_id)
        actor_name = str(result.actor_name or "").strip()
        if actor_name:
            self._display_name = f"{result.actor_no}番 {actor_name}" if result.actor_no else actor_name
        elif account and account.get("display_name"):
            self._display_name = str(account["display_name"])
        elif result.actor_no:
            self._display_name = f"{result.actor_no}番"
        else:
            self._display_name = user_id

        if result.actor_no and (remember or account):
            self._save_successful_account(
                actor_no=result.actor_no,
                user_id=user_id,
                password=password,
                display_name=self._display_name,
                actor_name=actor_name,
            )
        if result.actor_no:
            self._start_credential_sync(
                extra_account={
                    "actor_no": result.actor_no,
                    "user_id": user_id,
                    "password": password,
                    "display_name": self._display_name,
                    "name": actor_name,
                    "id_number": str(account.get("id_number", "") or "") if account else "",
                },
                notify_user=False,
            )
        self.set_logged_in_status()

    @Slot(int, str)
    def _login_failed(self, attempt_id: int, message: str) -> None:
        pending = self._pending_credentials.pop(attempt_id, None)
        if pending is None or not self._state.fail_login(attempt_id):
            return
        self._display_name = ""
        self._set_status(message, error=True)
        user_id = pending[0] if pending is not None else ""
        worker_pair = self._login_workers.get(attempt_id)
        diagnostic = dict(getattr(worker_pair[1], 'failure_diagnostic', {}) or {}) if worker_pair else {}
        if not diagnostic:
            diagnostic = capture_login_diagnostic(
                None, message, user_id=user_id, password=pending[1] if pending else '',
            )
        self._emit_login_failure(user_id, message, 'login_failed', pending[3] if pending else 'unknown', diagnostic)

    def take_login_diagnostic(self) -> dict:
        diagnostic, self._login_failure_diagnostic = self._login_failure_diagnostic, {}
        return dict(diagnostic)

    def _emit_login_failure(self, user_id: str, message: str, error_code: str, method: str, diagnostic: dict) -> None:
        # Only the accepted attempt's synchronous signal delivery may consume this evidence.
        self._login_failure_diagnostic = dict(diagnostic)
        try:
            self.loginAttemptFailed.emit(user_id, message, error_code, method)
        finally:
            self._login_failure_diagnostic = {}

    def _login_timed_out(self, attempt_id: int) -> None:
        pending = self._pending_credentials.pop(attempt_id, None)
        if not self._state.timeout_login(attempt_id):
            return
        worker_pair = self._login_workers.get(attempt_id)
        if worker_pair is not None:
            worker_pair[0].requestInterruption()
        self._display_name = ""
        message = "登入逾時：請確認帳號密碼或勤務系統是否有回應。"
        self._set_status(message, error=True)
        user_id = pending[0] if pending is not None else ""
        diagnostic = capture_login_diagnostic(None, message, reason_code='login_timeout')
        self._emit_login_failure(user_id, message, 'timeout', pending[3] if pending else 'unknown', diagnostic)

    def _save_successful_account(
        self,
        *,
        actor_no: str,
        user_id: str,
        password: str,
        display_name: str,
        actor_name: str,
    ) -> None:
        if self._read_only_acceptance:
            return
        existing = self._account_by_user_id(user_id) or {}
        updated = {
            "actor_no": actor_no,
            "user_id": user_id,
            "password": password,
            "display_name": display_name,
            "name": actor_name or str(existing.get("name", "") or ""),
            "id_number": str(existing.get("id_number", "") or ""),
        }
        accounts = self._sorted_accounts([
            updated if item is existing else item
            for item in self._accounts
        ] if existing else [*self._accounts, updated])
        self._repository.enable_persistence()
        if self._repository.save(accounts, user_id):
            self._accounts = accounts
            self._last_selected_identity = user_id
            self._local_save_warning = ""
            self._saved_accounts_model.replace_accounts(self._accounts)
        else:
            self._local_save_warning = self._save_failure_message()

    def _save_failure_message(self) -> str:
        reason = getattr(self._repository, "last_error", "") or "Windows DPAPI 不可用或帳號檔無法寫入。"
        return f"本機帳密未儲存：{reason}"

    @Slot(int)
    def _worker_finished(self, attempt_id: int) -> None:
        worker_pair = self._login_workers.get(attempt_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_login_thread_finished(attempt_id)
            return
        self._finalize_login_thread(attempt_id)

    def _poll_login_thread_finished(self, attempt_id: int) -> None:
        worker_pair = self._login_workers.get(attempt_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(50, lambda: self._poll_login_thread_finished(attempt_id))
            return
        self._finalize_login_thread(attempt_id)

    def _finalize_login_thread(self, attempt_id: int) -> None:
        worker_pair = self._login_workers.pop(attempt_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.deleteLater()
        self.sessionChanged.emit()

    def _start_credential_sync(
        self,
        *,
        extra_account: dict[str, str] | None = None,
        notify_user: bool,
    ) -> None:
        if self._read_only_acceptance:
            return
        if self._shutdown_admission:
            return
        session = self._state.session
        if session is None or not session.verified or not session.user_id or not session.password:
            if notify_user:
                self._set_status("請先登入後再同步本人帳密。", error=True)
            return
        if not session.actor_no:
            if notify_user:
                self._set_status("請先確認登入者番號後再同步本人帳密。", error=True)
            return
        if extra_account is not None and (
            extra_account.get("user_id") != session.user_id
            or extra_account.get("password") != session.password
            or extra_account.get("actor_no") != session.actor_no
        ):
            return
        if not self._credential_sync_service.enabled:
            message = "尚未設定 NAS 帳密同步 URL 或 token。"
            self._credential_sync_warning = message
            self._credential_sync_result = ""
            if notify_user:
                self._set_status(message, error=True)
            elif self.isLoggedIn:
                self._set_status(f"登入成功；{message}", tone="warning")
            return
        self._report_personal_verification()
        stored = self._account_by_user_id(session.user_id)
        account = dict(extra_account or stored or {})
        account.update(
            actor_no=session.actor_no,
            user_id=session.user_id,
            password=session.password,
            display_name=self._display_name or str(account.get("display_name", "") or ""),
            name=session.actor_name or str(account.get("name", "") or ""),
        )
        saved = stored is not None and stored.get("password") == session.password
        account["duty_pc_save_status"] = (
            "saved" if saved else "failed" if self._local_save_warning else "not_saved"
        )
        accounts = [account]
        if notify_user:
            self._set_status("本人帳密同步傳送中…")

        self._credential_sync_request_id += 1
        request_id = self._credential_sync_request_id
        worker = CredentialSyncWorker(
            request_id,
            self._credential_sync_service,
            accounts,
            notify_user,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._credential_sync_succeeded)
        worker.failed.connect(self._credential_sync_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._credential_sync_worker_finished)
        self._credential_sync_workers[request_id] = (thread, worker)
        session = self._state.session
        self._credential_sync_contexts[request_id] = (
            self._state.generation,
            str(session.user_id or "").strip() if session is not None else "",
        )
        thread.start()

    def _credential_sync_is_current(self, request_id: int) -> bool:
        if self._shutdown_admission:
            return False
        context = self._credential_sync_contexts.get(request_id)
        if context is None:
            return True
        generation, user_id = context
        session = self._state.session
        current_user_id = str(session.user_id or "").strip() if session is not None else ""
        return generation == self._state.generation and user_id == current_user_id

    @Slot(int, int, bool)
    def _credential_sync_succeeded(self, request_id: int, count: int, notify_user: bool) -> None:
        if not self._credential_sync_is_current(request_id):
            return
        self._credential_sync_warning = ""
        self._credential_sync_result = f"NAS 已收到 {count} 組本人帳密。"
        if notify_user:
            self._set_status("已同步本人帳密。")
        else:
            self._refresh_status()

    @Slot(int, str, bool)
    def _credential_sync_failed(self, request_id: int, message: str, notify_user: bool) -> None:
        if not self._credential_sync_is_current(request_id):
            return
        self._credential_sync_warning = message
        self._credential_sync_result = ""
        if notify_user:
            self._set_status(message, error=True)
        elif self.isLoggedIn:
            if self._status_base_message == "未登入":
                self._status_base_message = "登入成功"
                self._status_base_tone = "success"
            self._refresh_status()

    @Slot(int)
    def _credential_sync_worker_finished(self, request_id: int) -> None:
        worker_pair = self._credential_sync_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_credential_sync_thread_finished(request_id)
            return
        self._finalize_credential_sync_thread(request_id)

    def _poll_credential_sync_thread_finished(self, request_id: int) -> None:
        worker_pair = self._credential_sync_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(
                50,
                lambda: self._poll_credential_sync_thread_finished(request_id),
            )
            return
        self._finalize_credential_sync_thread(request_id)

    def _finalize_credential_sync_thread(self, request_id: int) -> None:
        worker_pair = self._credential_sync_workers.pop(request_id, None)
        self._credential_sync_contexts.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.deleteLater()
        self.sessionChanged.emit()

    def _set_status(
        self,
        message: str,
        *,
        error: bool = False,
        tone: str = "success",
    ) -> None:
        self._status_base_message = message
        self._status_base_tone = "error" if error else tone
        self._refresh_status()
        if error:
            self.errorOccurred.emit(message)

    def _refresh_status(self, *, notify_session: bool = True) -> None:
        message = self._status_base_message
        tone = self._status_base_tone
        warnings = [self._local_save_warning]
        if self.isLoggedIn:
            warnings.append(self._credential_sync_warning)
        details = [warning for warning in warnings if warning and warning not in message]
        if self.isLoggedIn and self._local_save_warning and self._credential_sync_result:
            details.append(self._credential_sync_result)
        if details:
            message = "；".join([message, *details])
        if any(warnings) and tone != "error":
            tone = "warning"
        self._login_status = message
        self._login_status_tone = tone
        self.statusChanged.emit()
        if notify_session:
            self.sessionChanged.emit()

    def _login_identity(self) -> str:
        session = self._state.session
        if session is None:
            return "-"
        actor_name = str(session.actor_name or "").strip()
        if actor_name:
            return actor_name
        display_name = str(self._display_name or "").strip()
        if display_name:
            return display_name
        if session.actor_no:
            return f"{session.actor_no}番"
        return session.user_id
