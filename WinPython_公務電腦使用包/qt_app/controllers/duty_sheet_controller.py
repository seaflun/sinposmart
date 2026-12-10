# -*- coding: utf-8 -*-
"""QML-facing state and confirmation flow for duty-sheet automation."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QObject, Property, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication

from app_core.duty_sheet_service import (
    DutySheetExecutionError,
    DutySheetRequest,
    DutySheetService,
    DutySheetValidationError,
    duty_sheet_report_date,
)
from app_core.schedule_repository import ScheduleRepository
from app_core.session import SessionState
from qt_app.workers.duty_sheet_worker import DutySheetWorker


VEHICLE_GROUP_LABELS = {
    "attack": "消防車（攻擊車）",
    "stop": "消防車（中繼車）",
    "amb": "救護車",
}


class DutySheetController(QObject):
    stateChanged = Signal()
    confirmationRequested = Signal()
    runStarted = Signal()
    runSucceeded = Signal(str)
    runFailed = Signal(str)
    errorOccurred = Signal(str)

    def __init__(
        self,
        session_state: SessionState,
        service: DutySheetService,
        parent: QObject | None = None,
        *,
        read_only_acceptance: bool = False,
        schedule_repository: ScheduleRepository | None = None,
    ) -> None:
        super().__init__(parent)
        self._session_state = session_state
        self._service = service
        self._schedule_repository = schedule_repository
        self._run_target_date = ""
        self._completed_duty_date = ""
        self._report_commanders: frozenset[int] | None = None
        self._completion_report = ""
        self._workbook_path = ""
        self._target_date = ""
        self._attack = ""
        self._stop = ""
        self._amb1 = ""
        self._amb2 = ""
        self._attack_options: list[str] = []
        self._stop_options: list[str] = []
        self._amb_options: list[str] = []
        self._notification_enabled = False
        self._status_text = "尚未載入勤務表設定"
        self._confirmation_summary = ""
        self._pending_request: DutySheetRequest | None = None
        self._request_id = 0
        self._failure_stage = "unknown"
        self._failure_code = "unknown"
        self._annotation_report: dict = {}
        self._workers: dict[int, tuple[QThread, DutySheetWorker]] = {}
        self._shutdown_admission = False
        self._read_only_acceptance = bool(read_only_acceptance)
        self._automatic_preparing = False
        self._personnel_deductions: list[dict] = []
        self._personnel_deduction_timer = QTimer(self)
        self._personnel_deduction_timer.setInterval(60_000)
        self._personnel_deduction_timer.timeout.connect(self.refreshPersonnelDeductions)
        self._personnel_deduction_timer.start()

    @Property(str, notify=stateChanged)
    def workbookPath(self) -> str:
        return self._workbook_path

    @Property(str, notify=stateChanged)
    def targetDate(self) -> str:
        return self._target_date

    @Property(str, notify=stateChanged)
    def attack(self) -> str:
        return self._attack

    @Property(str, notify=stateChanged)
    def stop(self) -> str:
        return self._stop

    @Property(str, notify=stateChanged)
    def amb1(self) -> str:
        return self._amb1

    @Property(str, notify=stateChanged)
    def amb2(self) -> str:
        return self._amb2

    @Property("QVariantList", notify=stateChanged)
    def attackOptions(self) -> list[str]:
        return self._attack_options

    @Property("QVariantList", notify=stateChanged)
    def stopOptions(self) -> list[str]:
        return self._stop_options

    @Property("QVariantList", notify=stateChanged)
    def ambOptions(self) -> list[str]:
        return self._amb_options

    @Property("QVariantList", notify=stateChanged)
    def personnelDeductions(self) -> list[dict]:
        return self._personnel_deductions

    @Property(bool, notify=stateChanged)
    def canEditPersonnelDeductions(self) -> bool:
        return not (
            self._read_only_acceptance
            or self._shutdown_admission
            or self.isRunning
            or self._pending_request is not None
        )

    @Property(bool, notify=stateChanged)
    def notificationEnabled(self) -> bool:
        return self._notification_enabled

    @Slot(bool)
    def setNotificationEnabled(self, enabled: bool) -> None:
        """Keep the screenshot-notification choice as the QML source of truth."""

        enabled = bool(enabled)
        if enabled == self._notification_enabled:
            return
        self._notification_enabled = enabled
        self.stateChanged.emit()

    @Property(str, notify=stateChanged)
    def statusText(self) -> str:
        return self._status_text

    @Property(str, notify=stateChanged)
    def completionReport(self) -> str:
        return self._completion_report

    @Property(bool, notify=stateChanged)
    def completionReportPending(self) -> bool:
        return bool(self._completed_duty_date and not self._completion_report)

    @Slot()
    def copyCompletionReport(self) -> None:
        if self._completion_report:
            QGuiApplication.clipboard().setText(self._completion_report)

    def _refresh_completion_report(self) -> None:
        if not self.completionReportPending or self._schedule_repository is None:
            return
        officer = self._schedule_repository.duty_report_officer(self._completed_duty_date, commanders=self._report_commanders)
        if officer:
            date_label = datetime.strptime(self._run_target_date, "%Y/%m/%d").strftime("%m/%d")
            self._completion_report = (
                f"新坡分隊\n{date_label}任務編組表，已由{officer}登打完成。\n"
                f"勤務分配表已由{officer}檢查確認無缺失。"
            )

    @Property(str, notify=stateChanged)
    def confirmationSummary(self) -> str:
        return self._confirmation_summary

    @Property(str, notify=stateChanged)
    def failureStage(self) -> str:
        return self._failure_stage

    @Property(str, notify=stateChanged)
    def failureCode(self) -> str:
        return self._failure_code

    @Property(bool, notify=stateChanged)
    def isRunning(self) -> bool:
        return bool(self._workers) or self._automatic_preparing

    def set_automatic_preparing(self, value: bool) -> None:
        if value and not self._automatic_preparing:
            self._failure_stage = "unknown"
            self._failure_code = "unknown"
        self._automatic_preparing = value
        self.stateChanged.emit()

    @Slot()
    def loadDefaults(self) -> None:
        if self._reject_read_only_execution():
            return
        defaults = self._service.load_defaults()
        self._apply_defaults(defaults)
        try:
            self._personnel_deductions = self._load_personnel_deductions()
        except (DutySheetValidationError, DutySheetExecutionError) as exc:
            self._set_error(str(exc))
            return
        self._status_text = "準備就緒。"
        self._refresh_completion_report()
        self.stateChanged.emit()

    def _load_personnel_deductions(self) -> list[dict]:
        loader = getattr(self._service, "load_personnel_deductions", None)
        return list(loader()) if callable(loader) else []

    @Slot()
    def refreshPersonnelDeductions(self) -> None:
        if self._shutdown_admission:
            return
        try:
            rows = self._load_personnel_deductions()
        except (DutySheetValidationError, DutySheetExecutionError) as exc:
            self._set_error(str(exc))
            return
        if rows != self._personnel_deductions:
            self._personnel_deductions = rows
            self.stateChanged.emit()

    @Slot(str, str, str, str, str, result=bool)
    def savePersonnelDeduction(
        self, people: str, start_date: str, end_date: str, reason: str, record_id: str
    ) -> bool:
        if self._reject_read_only_execution() or not self.canEditPersonnelDeductions:
            return False
        try:
            self._personnel_deductions = list(
                self._service.save_personnel_deduction(
                    people, start_date, end_date, reason, record_id
                )
            )
        except (DutySheetValidationError, DutySheetExecutionError) as exc:
            self._set_error(str(exc))
            return False
        self._status_text = "已儲存人力扣除。" if record_id else "已新增人力扣除。"
        self.stateChanged.emit()
        return True

    @Slot(str, result=bool)
    def removePersonnelDeduction(self, record_id: str) -> bool:
        if self._reject_read_only_execution() or not self.canEditPersonnelDeductions:
            return False
        try:
            self._personnel_deductions = list(
                self._service.remove_personnel_deduction(record_id)
            )
        except (DutySheetValidationError, DutySheetExecutionError) as exc:
            self._set_error(str(exc))
            return False
        self._status_text = "已移除人力扣除。"
        self.stateChanged.emit()
        return True

    def _apply_defaults(self, defaults) -> None:
        self._workbook_path = defaults.workbook_path
        self._target_date = defaults.target_date
        self._attack = defaults.attack
        self._stop = defaults.stop
        self._amb1 = defaults.amb1
        self._amb2 = defaults.amb2
        self._attack_options = list(defaults.attack_options)
        self._stop_options = list(defaults.stop_options)
        self._amb_options = list(defaults.amb_options)
        self._notification_enabled = defaults.notification_enabled

    @Slot(QUrl, result=str)
    def localPath(self, url: QUrl) -> str:
        return url.toLocalFile() if url.isLocalFile() else ""

    @Slot(str, str, str)
    def addVehicleOption(self, group: str, code: str, plate: str) -> None:
        if self._reject_read_only_execution():
            return
        try:
            value = self._service.add_vehicle_option(group, code, plate)
            defaults = self._service.load_defaults()
        except DutySheetValidationError as exc:
            self._set_error(str(exc))
            return
        self._apply_defaults(defaults)
        vehicle_type = VEHICLE_GROUP_LABELS.get(group, "車輛")
        self._status_text = f"已新增{vehicle_type}：{value}"
        self.stateChanged.emit()

    @Slot(str, str)
    def removeVehicleOption(self, group: str, value: str) -> None:
        if self._reject_read_only_execution():
            return
        try:
            removed = self._service.remove_vehicle_option(group, value)
            defaults = self._service.load_defaults()
        except DutySheetValidationError as exc:
            self._set_error(str(exc))
            return
        self._apply_defaults(defaults)
        vehicle_type = VEHICLE_GROUP_LABELS.get(group, "車輛")
        self._status_text = f"已移除{vehicle_type}：{removed}"
        self.stateChanged.emit()

    @Slot(str, str, str, str, str, str, bool)
    def prepareRun(
        self,
        workbook_path: str,
        target_date: str,
        attack: str,
        stop: str,
        amb1: str,
        amb2: str,
        notification_enabled: bool,
    ) -> None:
        if self._reject_read_only_execution():
            return
        if self.isRunning:
            return
        session = self._session_state.session
        if session is None or not session.verified:
            self._set_error("請先完成勤務系統登入。")
            return
        if not str(session.actor_no or "").strip():
            self._set_error("登入身分尚未完成番號確認，請稍候勤務表查詢完成。")
            return
        request = DutySheetRequest(
            session.user_id,
            session.password,
            workbook_path,
            target_date,
            attack,
            stop,
            amb1,
            amb2,
            notification_enabled,
        )
        try:
            request = self._service.validate(request)
        except DutySheetValidationError as exc:
            self._set_error(str(exc))
            return
        self._attack = request.attack
        self._target_date = request.target_date
        self._workbook_path = request.workbook_path
        self._stop = request.stop
        self._amb1 = request.amb1
        self._amb2 = request.amb2
        self._pending_request = request
        self._confirmation_summary = self._service.confirmation_summary(request)
        self._status_text = "等待使用者確認正式登打。"
        self.stateChanged.emit()
        self.confirmationRequested.emit()

    @Slot()
    def confirmRun(self) -> None:
        if self._reject_read_only_execution():
            return
        if self._shutdown_admission or self._pending_request is None or self._workers:
            return
        self._request_id += 1
        request_id = self._request_id
        self._failure_stage = "unknown"
        self._failure_code = "unknown"
        self.clear_annotation_report()
        request = self._pending_request
        self._pending_request = None
        self._run_target_date = request.target_date
        self._completed_duty_date = ""
        self._completion_report = ""
        self._confirmation_summary = ""
        self._status_text = "正在執行勤務表登打…"

        worker = DutySheetWorker(request_id, self._service, request)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._progress)
        worker.succeeded.connect(self._succeeded)
        worker.failed.connect(self._failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._worker_finished)
        self._workers[request_id] = (thread, worker)
        self.stateChanged.emit()
        self.runStarted.emit()
        thread.start()

    def start_automatic(self, request: DutySheetRequest) -> bool:
        if self._read_only_acceptance or self._shutdown_admission or self._workers or self._pending_request:
            return False
        self._target_date = request.target_date
        self._workbook_path = request.workbook_path
        self._pending_request = request
        self.confirmRun()
        return bool(self._workers)

    @Slot()
    def cancelPendingRun(self) -> None:
        self._pending_request = None
        self._confirmation_summary = ""
        self._status_text = "已取消勤務表登打。"
        self.stateChanged.emit()

    def _reject_read_only_execution(self) -> bool:
        if not self._read_only_acceptance:
            return False
        self._pending_request = None
        self._confirmation_summary = ""
        self._status_text = "唯讀驗收模式，不執行或變更設定。"
        self.stateChanged.emit()
        return True

    @Slot(int, str)
    def _progress(self, request_id: int, message: str) -> None:
        if request_id == self._request_id:
            self._status_text = message
            self.stateChanged.emit()

    @Slot(int, str)
    def _succeeded(self, request_id: int, message: str) -> None:
        if request_id != self._request_id:
            return
        self._capture_annotation_report(request_id)
        self._status_text = message
        if self._run_target_date:
            previous = duty_sheet_report_date(self._run_target_date)
            self._completed_duty_date = f"{previous.year - 1911:03d}{previous:%m%d}"
            worker_pair = self._workers.get(request_id)
            self._report_commanders = getattr(worker_pair[1], "report_commanders", None) if worker_pair else None
            self._refresh_completion_report()
        self.stateChanged.emit()
        self.runSucceeded.emit(message)

    @Slot(int, str)
    def _failed(self, request_id: int, message: str) -> None:
        if request_id != self._request_id:
            return
        worker_pair = self._workers.get(request_id)
        worker = worker_pair[1] if worker_pair is not None else None
        self._failure_stage = str(getattr(worker, "failure_stage", "unknown") or "unknown")
        self._failure_code = "invalid_credentials" if getattr(worker, "failure_code", "") == "invalid_credentials" else "unknown"
        self._capture_annotation_report(request_id)
        self.runFailed.emit(message)
        self._set_error(message)

    def clear_annotation_report(self) -> None:
        self._annotation_report = {}

    def _capture_annotation_report(self, request_id: int) -> None:
        worker_pair = self._workers.get(request_id)
        report = getattr(worker_pair[1], "annotation_report", None) if worker_pair is not None else None
        self._annotation_report = dict(report) if isinstance(report, dict) else {}

    def completed_run_details(self) -> dict:
        return {"duty_annotation": dict(self._annotation_report)} if self._annotation_report else {}

    @Slot(int)
    def _worker_finished(self, request_id: int) -> None:
        worker_pair = self._workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_worker_thread_finished(request_id)
            return
        self._finalize_worker_thread(request_id)

    def _poll_worker_thread_finished(self, request_id: int) -> None:
        worker_pair = self._workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(50, lambda: self._poll_worker_thread_finished(request_id))
            return
        self._finalize_worker_thread(request_id)

    def _finalize_worker_thread(self, request_id: int) -> None:
        worker_pair = self._workers.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.deleteLater()
        self.stateChanged.emit()

    @Slot()
    def prepare_shutdown_admission(self) -> None:
        self._shutdown_admission = True
        self._personnel_deduction_timer.stop()

    @Slot()
    def shutdown(self) -> None:
        self.prepare_shutdown_admission()
        for request_id, (thread, _worker) in tuple(self._workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(120_000):
                thread.wait()
            self._finalize_worker_thread(request_id)

    def _set_error(self, message: str) -> None:
        self._status_text = message
        self.stateChanged.emit()
        self.errorOccurred.emit(message)
