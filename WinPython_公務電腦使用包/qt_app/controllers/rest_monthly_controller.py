# -*- coding: utf-8 -*-
"""QML-facing state and confirmation flow for rest and monthly tools."""

from __future__ import annotations

from PySide6.QtCore import QObject, Property, QThread, QTimer, QUrl, Signal, Slot

from app_core.rest_monthly_service import (
    MonthlyBaseRequest,
    RestMonthlyService,
    RestMonthlyValidationError,
    RestTimeRequest,
)
from app_core.session import SessionState
from qt_app.workers.rest_monthly_worker import MonthlyBaseSourceWorker, RestMonthlyWorker


class RestMonthlyController(QObject):
    stateChanged = Signal()
    confirmationRequested = Signal(str)
    runStarted = Signal(str)
    runSucceeded = Signal(str, str)
    runFailed = Signal(str, str)
    errorOccurred = Signal(str)

    def __init__(
        self,
        session_state: SessionState,
        service: RestMonthlyService,
        parent: QObject | None = None,
        *,
        read_only_acceptance: bool = False,
    ) -> None:
        super().__init__(parent)
        self._session_state = session_state
        self._service = service
        self._rest_workbook_path = ""
        self._roc_year = 0
        self._month_options: list[str] = []
        self._rest_month = ""
        self._monthly_month = ""
        self._latest_month_index = 0
        self._monthly_source_loading = False
        self._monthly_source_ready = False
        self._status_text = "尚未載入設定"
        self._confirmation_summary = ""
        self._pending_request: RestTimeRequest | MonthlyBaseRequest | None = None
        self._pending_tool_id = ""
        self._request_id = 0
        self._failure_stage = "unknown"
        self._failure_code = "unknown"
        self._failure_detail = ""
        self._workers: dict[int, tuple[QThread, RestMonthlyWorker]] = {}
        self._monthly_source_request_id = 0
        self._monthly_source_workers: dict[int, tuple[QThread, MonthlyBaseSourceWorker]] = {}
        self._shutdown_admission = False
        self._read_only_acceptance = bool(read_only_acceptance)

    @Property(str, notify=stateChanged)
    def restWorkbookPath(self) -> str:
        return self._rest_workbook_path

    @Property(int, notify=stateChanged)
    def rocYear(self) -> int:
        return self._roc_year

    @Property("QVariantList", notify=stateChanged)
    def monthOptions(self) -> list[str]:
        return self._month_options

    @Property(str, notify=stateChanged)
    def restMonth(self) -> str:
        return self._rest_month

    @Property(str, notify=stateChanged)
    def monthlyMonth(self) -> str:
        return self._monthly_month

    @Property(str, notify=stateChanged)
    def monthlySourcePeriod(self) -> str:
        if self._monthly_source_loading:
            return "正在讀取 Google 試算表月份…"
        if self._monthly_source_ready:
            return f"{self._roc_year}年{int(self._monthly_month)}月"
        return "尚未讀取 Google 試算表月份"

    @Property(bool, notify=stateChanged)
    def monthlySourceReady(self) -> bool:
        return self._monthly_source_ready

    @Property(str, notify=stateChanged)
    def statusText(self) -> str:
        return self._status_text

    @Property(str, notify=stateChanged)
    def confirmationSummary(self) -> str:
        return self._confirmation_summary

    @Property(str, notify=stateChanged)
    def failureStage(self) -> str:
        return self._failure_stage

    @Property(str, notify=stateChanged)
    def failureCode(self) -> str:
        return self._failure_code

    @Property(str, notify=stateChanged)
    def failureDetail(self) -> str:
        return self._failure_detail

    @Property(bool, notify=stateChanged)
    def isRunning(self) -> bool:
        return bool(self._workers)

    @Slot()
    def loadRestDefaults(self) -> None:
        if self._reject_read_only_execution():
            return
        defaults = self._service.load_rest_defaults()
        self._rest_workbook_path = defaults.workbook_path
        self._roc_year = defaults.roc_year
        self._month_options = list(defaults.month_options)
        self._rest_month = defaults.selected_month
        self._status_text = self._ready_status() if defaults.workbook_path else "請先選擇可讀取的勤務表 Excel。"
        self.stateChanged.emit()

    @Slot()
    def loadMonthlyDefaults(self) -> None:
        if self._reject_read_only_execution():
            return
        if self._shutdown_admission or self._monthly_source_workers:
            return
        self._monthly_source_request_id += 1
        request_id = self._monthly_source_request_id
        self._monthly_source_loading = True
        self._monthly_source_ready = False
        self._roc_year = 0
        self._monthly_month = ""
        self._status_text = "正在讀取 Google 試算表月份…"
        worker = MonthlyBaseSourceWorker(request_id, self._service)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._monthly_source_succeeded)
        worker.failed.connect(self._monthly_source_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._monthly_source_finished)
        self._monthly_source_workers[request_id] = (thread, worker)
        self.stateChanged.emit()
        thread.start()

    @Slot(QUrl, result=str)
    def localPath(self, url: QUrl) -> str:
        return url.toLocalFile() if url.isLocalFile() else ""

    @Slot(QUrl)
    def selectRestWorkbook(self, url: QUrl) -> None:
        if self._reject_read_only_execution():
            return
        path = self.localPath(url)
        try:
            defaults = self._service.select_rest_workbook(path)
        except (RestMonthlyValidationError, OSError, ValueError) as exc:
            self._set_error(str(exc) or "請選擇有效的勤務表 Excel 檔案。")
            return
        self._rest_workbook_path = defaults.workbook_path
        self._roc_year = defaults.roc_year
        self._month_options = list(defaults.month_options)
        self._rest_month = defaults.selected_month
        self._status_text = "已選擇勤務表 Excel。"
        self.stateChanged.emit()

    @Slot(str, str)
    def prepareRestRun(self, workbook_path: str, month: str) -> None:
        if self._reject_read_only_execution():
            return
        session = self._verified_session()
        if session is None:
            return
        try:
            request = self._service.validate_rest(
                RestTimeRequest(
                    session.user_id,
                    session.password,
                    session.actor_no,
                    workbook_path,
                    self._roc_year,
                    int(month),
                    session.actor_name,
                )
            )
        except (RestMonthlyValidationError, ValueError) as exc:
            self._set_error(str(exc) or "請選擇正確的月份。")
            return
        self._rest_month = f"{request.month:02d}"
        self._prepare_confirmation("rest_time", request)

    @Slot(int)
    def stepMonthlyPeriod(self, delta: int) -> None:
        if not self._monthly_source_ready or self.isRunning or delta not in (-1, 1):
            return
        index = self._roc_year * 12 + int(self._monthly_month) - 1 + delta
        if not 12 <= index <= self._latest_month_index:
            return
        self._roc_year, month = divmod(index, 12)
        self._monthly_month = f"{month + 1:02d}"
        self._status_text = self._ready_status() if index == self._latest_month_index else "補登會先核對前月輪休基準表，再查歷史紀錄區。"
        self.stateChanged.emit()

    @Slot()
    def prepareMonthlyRun(self) -> None:
        if self._reject_read_only_execution():
            return
        session = self._verified_session()
        if session is None:
            return
        if not self._monthly_source_ready:
            self._set_error("尚未取得 Google 試算表月份，請稍候或重新開啟勤務基準表工具。")
            return
        try:
            request = self._service.validate_monthly(
                MonthlyBaseRequest(
                    session.user_id,
                    session.password,
                    session.actor_no,
                    self._roc_year,
                    int(self._monthly_month),
                    session.actor_name,
                )
            )
        except (RestMonthlyValidationError, ValueError) as exc:
            self._set_error(str(exc) or "請選擇正確的月份。")
            return
        self._monthly_month = f"{request.month:02d}"
        self._prepare_confirmation("monthly_base", request)

    @Slot()
    def confirmRun(self) -> None:
        if self._reject_read_only_execution():
            return
        if (
            self._shutdown_admission
            or self._pending_request is None
            or not self._pending_tool_id
            or self._workers
        ):
            return
        self._request_id += 1
        request_id = self._request_id
        self._failure_stage = "unknown"
        self._failure_code = "unknown"
        self._failure_detail = ""
        request = self._pending_request
        tool_id = self._pending_tool_id
        self._pending_request = None
        self._pending_tool_id = ""
        self._confirmation_summary = ""
        self._status_text = "正在執行登打…"
        worker = RestMonthlyWorker(request_id, tool_id, self._service, request)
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
        self.runStarted.emit(tool_id)
        thread.start()

    @Slot()
    def cancelPendingRun(self) -> None:
        self._pending_request = None
        self._pending_tool_id = ""
        self._confirmation_summary = ""
        self._status_text = "已取消登打。"
        self.stateChanged.emit()

    def _reject_read_only_execution(self) -> bool:
        if not self._read_only_acceptance:
            return False
        self._pending_request = None
        self._pending_tool_id = ""
        self._confirmation_summary = ""
        self._status_text = "唯讀驗收模式，不執行或變更設定。"
        self.stateChanged.emit()
        return True

    def _verified_session(self):
        session = self._session_state.session
        if session is None or not session.verified:
            self._set_error("請先完成勤務系統登入。")
            return None
        if not str(session.actor_no or "").strip():
            self._set_error("登入身分尚未完成番號確認，請稍候勤務表查詢完成。")
            return None
        if not str(session.actor_name or "").strip():
            self._set_error("登入資料缺少人員姓名，無法確認登打對象。")
            return None
        return session

    def _ready_status(self) -> str:
        session = self._session_state.session
        if session is None:
            return "準備就緒。"
        actor_no = str(session.actor_no or "").strip()
        actor_name = str(session.actor_name or "").strip()
        if actor_name:
            display_name = f"{actor_no}番 {actor_name}" if actor_no else actor_name
        else:
            display_name = actor_no or str(session.user_id or "").strip()
        return f"準備就緒。{display_name}"

    def _prepare_confirmation(
        self,
        tool_id: str,
        request: RestTimeRequest | MonthlyBaseRequest,
    ) -> None:
        self._pending_request = request
        self._pending_tool_id = tool_id
        self._confirmation_summary = self._service.confirmation_summary(request)
        self._status_text = "等待使用者確認正式登打。"
        self.stateChanged.emit()
        self.confirmationRequested.emit(tool_id)

    @Slot(int, str, str)
    def _progress(self, request_id: int, _tool_id: str, message: str) -> None:
        if request_id == self._request_id:
            self._status_text = message
            self.stateChanged.emit()

    @Slot(int, str, str)
    def _succeeded(self, request_id: int, tool_id: str, message: str) -> None:
        if request_id != self._request_id:
            return
        self._status_text = message
        self.stateChanged.emit()
        self.runSucceeded.emit(tool_id, message)

    @Slot(int, str, str)
    def _failed(self, request_id: int, tool_id: str, message: str) -> None:
        if request_id == self._request_id:
            worker_pair = self._workers.get(request_id)
            worker = worker_pair[1] if worker_pair is not None else None
            self._failure_stage = str(getattr(worker, "failure_stage", "unknown") or "unknown")
            self._failure_detail = str(getattr(worker, "failure_detail", "") or "")
            self._failure_code = "invalid_credentials" if getattr(worker, "failure_code", "") == "invalid_credentials" else "unknown"
            self.runFailed.emit(tool_id, message)
            self._set_error(message)

    @Slot(int, int, str)
    def _monthly_source_succeeded(self, request_id: int, roc_year: int, month: str) -> None:
        if request_id not in self._monthly_source_workers:
            return
        self._roc_year = int(roc_year)
        self._monthly_month = f"{int(month):02d}"
        self._latest_month_index = int(roc_year) * 12 + int(month) - 1
        self._monthly_source_ready = True
        self._status_text = self._ready_status()
        self.stateChanged.emit()

    @Slot(int, str)
    def _monthly_source_failed(self, request_id: int, message: str) -> None:
        if request_id not in self._monthly_source_workers:
            return
        self._monthly_source_ready = False
        self._set_error(message or "無法讀取 Google 試算表月份。")

    @Slot(int)
    def _monthly_source_finished(self, request_id: int) -> None:
        worker_pair = self._monthly_source_workers.get(request_id)
        if worker_pair is None:
            return
        self._monthly_source_loading = False
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_monthly_source_thread_finished(request_id)
            return
        self._finalize_monthly_source_thread(request_id)

    def _poll_monthly_source_thread_finished(self, request_id: int) -> None:
        worker_pair = self._monthly_source_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(50, lambda: self._poll_monthly_source_thread_finished(request_id))
            return
        self._finalize_monthly_source_thread(request_id)

    def _finalize_monthly_source_thread(self, request_id: int) -> None:
        worker_pair = self._monthly_source_workers.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        self._monthly_source_loading = bool(self._monthly_source_workers)
        thread.deleteLater()
        self.stateChanged.emit()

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
        for request_id, (thread, _worker) in tuple(self._monthly_source_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(120_000):
                thread.wait()
            self._finalize_monthly_source_thread(request_id)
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
