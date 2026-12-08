# -*- coding: utf-8 -*-
"""QML-facing confirmation flow for daily vehicle automation."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
from dataclasses import replace
from typing import Callable

from PySide6.QtCore import QObject, Property, QThread, QTimer, Signal, Slot

from app_core.daily_vehicle_service import (
    DailyVehicleRequest,
    DailyVehicleService,
    DailyVehicleValidationError,
)
from app_core.session import SessionState
from qt_app.workers.daily_vehicle_worker import DailyVehicleWorker


class DailyVehicleController(QObject):
    stateChanged = Signal()
    confirmationRequested = Signal()
    runStarted = Signal()
    runSucceeded = Signal(str)
    runFailed = Signal(str)
    errorOccurred = Signal(str)

    def __init__(
        self,
        session_state: SessionState,
        service: DailyVehicleService,
        parent: QObject | None = None,
        *,
        read_only_acceptance: bool = False,
        accounts_for_date: Callable[[str], tuple[tuple[int, str, str], ...]] | None = None,
    ) -> None:
        super().__init__(parent)
        self._session_state = session_state
        self._service = service
        self._target_date = ""
        self._operations: list[str] = []
        self._status_text = "尚未載入設定"
        self._confirmation_summary = ""
        self._pending_request: DailyVehicleRequest | None = None
        self._request_id = 0
        self._failure_stage = "unknown"
        self._execution_mode = "manual"
        self.automatic_start_failure: tuple[str, str] | None = None
        self._completion_report: dict = {}
        self._workers: dict[int, tuple[QThread, DailyVehicleWorker]] = {}
        self._shutdown_admission = False
        self._read_only_acceptance = bool(read_only_acceptance)
        self._accounts_for_date = accounts_for_date

    @Property(str, notify=stateChanged)
    def targetDate(self) -> str:
        return self._target_date

    @Property("QVariantList", notify=stateChanged)
    def operations(self) -> list[str]:
        return self._operations

    @Property(str, notify=stateChanged)
    def statusText(self) -> str:
        return self._status_text

    @Property(str, notify=stateChanged)
    def confirmationSummary(self) -> str:
        return self._confirmation_summary

    @Property(str, notify=stateChanged)
    def failureStage(self) -> str:
        return self._failure_stage

    @Property(bool, notify=stateChanged)
    def isRunning(self) -> bool:
        return bool(self._workers)

    @property
    def completion_report(self) -> dict:
        return deepcopy(self._completion_report)

    @property
    def run_context(self) -> dict:
        try:
            target_date = date.fromisoformat(self._target_date.replace("/", "-")).isoformat()
        except ValueError:
            target_date = date.today().isoformat()
        return {"target_date": target_date, "execution_mode": self._execution_mode}

    @Slot()
    def loadDefaults(self) -> None:
        if self._reject_read_only_execution():
            return
        defaults = self._service.load_defaults()
        self._target_date = defaults.target_date
        self._operations = list(defaults.operations)
        self._status_text = "準備就緒。"
        self.stateChanged.emit()

    @Slot()
    def prepareRun(self) -> None:
        if self._reject_read_only_execution():
            return
        session = self._session_state.session
        if session is None or not session.verified:
            self._set_error("請先完成勤務系統登入。")
            return
        if not str(session.actor_no or "").strip():
            self._set_error("登入身分尚未完成番號確認，請稍候勤務表查詢完成。")
            return
        self._execution_mode = "manual"
        self._reset_completion_report()
        try:
            request = self._service.validate(DailyVehicleRequest(session.user_id, session.password, date.today().isoformat()))
            summary = self._service.confirmation_summary(request)
        except DailyVehicleValidationError as exc:
            self._set_error(str(exc))
            return
        self._pending_request = request
        self._target_date = request.target_date
        self._execution_mode = "manual"
        self._confirmation_summary = summary
        self._status_text = "等待使用者確認正式登打。"
        self.stateChanged.emit()
        self.confirmationRequested.emit()

    @Slot()
    def confirmRun(self) -> None:
        if self._reject_read_only_execution():
            return
        if self._shutdown_admission or self._pending_request is None or self._workers:
            return
        self._reset_completion_report()
        stage = "preflight_request"
        try:
            request = self._service.validate(self._pending_request)
            if self._accounts_for_date is not None:
                stage = "preflight_roster"
                request = replace(request, accounts=self._accounts_for_date(request.target_date))
        except DailyVehicleValidationError as exc:
            self._pending_request = None
            message = str(exc)
            if self._execution_mode == "automatic":
                self.automatic_start_failure = (stage, message)
            self._set_error(message)
            return
        self._request_id += 1
        request_id = self._request_id
        self._failure_stage = "unknown"
        self._target_date = request.target_date
        self._completion_report["target_date"] = request.target_date
        self._pending_request = None
        self._confirmation_summary = ""
        self._status_text = "正在執行車輛保養清點…"
        worker = DailyVehicleWorker(request_id, self._service, request)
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

    @Slot()
    def cancelPendingRun(self) -> None:
        self._pending_request = None
        self._confirmation_summary = ""
        self._status_text = "已取消車輛保養清點。"
        self.stateChanged.emit()

    def start_automatic(self, target_date: str) -> bool:
        self.automatic_start_failure = None
        session = self._session_state.session
        if self._read_only_acceptance or self._shutdown_admission:
            self.automatic_start_failure = ("preflight_admission", "目前值班台不接受新的車輛清點作業。")
        elif self._workers or self._pending_request:
            self.automatic_start_failure = ("preflight_busy", "已有車輛清點執行中或等待確認。")
        elif session is None or not session.verified or not session.actor_no:
            self.automatic_start_failure = ("preflight_session", "勤務系統尚未登入或登入人員番號尚未確認。")
        if self.automatic_start_failure is not None:
            return False
        self._pending_request = DailyVehicleRequest(session.user_id, session.password, target_date=target_date)
        self._execution_mode = "automatic"
        self.confirmRun()
        return bool(self._workers)

    def _reject_read_only_execution(self) -> bool:
        if not self._read_only_acceptance:
            return False
        self._pending_request = None
        self._confirmation_summary = ""
        self._status_text = "唯讀驗收模式，不執行正式登打。"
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
        self._copy_worker_report(request_id)
        self._status_text = message
        self.stateChanged.emit()
        self.runSucceeded.emit(message)

    @Slot(int, str)
    def _failed(self, request_id: int, message: str) -> None:
        if request_id == self._request_id:
            worker_pair = self._workers.get(request_id)
            worker = worker_pair[1] if worker_pair is not None else None
            self._failure_stage = str(getattr(worker, "failure_stage", "unknown") or "unknown")
            self._copy_worker_report(request_id)
            self.runFailed.emit(message)
            self._set_error(message)

    def _copy_worker_report(self, request_id: int) -> None:
        worker_pair = self._workers.get(request_id)
        report = getattr(worker_pair[1], "completion_report", {}) if worker_pair else {}
        if isinstance(report, dict) and report:
            self._completion_report = deepcopy(report)
            self._completion_report["verified"] = report.get("verified") is True
        self._completion_report["execution_mode"] = self._execution_mode

    def _reset_completion_report(self) -> None:
        self._target_date = date.today().isoformat()
        self._completion_report = {"target_date": self._target_date, "verified": False,
                                   "reason_code": "report_missing", "items": [],
                                   "execution_mode": self._execution_mode}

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
