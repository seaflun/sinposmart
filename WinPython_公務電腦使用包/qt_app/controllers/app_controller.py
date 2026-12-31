# -*- coding: utf-8 -*-
"""Single QML context facade for the first Qt migration slice."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, Property, QProcess, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication

from app_core.credential_repository import CredentialRepository
from app_core.credential_sync_service import CredentialSyncService
from app_core.daily_vehicle_service import DailyVehicleService, DailyVehicleValidationError, vehicle_duty_accounts
from app_core.diagnostics_service import DiagnosticExportError, DiagnosticsService, DiagnosticSnapshot, redact_diagnostic_text
from app_core.duty_sheet_service import DutySheetRequest, DutySheetService
from app_core.duty_submission_service import (
    UNRETURNED_RETURN_QUERY_STARTED_STATUS,
    DutySubmissionRequest,
    DutySubmissionResult,
    DutySubmissionService,
)
from app_core.duty_task_projection import (
    AUTO_DUE_CATCH_UP_WINDOW,
    action_datetime,
    action_completion_key,
    action_return_pair_key,
    action_staff,
    action_summary,
    compact_action_snapshot,
    is_external_or_rest_return,
    parse_roc_date,
    target_short_label,
)
from app_core.login_verifier import LoginVerifier
from app_core.notice_collection_service import NoticeCollectionService
from app_core.operational_sync_service import (
    GUI_HEARTBEAT_INTERVAL_MS,
    HEARTBEAT_PHASES,
    GuiHeartbeatReporter,
    OperationalSyncService,
)
from app_core.civilpower_service import CivilpowerService
from qt_app.controllers.civilpower_controller import CivilpowerController
from app_core.rescue_video_service import RescueVideoService
from app_core.rest_monthly_service import RestMonthlyService
from app_core.schedule_repository import ScheduleLoadError, ScheduleRepository
from app_core.schedule_repository import business_roc_date
from app_core.schedule_capture_service import ScheduleCaptureRequest, ScheduleCaptureService
from app_core.scheduled_folder_service import ScheduledFolderService
from app_core.session import LoginSession, SessionState
from app_core.unreturned_return_queue import UnreturnedReturnQueue
from app_core.update_repository import UpdateRepository
from app_core.work_log_settings_service import WorkLogSettingsService
from qt_app.controllers.duty_controller import DutyController
from qt_app.controllers.daily_vehicle_controller import DailyVehicleController
from qt_app.controllers.duty_sheet_controller import DutySheetController
from qt_app.controllers.duty_execution_controller import DutyExecutionController
from qt_app.controllers.rest_monthly_controller import RestMonthlyController
from qt_app.controllers.rescue_desk_controller import RescueDeskController
from qt_app.controllers.rescue_video_controller import RescueVideoController
from qt_app.controllers.session_controller import SessionController
from qt_app.controllers.tool_controller import ToolController
from qt_app.controllers.tray_controller import TrayController
from qt_app.controllers.update_controller import UpdateController
from qt_app.controllers.work_log_settings_controller import WorkLogSettingsController
from qt_app.controllers.alarm_controller import AlarmController, is_active_windows_console
from qt_app.controllers.notice_collection_controller import NoticeCollectionController
from qt_app.workers.operational_sync_worker import OperationalSyncWorker
from qt_app.workers.schedule_capture_worker import ScheduleCaptureWorker
from qt_app.workers.scheduled_folder_worker import ScheduledFolderWorker
from qt_app.workers.duty_sheet_worker import DutySheetWorker


BACKGROUND_MANUAL_PREWARM_WINDOW = timedelta(minutes=1)


@dataclass
class _BackgroundManualChain:
    request: DutySubmissionRequest
    return_action_index: int | None
    phase: str = "departure_waiting"
    active_request_id: int | None = None
    prewarmed_phase: str = ""


class AppController(QObject):
    diagnosticsChanged = Signal()
    diagnosticsStatusRequested = Signal(str)
    nativeTitleBarRequested = Signal(QObject)
    dutyActionFailed = Signal(str, str)
    dutyActionRecovered = Signal(str)
    loginFailureChanged = Signal()

    def __init__(
        self,
        *,
        repository: CredentialRepository | None = None,
        verifier: LoginVerifier | None = None,
        credential_sync_service: CredentialSyncService | None = None,
        schedule_repository: ScheduleRepository | None = None,
        unreturned_return_queue: UnreturnedReturnQueue | None = None,
        tool_controller: ToolController | None = None,
        tray_controller: TrayController | None = None,
        update_repository: UpdateRepository | None = None,
        duty_sheet_service: DutySheetService | None = None,
        rest_monthly_service: RestMonthlyService | None = None,
        daily_vehicle_service: DailyVehicleService | None = None,
        civilpower_service: CivilpowerService | None = None,
        rescue_video_service: RescueVideoService | None = None,
        diagnostics_service: DiagnosticsService | None = None,
        operational_sync_service: OperationalSyncService | None = None,
        duty_submission_service: DutySubmissionService | None = None,
        schedule_capture_service: ScheduleCaptureService | None = None,
        work_log_settings_service: WorkLogSettingsService | None = None,
        scheduled_folder_service: ScheduledFolderService | None = None,
        notice_collection_service: NoticeCollectionService | None = None,
        read_only_acceptance: bool = False,
        offline_fixture_acceptance: bool = False,
        automatic_tools_enabled: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._offline_fixture_acceptance = bool(offline_fixture_acceptance)
        self._read_only_acceptance = bool(
            read_only_acceptance or self._offline_fixture_acceptance
        )
        self._session_state = SessionState()
        self._session_controller = SessionController(
            self._session_state,
            repository=repository,
            verifier=verifier,
            credential_sync_service=credential_sync_service,
            read_only_acceptance=self._read_only_acceptance,
            offline_fixture_acceptance=self._offline_fixture_acceptance,
            parent=self,
        )
        package_root = Path(__file__).resolve().parents[2]
        self._alarm_controller = AlarmController(
            package_root.parent / "local_data" / "DutyAutomation" / "alarms.json",
            package_root / "qt_app" / "assets" / "alarm-canon.wav",
            enabled=not self._read_only_acceptance,
            parent=self,
        )
        self._rescue_desk_controller = RescueDeskController.for_public_pc(
            lambda: (
                self._session_controller.isLoggedIn
                and bool(self._session_controller.actorNo)
                and not self._read_only_acceptance
                and not self._worker_admissions_closed
            ),
            self,
            background_allowed=lambda: not self._read_only_acceptance and not self._worker_admissions_closed,
        )
        self._diagnostics_service = diagnostics_service or DiagnosticsService(package_root)
        self._diagnostics_status = ""
        self._operational_sync_service = operational_sync_service or OperationalSyncService(package_root)
        self._operational_sync_request_id = 0
        self._operational_sync_workers: dict[int, tuple[QThread, OperationalSyncWorker]] = {}
        self._operational_sync_queue: deque[tuple[int, str, str, dict, dict]] = deque()
        self._operational_sync_shutting_down = False
        self._active_tool_runs: dict[str, tuple[str, str, str]] = {}
        self._automatic_tools_enabled = automatic_tools_enabled
        self._automatic_tool_record: dict | None = None
        self._automatic_tool_started = False
        self._automatic_prepared_request: DutySheetRequest | None = None
        self._automatic_verified_context: tuple | None = None
        self._automatic_prepare_id = 0
        self._automatic_prepare_workers: dict[int, tuple[QThread, DutySheetWorker]] = {}
        self._tool_run_actors: dict[str, dict[str, str]] = {}
        self._tool_run_contexts: dict[str, dict[str, str]] = {}
        self._tool_run_sessions: dict[str, tuple[int, str]] = {}
        self._tool_run_secrets: dict[str, tuple[str, ...]] = {}
        self._shutdown_terminal_tool_runs: set[str] = set()
        self._schedule_capture_service = schedule_capture_service or ScheduleCaptureService(package_root)
        self._schedule_repository = schedule_repository or ScheduleRepository(package_root / "runtime_outputs")
        self._duty_controller = DutyController(
            self,
            repository=self._schedule_repository,
            capture_service=self._schedule_capture_service,
            unreturned_return_queue=unreturned_return_queue,
            read_only_acceptance=self._read_only_acceptance,
            offline_fixture_acceptance=self._offline_fixture_acceptance,
        )
        self._tool_controller = tool_controller or ToolController(
            package_root,
            read_only_acceptance=self._read_only_acceptance,
            parent=self,
        )
        if self._tool_controller.parent() is None:
            self._tool_controller.setParent(self)
        self._tray_controller = tray_controller or TrayController(
            QApplication.instance(),
            parent=self,
        )
        if self._tray_controller.parent() is None:
            self._tray_controller.setParent(self)
        self._update_controller = UpdateController(
            update_repository or UpdateRepository(package_root / "VERSION.txt"),
            read_only_acceptance=self._read_only_acceptance,
            parent=self,
        )
        self._duty_sheet_controller = DutySheetController(
            self._session_state,
            duty_sheet_service or DutySheetService(package_root),
            self,
            read_only_acceptance=self._read_only_acceptance,
            schedule_repository=self._schedule_repository,
        )
        self._rest_monthly_controller = RestMonthlyController(
            self._session_state,
            rest_monthly_service or RestMonthlyService(
                package_root, overtime_request=lambda payload: self._operational_sync_service.overtime_request(payload),
            ),
            self,
            read_only_acceptance=self._read_only_acceptance,
        )
        self._civilpower_controller = CivilpowerController(
            self._session_state, civilpower_service or CivilpowerService(package_root), self,
            read_only_acceptance=self._read_only_acceptance,
        )
        self._session_controller.sessionChanged.connect(self._civilpower_controller.stateChanged)
        self._session_controller.personalVerificationChanged.connect(self._civilpower_controller.stateChanged)
        self._daily_vehicle_controller = DailyVehicleController(
            self._session_state,
            daily_vehicle_service or DailyVehicleService(package_root),
            self,
            read_only_acceptance=self._read_only_acceptance,
            accounts_for_date=self._daily_vehicle_accounts if daily_vehicle_service is None else None,
        )
        self._rescue_video_controller = RescueVideoController(
            rescue_video_service or RescueVideoService(package_root),
            self,
            session_state=self._session_state,
            read_only_acceptance=self._read_only_acceptance,
        )
        self._duty_submission_service = duty_submission_service or DutySubmissionService(package_root)
        self._duty_execution_controller = DutyExecutionController(
            self._duty_submission_service,
            self,
        )
        self._work_log_settings_controller = WorkLogSettingsController(
            work_log_settings_service or WorkLogSettingsService(),
            self,
            read_only_acceptance=self._read_only_acceptance,
        )
        self._scheduled_folder_service = scheduled_folder_service
        self._scheduled_folder_timer: QTimer | None = None
        self._scheduled_folder_request_id = 0
        self._scheduled_folder_workers: dict[int, tuple[QThread, ScheduledFolderWorker]] = {}
        if self._scheduled_folder_service is not None:
            self._scheduled_folder_timer = QTimer(self)
            self._scheduled_folder_timer.setInterval(1_000)
            self._scheduled_folder_timer.timeout.connect(self._check_scheduled_folders)
            self._scheduled_folder_timer.start()
        self._synced_actor_no = ""
        self._synced_user_id = ""
        self._synced_session_generation = -1
        self._notice_signing_login_at: datetime | None = None
        self._last_login_actor_no = ""
        self._last_login_user_id = ""
        self._last_login_display_name = ""
        self._provisional_actor_no = ""
        self._actor_identity_pending = False
        self._logout_pending = False
        self._login_failure_message = ""
        self._login_failure_exit_requested = False
        self._login_failure_exit_timer = QTimer(self)
        self._login_failure_exit_timer.setInterval(250)
        self._login_failure_exit_timer.timeout.connect(self._finish_login_failure_exit)
        self._pending_logout_message = ""
        self._pending_logout_method = "unknown"
        self._pending_auto_login_actor_no = ""
        self._pending_auto_login_name = ""
        self._pending_update_auto_login = False
        self._update_login_notice_retries = 40
        self._pending_update_logout = False
        self._logout_waiting_for_update = False
        self._auto_login_marker_path = self._auto_login_marker_file(package_root)
        self._restore_auto_login_marker()
        self._update_shutdown_started = False
        self._update_shutdown_prepared = False
        self._worker_admissions_closed = False
        self._allow_shutdown_operational_sync = False
        self._pending_live_refresh_generation: int | None = None
        self._pending_fire_day_refresh = ""
        self._operational_staff: dict[str, dict] = {}
        self._last_hourly_refresh_key = ""
        self._last_schedule_snapshot_signature = ""
        self._duty_mode_active = True
        self._notice_collection_controller = NoticeCollectionController(
            notice_collection_service or NoticeCollectionService(package_root),
            self._session_controller.saved_account_for_automation,
            self._notice_collection_busy_reason,
            schedule_repository or ScheduleRepository(package_root / "runtime_outputs"),
            self,
            read_only_acceptance=self._read_only_acceptance,
            responsibility_provider=getattr(self._duty_controller, "notice_responsibility", None),
            signing_backfill_provider=self._notice_signing_backfill,
            reminder_actor_provider=lambda: self._session_controller.actorNo
                if self._session_controller.isLoggedIn and self._duty_mode_active else "",
            reminder_state_path=package_root / "runtime_outputs" / "notice_collection" / "reminder.json",
            reminder_active_console=is_active_windows_console,
        )
        self._notice_collection_controller.reminderChanged.connect(
            lambda: self._alarm_controller.setNoticeReminderActive(
                bool(self._notice_collection_controller.handoffReminder.get("visible"))
            )
        )
        self._alarm_controller.setNoticeReminderActive(
            bool(self._notice_collection_controller.handoffReminder.get("visible"))
        )
        self._remote_notice_verification_request = ""
        self._session_controller.noticePasswordSaved.connect(self._remote_notice_manual_override)
        self._session_controller.noticePasswordSaved.connect(self._notice_collection_controller.verifyLogin)
        self._notice_collection_controller.reportReady.connect(self._notice_collection_report_ready)
        self._notice_collection_controller.verificationStatusChanged.connect(
            lambda: self._session_controller.set_notice_verification_status(
                self._notice_collection_controller.verificationStatus,
                self._notice_collection_controller.verificationState,
            )
        )
        self._notice_collection_controller.verificationStatusChanged.connect(self._remote_notice_verification_changed)
        self._start_background_timers(automatic_tools_enabled)
        self._connect_session_signals()
        self._connect_tool_signals()
        self._connect_execution_signals()
        self._start_overtime_and_heartbeat()

    def _start_background_timers(self, automatic_tools_enabled: bool) -> None:
        self._background_manual_chains: dict[str, _BackgroundManualChain] = {}
        self._background_manual_workers: dict[
            int,
            tuple[str, str, DutySubmissionRequest],
        ] = {}
        self._background_manual_request_id = 0
        self._background_manual_timer = QTimer(self)
        self._background_manual_timer.setInterval(1_000)
        self._background_manual_timer.timeout.connect(self._check_background_manual_chains)
        self._background_manual_timer.start()
        self._hourly_refresh_timer = QTimer(self)
        self._hourly_refresh_timer.setInterval(60_000)
        self._hourly_refresh_timer.timeout.connect(self._refresh_hourly_live_schedule)
        self._hourly_refresh_timer.start()
        self._board_retry_timer = QTimer(self)
        self._board_retry_timer.setInterval(60_000)
        self._board_retry_timer.timeout.connect(self._retry_current_duty_board)
        self._board_retry_timer.start()
        self._diagnostic_retry_timer = QTimer(self)
        self._diagnostic_retry_timer.setInterval(60_000)
        self._diagnostic_retry_timer.timeout.connect(self._retry_diagnostic_uploads)
        if not self._read_only_acceptance:
            self._diagnostic_retry_timer.start()
            QTimer.singleShot(15_000, self._retry_diagnostic_uploads)
        self._notice_credentials_timer = QTimer(self)
        self._notice_credentials_timer.setInterval(60_000)
        self._notice_credentials_timer.timeout.connect(self._poll_remote_notice_credentials)
        if not self._read_only_acceptance:
            self._notice_credentials_timer.start()
            QTimer.singleShot(15_000, self._poll_remote_notice_credentials)
        self._tomorrow_schedule_request_id = 0
        self._tomorrow_schedule_workers: dict[int, tuple[QThread, ScheduleCaptureWorker]] = {}
        self._tomorrow_schedule_contexts: dict[int, tuple[int, str, str, str]] = {}
        self._tomorrow_schedule_timer = QTimer(self)
        self._tomorrow_schedule_timer.setInterval(30_000)
        self._tomorrow_schedule_timer.timeout.connect(self._capture_evening_tomorrow_schedule)
        self._tomorrow_schedule_timer.start()
        QTimer.singleShot(15_000, self._capture_evening_tomorrow_schedule)
        self._automatic_tools_timer = QTimer(self)
        self._automatic_tools_timer.setInterval(1_000)
        self._automatic_tools_timer.timeout.connect(self._check_daily_automatic_tools)
        if automatic_tools_enabled and not self._read_only_acceptance:
            self._automatic_tools_timer.start()

    def _connect_session_signals(self) -> None:
        self._tool_controller.automaticNotice.connect(self._record_automatic_notice)
        self._session_controller.sessionChanged.connect(self._sync_session_actor)
        self._session_controller.sessionChanged.connect(self._notice_collection_controller.refreshReminder)
        self._session_controller.loginAttemptFailed.connect(self._login_attempt_failed)
        self._duty_controller.liveScheduleCaptured.connect(self._live_schedule_captured)
        self._duty_controller.liveSnapshotCaptured.connect(self._live_snapshot_captured)
        self._duty_controller.liveCaptureFailed.connect(self._live_capture_failed)
        self._duty_controller.cachedScheduleLoaded.connect(self._cached_schedule_loaded)
        self._duty_controller.liveScheduleCaptured.connect(self._notice_collection_controller.set_schedule_data)
        self._duty_controller.cachedScheduleLoaded.connect(self._notice_collection_controller.set_schedule_data)
        self._duty_controller.fireDayChanged.connect(self._refresh_after_fire_day_change)
        self._duty_controller.fireDayChanged.connect(self._tool_controller.refreshDailyCompletion)
        self._duty_controller.dueTasksAvailable.connect(self._enqueue_due_tasks)
        self._duty_controller.dueExistingTasksAvailable.connect(self._mark_due_existing_tasks)
        self._duty_controller.handoffPrewarmRequested.connect(self._prewarm_handoff_entry_browser)
        self._duty_controller.handoffWorkPrewarmRequested.connect(self._prewarm_handoff_work_browser)
        self._duty_controller.autoLogoutRequested.connect(self._auto_logout)
        self._duty_controller.reloginRequired.connect(self._force_logout)
        self._duty_controller.credentialsRejected.connect(self._credentials_rejected)
        self._duty_controller.sessionExpired.connect(self._website_session_expired)
        self._duty_controller.manualSubmissionRequested.connect(self._enqueue_manual_tasks)
        self._duty_controller.manualWaitingScheduled.connect(self._register_background_manual_waiting)
        self._duty_controller.manualWaitingCancelled.connect(self._cancel_background_manual_waiting)
        self._duty_controller.externalReturnQueueManualSubmissionRequested.connect(
            self._enqueue_queued_external_return_manual_submission
        )
        self._duty_controller.externalReturnRecoveryDue.connect(
            self._enqueue_external_return_recovery
        )
        self._duty_controller.unreturnedReturnEvent.connect(self._publish_unreturned_return_event)
        self._update_controller.unreturnedCancellationsReceived.connect(self._duty_controller.cancel_unreturned_records)
        self._update_controller.stateChanged.connect(self._resume_auto_login_after_logout_update)
        self._duty_controller.scheduleChanged.connect(self._retry_pending_live_refresh)
        self._work_log_settings_controller.settingsSaved.connect(self._refresh_after_settings_save)
        self._duty_execution_controller.allLanesUnavailable.connect(self._handle_execution_unavailable)

    def _connect_tool_signals(self) -> None:
        self._duty_sheet_controller.runStarted.connect(
            lambda: self._tool_run_started("duty_sheet", "勤務表登打")
        )
        self._duty_sheet_controller.runSucceeded.connect(
            lambda message: self._tool_run_finished("duty_sheet", "勤務表登打", message)
        )
        self._duty_sheet_controller.runFailed.connect(
            lambda message: self._tool_run_failed("duty_sheet", "勤務表登打", message)
        )
        self._rest_monthly_controller.runStarted.connect(
            lambda tool_id: self._tool_run_started(tool_id, self._tool_label(tool_id))
        )
        self._rest_monthly_controller.runSucceeded.connect(
            lambda tool_id, message: self._tool_run_finished(tool_id, self._tool_label(tool_id), message)
        )
        self._rest_monthly_controller.runFailed.connect(
            lambda tool_id, message: self._tool_run_failed(tool_id, self._tool_label(tool_id), message)
        )
        self._civilpower_controller.runStarted.connect(
            lambda: self._tool_run_started("civilpower", "民力系統")
        )
        self._civilpower_controller.runSucceeded.connect(
            lambda message: self._tool_run_finished("civilpower", "民力系統", message)
        )
        self._civilpower_controller.runFailed.connect(
            lambda message: self._tool_run_failed("civilpower", "民力系統", message)
        )
        self._daily_vehicle_controller.runStarted.connect(
            lambda: self._tool_run_started("daily_vehicle", "車輛保養清點")
        )
        self._daily_vehicle_controller.runSucceeded.connect(
            lambda message: self._tool_run_finished("daily_vehicle", "車輛保養清點", message)
        )
        self._daily_vehicle_controller.runFailed.connect(
            lambda message: self._tool_run_failed("daily_vehicle", "車輛保養清點", message)
        )
        self._rescue_video_controller.preflightStarted.connect(
            lambda: self._tool_run_started(
                "rescue_video_preflight", "救護行車紀錄器前置檢查", mode="preflight"
            )
        )
        self._rescue_video_controller.preflightSucceeded.connect(
            lambda message: self._tool_run_finished(
                "rescue_video_preflight", "救護行車紀錄器前置檢查", message, notify=False,
                snapshot_extra=self._rescue_video_controller.completed_preflight_details(),
            )
        )
        self._rescue_video_controller.preflightFailed.connect(
            lambda message: self._tool_run_failed(
                "rescue_video_preflight", "救護行車紀錄器前置檢查", message,
                mode="preflight", notify=False,
                snapshot_extra=self._rescue_video_controller.completed_preflight_details(),
            )
        )
        self._rescue_video_controller.runStarted.connect(
            lambda mode: self._tool_run_started("rescue_video", "救護行車紀錄器", mode=mode)
        )
        self._rescue_video_controller.runSucceeded.connect(
            self._rescue_video_run_succeeded
        )
        self._rescue_video_controller.runFailed.connect(
            lambda mode, message: self._tool_run_failed(
                "rescue_video",
                "救護行車紀錄器",
                message,
                mode=mode,
                notify=False,
                snapshot_extra=self._rescue_video_controller.completed_preflight_details(),
            )
        )

    def _connect_execution_signals(self) -> None:
        self._duty_execution_controller.submissionQueued.connect(self._submission_queued)
        self._duty_execution_controller.submissionStarted.connect(self._submission_started)
        self._duty_execution_controller.submissionProgress.connect(self._submission_progress)
        self._duty_execution_controller.submissionFinished.connect(self._submission_finished)
        self._duty_execution_controller.submissionFailed.connect(self._submission_failed)
        self._duty_execution_controller.prewarmFailed.connect(self._prewarm_failed)
        self._duty_execution_controller.submissionCancelled.connect(self._submission_cancelled)
        self._duty_execution_controller.submissionFinished.connect(self._background_manual_submission_succeeded)
        self._duty_execution_controller.submissionFailed.connect(self._background_manual_submission_failed)
        self._duty_execution_controller.submissionCancelled.connect(self._background_manual_submission_cancelled)
        self._duty_execution_controller.stateChanged.connect(self._finish_pending_logout)
        self._tray_controller.setStopGuard(self._stop_block_reason)
        self._tray_controller.stateChanged.connect(self._stop_alarms_on_quit)
        self._update_controller.setStopGuard(self._stop_block_reason)

    def _start_overtime_and_heartbeat(self) -> None:
        from qt_app.overtime_dialog import OvertimeAgent

        self._overtime_agent = OvertimeAgent(self)
        self._heartbeat_stopped = False
        self._heartbeat_reporter = None
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.setInterval(GUI_HEARTBEAT_INTERVAL_MS)
        self._heartbeat_timer.timeout.connect(self._pulse_gui_heartbeat)
        if not self._read_only_acceptance:
            self._heartbeat_reporter = GuiHeartbeatReporter(
                self._operational_sync_service,
                component="gui",
                app_version=self._update_controller.currentVersion,
            )
            self._heartbeat_timer.start()
            QTimer.singleShot(0, lambda: self._pulse_gui_heartbeat(starting=True))

    def _pulse_gui_heartbeat(self, *, starting: bool = False, stopping: bool = False) -> None:
        if self._heartbeat_stopped or self._heartbeat_reporter is None:
            return
        fields = {}
        describe_update = getattr(self._update_controller, "heartbeat_fields", None)
        if callable(describe_update):
            try:
                value = describe_update()
                if isinstance(value, dict):
                    fields = value
            except Exception:
                pass
        login_state = ("logging_in" if self._session_controller.isBusy else
                       "logged_in" if self._session_controller.isLoggedIn else "logged_out")
        phase = fields.get("phase", "unknown")
        if not isinstance(phase, str) or phase not in HEARTBEAT_PHASES:
            phase = "unknown"
        if stopping:
            state, phase = "stopping", "stopping"
        elif starting:
            state, phase = "starting", "startup"
        elif self._update_shutdown_started or phase in {
            "preparing", "staged", "waiting_handoff", "waiting_parent", "preflight", "waiting_busy", "applying",
        }:
            state = "updating"
            if phase == "unknown":
                phase = "waiting_parent"
        else:
            state = "busy" if self._stop_block_reason() else "idle"
            if phase in {"unknown", "idle", "startup"}:
                phase = state
        self._heartbeat_reporter.pulse(
            state=state,
            login_state=login_state,
            phase=phase,
            update_request_id=fields.get("update_request_id", ""),
            target_version=fields.get("target_version", ""),
            result_code="closed" if stopping else "",
        )

    @Property(str, notify=loginFailureChanged)
    def loginFailureMessage(self) -> str:
        return self._login_failure_message

    @Property(QObject, constant=True)
    def sessionController(self) -> SessionController:
        return self._session_controller

    @Property(QObject, constant=True)
    def rescueDeskController(self) -> RescueDeskController:
        return self._rescue_desk_controller

    @Property(QObject, constant=True)
    def dutyController(self) -> DutyController:
        return self._duty_controller

    @Property(QObject, constant=True)
    def toolController(self) -> ToolController:
        return self._tool_controller

    @Property(QObject, constant=True)
    def trayController(self) -> TrayController:
        return self._tray_controller

    @Property(QObject, constant=True)
    def updateController(self) -> UpdateController:
        return self._update_controller

    @Property(QObject, constant=True)
    def dutySheetController(self) -> DutySheetController:
        return self._duty_sheet_controller

    @Property(QObject, constant=True)
    def restMonthlyController(self) -> RestMonthlyController:
        return self._rest_monthly_controller

    @Property(QObject, constant=True)
    def civilpowerController(self) -> CivilpowerController:
        return self._civilpower_controller

    @Property(QObject, constant=True)
    def dailyVehicleController(self) -> DailyVehicleController:
        return self._daily_vehicle_controller

    @Property(QObject, constant=True)
    def rescueVideoController(self) -> RescueVideoController:
        return self._rescue_video_controller

    @Property(QObject, constant=True)
    def dutyExecutionController(self) -> DutyExecutionController:
        return self._duty_execution_controller

    @Property(QObject, constant=True)
    def workLogSettingsController(self) -> WorkLogSettingsController:
        return self._work_log_settings_controller

    @Property(QObject, constant=True)
    def alarmController(self) -> AlarmController:
        return self._alarm_controller

    @Property(QObject, constant=True)
    def noticeCollectionController(self) -> NoticeCollectionController:
        return self._notice_collection_controller

    @Property(bool, constant=True)
    def readOnlyAcceptance(self) -> bool:
        return self._read_only_acceptance

    @Property(bool, constant=True)
    def offlineFixtureAcceptance(self) -> bool:
        return self._offline_fixture_acceptance

    @Property(str, notify=diagnosticsChanged)
    def diagnosticsStatus(self) -> str:
        return self._diagnostics_status

    @Slot(QObject)
    def configureNativeTitleBar(self, window: QObject) -> None:
        """Request the platform shell to style one QML-owned native window."""

        if window is not None:
            self.nativeTitleBarRequested.emit(window)

    @Slot()
    def exportIssuePackage(self) -> None:
        if self._read_only_acceptance:
            self._diagnostics_status = "唯讀驗收模式，不匯出問題包。"
            self.diagnosticsChanged.emit()
            self.diagnosticsStatusRequested.emit(self._diagnostics_status)
            return
        try:
            package_path = self._diagnostics_service.export(
                DiagnosticSnapshot(
                    login_status=self._session_controller.loginStatus,
                    duty_status=self._duty_controller.scheduleStatus,
                    target_date=self._duty_controller.targetDateText,
                    session_actor=self._session_controller.actorNo,
                    session_verified=self._session_controller.isLoggedIn,
                ),
                secrets=(self._session_state.session.password,) if self._session_state.session else (),
            )
        except DiagnosticExportError as exc:
            self._diagnostics_status = str(exc)
            self.diagnosticsChanged.emit()
            self.diagnosticsStatusRequested.emit(self._diagnostics_status)
            return
        self._diagnostics_status = f"問題包已匯出：{package_path.name}"
        if self._queue_diagnostic_package(package_path):
            self._diagnostics_status += "；已排入 NAS 背景上傳。"
        self.diagnosticsChanged.emit()
        self.diagnosticsStatusRequested.emit(self._diagnostics_status)

    def _queue_diagnostic_package(self, package_path: Path) -> bool:
        queue = getattr(self._operational_sync_service, "queue_diagnostic_package", None)
        if self._read_only_acceptance or not callable(queue):
            return False
        try:
            queue(package_path)
        except Exception as exc:
            self._operational_sync_service.record_unhandled_failure("diagnostic_drain", exc)
            self._diagnostics_status = "問題包已保存本機，尚未排入 NAS 上傳。"
            self.diagnosticsChanged.emit()
            return False
        self._start_operational_sync("diagnostic_drain")
        return True

    def _retry_diagnostic_uploads(self) -> None:
        if (self._read_only_acceptance or self._worker_admissions_closed
                or self._operational_sync_shutting_down):
            return
        if getattr(self._operational_sync_service, "has_pending_diagnostics", False) is True:
            self._start_operational_sync("diagnostic_drain")

    @Slot(result=bool)
    def recordUpdateLogout(self) -> bool:
        """Durably queue the update logout before the updater may stop this process."""

        if self._read_only_acceptance:
            return False
        session = self._session_state.session
        actor_no = (
            str(session.actor_no or "").strip()
            if session is not None and session.verified
            else ""
        ) or self._last_login_actor_no
        user_id = (
            str(session.user_id or "").strip()
            if session is not None and session.verified
            else ""
        ) or self._last_login_user_id
        display_name = (
            self._session_controller.displayName
            if session is not None and session.verified
            else self._last_login_display_name
        )
        if not actor_no and not user_id:
            return False
        self._operational_sync_service.enqueue_event(
            "logout",
            status="ok",
            trigger_type="update",
            actor_no=actor_no,
            user_id=user_id,
            display_name=self._operational_display_name(actor_no, display_name),
            content="更新前登出",
            snapshot={"logout_method": "update"},
            durable_only=True,
        )
        return True

    @Slot(result=str)
    def prepareUpdateShutdown(self) -> str:
        """Return the updater handshake result without risking an in-flight task."""

        if self._read_only_acceptance:
            return "failed"
        if self._update_shutdown_prepared:
            return "ready"
        if not self._update_shutdown_started:
            block_reason = self._stop_block_reason()
            if block_reason:
                self._update_controller.deferUpdate(block_reason)
                return "busy"
            session = self._session_state.session
            has_identity = bool(
                (session is not None and session.verified)
                or self._last_login_actor_no
                or self._last_login_user_id
            )
            if has_identity:
                try:
                    if not self.recordUpdateLogout():
                        return "failed"
                except Exception:
                    return "failed"
            try:
                self._persist_auto_login_marker(self._pending_auto_login_actor_no)
            except OSError:
                return "failed"
            self._pending_live_refresh_generation = None
            self._update_shutdown_started = True
        if not self._close_worker_admissions():
            self._update_controller.report_shutdown_wait("勤務登打或通報收取")
            return "busy"
        notice_pending = self._notice_collection_controller.prepare_update_shutdown()
        pending = notice_pending or self._update_shutdown_background_reason()
        if pending:
            self._update_controller.report_shutdown_wait(pending)
            return "busy"

        # This can enqueue a terminal result. Finish its worker while Qt still processes events.
        self._finalize_active_tool_runs_for_shutdown()
        pending = self._update_shutdown_background_reason()
        if pending:
            self._update_controller.report_shutdown_wait(pending)
            return "busy"
        self._alarm_controller.shutdown()
        self._update_shutdown_prepared = True
        return "ready"

    def _update_shutdown_background_reason(self) -> str:
        if self._operational_sync_workers or self._operational_sync_queue:
            return "後台狀態同步"
        labels = {
            self._duty_execution_controller: "勤務登打瀏覽器",
            self._duty_controller: "勤務資料查詢",
            self._update_controller: "更新檢查或狀態回報",
            self._session_controller: "登入驗證或帳密同步",
            self._notice_collection_controller: "通報背景工作",
        }
        for thread in self.findChildren(QThread):
            if thread.isRunning() or (thread.isFinished() and not thread.wait(0)):
                return labels.get(thread.parent(), "其他背景工作")
        for process in self.findChildren(QProcess):
            if process.state() != QProcess.ProcessState.NotRunning:
                if process.parent() is self._rescue_desk_controller:
                    return "Windows 登入啟動捷徑作業"
                return "背景程式"
        return ""

    def _close_worker_admissions(self) -> bool:
        """Stop every timer and controller entry point before process exit."""

        self._worker_admissions_closed = True
        self._background_manual_timer.stop()
        self._automatic_tools_timer.stop()
        self._hourly_refresh_timer.stop()
        self._board_retry_timer.stop()
        self._diagnostic_retry_timer.stop()
        self._notice_credentials_timer.stop()
        self._tomorrow_schedule_timer.stop()
        if self._scheduled_folder_timer is not None:
            self._scheduled_folder_timer.stop()
        for controller in (
            self._session_controller,
            self._update_controller,
            self._duty_sheet_controller,
            self._rest_monthly_controller,
            self._daily_vehicle_controller,
            self._rescue_video_controller,
            self._civilpower_controller,
            self._notice_collection_controller,
            self._rescue_desk_controller,
        ):
            prepare = getattr(controller, "prepare_shutdown_admission", None)
            if callable(prepare):
                prepare()
        duty_ready = self._duty_controller.prepare_session_end()
        execution_ready = self._duty_execution_controller.prepare_session_end()
        return (duty_ready and execution_ready
                and not self._duty_execution_controller.hasPendingSubmissions
                and not self._notice_collection_controller.isRunning)

    def _background_return_can_resume_after_restart(
        self, chain: _BackgroundManualChain, current: datetime
    ) -> bool:
        if (
            chain.phase != "return_waiting"
            or chain.active_request_id is not None
            or chain.return_action_index is None
        ):
            return False
        index = chain.return_action_index
        action_at = self._background_action_datetime(chain.request, index, current)
        if action_at is None or action_at <= current:
            return False
        action = chain.request.schedule_data["actions"][index]
        return self._duty_controller.has_saved_departure_for_return(action)

    def _waiting_background_duty_count(self) -> int:
        current = datetime.now()
        return sum(
            not self._background_return_can_resume_after_restart(chain, current)
            for chain in self._background_manual_chains.values()
        )

    def _stop_block_reason(self) -> str:
        """Describe the first activity that makes quit or update unsafe."""

        if self._login_failure_message and not self._login_failure_exit_requested:
            return "等待確認勤務網站登入失敗提醒"
        if self._update_shutdown_prepared or self._worker_admissions_closed:
            return "程式正在關閉"
        if self._automatic_prepare_workers:
            return "勤務表資料正在讀取"
        if self._notice_collection_controller.isRunning:
            return "通報收取尚未完成"
        if self._background_manual_workers:
            return "到點自動登打正在執行"
        waiting_count = self._waiting_background_duty_count()
        if waiting_count:
            return f"尚有 {waiting_count} 筆到點自動登打等待中"
        if (self._duty_execution_controller.isBusy
                or self._duty_execution_controller.hasPendingSubmissions or self._logout_pending):
            return "勤務登打尚未完成"
        if self._session_controller.isBusy or self._session_controller.hasRunningWorkers:
            return "登入驗證尚未完成"
        if self._duty_controller.isRefreshing or self._tomorrow_schedule_workers:
            return "勤務資料正在更新"
        running_tools = (
            (self._duty_sheet_controller.isRunning, "勤務表登打"),
            (self._rest_monthly_controller.isRunning, "休息時間或勤務基準表登打"),
            (self._daily_vehicle_controller.isRunning, "車輛保養清點"),
            (self._rescue_video_controller.isRunning, "救護行車紀錄器處理"),
            (self._civilpower_controller.isRunning, "民力系統登打"),
        )
        for is_running, label in running_tools:
            if is_running:
                return f"{label}尚未完成"
        if self._scheduled_folder_workers:
            return "排程資料夾作業尚未完成"
        if self._operational_sync_workers or self._operational_sync_queue:
            return "後台狀態正在同步"
        if self._update_controller.isChecking:
            return "更新檢查尚未完成"
        return ""

    def _daily_identity_context(self, now: datetime) -> tuple | None:
        session = self._session_state.session
        if session is None or not session.verified or not session.actor_no:
            return None
        return (self._session_state.generation, session.user_id, session.actor_no, business_roc_date(now))

    def _daily_tools_idle(self) -> bool:
        if (self._logout_pending or self._session_controller.isBusy
                or self._session_controller.hasRunningWorkers or self._actor_identity_pending
                or self._pending_live_refresh_generation is not None or self._pending_fire_day_refresh
                or self._duty_controller.isRefreshing or self._tomorrow_schedule_workers
                or self._duty_execution_controller.isBusy
                or self._duty_execution_controller.hasPendingSubmissions or self._background_manual_workers
                or self._update_controller.isChecking or self._update_controller.remoteUpdateActive
                or self._update_controller._install_launched):
            return False
        # A future waiting chain is not a submitted/queued job and does not block.
        for controller in (self._duty_sheet_controller, self._daily_vehicle_controller,
                           self._rest_monthly_controller, self._rescue_video_controller,
                           self._civilpower_controller):
            running = (bool(controller._workers) if controller is self._duty_sheet_controller
                       else controller.isRunning)
            if (running or getattr(controller, "_pending_request", None)
                    or getattr(controller, "isAwaitingConfirmation", False)):
                return False
        return True

    @Slot()
    def _check_daily_automatic_tools(self, now: datetime | None = None) -> None:
        if (not self._automatic_tools_enabled or self._read_only_acceptance
                or self._worker_admissions_closed or not self._duty_mode_active):
            return
        current = now or datetime.now()
        record = self._automatic_tool_record
        if record is not None:
            if self._automatic_tool_started:
                return
            if current >= datetime.fromisoformat(record["expires_at"]):
                self._automatic_preflight_failed(0, "已超過補跑期限，未送出，請人工確認。")
                return
            if self._automatic_prepare_workers or self._automatic_prepared_request is None:
                return
        else:
            try:
                record = self._tool_controller.next_daily_automatic(current)
            except RuntimeError as exc:
                self._automatic_tools_enabled = False
                self._record_automatic_notice(str(exc))
                return
            if record is None or self._automatic_prepare_workers:
                return
        identity = self._daily_identity_context(current)
        if identity is None or identity != self._automatic_verified_context or not self._daily_tools_idle():
            return
        if self._automatic_tool_record is None:
            # Let the hourly timer start first. While it runs, _daily_tools_idle blocks admission.
            if (record["tool_id"] == "daily_vehicle" and current.hour == 9 and current.minute < 5
                    and self._last_hourly_refresh_key != f"{current:%Y%m%d%H}"):
                return
            try:
                if not self._tool_controller.claim_daily_automatic(record["key"], current):
                    return
            except RuntimeError as exc:
                self._automatic_tools_enabled = False
                self._record_automatic_notice(str(exc))
                return
            self._automatic_tool_record = record
            if record["tool_id"] == "duty_sheet":
                self._prepare_automatic_duty_sheet(record)
                return
        self._automatic_tool_started = True
        if record["tool_id"] == "daily_vehicle":
            controller = self._daily_vehicle_controller
            if not controller.start_automatic(record["target_date"]):
                stage, message = controller.automatic_start_failure or ("preflight", "車輛清點未能啟動。")
                self._automatic_preflight_failed(0, message, failure_stage=stage)
            return

        session = self._session_state.session
        request = replace(self._automatic_prepared_request, user_id=session.user_id, password=session.password)
        self._automatic_prepared_request = None
        self._duty_sheet_controller.set_automatic_preparing(False)
        if not self._duty_sheet_controller.start_automatic(request):
            self._automatic_preflight_failed(0, "工具未能啟動，請人工確認。")

    def _prepare_automatic_duty_sheet(self, record: dict) -> None:
        session = self._session_state.session
        self._automatic_prepare_id += 1
        request_id = self._automatic_prepare_id
        request = DutySheetRequest(session.user_id, session.password, "", record["target_date"], "", "", "", "", False)
        worker = DutySheetWorker(request_id, self._duty_sheet_controller._service, request, prepare_only=True)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.prepared.connect(self._automatic_source_prepared)
        worker.failed.connect(self._automatic_preflight_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(thread.quit, Qt.DirectConnection)
        worker.finished.connect(self._automatic_prepare_finished)
        self._automatic_prepare_workers[request_id] = (thread, worker)
        self._duty_sheet_controller.set_automatic_preparing(True)
        thread.start()

    @Slot(int, object)
    def _automatic_source_prepared(self, request_id: int, request: DutySheetRequest) -> None:
        if (request_id == self._automatic_prepare_id and self._automatic_tool_record
                and not self._worker_admissions_closed):
            # Credentials are taken again from the verified session at actual admission.
            self._automatic_prepared_request = replace(request, user_id="", password="")

    @Slot(int, str)
    def _automatic_preflight_failed(self, request_id: int, message: str, *, failure_stage: str = "") -> None:
        record = self._automatic_tool_record
        if record is None or (request_id and request_id != self._automatic_prepare_id):
            return
        tool_id, label = record["tool_id"], record["label"]
        self._automatic_tool_started = True
        if tool_id not in self._active_tool_runs:
            self._tool_run_started(tool_id, label)
        self._tool_run_failed(
            tool_id, label, message, notify=False,
            failure_stage=failure_stage or ("preflight" if tool_id == "daily_vehicle" else ""),
        )

    @Slot(int)
    def _automatic_prepare_finished(self, request_id: int) -> None:
        pair = self._automatic_prepare_workers.get(request_id)
        if pair is None:
            return
        thread, _worker = pair
        if not thread.wait(10):
            QTimer.singleShot(50, lambda: self._automatic_prepare_finished(request_id))
            return
        self._automatic_prepare_workers.pop(request_id)
        thread.deleteLater()

    def _finish_automatic_tool(self, tool_name: str, succeeded: bool) -> None:
        record = self._automatic_tool_record
        if record is None or record["tool_id"] != tool_name or not self._automatic_tool_started:
            return
        try:
            self._tool_controller.finish_daily_automatic(record["key"], succeeded)
        except RuntimeError as exc:
            self._automatic_tools_enabled = False
            self._record_automatic_notice(str(exc))
        self._automatic_tool_record = None
        self._automatic_tool_started = False
        self._automatic_prepared_request = None
        self._duty_sheet_controller.set_automatic_preparing(False)

    @Slot(str)
    def _record_automatic_notice(self, message: str) -> None:
        # No new GUI prompts; retain an auditable backend result.
        self._send_operational_event("error", status="failed", trigger_type="daily_tool_schedule", error=message)

    def _notice_collection_busy_reason(self) -> str:
        """Defer low-priority notice work without coupling it to duty logout."""

        if self._worker_admissions_closed or self._update_shutdown_started:
            return "程式正在關閉"
        if getattr(self._operational_sync_service, "notice_oa_ready", True) is False:
            return "NAS 入口網開關同步"
        if self._automatic_prepare_workers:
            return "勤務表資料正在讀取"
        if (self._logout_pending or self._background_manual_workers
                or self._duty_execution_controller.hasPendingSubmissions):
            return "勤務登打或交接正在執行"
        if self._duty_controller.notice_handoff_pending(datetime.now()):
            return "值班交接待處理"
        if self._session_controller.isBusy or self._session_controller.hasRunningLoginWorkers:
            return "登入驗證正在執行"
        if self._duty_controller.isRefreshing or self._tomorrow_schedule_workers:
            return "勤務資料正在更新"
        if any(controller.isRunning for controller in (
            self._duty_sheet_controller, self._rest_monthly_controller,
            self._civilpower_controller, self._daily_vehicle_controller,
        )):
            return "公務工具正在執行"
        return ""

    def _register_background_manual_waiting(self, indices: list[int]) -> None:
        if self._read_only_acceptance or self._worker_admissions_closed:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        requests = self._duty_controller.background_manual_waiting_requests(
            session.user_id,
            session.password,
            list(indices),
        )
        registered_keys: list[str] = []
        for request in requests:
            chain_id = self._background_manual_chain_id(request)
            if chain_id in self._background_manual_chains:
                continue
            self._background_manual_chains[chain_id] = _BackgroundManualChain(
                request=replace(request, background=True),
                return_action_index=self._background_return_action_index(request),
            )
            registered_keys.append(str(request.action_key or "").strip())
        if registered_keys:
            self._duty_controller.mark_background_manual_waiting(registered_keys)

    def _cancel_background_manual_waiting(self, action_keys: list[str]) -> None:
        session = self._session_state.session
        if session is None or not session.verified:
            return
        action_key_set = {str(action_key).strip() for action_key in action_keys if str(action_key).strip()}
        if not action_key_set:
            return
        for chain_id, chain in tuple(self._background_manual_chains.items()):
            request = chain.request
            if (
                chain.phase == "departure_waiting"
                and request.session_generation == self._session_state.generation
                and request.user_id == session.user_id
                and request.action_key in action_key_set
            ):
                self._discard_background_manual_chain(chain_id)

    @staticmethod
    def _background_manual_chain_id(request: DutySubmissionRequest) -> str:
        return ":".join(
            (
                str(request.session_generation),
                str(request.user_id),
                str(request.schedule_data.get("target_date", "") or ""),
                str(request.action_key or ""),
            )
        )

    @staticmethod
    def _background_return_action_index(request: DutySubmissionRequest) -> int | None:
        actions = request.schedule_data.get("actions", [])
        if not isinstance(actions, list) or not 0 <= request.action_index < len(actions):
            return None
        departure = actions[request.action_index]
        if not isinstance(departure, Mapping):
            return None
        pair_key = action_return_pair_key(departure)
        if not pair_key:
            return None
        matches = [
            index
            for index, action in enumerate(actions)
            if isinstance(action, Mapping)
            and is_external_or_rest_return(action)
            and action_return_pair_key(action) == pair_key
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _background_action_datetime(
        request: DutySubmissionRequest,
        action_index: int,
        current: datetime,
    ) -> datetime | None:
        actions = request.schedule_data.get("actions", [])
        if not isinstance(actions, list) or not 0 <= action_index < len(actions):
            return None
        action = actions[action_index]
        if not isinstance(action, Mapping):
            return None
        return action_datetime(
            action,
            str(request.schedule_data.get("target_date", "") or ""),
            fallback_date=current.date(),
        )

    def _sync_background_return_status(self) -> None:
        actions: dict[tuple[str, str], str] = {}
        for chain in self._background_manual_chains.values():
            if chain.phase not in {"return_waiting", "return_submitting"}:
                continue
            index = chain.return_action_index
            snapshot = chain.request.schedule_data
            snapshot_actions = snapshot.get("actions", [])
            if index is None or not 0 <= index < len(snapshot_actions):
                continue
            key = action_completion_key(snapshot_actions[index])
            target_date = str(snapshot.get("target_date", "") or "")
            actions[(target_date, key)] = chain.phase
            staff_date = str(snapshot_actions[index].get("staff_roc_date", "") or "").strip()
            if staff_date:
                actions[(staff_date, key)] = chain.phase
        self._duty_controller.set_background_return_actions(actions)

    def _check_background_manual_chains(self, current: datetime | None = None) -> None:
        if self._worker_admissions_closed or self._background_manual_workers:
            return
        now = current or datetime.now()
        for chain_id, chain in tuple(self._background_manual_chains.items()):
            if chain.active_request_id is not None:
                continue
            if chain.phase == "departure_waiting":
                phase = "departure"
                action_index = chain.request.action_index
            elif chain.phase == "return_waiting" and chain.return_action_index is not None:
                phase = "return"
                action_index = chain.return_action_index
            else:
                self._discard_background_manual_chain(chain_id)
                continue
            action_at = self._background_action_datetime(chain.request, action_index, now)
            if action_at is None:
                self._discard_background_manual_chain(chain_id)
                continue
            if action_at > now:
                self._prewarm_background_manual_chain(chain, phase, action_at, now)
                continue
            if now > action_at + AUTO_DUE_CATCH_UP_WINDOW:
                self._expire_background_manual_chain(chain_id, phase, now)
                continue
            if self._start_background_manual_submission(chain_id, phase, now):
                return

    def _current_background_session(self) -> LoginSession | None:
        """Return the authenticated on-duty session allowed to run background work."""

        session = self._session_state.session
        if session is None or not session.verified:
            return None
        if not str(session.user_id or "").strip() or not session.password:
            return None
        if not str(session.actor_no or "").strip():
            return None
        return session

    def _background_submission_request(
        self,
        chain: _BackgroundManualChain,
        phase: str,
        submit_at: datetime,
    ) -> DutySubmissionRequest | None:
        base_request = chain.request
        session = self._current_background_session()
        if session is None:
            return None
        actions = base_request.schedule_data.get("actions", [])
        if not isinstance(actions, list):
            return None
        action_index = (
            base_request.action_index
            if phase == "departure"
            else chain.return_action_index
        )
        if action_index is None or not 0 <= action_index < len(actions):
            return None
        snapshot_actions = []
        for source_action in actions:
            if not isinstance(source_action, Mapping):
                return None
            snapshot_action = dict(source_action)
            fields = source_action.get("fields", {})
            snapshot_action["fields"] = dict(fields) if isinstance(fields, Mapping) else {}
            snapshot_actions.append(snapshot_action)
        schedule_data = dict(base_request.schedule_data)
        staff_date = str(snapshot_actions[action_index].get("staff_roc_date", "") or "").strip()
        if staff_date:
            tomorrow = schedule_data.get("tomorrow")
            try:
                next_date = parse_roc_date(str(schedule_data.get("target_date", ""))) + timedelta(days=1)
                expected_date = f"{next_date.year - 1911:03d}{next_date.month:02d}{next_date.day:02d}"
                if (staff_date != expected_date or not isinstance(tomorrow, Mapping)
                        or tomorrow.get("roc_date") != staff_date or not action_staff(schedule_data, snapshot_actions[action_index])):
                    return None
                for snapshot_action in snapshot_actions:
                    snapshot_action["date_offset"] = int(snapshot_action.get("date_offset", 0) or 0) - 1
            except (TypeError, ValueError):
                return None
            schedule_data.update(target_date=staff_date, yesterday=schedule_data.get("today"),
                                 today=tomorrow, tomorrow=None)
        if phase == "departure":
            if staff_date:
                snapshot_actions[action_index]["scheduled_at"] = action_datetime(
                    actions[action_index], str(base_request.schedule_data.get("target_date", ""))
                ).isoformat(timespec="seconds")
            stamped_action = DutyController._stamped_submission_action(
                snapshot_actions[action_index],
                submit_at,
            )
            if stamped_action is None:
                return None
            snapshot_actions[action_index] = stamped_action
        schedule_data["actions"] = snapshot_actions
        action = snapshot_actions[action_index]
        if phase == "return":
            actor_no = str(action.get("actor", "") or "").strip()
            if not actor_no:
                return None
            if staff_date:
                actor_name = str(action_staff(schedule_data, action).get(actor_no, {}).get("name", "") or "")
                if (session.actor_no != actor_no or not actor_name.strip()
                        or "".join(session.actor_name.split()) != "".join(actor_name.split())):
                    return None
            if actor_no != str(base_request.session_actor_no or "").strip():
                session = self._session_state.session
                if (
                    session is None
                    or not session.verified
                    or str(session.actor_no or "").strip() != actor_no
                    or not str(session.user_id or "").strip()
                    or not session.password
                ):
                    return None
                # The paired return can belong to a different duty shift.
                # Keep its action snapshot, but use that actor's verified login.
                base_request = replace(
                    base_request,
                    user_id=session.user_id,
                    password=session.password,
                    session_actor_no=actor_no,
                    session_generation=self._session_state.generation,
                )
        return replace(
            base_request,
            user_id=session.user_id,
            password=session.password,
            action_index=action_index,
            schedule_data=schedule_data,
            session_generation=self._session_state.generation,
            schedule_generation=self._duty_controller.schedule_generation,
            session_actor_no=session.actor_no,
            trigger_type="manual" if phase == "departure" else "due",
            action_key=action_completion_key(action),
            background=True,
        )

    def _prewarm_background_manual_chain(
        self,
        chain: _BackgroundManualChain,
        phase: str,
        action_at: datetime,
        current: datetime,
    ) -> None:
        if chain.prewarmed_phase == phase:
            return
        if action_at - current > BACKGROUND_MANUAL_PREWARM_WINDOW:
            return
        request = self._background_submission_request(chain, phase, action_at)
        if request is not None and self._duty_execution_controller.prewarm_background_browser(request):
            chain.prewarmed_phase = phase

    def _start_background_manual_submission(
        self,
        chain_id: str,
        phase: str,
        submit_at: datetime,
    ) -> bool:
        chain = self._background_manual_chains.get(chain_id)
        if chain is None or chain.active_request_id is not None:
            return False
        request = self._background_submission_request(chain, phase, submit_at)
        if request is None:
            if phase != "return":
                self._discard_background_manual_chain(chain_id)
            return False
        self._background_manual_request_id += 1
        request_id = self._background_manual_request_id
        self._background_manual_workers[request_id] = (chain_id, phase, request)
        chain.active_request_id = request_id
        chain.phase = f"{phase}_submitting"
        chain.prewarmed_phase = ""
        self._sync_background_return_status()
        if phase == "departure":
            self._duty_controller.release_background_manual_waiting(request)
        if self._duty_execution_controller.enqueue_background(request):
            return True
        if request_id in self._background_manual_workers:
            self._background_manual_workers.pop(request_id, None)
            if chain.active_request_id == request_id:
                chain.active_request_id = None
            if chain_id in self._background_manual_chains:
                chain.phase = f"{phase}_waiting"
                self._sync_background_return_status()
        return False

    def _expire_background_manual_chain(
        self,
        chain_id: str,
        phase: str,
        current: datetime,
    ) -> None:
        chain = self._background_manual_chains.get(chain_id)
        if chain is None:
            return
        request = self._background_submission_request(chain, phase, current)
        if request is not None:
            message = "到點自動登打逾時未執行。"
            self._submission_cancelled(request, message, "missed_due")
            self._tray_controller.notify(
                "SinpoSmart",
                self._format_duty_notification(
                    self._submission_action(request),
                    self._submission_staff(request),
                    "到點逾時，未送出",
                ),
            )
        elif phase == "return":
            self._tray_controller.notify("SinpoSmart", "返隊未取得有效登打身分，逾時未送出。")
        self._discard_background_manual_chain(chain_id)

    @staticmethod
    def _background_manual_request_identity(
        request: DutySubmissionRequest,
    ) -> tuple[int, str, str, str, int]:
        actions = request.schedule_data.get("actions", [])
        action = (
            actions[request.action_index]
            if isinstance(actions, list) and 0 <= request.action_index < len(actions)
            else {}
        )
        action_key = str(request.action_key or "").strip()
        if not action_key and isinstance(action, Mapping):
            action_key = action_completion_key(action)
        return (
            int(request.session_generation),
            str(request.user_id or "").strip(),
            str(request.schedule_data.get("target_date", "") or ""),
            action_key,
            int(request.action_index),
        )

    def _take_background_manual_execution(
        self,
        request: DutySubmissionRequest,
    ) -> tuple[int, str, str, DutySubmissionRequest] | None:
        identity = self._background_manual_request_identity(request)
        for request_id, (chain_id, phase, tracked_request) in tuple(
            self._background_manual_workers.items()
        ):
            if self._background_manual_request_identity(tracked_request) != identity:
                continue
            self._background_manual_workers.pop(request_id, None)
            return request_id, chain_id, phase, tracked_request
        return None

    @Slot(object, object)
    def _background_manual_submission_succeeded(
        self,
        request: DutySubmissionRequest,
        result: DutySubmissionResult,
    ) -> None:
        if not request.background:
            return
        worker_data = self._take_background_manual_execution(request)
        if worker_data is None:
            return
        request_id, chain_id, phase, _tracked_request = worker_data
        chain = self._background_manual_chains.get(chain_id)
        if chain is None:
            return
        if chain.active_request_id == request_id:
            chain.active_request_id = None
        if (
            phase == "departure"
            and result.status in {"submitted", "skipped_duplicate"}
            and chain.return_action_index is not None
        ):
            chain.phase = "return_waiting"
            chain.prewarmed_phase = ""
            self._sync_background_return_status()
            return
        self._discard_background_manual_chain(chain_id)

    @Slot(object, str, str, str)
    def _background_manual_submission_failed(
        self,
        request: DutySubmissionRequest,
        _message: str,
        _error_code: str,
        _result_path: str,
    ) -> None:
        if not request.background:
            return
        worker_data = self._take_background_manual_execution(request)
        if worker_data is None:
            return
        request_id, chain_id, _phase, _tracked_request = worker_data
        chain = self._background_manual_chains.get(chain_id)
        if chain is not None and chain.active_request_id == request_id:
            chain.active_request_id = None
        self._discard_background_manual_chain(chain_id)

    @Slot(object, str, str)
    def _background_manual_submission_cancelled(
        self,
        request: DutySubmissionRequest,
        _message: str,
        _error_code: str,
    ) -> None:
        if not request.background:
            return
        worker_data = self._take_background_manual_execution(request)
        if worker_data is None:
            return
        request_id, chain_id, _phase, _tracked_request = worker_data
        chain = self._background_manual_chains.get(chain_id)
        if chain is not None and chain.active_request_id == request_id:
            chain.active_request_id = None
        self._discard_background_manual_chain(chain_id)

    def _discard_background_manual_chain(self, chain_id: str) -> None:
        chain = self._background_manual_chains.pop(chain_id, None)
        if chain is None:
            return
        for request_id, (candidate_chain_id, _phase, _request) in tuple(
            self._background_manual_workers.items()
        ):
            if candidate_chain_id == chain_id:
                self._background_manual_workers.pop(request_id, None)
        chain.request = DutySubmissionRequest("", "", 0, {"target_date": "", "actions": []})
        self._sync_background_return_status()

    @Slot(int)
    def shiftAuditDate(self, days: int) -> None:
        target = shift_roc_date(self._duty_controller.targetDateText or business_roc_date(), int(days))
        self.refreshAuditDate(target)

    @Slot()
    def openAuditMode(self) -> None:
        self.setDutyModeActive(False)
        self._duty_controller.setAuditStatusFilter("需處理")
        self._duty_controller.setAuditKindFilter("全部")
        self.refreshAuditDate(self._duty_controller.targetDateText or business_roc_date())

    @Slot(str)
    def refreshAuditDate(self, target_roc_date: str) -> None:
        try:
            normalized = clamp_audit_roc_date(target_roc_date)
        except ValueError:
            return
        self._duty_controller.load_audit_schedule(normalized)

    @Slot(result=bool)
    def refreshAuditLiveData(self) -> bool:
        """Refresh the selected audit date without publishing a NAS event."""

        if self._read_only_acceptance:
            self._duty_controller.set_refresh_status("測試驗收模式不會執行即時勤務查詢。")
            return False
        session = self._session_state.session
        if session is None or not session.verified:
            self._duty_controller.set_refresh_status("請先完成勤務系統登入驗證後再重新查詢。")
            return False
        try:
            target_roc_date = clamp_audit_roc_date(
                self._duty_controller.targetDateText or business_roc_date()
            )
        except ValueError:
            self._duty_controller.set_refresh_status("審核日期格式錯誤，請重新選擇日期。")
            return False
        accepted = self._duty_controller.refresh_live_schedule(
            session.user_id,
            session.password,
            session.actor_no,
            target_roc_date=target_roc_date,
            actor_name=session.actor_name,
            publish_events=False,
            allow_auto_execution=False,
        )
        if not accepted:
            if self._duty_controller.isRefreshing:
                self._duty_controller.set_refresh_status("勤務資料正在更新，請稍候再重新查詢。")
            else:
                self._duty_controller.set_refresh_status("登入資料不完整，請重新登入後再重新查詢。")
        return accepted

    @Slot()
    def returnToDutySchedule(self) -> None:
        self._duty_mode_active = True
        self._duty_controller.disable_auto_execution()
        if self._read_only_acceptance:
            self.refreshAuditDate(business_roc_date())
            return
        session = self._session_state.session
        if session is None or not session.verified:
            self._duty_controller.set_refresh_status("請先完成登入驗證。")
            return
        accepted = self._duty_controller.refresh_live_schedule(
            session.user_id,
            session.password,
            session.actor_no,
            target_roc_date=business_roc_date(),
            actor_name=session.actor_name,
        )
        if not accepted:
            self._duty_controller.set_refresh_status("勤務資料正在更新，完成後才會恢復自動登打。")

    @Slot()
    def requestLogout(self) -> None:
        if self._offline_fixture_acceptance:
            self._session_controller.setOperationalStatus("離線審核 fixture 僅供查看。", "info")
            return
        """Cancel queued work and wait for an irreversible active request."""

        self._begin_session_logout(
            "",
            logout_method="manual",
            apply_update=self._update_controller.remoteUpdateActive,
        )

    def _begin_session_logout(
        self, message: str, *, logout_method: str = "system", apply_update: bool = False
    ) -> None:
        if self._logout_pending:
            return
        self._pending_logout_method = logout_method
        self._pending_update_logout = bool(apply_update)
        self._pending_live_refresh_generation = None
        self._duty_controller.prepare_session_end()
        if self._duty_execution_controller.prepare_session_end():
            self._complete_session_logout(message, apply_update=self._pending_update_logout)
            return
        self._logout_pending = True
        self._pending_logout_message = str(message or "")
        self._session_controller.setOperationalStatus(
            "正在完成目前登打，完成後會自動登出。",
            "warning",
        )

    @Slot()
    def _finish_pending_logout(self) -> None:
        if not self._logout_pending or self._duty_execution_controller.isBusy:
            return
        message = self._pending_logout_message
        apply_update = self._pending_update_logout
        self._logout_pending = False
        self._pending_logout_message = ""
        self._complete_session_logout(message, apply_update=apply_update)

    def _complete_session_logout(self, message: str, *, apply_update: bool) -> None:
        self._pending_update_logout = False
        if message:
            self._session_controller.systemLogout(message)
        else:
            self._session_controller.logout()
        self._logout_waiting_for_update = bool(apply_update)
        if apply_update:
            waiting_count = self._waiting_background_duty_count()
            # Waiting duties need an authenticated on-duty session to run.
            waiting_for_next_handoff = (
                waiting_count > 0
                and not self._background_manual_workers
                and self._update_controller.wait_for_next_handoff(waiting_count)
            )
            if not waiting_for_next_handoff and self._update_controller.applyRemoteUpdate():
                return
            if not self._logout_waiting_for_update:
                return
            self._logout_waiting_for_update = False
            self._clear_auto_login_marker()
        self._schedule_auto_login_successor()

    @Slot()
    def _resume_auto_login_after_logout_update(self) -> None:
        if not self._logout_waiting_for_update or self._update_controller.remoteUpdateActive:
            return
        self._logout_waiting_for_update = False
        self._clear_auto_login_marker()
        self._schedule_auto_login_successor()

    def _schedule_auto_login_successor(self) -> None:
        actor_no = self._pending_auto_login_actor_no
        actor_name = self._pending_auto_login_name
        self._pending_auto_login_actor_no = ""
        self._pending_auto_login_name = ""
        if not actor_no:
            return
        QTimer.singleShot(
            0,
            lambda: self._auto_login_successor(actor_no, actor_name),
        )

    def _auto_login_successor(self, actor_no: str, actor_name: str) -> None:
        if (
            self._worker_admissions_closed
            or self._session_controller.isLoggedIn
            or self._session_controller.isBusy
        ):
            return
        identity = self._duty_controller._repository.current_duty_identity(datetime.now())
        if (not identity or not actor_name
                or "".join(identity["actor_name"].split()) != "".join(actor_name.split())):
            self._session_controller.setOperationalStatus("無法核對接班人姓名及當班時段，請手動登入。", "warning")
            return
        actor_no = identity["actor_no"]
        credentials = self._session_controller.saved_credentials_for_person(actor_no, actor_name)
        if credentials is None:
            self._session_controller.setOperationalStatus("找不到接班人唯一的已儲存帳密，請手動登入。", "warning")
            return
        user_id, password = credentials
        self._tray_controller.notify(
            "SinpoSmart",
            f"{actor_no}番接班人已辨識，正在自動登入",
        )
        self._session_controller.login(user_id, password, False, login_method="automatic")

    @staticmethod
    def _auto_login_marker_file(package_root: Path) -> Path:
        state_root = os.environ.get("LOCALAPPDATA", "").strip() or tempfile.gettempdir()
        return Path(state_root) / "SinpoSmart" / "pending_auto_login.json"

    def _restore_auto_login_marker(self) -> None:
        try:
            payload = json.loads(self._auto_login_marker_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        version = self._update_controller.currentVersion
        if payload.get("state") == "consumed" and payload.get("version") == version:
            self._update_login_notice_retries = 0
            return
        if (payload.get("schema_version") == 2 and payload.get("state") == "pending"
                and payload.get("before_version") == version):
            self._update_login_notice_retries = 0
            return
        if (payload.get("state") != "consumed"
                and (payload.get("reason") == "update" or payload.get("actor_no"))
                and self._recent_update_login_intent(payload.get("created_at"))
                and payload.get("before_version") != version):
            self._pending_update_auto_login = True
            return
        # Older installed GUIs can exit through the updater without writing an intent.
        # The installer's version-matched notice proves this is an update restart.
        try:
            notice = json.loads(self._auto_login_marker_path.with_name(
                "pending_update_notice.json").read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return
        if (isinstance(notice, dict) and isinstance(notice.get("pending_versions"), list)
                and version in notice["pending_versions"]
                and self._recent_update_login_intent(notice.get("updated_at"))):
            self._pending_update_auto_login = True

    @staticmethod
    def _recent_update_login_intent(timestamp: object) -> bool:
        try:
            created = datetime.fromisoformat(str(timestamp or ""))
            if created.tzinfo is not None:
                created = created.astimezone().replace(tzinfo=None)
            elapsed = datetime.now() - created
            return timedelta(0) <= elapsed <= timedelta(hours=24)
        except (TypeError, ValueError, OverflowError):
            return False

    def _write_auto_login_marker(self, payload: dict) -> None:
        self._auto_login_marker_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._auto_login_marker_path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp_path.replace(self._auto_login_marker_path)

    def _persist_auto_login_marker(self, actor_no: str) -> None:
        self._write_auto_login_marker({
            "schema_version": 2,
            "reason": "update",
            "state": "pending",
            "actor_no": str(actor_no or "").strip(),
            "before_version": self._update_controller.currentVersion,
            "created_at": datetime.now().isoformat(timespec="seconds"),
        })

    def _clear_auto_login_marker(self) -> bool:
        self._pending_update_auto_login = False
        self._update_login_notice_retries = 0
        try:
            self._write_auto_login_marker({"state": "consumed", "version": self._update_controller.currentVersion,
                                          "created_at": datetime.now().isoformat(timespec="seconds")})
        except OSError:
            return False
        return True

    def _recover_notice_after_update(self) -> None:
        # One approved repair for the shared guard affected by overtime lookups.
        # The update intent is already consumed. Also claim once across Windows profiles.
        if self._update_controller.currentVersion != "2026.12.30.2136":
            return
        sync = self._operational_sync_service
        try:
            if sync.load_notice_credential_receipt().get("state") != "verified":
                return
            directory = sync.package_root / "runtime_outputs" / "notice_collection"
            (directory / "recheck-202612302136.claim").touch(exist_ok=False)
        except (OSError, ValueError):
            return
        self._notice_collection_controller.recheck_interrupted_login()

    @Slot()
    def resumePendingAutoLogin(self) -> None:
        if self._read_only_acceptance or self._worker_admissions_closed:
            return
        if not self._pending_update_auto_login:
            if self._update_login_notice_retries <= 0:
                return
            self._update_login_notice_retries -= 1
            self._restore_auto_login_marker()
            if not self._pending_update_auto_login:
                if self._update_login_notice_retries > 0:
                    QTimer.singleShot(250, self.resumePendingAutoLogin)
                return
        if self._session_controller.isBusy:
            QTimer.singleShot(500, self.resumePendingAutoLogin)
            return
        self._pending_auto_login_actor_no = ""
        if not self._clear_auto_login_marker():
            self._session_controller.setOperationalStatus("無法保存更新後登入狀態，請手動確認值班人員並登入。", "warning")
            return
        self._recover_notice_after_update()
        if self._session_controller.isLoggedIn:
            return
        identity = self._duty_controller._repository.current_duty_identity(datetime.now())
        if identity is None:
            self._session_controller.setOperationalStatus("目前班表或值班人員無法唯一確認，請手動登入。", "warning")
            return
        credentials = self._session_controller.saved_credentials_for_person(identity["actor_no"], identity["actor_name"])
        if credentials is None:
            self._session_controller.setOperationalStatus("已確認目前值班人員，但找不到唯一完整的已儲存帳密，請手動登入。", "warning")
            return
        user_id, password = credentials
        self._session_controller.login(user_id, password, False, login_method="automatic")

    def _notice_signing_backfill(self, current_proof: dict | None) -> dict | None:
        if (self._notice_signing_login_at is None or self._actor_identity_pending
                or not self._session_controller.isLoggedIn or not isinstance(current_proof, dict)):
            return None
        return self._duty_controller.notice_signing_backfill(
            self._session_controller.actorNo, self._notice_signing_login_at, current_proof,
        )

    def _sync_session_actor(self) -> None:
        previous_actor_no = self._synced_actor_no
        previous_user_id = self._synced_user_id
        previous_generation = self._synced_session_generation
        session_generation = self._session_state.generation
        logged_in = self._session_controller.isLoggedIn
        actor_no = self._session_controller.actorNo if logged_in else ""
        user_id = self._session_controller.userId if logged_in else ""
        session = self._session_state.session
        if not logged_in or session is None or not session.verified:
            self._notice_signing_login_at = None
        elif self._notice_signing_login_at is None or session_generation != previous_generation or user_id != previous_user_id:
            self._notice_signing_login_at = datetime.now()
        if (
            actor_no == self._synced_actor_no
            and user_id == self._synced_user_id
            and session_generation == self._synced_session_generation
        ):
            return
        if hasattr(self, "_overtime_agent"):
            self._overtime_agent.invalidate()
        if previous_actor_no or previous_user_id:
            self._duty_execution_controller.close_entry_session()
        self._automatic_verified_context = None
        self._duty_controller.disable_auto_execution()
        self._synced_actor_no = actor_no
        self._synced_user_id = user_id
        self._synced_session_generation = session_generation
        if session_generation != previous_generation:
            self._actor_identity_pending = False
        self._duty_execution_controller.set_session_generation(session_generation)
        self._duty_controller.set_session_context(session_generation, user_id)
        if logged_in and self._session_controller.displayName:
            self._last_login_display_name = self._session_controller.displayName
        if logged_in and user_id:
            self._duty_execution_controller.reset_parallel_lanes()
            if user_id != self._last_login_user_id:
                self._last_login_actor_no = actor_no
            elif actor_no:
                self._last_login_actor_no = actor_no
            self._last_login_user_id = user_id
        elif logged_in and actor_no:
            self._last_login_actor_no = actor_no
        provisional_actor_no = "" if self._actor_identity_pending else (
            actor_no
            or (self._session_controller.saved_actor_no(user_id) if logged_in and user_id else "")
        )
        self._provisional_actor_no = provisional_actor_no
        self._duty_controller.set_actor_no(provisional_actor_no)
        if self._offline_fixture_acceptance:
            self._pending_live_refresh_generation = None
            return
        if session is not None and session.verified:
            self._duty_controller.resume_unreturned_return_recovery_after_verified_login()
            if actor_no and not self._actor_identity_pending:
                self._send_operational_event("login", status="ok", trigger_type="login")
            self._duty_controller.load_current_schedule()
            accepted = self._duty_controller.refresh_live_schedule(
                session.user_id,
                session.password,
                provisional_actor_no,
                actor_name=session.actor_name,
            )
            self._pending_live_refresh_generation = (
                None if accepted else session_generation
            )
        elif previous_actor_no:
            self._pending_live_refresh_generation = None
            self._send_operational_event(
                "logout",
                status="ok",
                trigger_type="logout",
                actor_no=previous_actor_no,
                user_id=previous_user_id,
                display_name=self._last_login_display_name,
                snapshot={"logout_method": self._pending_logout_method},
            )
            self._pending_logout_method = "unknown"

    @Slot()
    def _retry_pending_live_refresh(self) -> None:
        if self._offline_fixture_acceptance:
            self._pending_live_refresh_generation = None
            return
        generation = self._pending_live_refresh_generation
        if generation is None or self._duty_controller.isRefreshing:
            return
        session = self._session_state.session
        if (
            session is None
            or not session.verified
            or generation != self._session_state.generation
        ):
            self._pending_live_refresh_generation = None
            return
        self._pending_live_refresh_generation = None
        accepted = self._duty_controller.refresh_live_schedule(
            session.user_id,
            session.password,
            self._provisional_actor_no,
            actor_name=session.actor_name,
        )
        if not accepted and generation == self._session_state.generation:
            self._pending_live_refresh_generation = generation

    @Slot(bool)
    def setDutyModeActive(self, active: bool) -> None:
        self._duty_mode_active = bool(active)
        self._notice_collection_controller.refreshReminder()
        if not self._duty_mode_active:
            self._duty_controller.disable_auto_execution()
            self._duty_execution_controller.set_automatic_execution_enabled(False)

    @Slot(object)
    def _cached_schedule_loaded(self, schedule_data: dict) -> None:
        session = self._session_state.session
        actor_no = session.actor_no if session is not None else ""
        actor_no = str(actor_no or self._provisional_actor_no or "").strip()
        if session is None or not session.verified:
            return
        if session.actor_name:
            actor_no = actor_no_from_schedule(schedule_data, session.actor_name)
            if actor_no and actor_no != session.actor_no:
                self._duty_controller.set_actor_no(actor_no)
                self._session_controller.resolve_actor_no(actor_no, session.actor_name)
        if not actor_no:
            return
        self._session_controller.set_logged_in_status(
            duty_identity_label(
                schedule_data,
                actor_no,
                self._session_controller.displayName,
            ),
            duty_shift_label(schedule_data, actor_no),
        )
        self._work_log_settings_controller.set_schedule_data(schedule_data)

    @Slot(object)
    def _live_schedule_captured(self, schedule_data: dict) -> None:
        self._automatic_verified_context = None
        schedule_data = dict(schedule_data)
        authenticated_actor = schedule_data.pop("_authenticated_actor", {})
        self._operational_staff = operational_staff_from_schedule(schedule_data)
        session = self._session_state.session
        if str(schedule_data.get("target_date") or "") != business_roc_date():
            self._duty_controller.disable_auto_execution()
            self._duty_execution_controller.set_automatic_execution_enabled(False)
            return
        resolved_actor_no = ""
        actor_identity_unresolved = False
        actor_was_unresolved = False
        if session is not None and session.verified:
            actor_was_unresolved = not session.actor_no
            candidate_actor_no = str(authenticated_actor.get("actor_no", "") or "").strip()
            resolved_actor_name = str(authenticated_actor.get("actor_name", "") or "").strip()
            if not candidate_actor_no:
                candidate_actor_no = actor_no_from_schedule(schedule_data, session.actor_name)
                resolved_actor_name = session.actor_name
            if not candidate_actor_no:
                actor_identity_unresolved = True
                self._actor_identity_pending = True
                self._synced_actor_no = ""
                self._duty_controller.disable_auto_execution()
                self._duty_controller.set_actor_no("")
            elif candidate_actor_no != session.actor_no:
                resolved_actor_no = candidate_actor_no
                self._actor_identity_pending = False
                self._duty_controller.disable_auto_execution()
                self._synced_actor_no = resolved_actor_no
                self._synced_user_id = session.user_id
                self._last_login_actor_no = resolved_actor_no
                self._last_login_user_id = session.user_id
                self._duty_controller.set_actor_no(resolved_actor_no)
                self._session_controller.resolve_actor_no(
                    resolved_actor_no,
                    resolved_actor_name,
                )
            else:
                self._actor_identity_pending = False
                self._duty_controller.set_actor_no(candidate_actor_no)
        if session is not None and session.verified and session.actor_no and not actor_identity_unresolved:
            self._session_controller.set_logged_in_status(
                duty_identity_label(
                    schedule_data,
                    session.actor_no,
                    self._session_controller.displayName,
                ),
                duty_shift_label(schedule_data, session.actor_no),
            )
        elif actor_identity_unresolved:
            self._session_controller.setOperationalStatus(
                "已登入：登入身分待確認，已暫停自動登打。",
                "warning",
            )
        self._work_log_settings_controller.set_schedule_data(schedule_data)
        verified_session = self._session_state.session
        if (verified_session is not None and verified_session.verified
                and verified_session.actor_no and not actor_identity_unresolved
                and (verified_session.actor_name or resolved_actor_name)):
            self._automatic_verified_context = self._daily_identity_context(datetime.now())
        if self._read_only_acceptance:
            QTimer.singleShot(0, self._duty_controller.disable_auto_execution)
            return
        current_session = self._session_state.session
        self._duty_execution_controller.set_automatic_execution_enabled(bool(
            self._duty_mode_active and current_session and current_session.verified
            and current_session.actor_no and not actor_identity_unresolved
        ))
        if resolved_actor_no and actor_was_unresolved:
            self._send_operational_event("login", status="ok", trigger_type="login")
        if str(schedule_data.get("target_date") or "") == business_roc_date():
            self._start_operational_sync("board", schedule_data=schedule_data)

    @Slot()
    def _retry_current_duty_board(self) -> None:
        """Retry a failed Google duty-board post without repeating a successful hash."""

        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        if not bool(getattr(self._operational_sync_service, "board_enabled", True)):
            return
        schedule_data = dict(self._duty_controller._schedule_data)
        if str(schedule_data.get("target_date") or "") != business_roc_date():
            return
        self._start_operational_sync("board", schedule_data=schedule_data)

    @Slot(str)
    def _refresh_after_fire_day_change(self, target_roc_date: str) -> None:
        """Pause automatic work at 08:00 until the new fire-day capture succeeds."""

        target = str(target_roc_date or "").strip()
        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified or not target:
            return
        self._duty_controller.disable_auto_execution()
        if self._duty_controller.refresh_live_schedule(
            session.user_id,
            session.password,
            session.actor_no,
            target_roc_date=target,
            actor_name=session.actor_name,
        ):
            self._pending_fire_day_refresh = ""
            return
        self._pending_fire_day_refresh = target
        QTimer.singleShot(1_000, self._retry_pending_fire_day_refresh)

    @Slot()
    def _retry_pending_fire_day_refresh(self) -> None:
        target = self._pending_fire_day_refresh
        if not target:
            return
        if target != business_roc_date():
            self._pending_fire_day_refresh = ""
            return
        self._refresh_after_fire_day_change(target)

    @Slot(str, str, str, str)
    def _login_attempt_failed(self, user_id: str, message: str, error_code: str, login_method: str = "unknown") -> None:
        if self._read_only_acceptance:
            return
        snapshot = {"error_code": error_code, "login_method": login_method}
        diagnostic = self._session_controller.take_login_diagnostic()
        if diagnostic:
            snapshot['login_diagnostic'] = diagnostic
        self._send_operational_event(
            "login_failed",
            status="failed",
            trigger_type="login",
            user_id=str(user_id or "").strip(),
            error=message,
            snapshot=snapshot,
        )

    @Slot(str, str)
    def _live_capture_failed(self, message: str, error_code: str) -> None:
        trigger_type = "comparison" if error_code.startswith("comparison_") else "schedule"
        self._send_operational_event(
            "error",
            status="failed",
            trigger_type=trigger_type,
            error=message,
            snapshot={"error_code": error_code},
        )

    @Slot(object)
    def _live_snapshot_captured(self, snapshot) -> None:
        if self._read_only_acceptance:
            return
        schedule_data = snapshot.data if isinstance(snapshot.data, Mapping) else {}
        schedule_data_by_date = (
            snapshot.schedule_data_by_date
            if isinstance(snapshot.schedule_data_by_date, Mapping) and snapshot.schedule_data_by_date
            else {}
        )
        schedule_days = []
        schedule_paths = []
        for target_date, payload in sorted(schedule_data_by_date.items()):
            if not isinstance(payload, Mapping):
                continue
            actions = payload.get("actions", [])
            actions = actions if isinstance(actions, list) else []
            target_date = str(target_date or payload.get("target_date", ""))
            schedule_paths.append(f"schedule_output_{target_date}.json")
            schedule_days.append(
                {
                    "target_date": target_date,
                    "action_count": len(actions),
                    "actions": [
                        compact_action_snapshot(action)
                        for action in actions[:80]
                        if isinstance(action, Mapping)
                    ],
                }
            )
        if schedule_days:
            schedule_snapshot = {
                "paths": schedule_paths,
                "days": schedule_days,
            }
            personnel_titles = official_personnel_title_snapshot(
                str(snapshot.target_roc_date or ""),
                schedule_data_by_date.get(snapshot.target_roc_date, schedule_data),
            )
            if personnel_titles is not None:
                schedule_snapshot["personnel_titles"] = personnel_titles
            signature = json.dumps(
                schedule_snapshot,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if signature != self._last_schedule_snapshot_signature:
                self._last_schedule_snapshot_signature = signature
                self._send_operational_event(
                    "schedule_snapshot",
                    status="ok",
                    trigger_type="schedule",
                    snapshot=schedule_snapshot,
                )
        comparison_days = []
        for target_date, payload in sorted(snapshot.comparison_data.items()):
            if not isinstance(payload, Mapping):
                continue
            work_rows = payload.get("visible_work_rows", [])
            entry_rows = payload.get("visible_entry_rows", [])
            work_rows = work_rows if isinstance(work_rows, list) else []
            entry_rows = entry_rows if isinstance(entry_rows, list) else []
            comparison_day = {
                "target_date": str(target_date),
                "work_count": len(work_rows),
                "entry_count": len(entry_rows),
                "work_rows": [str(row)[:260] for row in work_rows[:50]],
                "entry_rows": [str(row)[:260] for row in entry_rows[:50]],
            }
            if "visible_entry_metadata" in payload:
                entry_metadata = payload["visible_entry_metadata"]
                aligned = isinstance(entry_metadata, list) and len(entry_metadata) == len(entry_rows)
                metadata_keys = (
                    "schema", "primary_index", "direction_index", "primary_name", "direction",
                    "category", "record_at", "system_written_at", "record_time_valid",
                    "system_written_valid", "structure_valid", "detail_present", "detail_status",
                    "reason", "_invalid",
                )
                comparison_day["entry_metadata"] = [
                    {
                        key: value
                        for key, value in entry_metadata[index].items()
                        if key in metadata_keys and (value is None or type(value) in (str, int, bool))
                    }
                    if aligned and isinstance(entry_metadata[index], Mapping)
                    else {"_invalid": True}
                    for index in range(min(len(entry_rows), 50))
                ]
            comparison_days.append(comparison_day)
        if comparison_days:
            self._send_operational_event(
                "comparison_snapshot",
                status="ok",
                trigger_type="comparison",
                snapshot={
                    "paths": [
                        f"comparison_output_{day['target_date']}.json"
                        for day in comparison_days
                    ],
                    "days": comparison_days,
                },
            )

    @Slot()
    def _refresh_hourly_live_schedule(self) -> None:
        if self._read_only_acceptance or self._worker_admissions_closed:
            return
        now = datetime.now()
        session = self._session_state.session
        if session is None or not session.verified or now.minute >= 5:
            return
        key = f"{now:%Y%m%d%H}"
        if key == self._last_hourly_refresh_key:
            return
        if self._duty_mode_active:
            accepted = self._duty_controller.refresh_live_schedule(
                session.user_id,
                session.password,
                session.actor_no,
                actor_name=session.actor_name,
            )
        else:
            accepted = self._duty_controller.refresh_live_comparisons(
                session.user_id,
                session.password,
                session.actor_no,
                target_roc_date=business_roc_date(now),
                actor_name=session.actor_name,
            )
        if accepted:
            self._last_hourly_refresh_key = key

    @Slot()
    def _capture_evening_tomorrow_schedule(self) -> None:
        """Match the legacy 18:00-24:00 missing-tomorrow snapshot prefetch."""

        if (
            self._read_only_acceptance
            or self._worker_admissions_closed
            or self._tomorrow_schedule_workers
        ):
            return
        now = datetime.now()
        session = self._session_state.session
        if session is None or not session.verified or not 18 <= now.hour < 24:
            return
        if self._duty_controller.isRefreshing:
            return
        target_roc_date = shift_roc_date(business_roc_date(now), 1)
        runtime_dir = getattr(self._schedule_capture_service, "runtime_dir", None)
        if runtime_dir is None:
            return
        schedule_path = (
            Path(runtime_dir)
            / "schedule"
            / f"schedule_output_{target_roc_date}.json"
        )
        if schedule_path.is_file():
            return
        self._tomorrow_schedule_request_id += 1
        request_id = self._tomorrow_schedule_request_id
        lane_owner = f"tomorrow-schedule:{request_id}"
        if not self._duty_controller.claim_capture_lane(lane_owner):
            return
        request = ScheduleCaptureRequest(
            session.user_id,
            session.password,
            session.actor_no,
            target_roc_date,
            session.actor_name,
        )
        worker = ScheduleCaptureWorker(
            request_id,
            self._schedule_capture_service,
            request,
            include_comparisons=False,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._tomorrow_schedule_succeeded)
        worker.failed.connect(self._tomorrow_schedule_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(
            self._tomorrow_schedule_worker_finished,
            Qt.ConnectionType.QueuedConnection,
        )
        self._tomorrow_schedule_workers[request_id] = (thread, worker)
        self._tomorrow_schedule_contexts[request_id] = (
            self._session_state.generation,
            session.user_id,
            session.actor_no,
            lane_owner,
        )
        thread.start()

    def _tomorrow_schedule_request_is_current(self, request_id: int) -> bool:
        context = self._tomorrow_schedule_contexts.get(request_id)
        session = self._session_state.session
        if context is None or session is None or not session.verified:
            return False
        generation, user_id, actor_no, _lane_owner = context
        return (
            generation == self._session_state.generation
            and user_id == session.user_id
            and actor_no == session.actor_no
        )

    @Slot(int, str, object)
    def _tomorrow_schedule_succeeded(self, request_id: int, _actor_no: str, snapshot) -> None:
        if not self._tomorrow_schedule_request_is_current(request_id):
            return
        # NAS schedule-snapshot events remain on hold until the backend update is approved.
        del snapshot

    @Slot(int, str, str, str)
    def _tomorrow_schedule_failed(
        self,
        request_id: int,
        _actor_no: str,
        message: str,
        error_code: str,
    ) -> None:
        if not self._tomorrow_schedule_request_is_current(request_id):
            return
        if error_code == "invalid_credentials":
            self._credentials_rejected(message)
        elif error_code == "login_failed":
            self._force_logout(message)

    @Slot(int)
    def _tomorrow_schedule_worker_finished(self, request_id: int) -> None:
        worker_pair = self._tomorrow_schedule_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        self._poll_tomorrow_schedule_thread(request_id)

    def _poll_tomorrow_schedule_thread(self, request_id: int) -> None:
        worker_pair = self._tomorrow_schedule_workers.get(request_id)
        if worker_pair is None:
            return
        if worker_pair[0].isFinished():
            self._tomorrow_schedule_thread_finished(request_id)
            return
        QTimer.singleShot(
            10,
            lambda request_id=request_id: self._poll_tomorrow_schedule_thread(request_id),
        )

    @Slot(int)
    def _tomorrow_schedule_thread_finished(self, request_id: int) -> None:
        worker_pair = self._tomorrow_schedule_workers.pop(request_id, None)
        context = self._tomorrow_schedule_contexts.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.deleteLater()
        if context is not None:
            self._duty_controller.release_capture_lane(context[3])

    @staticmethod
    def _tool_label(tool_id: str) -> str:
        return {
            "rest_time": "休息時間登打",
            "monthly_base": "勤務基準表登打",
        }.get(str(tool_id or ""), str(tool_id or ""))

    @staticmethod
    def _submission_action(
        request: DutySubmissionRequest,
        result: DutySubmissionResult | None = None,
    ) -> dict:
        if result is not None and result.action:
            return dict(result.action)
        actions = request.schedule_data.get("actions", [])
        if 0 <= request.action_index < len(actions) and isinstance(actions[request.action_index], Mapping):
            return dict(actions[request.action_index])
        return {}

    def _submission_ui_action_key(self, request: DutySubmissionRequest) -> str:
        """Return a key only when it still names one current task in the UI."""

        return self._duty_controller.ui_action_key_for_request(request)

    def _daily_vehicle_accounts(self, target_date: str) -> tuple[tuple[int, str, str], ...]:
        day = date.fromisoformat(target_date)
        roc_date = f"{day.year - 1911:03d}{day:%m%d}"
        path = self._schedule_repository.schedule_path(roc_date)
        if not path.is_file():
            raise DailyVehicleValidationError("尚無當日正式勤務表，車輛清點待處理。")
        try:
            snapshot = self._schedule_repository.load_path(path)
        except ScheduleLoadError:
            raise DailyVehicleValidationError("當日勤務表無法讀取，車輛清點待處理。") from None
        roster = snapshot.data.get("today")
        if snapshot.target_roc_date != roc_date or not isinstance(roster, Mapping):
            raise DailyVehicleValidationError("尚無當日勤務表，車輛清點待處理。")

        def credentials_for_person(actor, name):
            session = self._session_state.session
            if (session is not None and session.verified and session.actor_name
                    and "".join(session.actor_name.split()) == "".join(name.split())):
                return session.user_id, session.password
            return self._session_controller.saved_credentials_for_person(actor, name)

        if (roster.get("staff_complete") is False and roster.get("roc_date") == roc_date
                and self._schedule_repository.vehicle_roster_verified(roster)):
            roster = {**roster, "staff_complete": True}
        return vehicle_duty_accounts(roster, roc_date, credentials_for_person)

    @staticmethod
    def _submission_staff(request: DutySubmissionRequest) -> dict[str, dict]:
        actions = request.schedule_data.get("actions", [])
        if 0 <= request.action_index < len(actions) and actions[request.action_index].get("staff_roc_date"):
            return action_staff(request.schedule_data, actions[request.action_index])
        return operational_staff_from_schedule(request.schedule_data)

    def _submission_event_fields(
        self,
        request: DutySubmissionRequest,
        action: Mapping,
    ) -> dict[str, str]:
        actor_no = str(request.session_actor_no or "").strip()
        staff = self._submission_staff(request)
        actor_name = str(staff.get(actor_no, {}).get("name", "") or "").strip()
        if action.get("staff_roc_date"):
            session = self._session_state.session
            actor_name = (session.actor_name if session and session.verified
                          and session.user_id == request.user_id and session.actor_no == actor_no else "")
        return {
            "actor_no": actor_no,
            "user_id": str(request.user_id or "").strip(),
            "display_name": self._operational_display_name(actor_no, actor_name),
            "target": operational_person_label(str(action.get("target") or ""), staff),
        }

    @staticmethod
    def _external_return_queue_id(request: DutySubmissionRequest) -> str:
        return str(request.schedule_data.get("_unreturned_return_queue_id", "") or "").strip()

    def _is_unreturned_recovery_request(self, request: DutySubmissionRequest) -> bool:
        return request.trigger_type == "recovery" and bool(self._external_return_queue_id(request))

    def _should_send_operational_submission_event(
        self,
        request: DutySubmissionRequest,
        *,
        status: str = "",
    ) -> bool:
        if not self._is_unreturned_recovery_request(request):
            return True
        return status in {"submitted", "skipped_duplicate", "cancelled", "failed"}

    @Slot(object)
    def _publish_unreturned_return_event(self, event: Mapping) -> None:
        record = event.get("record", {}) if isinstance(event, Mapping) else {}
        if not isinstance(record, Mapping):
            return
        trigger_type = str(event.get("trigger_type") or "recovery")
        status = str(event.get("status") or "pending")
        if status == "pending" and "review_required" in dict(record.get("pending_statuses", {})).values():
            status = "review_required"
        actions = [
            dict(item)
            for item in record.get("actions", [])
            if isinstance(item, Mapping)
        ]
        if not actions and isinstance(record.get("action"), Mapping):
            actions = [dict(record["action"])]
        if not actions:
            return
        context = record.get("schedule_context", {}) if isinstance(record, Mapping) else {}
        staff = operational_staff_from_schedule(context) if isinstance(context, Mapping) else {}
        outgoing = next(
            (
                action
                for action in actions
                if action.get("kind") == "entry_log"
                and isinstance(action.get("fields"), Mapping)
                and action["fields"].get("出或入") == "值退"
            ),
            actions[0],
        )
        incoming = next(
            (
                action
                for action in actions
                if action.get("kind") == "entry_log"
                and isinstance(action.get("fields"), Mapping)
                and action["fields"].get("出或入") == "值班"
            ),
            None,
        )
        snapshot = {
            key: str(record.get(key) or "")
            for key in (
                "queue_id",
                "cancellation_id",
                "cancelled_at",
                "completion_key",
                "source_target_date",
                "origin_actor_no",
                "last_owner_actor_no",
                "blocked_actor_no",
                "unreturned_entry_at",
                "first_paused_at",
                "last_attempt_at",
                "next_retry_at",
                "expires_at",
            )
        }
        known_departures = record.get("known_departures", {})
        snapshot["known_departures"] = (
            {str(actor_no): str(entry_at) for actor_no, entry_at in known_departures.items()}
            if isinstance(known_departures, Mapping)
            else {}
        )
        snapshot["retry_interval_minutes"] = int(record.get("retry_interval_minutes") or 0)
        if record.get("record_type") in {"handoff_group", "bridge_history"}:
            bridge_history = [
                bridge
                for bridge in record.get("bridge_history", [])
                if isinstance(bridge, Mapping)
            ]
            latest_bridge = bridge_history[-1] if bridge_history else {}
            snapshot["handoff"] = {
                "completion_confirmed": status == "resolved",
                "original_handoff_time": str(outgoing.get("time") or ""),
                "outgoing_person": operational_person_label(
                    str(outgoing.get("target") or outgoing.get("actor") or ""),
                    staff or self._operational_staff,
                ),
                "scheduled_incoming_person": operational_person_label(
                    str(incoming.get("target") or "") if incoming else "",
                    staff or self._operational_staff,
                ),
                "actual_incoming_person": operational_person_label(
                    str(incoming.get("target") or "") if incoming else "",
                    staff or self._operational_staff,
                ) if status == "resolved" else "",
                "bridge_at": str(latest_bridge.get("bridged_at") or ""),
                "skipped_scheduled_people": "、".join(
                    operational_person_label(
                        str(actor_no or ""), staff or self._operational_staff
                    )
                    for actor_no in latest_bridge.get("skipped_actor_nos", [])
                ),
                "actual_incoming_people": "、".join(
                    operational_person_label(
                        str(actor_no or ""), staff or self._operational_staff
                    )
                    for actor_no in latest_bridge.get("incoming_actor_nos", [])
                    if status == "resolved"
                ),
            }
        self._send_operational_event(
            "unreturned_return",
            status=status,
            trigger_type=trigger_type,
            action=outgoing,
            target=operational_person_label(
                str(outgoing.get("target") or ""),
                staff or self._operational_staff,
            ),
            snapshot=snapshot,
        )

    @staticmethod
    def _format_duty_notification(
        action: Mapping,
        staff: Mapping[str, Mapping],
        outcome: str,
    ) -> str:
        """Keep duty notifications specific enough for parallel submissions."""

        if action.get("kind") == "handoff_preflight":
            kind = "交接預檢"
        elif action.get("kind") == "entry_log":
            kind = "出入"
        else:
            kind = "工作"
        summary = action_summary(action) or "勤務登打"
        target = target_short_label(action, staff)
        target_text = f" {target}" if target and target != "-" else ""
        return f"{kind}｜{summary}{target_text}｜{outcome}"

    def _should_notify_duty_submission(
        self,
        request: DutySubmissionRequest,
        result: DutySubmissionResult | None = None,
    ) -> bool:
        if self._duty_controller.is_handoff_preflight_request(request):
            return False
        if self._is_unreturned_return_check_request(request):
            if request.trigger_type == "manual":
                return True
            return bool(
                result is not None
                and result.status in ("submitted", "skipped_duplicate", "review_required")
            )
        if not self._external_return_queue_id(request):
            return True
        if request.trigger_type != "recovery":
            return True
        return bool(result is not None and result.status in ("submitted", "skipped_duplicate"))

    def _is_unreturned_return_check_request(self, request: DutySubmissionRequest) -> bool:
        if request.trigger_type not in ("due", "recovery", "manual"):
            return False
        action = self._submission_action(request)
        fields = action.get("fields", {})
        return bool(
            action.get("kind") == "entry_log"
            and isinstance(fields, Mapping)
            and fields.get("領用事由及地點", "") in ("退勤", "休息後退勤")
        )

    @Slot(object)
    def _submission_started(self, request: DutySubmissionRequest) -> None:
        if not self._should_notify_duty_submission(request):
            return
        action = self._submission_action(request)
        self._tray_controller.notify(
            "SinpoSmart",
            self._format_duty_notification(
                action,
                self._submission_staff(request),
                "開始登打",
            ),
        )

    @Slot(object, str)
    def _submission_progress(self, request: DutySubmissionRequest, message: str) -> None:
        if (
            message != UNRETURNED_RETURN_QUERY_STARTED_STATUS
            or request.trigger_type not in ("recovery", "manual")
        ):
            return
        queue_id = self._external_return_queue_id(request)
        if queue_id:
            self._duty_controller.report_external_return_recovery_started(
                queue_id,
                trigger_type=request.trigger_type,
            )

    @Slot(object)
    def _submission_queued(self, request: DutySubmissionRequest) -> None:
        action = self._submission_action(request)
        is_handoff_preflight = self._duty_controller.is_handoff_preflight_request(request)
        if (
            not is_handoff_preflight
            and self._should_send_operational_submission_event(request)
        ):
            self._send_operational_event(
                "action_queued",
                status="pending_write_automation",
                trigger_type=request.trigger_type,
                action=action,
                snapshot={
                    "action_index": request.action_index,
                    "completion_key": request.action_key or action_completion_key(action),
                },
                **self._submission_event_fields(request, action),
            )

    @Slot(object, str, str)
    def _submission_cancelled(
        self,
        request: DutySubmissionRequest,
        message: str,
        error_code: str,
    ) -> None:
        queue_id = self._external_return_queue_id(request)
        if queue_id:
            self._duty_controller.release_external_return_recovery(queue_id)
        if self._duty_controller.is_handoff_preflight_request(request):
            if error_code == "automation_paused":
                self._duty_controller.handle_handoff_preflight_failure(request, message, error_code)
            return
        if error_code == "automation_paused" and self._duty_controller.request_matches_current_session(request):
            self._duty_controller.handle_submission_request_result(request, "cancelled", message, "")
        if not self._should_send_operational_submission_event(request, status="cancelled"):
            return
        action = self._submission_action(request)
        self._send_operational_event(
            "action_result",
            status="cancelled",
            trigger_type=request.trigger_type,
            action=action,
            error=message,
            snapshot={
                "action_index": request.action_index,
                "completion_key": request.action_key or action_completion_key(action),
                "error_code": error_code,
            },
            **self._submission_event_fields(request, action),
        )

    @Slot(object, object)
    def _submission_finished(
        self,
        request: DutySubmissionRequest,
        result: DutySubmissionResult,
    ) -> None:
        queue_id = self._external_return_queue_id(request)
        is_handoff_preflight = self._duty_controller.is_handoff_preflight_request(request)
        request_is_current = self._duty_controller.request_matches_current_session(request)
        if not is_handoff_preflight:
            self._duty_controller.record_verified_notice_handoff(request, result.status)
        result_applied = False
        if is_handoff_preflight and request_is_current:
            if result.status == "paused_external":
                self._duty_controller.handle_handoff_preflight_paused(
                    request,
                    result.comparison,
                )
            elif result.status == "handoff_preflight_ready":
                if self._duty_controller.handle_handoff_preflight_ready(request):
                    self._enqueue_handoff_group_after_preflight(request)
            else:
                self._duty_controller.handle_handoff_preflight_failure(
                    request,
                    result.message,
                    "preflight_incomplete",
                )
        elif queue_id and request_is_current:
            action = self._submission_action(request, result)
            component_key = str(
                request.schedule_data.get("_unreturned_return_component_key", "") or ""
            )
            result_applied = self._duty_controller.handle_external_return_queue_result(
                queue_id,
                action,
                result.status,
                component_key,
                trigger_type=request.trigger_type,
                comparison=result.comparison,
            )
        elif not is_handoff_preflight and not queue_id:
            result_applied = self._duty_controller.handle_submission_request_result(
                request,
                result.status,
                result.message,
                str(result.result_path),
                result.comparison,
            )
        action = self._submission_action(request, result)
        if (
            not is_handoff_preflight
            and result_applied
            and result.status in {"submitted", "skipped_duplicate"}
        ):
            action_key = self._submission_ui_action_key(request)
            if action_key:
                self.dutyActionRecovered.emit(action_key)
        if (
            not is_handoff_preflight
            and self._should_send_operational_submission_event(request, status=result.status)
        ):
            result_snapshot = {
                "action_index": request.action_index,
                "completion_key": request.action_key or action_completion_key(action),
            }
            confirmation_state = str(result.comparison.get("confirmation_state", "") or "")
            confirmation_error_code = str(
                result.comparison.get("confirmation_error_code", "") or ""
            )
            if confirmation_state:
                result_snapshot["confirmation_state"] = confirmation_state
            if confirmation_error_code:
                result_snapshot["confirmation_error_code"] = confirmation_error_code
            self._send_operational_event(
                "action_result",
                status=result.status,
                trigger_type=request.trigger_type,
                action=action,
                result_ref=Path(result.result_path).name,
                error=result.message if confirmation_state == "form_not_submitted" else "",
                snapshot=result_snapshot,
                **self._submission_event_fields(request, action),
            )
            if result.status == "submitted":
                outcome = "登打完成"
            elif result.status == "skipped_duplicate":
                outcome = "已有資料，略過"
            else:
                outcome = str(result.message or "登打未完成").strip()
            if self._should_notify_duty_submission(request, result):
                self._tray_controller.notify(
                    "SinpoSmart",
                    self._format_duty_notification(action, self._submission_staff(request), outcome),
                )

    @Slot(object, str, str, str)
    def _submission_failed(
        self,
        request: DutySubmissionRequest,
        message: str,
        error_code: str,
        result_path: str,
    ) -> None:
        credentials_rejected = (error_code == "invalid_credentials"
                                and self._duty_controller.request_matches_current_session(request))
        if self._read_only_acceptance:
            is_handoff_preflight = self._duty_controller.is_handoff_preflight_request(request)
            if not is_handoff_preflight:
                failure_applied = self._duty_controller.handle_submission_request_failure(
                    request,
                    message,
                    error_code,
                )
                if failure_applied:
                    action_key = self._submission_ui_action_key(request)
                    if action_key:
                        self.dutyActionFailed.emit(action_key, str(message or "").strip())
            if error_code == "login_failed":
                self._duty_controller.disable_auto_execution()
                self._force_logout(message)
            elif credentials_rejected:
                self._credentials_rejected(message)
            elif error_code == "session_expired" and self._duty_controller.request_matches_current_session(request):
                self._website_session_expired(message)
            return
        queue_id = self._external_return_queue_id(request)
        action = self._submission_action(request)
        is_handoff_preflight = self._duty_controller.is_handoff_preflight_request(request)
        request_is_current = self._duty_controller.request_matches_current_session(request)
        failure_applied = False
        if is_handoff_preflight and request_is_current:
            self._duty_controller.handle_handoff_preflight_failure(request, message, error_code)
        elif queue_id and request_is_current:
            component_key = str(
                request.schedule_data.get("_unreturned_return_component_key", "") or ""
            )
            failure_applied = self._duty_controller.handle_external_return_queue_failure(
                queue_id,
                action,
                message,
                component_key,
                trigger_type=request.trigger_type,
                error_code=error_code,
            )
            if error_code == "login_failed":
                self._duty_controller.disable_auto_execution()
                self._force_logout(message)
        elif not is_handoff_preflight and not queue_id:
            failure_applied = self._duty_controller.handle_submission_request_failure(
                request,
                message,
                error_code,
            )
            if not failure_applied and request_is_current and error_code == "login_failed":
                self._duty_controller.disable_auto_execution()
                self._force_logout(message)
        if not is_handoff_preflight and failure_applied:
            action_key = self._submission_ui_action_key(request)
            if action_key:
                self.dutyActionFailed.emit(action_key, str(message or "").strip())
        if (
            not is_handoff_preflight
            and self._should_send_operational_submission_event(request, status="failed")
        ):
            self._send_operational_event(
                "action_result",
                status="failed",
                trigger_type=request.trigger_type,
                action=action,
                error=message,
                result_ref=Path(result_path).name if result_path else "",
                snapshot={
                    "action_index": request.action_index,
                    "completion_key": request.action_key or action_completion_key(action),
                    "error_code": error_code,
                },
                **self._submission_event_fields(request, action),
            )
            detail = str(message or "登打失敗").strip()
            if self._should_notify_duty_submission(request):
                self._tray_controller.notify(
                    "SinpoSmart",
                    self._format_duty_notification(
                        action,
                        self._submission_staff(request),
                        f"登打失敗：{detail}",
                    ),
                )
        if error_code == "validation_error":
            return
        try:
            package_path = self._diagnostics_service.export(
                DiagnosticSnapshot(
                    login_status=self._session_controller.loginStatus,
                    duty_status=message,
                    target_date=str(request.schedule_data.get("target_date", "")),
                    session_actor=request.session_actor_no,
                    session_verified=request_is_current,
                    action_key=request.action_key or action_completion_key(action),
                    action_kind=str(action.get("kind") or ""),
                    trigger_type=request.trigger_type,
                    error_code=error_code,
                    result_ref=Path(result_path).name if result_path else "",
                ),
                secrets=(request.password,),
            )
        except DiagnosticExportError as exc:
            self._diagnostics_status = str(exc)
        else:
            self._diagnostics_status = f"問題包已匯出：{package_path.name}"
            if self._queue_diagnostic_package(package_path):
                self._diagnostics_status += "；已排入 NAS 背景上傳。"
        self.diagnosticsChanged.emit()
        if credentials_rejected:
            self._credentials_rejected(message)
        elif error_code == "session_expired" and request_is_current:
            self._website_session_expired(message)

    def _tool_run_started(self, tool_name: str, tool_label: str, *, mode: str = "") -> None:
        run_id = uuid4().hex
        self._active_tool_runs[tool_name] = (tool_label, mode, run_id)
        self._shutdown_terminal_tool_runs.discard(tool_name)
        session = self._session_state.session
        self._tool_run_sessions[tool_name] = (
            self._session_state.generation, str(session.user_id or "") if session else ""
        )
        self._tool_run_secrets[tool_name] = (session.password,) if session and session.password else ()
        tool_controller = {"duty_sheet": self._duty_sheet_controller,
                           "rest_time": self._rest_monthly_controller,
                           "monthly_base": self._rest_monthly_controller,
                           "daily_vehicle": self._daily_vehicle_controller}.get(tool_name)
        if tool_controller is not None:
            worker_pair = tool_controller._workers.get(tool_controller._request_id)
            request = getattr(worker_pair[1], "request", None) if worker_pair else None
            request_secret = getattr(request, "password", "")
            if isinstance(request_secret, str) and request_secret:
                self._tool_run_secrets[tool_name] = tuple(dict.fromkeys(
                    (*self._tool_run_secrets[tool_name], request_secret)))
        self._tool_run_actors[tool_name] = {
            "actor_no": str(session.actor_no or "") if session else self._session_controller.actorNo,
            "user_id": str(session.user_id or "") if session else self._session_controller.userId,
            "display_name": self._session_controller.displayName or (str(session.actor_name or "") if session else ""),
        }
        actor_no = self._session_controller.actorNo
        actor_name = str(session.actor_name or "").strip() if session is not None else ""
        operator = (
            f"{actor_no}番 {actor_name}"
            if actor_no and actor_name
            else actor_name
            or self._session_controller.displayName
            or self._session_controller.userId
            or "目前登入人員"
        )
        self._tool_controller.record_started(
            tool_name,
            tool_label,
            operator,
            self._tool_usage_period(tool_name),
            actor_no=self._session_controller.actorNo,
            user_id=self._session_controller.userId,
        )
        snapshot = {"tool_name": tool_name, "tool_label": tool_label}
        run_context = {}
        if tool_name == "duty_sheet":
            self._duty_sheet_controller.clear_annotation_report()
            automatic_record = getattr(self, "_automatic_tool_record", None)
            automatic = bool(automatic_record and automatic_record["tool_id"] == tool_name)
            if automatic and not self._duty_sheet_controller.isRunning:
                prepared = getattr(self, "_automatic_prepared_request", None)
                workbook_path = prepared.workbook_path if prepared else ""
                target_date = prepared.target_date if prepared else automatic_record["target_date"]
            else:
                workbook_path = self._duty_sheet_controller.workbookPath
                target_date = self._duty_sheet_controller.targetDate
            run_context = {
                "workbook_name": Path(workbook_path).name if workbook_path else "",
                "target_date": str(target_date or ""),
                "execution_mode": "automatic" if automatic else "manual",
            }
        elif tool_name == "daily_vehicle":
            run_context = self._daily_vehicle_controller.run_context
            automatic_record = self._automatic_tool_record
            if (automatic_record and automatic_record["tool_id"] == tool_name
                    and not self._daily_vehicle_controller.isRunning):
                run_context = {
                    "target_date": parse_roc_date(automatic_record["target_date"]).isoformat(),
                    "execution_mode": "automatic",
                }
        elif tool_name == "civilpower":
            run_context = dict(getattr(self._civilpower_controller, "run_context", {}))
        self._tool_run_contexts[tool_name] = run_context
        snapshot.update(run_context)
        if self._automatic_tool_record and self._automatic_tool_record["tool_id"] == tool_name:
            snapshot["automatic"] = True
            snapshot.setdefault("target_date", self._automatic_tool_record["target_date"])
        if run_id:
            snapshot["run_id"] = run_id
        if mode:
            snapshot["mode"] = mode
        self._send_operational_event(
            "tool_action_started",
            status="started",
            trigger_type="tool_start",
            snapshot=snapshot,
            **self._tool_run_actors[tool_name],
        )

    def _tool_run_finished(
        self,
        tool_name: str,
        tool_label: str,
        message: str,
        *,
        notify: bool = True,
        snapshot_extra: Mapping[str, object] | None = None,
        allow_during_shutdown: bool = False,
    ) -> None:
        if self._operational_sync_shutting_down and not allow_during_shutdown:
            return
        if tool_name in self._shutdown_terminal_tool_runs:
            return
        active_run = self._active_tool_runs.pop(tool_name, None)
        self._tool_run_sessions.pop(tool_name, None)
        self._tool_run_secrets.pop(tool_name, None)
        run_actor = self._tool_run_actors.pop(tool_name, {})
        run_context = self._tool_run_contexts.pop(tool_name, {})
        if tool_name == "daily_vehicle" and not run_context:
            run_context = self._daily_vehicle_controller.run_context
        rescue_state = str((snapshot_extra or {}).get("rescue_video_state") or "") if tool_name.startswith("rescue_video") else ""
        status = {"loaded": "loaded", "needs_input": "waiting", "partial": "partial"}.get(rescue_state, "completed")
        vehicle_report = self._daily_vehicle_controller.completion_report if tool_name == "daily_vehicle" else None
        usage_extra = {"vehicle_report": vehicle_report} if vehicle_report is not None else {}
        if tool_name == "civilpower":
            usage_extra["attendance_details"] = run_context
        self._tool_controller.record_finished(tool_name, rescue_state or status, message, **usage_extra)
        self._finish_automatic_tool(tool_name, True)
        snapshot = {"tool_name": tool_name, "tool_label": tool_label}
        snapshot.update(run_context)
        run_id = active_run[2] if active_run is not None else ""
        if vehicle_report is not None:
            if vehicle_report.get("ppe_signals"):
                snapshot["ppe_signals"] = vehicle_report["ppe_signals"]
            snapshot["daily_vehicle_report"] = {key: value for key, value in vehicle_report.items() if key not in {"assignments", "ppe_signals"}}
        if run_id:
            snapshot["run_id"] = run_id
            if tool_name == "duty_sheet":
                snapshot.update(self._duty_sheet_controller.completed_run_details())
        if snapshot_extra:
            snapshot.update(snapshot_extra)
        self._send_operational_event(
            "tool_action_finished",
            status=status,
            trigger_type="tool_finish",
            content=message,
            snapshot=snapshot,
            **run_actor,
        )
        if notify:
            self._tray_controller.notify("SinpoSmart", message)

    def _tool_run_failed(
        self,
        tool_name: str,
        tool_label: str,
        message: str,
        *,
        mode: str = "",
        notify: bool = True,
        force: bool = False,
        allow_during_shutdown: bool = False,
        snapshot_extra: Mapping[str, object] | None = None,
        failure_stage: str = "",
    ) -> None:
        if self._operational_sync_shutting_down and not allow_during_shutdown:
            return
        if tool_name in self._shutdown_terminal_tool_runs and not force:
            return
        if tool_name.startswith("rescue_video") and (snapshot_extra or {}).get("rescue_video_state") == "needs_input":
            self._tool_run_finished(
                tool_name, tool_label, message, notify=notify,
                snapshot_extra=snapshot_extra, allow_during_shutdown=allow_during_shutdown,
            )
            return
        active_run = self._active_tool_runs.pop(tool_name, None)
        run_session = self._tool_run_sessions.pop(tool_name, None)
        run_secrets = self._tool_run_secrets.pop(tool_name, ())
        message = redact_diagnostic_text(message, run_secrets)
        run_actor = self._tool_run_actors.pop(tool_name, {})
        run_context = self._tool_run_contexts.pop(tool_name, {})
        if tool_name == "daily_vehicle" and not run_context:
            run_context = self._daily_vehicle_controller.run_context
        if tool_name == "duty_sheet" and (run_context.get("workbook_name") or run_context.get("target_date")):
            execution_mode = "自動" if run_context.get("execution_mode") == "automatic" else "手動"
            message = (
                f"Excel：{run_context.get('workbook_name') or '尚未選定'}\n"
                f"登打日期：{run_context.get('target_date') or '未知'}\n"
                f"執行方式：{execution_mode}\n\n{message}"
            )
        vehicle_report = self._daily_vehicle_controller.completion_report if tool_name == "daily_vehicle" else None
        if tool_name == "daily_vehicle" and failure_stage:
            vehicle_report = {
                "target_date": run_context["target_date"], "execution_mode": "automatic",
                "verified": False, "reason_code": "execution_unconfirmed", "items": [],
            }
        usage_extra = {"vehicle_report": vehicle_report} if vehicle_report is not None else {}
        credentials_pending = bool(vehicle_report and vehicle_report.get("account_rejections_only") is True)
        self._tool_controller.record_finished(tool_name, "waiting" if credentials_pending else "failed",
                                              message, **usage_extra)
        self._finish_automatic_tool(tool_name, False)
        snapshot = {"tool_name": tool_name, "tool_label": tool_label}
        snapshot.update(run_context)
        run_id = active_run[2] if active_run is not None else ""
        if vehicle_report is not None:
            if vehicle_report.get("ppe_signals"):
                snapshot["ppe_signals"] = vehicle_report["ppe_signals"]
            snapshot["daily_vehicle_report"] = {
                key: value for key, value in vehicle_report.items() if key not in {"assignments", "account_rejections_only", "ppe_signals"}
            }
            if credentials_pending:
                snapshot["daily_vehicle_report"]["reason_code"] = "execution_unconfirmed"
                snapshot["daily_vehicle_report"]["items"] = [
                    dict(item, reason_code="execution_unconfirmed") if item["reason_code"] == "no_eligible_account" else item
                    for item in vehicle_report["items"]
                ]
        if run_id:
            snapshot["run_id"] = run_id
            if tool_name == "duty_sheet":
                snapshot.update(self._duty_sheet_controller.completed_run_details())
        failure_stage = failure_stage or self._failure_stage_for_tool(tool_name)
        if failure_stage and not credentials_pending:
            snapshot["failure_stage"] = failure_stage
        failure_detail = self._failure_detail_for_tool(tool_name)
        if failure_detail and not credentials_pending:
            snapshot["failure_detail"] = redact_diagnostic_text(failure_detail, run_secrets)
        controller = {"duty_sheet": self._duty_sheet_controller,
                      "rest_time": self._rest_monthly_controller,
                      "monthly_base": self._rest_monthly_controller,
                      "civilpower": self._civilpower_controller}.get(tool_name)
        failure_code = str(getattr(controller, "failureCode", "unknown") or "unknown")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", failure_code):
            failure_code = "unknown"
        if failure_code not in {"unknown", "unknown_error"}:
            snapshot["error_code"] = failure_code
        if mode:
            snapshot["mode"] = mode
        if snapshot_extra:
            snapshot.update(snapshot_extra)
        if credentials_pending:
            message = "無其他隊員可接手，剩餘車輛清點待處理。"
        self._send_operational_event(
            "tool_action_finished",
            status="pending" if credentials_pending else "failed",
            trigger_type="tool_finish",
            error="" if credentials_pending else message,
            content=message if credentials_pending else "",
            snapshot=snapshot,
            **run_actor,
        )
        if notify:
            self._tray_controller.notify("SinpoSmart", message)
        if (not credentials_pending and active_run is not None and not self._read_only_acceptance
                and not allow_during_shutdown and not self._worker_admissions_closed):
            try:
                package_path = self._diagnostics_service.export(DiagnosticSnapshot(
                    duty_status=message,
                    target_date=self._diagnostic_target_date(run_context.get("target_date")),
                    session_actor=str(run_actor.get("actor_no") or ""),
                    action_key=run_id, action_kind=tool_name, trigger_type="tool_finish",
                    error_code=failure_code if failure_code not in {"unknown", "unknown_error"}
                    else failure_stage or "unknown_error",
                ), secrets=run_secrets)
                if self._queue_diagnostic_package(package_path):
                    self._diagnostics_status = "工具問題包已保存本機並排入 NAS 上傳。"
                    self.diagnosticsChanged.emit()
            except Exception as exc:
                self._operational_sync_service.record_unhandled_failure("diagnostic_drain", exc)
                self._diagnostics_status = "工具問題包建立失敗，已保留原有執行結果。"
                self.diagnosticsChanged.emit()
        session = self._session_state.session
        if (active_run is not None and failure_code == "invalid_credentials" and session is not None
                and run_session == (self._session_state.generation, session.user_id)):
            self._credentials_rejected(message)

    @staticmethod
    def _diagnostic_target_date(value: object) -> str:
        """Use only the frozen run's valid date when selecting diagnostic files."""
        text = str(value or "").strip()
        try:
            if re.fullmatch(r"\d{7}", text):
                target = date(int(text[:3]) + 1911, int(text[3:5]), int(text[5:]))
            else:
                target = date.fromisoformat(text.replace("/", "-"))
            year = target.year - 1911
            return f"{year:03d}{target.month:02d}{target.day:02d}" if 0 < year < 1000 else ""
        except (TypeError, ValueError):
            return ""

    def _finalize_active_tool_runs_for_shutdown(self) -> None:
        self._allow_shutdown_operational_sync = True
        try:
            for tool_name, (tool_label, mode, _run_id) in tuple(self._active_tool_runs.items()):
                self._shutdown_terminal_tool_runs.add(tool_name)
                self._tool_run_failed(
                    tool_name,
                    tool_label,
                    "主程式關閉，未取得工具完成結果。",
                    mode=mode,
                    notify=False,
                    force=True,
                    allow_during_shutdown=True,
                )
        finally:
            self._allow_shutdown_operational_sync = False

    def _rescue_video_run_succeeded(self, message: str) -> None:
        self._tool_run_finished(
            "rescue_video",
            "救護行車紀錄器",
            message,
            notify=self._rescue_video_controller.lastCompletedMode in {"copy", "delete"},
            snapshot_extra=self._rescue_video_controller.completed_run_details(),
        )

    def _failure_stage_for_tool(self, tool_name: str) -> str:
        controllers = {
            "duty_sheet": self._duty_sheet_controller,
            "civilpower": self._civilpower_controller,
            "rest_time": self._rest_monthly_controller,
            "monthly_base": self._rest_monthly_controller,
            "daily_vehicle": self._daily_vehicle_controller,
            "rescue_video": self._rescue_video_controller,
            "rescue_video_preflight": self._rescue_video_controller,
        }
        controller = controllers.get(tool_name)
        return str(getattr(controller, "failureStage", "unknown") or "unknown")

    def _failure_detail_for_tool(self, tool_name: str) -> str:
        controllers = {
            "rest_time": self._rest_monthly_controller,
            "monthly_base": self._rest_monthly_controller,
        }
        controller = controllers.get(tool_name)
        return str(getattr(controller, "failureDetail", "") or "")

    def _tool_usage_period(self, tool_name: str) -> str:
        if self._automatic_tool_record and self._automatic_tool_record["tool_id"] == tool_name:
            return self._automatic_tool_record["target_date"]
        if tool_name == "duty_sheet":
            try:
                target = datetime.strptime(self._duty_sheet_controller.targetDate, "%Y/%m/%d")
                return f"{target.year - 1911:03d}{target.month:02d}{target.day:02d}"
            except ValueError:
                return ""
        if tool_name == "daily_vehicle":
            return self._tool_controller.current_calendar_roc_date()
        if tool_name == "rest_time":
            month = self._rest_monthly_controller.restMonth
        elif tool_name == "monthly_base":
            month = self._rest_monthly_controller.monthlyMonth
        else:
            return ""
        month_digits = "".join(character for character in str(month) if character.isdigit())
        return f"{self._rest_monthly_controller.rocYear:03d}{int(month_digits or '0'):02d}"

    def _poll_remote_notice_credentials(self) -> None:
        if (self._read_only_acceptance or self._worker_admissions_closed or self._operational_sync_shutting_down
                or getattr(self._operational_sync_service, "heartbeat_enabled", False) is not True):
            return
        if any(item[1] == "notice_credentials_pull" for item in self._operational_sync_queue):
            return
        if any(getattr(worker, "operation", "") == "notice_credentials_pull"
               for _thread, worker in self._operational_sync_workers.values()):
            return
        self._start_operational_sync("notice_credentials_pull")

    def _ack_remote_notice_credentials(self, request_id: str, status: str, code: str = "") -> None:
        self._start_operational_sync("notice_credentials_ack", fields={
            "request_id": request_id, "status": status, "result_code": code})

    @Slot(object)
    def _remote_notice_credentials_received(self, command) -> None:
        if (self._read_only_acceptance or self._worker_admissions_closed or not isinstance(command, dict)
                or command.get("account") != "tyfd01214"):
            return
        request_id = str(command.get("request_id") or "")
        if command.get("status") not in {"pending", "stored"}:
            return
        try:
            receipt = self._operational_sync_service.load_notice_credential_receipt()
            if receipt.get("request_id") != request_id:
                if command["status"] != "pending":
                    self._ack_remote_notice_credentials(request_id, "failed", "receipt_failed")
                    return
                if (self._notice_collection_controller.isRunning
                        or self._notice_collection_controller.verificationState in {"waiting", "verifying"}):
                    return
                self._operational_sync_service.save_notice_credential_receipt(request_id, "applying")
                if not self._session_controller.saveNoticePassword(command.get("password", ""), verify=False):
                    self._operational_sync_service.save_notice_credential_receipt(request_id, "failed")
                    self._ack_remote_notice_credentials(request_id, "failed", "storage_failed")
                    return
                self._operational_sync_service.save_notice_credential_receipt(request_id, "stored")
                receipt = {"request_id": request_id, "state": "stored"}
            state = receipt["state"]
            if state == "verifying" and self._remote_notice_verification_request == request_id:
                return
            if state in {"applying", "verifying"}:
                self._operational_sync_service.save_notice_credential_receipt(request_id, "failed")
                self._ack_remote_notice_credentials(request_id, "failed", "verification_interrupted")
            elif state in {"stored", "verified", "failed"}:
                self._ack_remote_notice_credentials(request_id, state,
                    "verification_failed" if state == "failed" else "")
        except Exception:
            self._ack_remote_notice_credentials(request_id, "failed", "receipt_failed")
        finally:
            command.pop("password", None)

    @Slot(object)
    def _remote_notice_credentials_acknowledged(self, command) -> None:
        if (self._read_only_acceptance or self._worker_admissions_closed or not isinstance(command, dict)
                or command.get("status") != "stored"):
            return
        request_id = str(command.get("request_id") or "")
        try:
            receipt = self._operational_sync_service.load_notice_credential_receipt()
            if receipt != {"request_id": request_id, "state": "stored"}:
                return
            self._operational_sync_service.save_notice_credential_receipt(request_id, "verifying")
            self._remote_notice_verification_request = request_id
            self._notice_collection_controller.verifyLogin()
        except Exception:
            self._remote_notice_verification_request = ""
            self._ack_remote_notice_credentials(request_id, "failed", "receipt_failed")

    @Slot()
    def _remote_notice_verification_changed(self) -> None:
        request_id = self._remote_notice_verification_request
        state = self._notice_collection_controller.verificationState
        if not request_id or state not in {"verified", "error"}:
            return
        status = "verified" if state == "verified" else "failed"
        try:
            self._operational_sync_service.save_notice_credential_receipt(request_id, status)
            self._ack_remote_notice_credentials(request_id, status,
                "verification_failed" if status == "failed" else "")
        except Exception:
            self._ack_remote_notice_credentials(request_id, "failed", "receipt_failed")
        finally:
            self._remote_notice_verification_request = ""

    @Slot()
    def _remote_notice_manual_override(self) -> None:
        request_id = self._remote_notice_verification_request
        if not request_id:
            try:
                receipt = self._operational_sync_service.load_notice_credential_receipt()
                if isinstance(receipt, dict) and receipt.get("state") in {"applying", "stored", "verifying"}:
                    request_id = str(receipt.get("request_id") or "")
            except Exception:
                return
        if request_id:
            self._remote_notice_verification_request = ""
            try:
                self._operational_sync_service.save_notice_credential_receipt(request_id, "failed")
            except Exception:
                pass
            self._ack_remote_notice_credentials(request_id, "failed", "verification_interrupted")

    @Slot(object)
    def _notice_collection_report_ready(self, report: dict) -> None:
        if self._read_only_acceptance:
            return
        verification_only = report.get("verification_only") is True
        trigger_type = "notice_verify" if verification_only else "notice_poll"
        fields = {
            "status": report["state"], "trigger_type": trigger_type,
            "actor_no": "", "user_id": "", "display_name": "",
            "content": "通報登入驗證" if verification_only else "通報收取檢查",
            "error": report["message"] if report["state"] in {"failed", "partial", "uncertain"} else "",
            "snapshot": {"run_id": report["run_id"], "notice_collection": report},
        }
        try:
            payload = self._operational_sync_service.build_event_payload("notice_collection", **fields)
            self._operational_sync_service.persist_event_payload(payload)
        except Exception as exc:
            self._operational_sync_service.record_unhandled_failure("event", exc)
            return
        if not self._worker_admissions_closed:
            self._start_operational_sync("event_drain")
        if report.get("state") in {"failed", "partial", "uncertain"} and report.get("part_index", 0) == 0:
            try:
                day = datetime.fromisoformat(str(report.get("calendar_day") or ""))
                package_path = self._diagnostics_service.export(DiagnosticSnapshot(
                    duty_status=str(report.get("message") or "通報收取失敗"),
                    target_date=f"{day.year - 1911:03d}{day.month:02d}{day.day:02d}",
                    action_key=str(report.get("run_id") or ""), action_kind="notice_collection", trigger_type=trigger_type,
                    error_code=str(report.get("error_code") or report.get("error_stage") or "unknown_error"),
                ))
                if self._queue_diagnostic_package(package_path):
                    self._diagnostics_status = "通報問題包已保存本機並排入 NAS 上傳。"
                    self.diagnosticsChanged.emit()
            except Exception as exc:
                self._operational_sync_service.record_unhandled_failure("diagnostic_drain", exc)
                self._diagnostics_status = "通報問題包建立失敗，已保留原有收取紀錄。"
                self.diagnosticsChanged.emit()

    def _send_operational_event(self, record_type: str, **fields) -> None:
        if self._read_only_acceptance:
            return
        session = self._session_state.session
        action = fields.get("action") if isinstance(fields.get("action"), Mapping) else {}
        if action and "target" not in fields:
            fields["target"] = operational_person_label(
                str(action.get("target") or ""),
                action_staff(self._duty_controller._schedule_data, action)
                if action.get("staff_roc_date") else self._operational_staff,
            )
        event_fields = {
            "actor_no": session.actor_no if session else self._synced_actor_no,
            "user_id": session.user_id if session else self._synced_user_id,
            "display_name": self._session_controller.displayName,
        }
        event_fields.update(fields)
        if isinstance(fields.get("snapshot"), Mapping) and fields["snapshot"].get("tool_name") == "civilpower":
            event_fields.update(self._civilpower_controller.run_actor)
        if record_type == "login":
            event_fields["snapshot"] = {
                **dict(event_fields.get("snapshot") or {}),
                "login_method": session.login_method if session else "unknown",
            }
            evidence = getattr(session, "login_evidence", None)
            if isinstance(evidence, dict):
                signals = evidence.get("ppe_signals")
                digest = evidence.get("ppe_source_sha")
                if (isinstance(signals, dict) and signals.get("login") in ("native", "scripted")
                        and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)):
                    event_fields["snapshot"].update(ppe_signals={"login": signals["login"]}, ppe_source_sha=digest)
                    shapes = evidence.get("shadow_shape")
                    value = shapes.get("login") if isinstance(shapes, dict) else None
                    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
                        event_fields["snapshot"]["shadow_shape"] = {"login": value}
        event_fields["display_name"] = self._operational_display_name(
            str(event_fields.get("actor_no") or ""),
            str(event_fields.get("display_name") or ""),
        )
        self._start_operational_sync(
            "event",
            record_type=record_type,
            fields=event_fields,
        )

    @staticmethod
    def _operational_display_name(actor_no: str, display_name: str) -> str:
        """Keep NAS login records in the single ``番號 姓名`` display format."""

        actor = str(actor_no or "").strip().removesuffix("番").strip()
        raw = str(display_name or "").strip()
        if not actor:
            match = re.match(r"^(\d+)\s*番(?:\s+|$)", raw)
            if match is not None:
                actor = match.group(1)
        name = re.sub(r"^\s*\d+\s*番\s*", "", raw)
        name = re.sub(
            r"^(?:(?:副小隊長|小隊長|分隊長|副中隊長|中隊長|大隊長|隊員)\s+)+",
            "",
            name,
        ).strip()
        name = re.sub(r"\s+", " ", name)
        return f"{actor}番 {name}".strip() if actor else name

    def _start_operational_sync(
        self,
        operation: str,
        *,
        record_type: str = "",
        fields: dict | None = None,
        schedule_data: dict | None = None,
    ) -> None:
        if self._worker_admissions_closed and not self._allow_shutdown_operational_sync:
            return
        self._operational_sync_request_id += 1
        request_id = self._operational_sync_request_id
        request = (
            request_id,
            operation,
            record_type,
            dict(fields or {}),
            dict(schedule_data or {}),
        )
        self._operational_sync_queue.append(request)
        self._start_next_operational_sync()

    def _start_next_operational_sync(self) -> None:
        if (
            self._operational_sync_shutting_down
            or self._operational_sync_workers
            or not self._operational_sync_queue
        ):
            return
        self._launch_operational_sync(self._operational_sync_queue.popleft())

    def _launch_operational_sync(
        self,
        request: tuple[int, str, str, dict, dict],
    ) -> None:
        request_id, operation, record_type, fields, schedule_data = request
        worker = OperationalSyncWorker(
            request_id,
            self._operational_sync_service,
            operation,
            record_type=record_type,
            fields=fields,
            schedule_data=schedule_data,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        worker.noticeCredentialsReceived.connect(self._remote_notice_credentials_received)
        worker.noticeCredentialsAcknowledged.connect(self._remote_notice_credentials_acknowledged)
        thread.started.connect(worker.run)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._operational_sync_worker_finished)
        self._operational_sync_workers[request_id] = (thread, worker)
        thread.start()

    @Slot(int)
    def _operational_sync_worker_finished(self, request_id: int) -> None:
        worker_pair = self._operational_sync_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_operational_sync_thread_finished(request_id)
            return
        self._operational_sync_thread_finished(request_id)
        thread.deleteLater()

    def _poll_operational_sync_thread_finished(self, request_id: int) -> None:
        worker_pair = self._operational_sync_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(
                50,
                lambda: self._poll_operational_sync_thread_finished(request_id),
            )
            return
        self._operational_sync_thread_finished(request_id)
        thread.deleteLater()

    @Slot(int)
    def _operational_sync_thread_finished(self, request_id: int) -> None:
        worker_pair = self._operational_sync_workers.pop(request_id, None)
        if worker_pair is None:
            return
        QTimer.singleShot(0, self._start_next_operational_sync)

    def _drain_queued_operational_sync(self) -> None:
        while self._operational_sync_queue:
            _request_id, operation, record_type, fields, schedule_data = (
                self._operational_sync_queue.popleft()
            )
            try:
                if operation == "event":
                    self._operational_sync_service.enqueue_event(
                        record_type,
                        **fields,
                        immediate=True,
                    )
                elif operation == "board":
                    sync_board = getattr(self._operational_sync_service, "sync_board", None)
                    if callable(sync_board):
                        sync_board(schedule_data)
                    else:
                        sync_board_async = getattr(
                            self._operational_sync_service,
                            "sync_board_async",
                            None,
                        )
                        if callable(sync_board_async):
                            sync_board_async(schedule_data)
            except Exception as exc:
                self._operational_sync_service.record_unhandled_failure(operation, exc)

    @Slot(object)
    def _enqueue_due_tasks(self, indices: list[int]) -> None:
        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        for request in self._duty_controller.due_submission_requests(
            session.user_id,
            session.password,
            list(indices),
        ):
            if self._duty_execution_controller.enqueue(request):
                self._duty_controller.mark_submission_enqueued(request.action_index)

    @Slot(object)
    def _mark_due_existing_tasks(self, indices: list[int]) -> None:
        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        for request in self._duty_controller.due_existing_submission_requests(
            session.user_id,
            session.password,
            list(indices),
        ):
            self._duty_controller.mark_due_existing_submission(request)

    @Slot(int)
    def _prewarm_handoff_entry_browser(self, action_index: int) -> None:
        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        request = self._duty_controller.handoff_prewarm_request(
            session.user_id,
            session.password,
            action_index,
        )
        if request is not None:
            self._duty_execution_controller.prewarm_entry_browser(request)

    @Slot(int)
    def _prewarm_handoff_work_browser(self, action_index: int) -> None:
        if self._read_only_acceptance or not self._duty_mode_active:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        request = self._duty_controller.handoff_work_prewarm_request(
            session.user_id,
            session.password,
            action_index,
        )
        if request is not None:
            self._duty_execution_controller.prewarm_work_browser(request)

    @Slot(str)
    def _handle_execution_unavailable(self, message: str) -> None:
        self._duty_controller.disable_auto_execution()
        self._tray_controller.notify("SinpoSmart", message)

    @Slot(object)
    def _enqueue_manual_tasks(self, indices: list[int]) -> None:
        if self._read_only_acceptance:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        for request in self._duty_controller.manual_submission_requests(
            session.user_id,
            session.password,
            list(indices),
        ):
            if self._duty_execution_controller.enqueue(request):
                if not self._external_return_queue_id(request):
                    self._duty_controller.mark_submission_enqueued(request.action_index)

    @Slot(str)
    def _enqueue_queued_external_return_manual_submission(self, queue_id: str) -> None:
        if self._read_only_acceptance:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            return
        requests = self._duty_controller.queued_external_return_manual_submission_requests(
            session.user_id,
            session.password,
            queue_id,
        )
        for request in requests:
            self._duty_execution_controller.enqueue(request)

    @Slot(object)
    def _enqueue_external_return_recovery(self, record: Mapping) -> None:
        queue_id = str(record.get("queue_id") or "") if isinstance(record, Mapping) else ""
        if self._read_only_acceptance:
            self._duty_controller.release_external_return_recovery(queue_id)
            return
        session = self._session_state.session
        if session is None or not session.verified:
            self._duty_controller.release_external_return_recovery(queue_id)
            return
        requests = self._duty_controller.recovery_submission_requests(
            session.user_id,
            session.password,
            record,
        )
        if not requests:
            self._duty_controller.handle_external_return_queue_failure(queue_id)
            return
        for request in requests:
            self._duty_execution_controller.enqueue(request)

    def _enqueue_handoff_group_after_preflight(self, request: DutySubmissionRequest) -> None:
        session = self._session_state.session
        if session is None or not session.verified:
            self._duty_controller.handle_handoff_preflight_failure(
                request,
                "登入狀態已失效，未執行值班交接登打。",
                "login_failed",
            )
            return
        group_requests = self._duty_controller.handoff_group_submission_requests(
            session.user_id,
            session.password,
            request,
        )
        for group_request in group_requests:
            if self._duty_execution_controller.enqueue(group_request):
                if not self._external_return_queue_id(group_request):
                    self._duty_controller.mark_submission_enqueued(group_request.action_index)
        self._duty_controller.finish_handoff_preflight_group(request)

    @Slot(str)
    def _auto_logout(self, actor_no: str) -> None:
        successor_actor_no = self._duty_controller.take_auto_logout_successor_actor_no()
        session = self._session_state.session
        if (
            session is None
            or not session.verified
            or str(session.actor_no) != str(actor_no)
            or self._logout_pending
        ):
            return
        self._pending_auto_login_actor_no = str(successor_actor_no or "").strip()
        schedule = self._duty_controller._schedule_data
        name = str(schedule.get("today", {}).get("staff", {}).get(self._pending_auto_login_actor_no, {}).get("name") or "")
        self._pending_auto_login_name = name if actor_no_from_schedule(schedule, name) == self._pending_auto_login_actor_no else ""
        remote_update = self._update_controller.remoteUpdateActive
        if remote_update and self._pending_auto_login_actor_no:
            self._persist_auto_login_marker(self._pending_auto_login_actor_no)
        self._tray_controller.notify("SinpoSmart", f"{actor_no} 值班交接已完成，自動登出")
        self._begin_session_logout(
            "系統已自動登出",
            logout_method="automatic",
            apply_update=remote_update,
        )

    @Slot(object, str, str)
    def _prewarm_failed(self, request: DutySubmissionRequest, message: str, error_code: str) -> None:
        if error_code == "invalid_credentials" and self._duty_controller.request_matches_current_session(request):
            self._credentials_rejected(message)
        elif error_code == "session_expired" and self._duty_controller.request_matches_current_session(request):
            self._website_session_expired(message)

    @Slot(str)
    def _website_session_expired(self, _message: str) -> None:
        session = self._session_state.session
        if session is None or not session.verified or self._logout_pending:
            return
        message = "勤務網站登入狀態已失效，請重新登入網站。"
        self._send_operational_event(
            "login_expired", status="failed", trigger_type="login", error=message,
            snapshot={"error_code": "session_expired"},
        )
        self._pending_auto_login_actor_no = ""
        self._clear_auto_login_marker()
        self._duty_controller.disable_auto_execution()
        self._duty_execution_controller.set_automatic_execution_enabled(False)
        self._duty_execution_controller.close_entry_session(force=True)
        self._tray_controller.notify("SinpoSmart", message)
        self._begin_session_logout(message)
        self._tray_controller.showWindow()

    @Slot(str)
    def _credentials_rejected(self, _message: str) -> None:
        session = self._session_state.session
        if session is None or not session.verified or self._logout_pending:
            return
        message = "帳號或密碼錯誤，已自動登出，請重新登入。"
        self._send_operational_event(
            "login_expired", status="failed", trigger_type="login", error=message,
            snapshot={"error_code": "invalid_credentials"},
        )
        self._pending_auto_login_actor_no = ""
        self._clear_auto_login_marker()
        self._duty_execution_controller.set_automatic_execution_enabled(False)
        self._tray_controller.notify("SinpoSmart", message)
        self._begin_session_logout(message)
        self._tray_controller.showWindow()

    @Slot(str)
    def _force_logout(self, message: str) -> None:
        session = self._session_state.session
        if session is None or not session.verified or self._login_failure_message:
            return
        self._login_failure_message = str(message or "勤務網站登入失敗，請確認帳號密碼。")
        self._send_operational_event(
            "login_expired",
            status="failed",
            trigger_type="login",
            error=message,
        )
        self._tray_controller.notify("SinpoSmart", message)
        self._pending_auto_login_actor_no = ""
        self._session_controller.prepare_shutdown_admission()
        self._background_manual_timer.stop()
        self._duty_execution_controller.close_entry_session(force=True)
        self._begin_session_logout(message)
        self.loginFailureChanged.emit()

    @Slot()
    def confirmLoginFailureExit(self) -> None:
        if not self._login_failure_message or self._login_failure_exit_requested:
            return
        self._login_failure_exit_requested = True
        self._login_failure_exit_timer.start()
        self._finish_login_failure_exit()

    def _finish_login_failure_exit(self) -> None:
        if self._worker_admissions_closed:
            self._login_failure_exit_timer.stop()
            return
        if self._login_failure_exit_requested and not self._background_manual_workers:
            self._shutdown_background_manual_chains()
        if self._login_failure_exit_requested and not self._stop_block_reason():
            self._login_failure_exit_timer.stop()
            self._tray_controller.requestQuit()

    @Slot()
    def _refresh_after_settings_save(self) -> None:
        if self._read_only_acceptance or self._worker_admissions_closed:
            return
        session = self._session_state.session
        if session is not None and session.verified:
            self._duty_controller.refresh_live_schedule(
                session.user_id,
                session.password,
                session.actor_no,
                actor_name=session.actor_name,
            )

    @Slot()
    def _check_scheduled_folders(self) -> None:
        if self._worker_admissions_closed or self._scheduled_folder_service is None:
            return
        folder = self._scheduled_folder_service.claim_due_folder(datetime.now())
        if folder is None:
            return
        self._scheduled_folder_request_id += 1
        request_id = self._scheduled_folder_request_id
        worker = ScheduledFolderWorker(
            request_id,
            self._scheduled_folder_service,
            folder,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._scheduled_folder_worker_finished)
        self._scheduled_folder_workers[request_id] = (thread, worker)
        thread.start()

    @Slot(int)
    def _scheduled_folder_worker_finished(self, request_id: int) -> None:
        worker_pair = self._scheduled_folder_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_scheduled_folder_thread_finished(request_id)
            return
        self._scheduled_folder_thread_finished(request_id)
        thread.deleteLater()

    def _poll_scheduled_folder_thread_finished(self, request_id: int) -> None:
        worker_pair = self._scheduled_folder_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(
                50,
                lambda: self._poll_scheduled_folder_thread_finished(request_id),
            )
            return
        self._scheduled_folder_thread_finished(request_id)
        thread.deleteLater()

    @Slot(int)
    def _scheduled_folder_thread_finished(self, request_id: int) -> None:
        worker_pair = self._scheduled_folder_workers.pop(request_id, None)
        if worker_pair is None:
            return

    def _shutdown_background_manual_chains(self) -> None:
        self._background_manual_timer.stop()
        self._background_manual_chains.clear()
        self._background_manual_workers.clear()
        self._sync_background_return_status()

    def _stop_alarms_on_quit(self) -> None:
        if self._tray_controller.quitRequested:
            self._alarm_controller.shutdown()

    @Slot()
    def shutdown(self) -> None:
        self._overtime_agent.close()
        self._alarm_controller.shutdown()
        self._login_failure_exit_timer.stop()
        if not self._heartbeat_stopped:
            self._heartbeat_timer.stop()
            self._pulse_gui_heartbeat(stopping=True)
            self._heartbeat_stopped = True
            if self._heartbeat_reporter is not None:
                self._heartbeat_reporter.stop(timeout=1.0)
        self._shutdown_background_manual_chains()
        self._close_worker_admissions()
        for request_id, (thread, _worker) in tuple(self._automatic_prepare_workers.items()):
            thread.requestInterruption()
            thread.quit()
            thread.wait()
            self._automatic_prepare_workers.pop(request_id, None)
            thread.deleteLater()
        self._notice_collection_controller.shutdown()
        for request_id, (thread, _worker) in tuple(self._scheduled_folder_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(10_000):
                thread.wait()
            self._scheduled_folder_thread_finished(request_id)
            thread.deleteLater()
        for request_id, (thread, _worker) in tuple(self._tomorrow_schedule_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(10_000):
                thread.wait()
            self._tomorrow_schedule_thread_finished(request_id)
            thread.deleteLater()
        self._finalize_active_tool_runs_for_shutdown()
        self._duty_execution_controller.shutdown()
        self._duty_controller.shutdown()
        self._duty_sheet_controller.shutdown()
        self._rest_monthly_controller.shutdown()
        self._daily_vehicle_controller.shutdown()
        self._civilpower_controller.shutdown()
        self._rescue_video_controller.shutdown()
        self._session_controller.shutdown()
        self._update_controller.shutdown()
        self._operational_sync_shutting_down = True
        for request_id, (thread, _worker) in tuple(self._operational_sync_workers.items()):
            thread.quit()
            if not thread.wait(60_000):
                thread.wait()
            self._operational_sync_thread_finished(request_id)
            thread.deleteLater()
        self._drain_queued_operational_sync()
        self._tray_controller.shutdown()


def shift_roc_date(target_roc_date: str, days: int) -> str:
    value = "".join(ch for ch in str(target_roc_date or "") if ch.isdigit())
    if len(value) != 7:
        raise ValueError("民國日期格式錯誤")
    year = int(value[:3]) + 1911
    shifted = date(year, int(value[3:5]), int(value[5:7])) + timedelta(days=int(days))
    return f"{shifted.year - 1911:03d}{shifted.month:02d}{shifted.day:02d}"


def clamp_audit_roc_date(target_roc_date: str, today: date | None = None) -> str:
    """Keep audit lookup within the legacy upper bound of tomorrow."""
    normalized = shift_roc_date(target_roc_date, 0)
    calendar_day = today or date.today()
    today_roc_date = f"{calendar_day.year - 1911:03d}{calendar_day.month:02d}{calendar_day.day:02d}"
    return min(normalized, shift_roc_date(today_roc_date, 1))


def actor_no_from_schedule(schedule_data: Mapping, actor_name: str) -> str:
    """Resolve one authenticated name against the existing duty-sheet staff map."""

    normalized_name = "".join(str(actor_name or "").split())
    today = schedule_data.get("today", {}) if isinstance(schedule_data, Mapping) else {}
    staff = today.get("staff", {}) if isinstance(today, Mapping) else {}
    if not normalized_name or not isinstance(staff, Mapping):
        return ""
    matches = [
        str(actor_no or "").strip()
        for actor_no, info in staff.items()
        if isinstance(info, Mapping)
        and "".join(str(info.get("name", "") or "").split()) == normalized_name
    ]
    return matches[0] if len(matches) == 1 else ""


def duty_identity_label(schedule_data: Mapping, actor_no: str, fallback: str = "") -> str:
    """Return the finalized legacy GUI identity label for the login status row."""

    actor_no = str(actor_no or "").strip()
    for day_name in ("today", "yesterday"):
        day = schedule_data.get(day_name, {}) if isinstance(schedule_data, Mapping) else {}
        staff = day.get("staff", {}) if isinstance(day, Mapping) else {}
        info = staff.get(actor_no, {}) if isinstance(staff, Mapping) else {}
        if not isinstance(info, Mapping):
            continue
        name = str(info.get("name", "") or "").strip()
        role = str(info.get("role", "") or "").strip()
        if role and name:
            return f"{role} {name}"
        if name:
            return name
    return str(fallback or "").strip() or (f"{actor_no}番" if actor_no else "-")


def duty_shift_label(schedule_data: Mapping, actor_no: str) -> str:
    """List the actor's continuous duty spans in 08:00-to-08:00 order."""

    actor_no = str(actor_no or "").strip()
    today = schedule_data.get("today", {}) if isinstance(schedule_data, Mapping) else {}
    rows = today.get("rows", []) if isinstance(today, Mapping) else []
    spans: list[tuple[int, int]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        columns = row.get("columns", {})
        duty_people = columns.get("值班", []) if isinstance(columns, Mapping) else []
        if actor_no not in [str(value) for value in duty_people]:
            continue
        match = re.fullmatch(r"\s*(\d{1,2})\s*[~～-]\s*(\d{1,2})\s*", str(row.get("slot", "")))
        if not match:
            continue
        start, end = int(match.group(1)), int(match.group(2))
        if not (0 <= start <= 24 and 0 <= end <= 24):
            continue
        start += 24 if start < 8 else 0
        end += 24 if end < 8 else 0
        if end <= start:
            end += 24
        if 8 <= start < end <= 32:
            spans.append((start, end))
    if not spans:
        return "今日無值班時段"
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return "、".join(
        f"{start % 24:02d} - {24 if end == 24 else end % 24:02d}"
        for start, end in merged
    )


def official_personnel_title_snapshot(target_roc_date: str, schedule_data: Mapping) -> dict | None:
    """Publish only a complete, explicitly verified official roster, or its invalidation."""
    if not re.fullmatch(r"[0-9]{7}", target_roc_date):
        return None
    try:
        target_date = date(int(target_roc_date[:3]) + 1911, int(target_roc_date[3:5]), int(target_roc_date[5:])).isoformat()
    except ValueError:
        return None
    result = {"schema_version": 1, "source": "official_duty_staff", "target_date": target_date,
              "complete": False, "members": []}
    today = schedule_data.get("today") if isinstance(schedule_data, Mapping) else None
    if not isinstance(today, Mapping) or today.get("roc_date") != target_roc_date or today.get("staff_complete") is not True:
        return result
    staff = today.get("staff")
    if not isinstance(staff, Mapping) or not 1 <= len(staff) <= 200:
        return result
    actors, names, members = set(), set(), []
    for raw_actor, info in staff.items():
        if not isinstance(raw_actor, str) or not re.fullmatch(r"[0-9]{1,4}", raw_actor) or not isinstance(info, Mapping):
            return result
        actor = str(int(raw_actor))
        name = info.get("name")
        if not isinstance(name, str):
            return result
        name = name.strip()
        name_key = "".join(name.split()).casefold()
        if (not 1 <= len(name) <= 80 or not all(char.isalpha() or char in " ·・-'’" for char in name)
                or actor in actors or name_key in names):
            return result
        title = info.get("role")
        title = title.strip() if isinstance(title, str) else ""
        members.append({"actor_no": actor, "name": name, "title": title if title in {"分隊長", "小隊長", "隊員"} else ""})
        actors.add(actor)
        names.add(name_key)
    result.update(complete=True, members=sorted(members, key=lambda member: int(member["actor_no"])))
    return result


def operational_staff_from_schedule(schedule_data: Mapping) -> dict[str, dict]:
    """Combine the legacy yesterday/today staff maps used by event labels."""
    today = schedule_data.get("today", {}) if isinstance(schedule_data, Mapping) else {}
    yesterday = schedule_data.get("yesterday", {}) if isinstance(schedule_data, Mapping) else {}
    today_staff = today.get("staff", {}) if isinstance(today, Mapping) else {}
    yesterday_staff = yesterday.get("staff", {}) if isinstance(yesterday, Mapping) else {}
    return {
        str(number): dict(info)
        for number, info in {**yesterday_staff, **today_staff}.items()
        if isinstance(info, Mapping)
    }


def operational_person_label(number: str, staff: Mapping[str, Mapping]) -> str:
    """Build NAS target labels as number-plus-name without role titles."""
    targets = [
        target.strip()
        for target in str(number or "").replace("，", ",").split(",")
        if target.strip()
    ]
    labels = []
    for target in targets:
        info = staff.get(target, {}) if isinstance(staff, Mapping) else {}
        name = str(info.get("name", "") or "").strip() if isinstance(info, Mapping) else ""
        labels.append(f"{target}番 {name}" if name else f"{target}番")
    return "、".join(labels)
