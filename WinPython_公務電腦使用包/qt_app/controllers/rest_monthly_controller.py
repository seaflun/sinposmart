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
        self._team_worker = None
        self._team_preview = None
        self._team_text = ""
        self._team_generation = -1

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
        return bool(self._workers) or self._team_worker is not None

    @Property(str, notify=stateChanged)
    def teamText(self):
        return self._team_text if self._team_generation == self._session_state.generation else ""

    @Property(bool, notify=stateChanged)
    def teamReady(self):
        return bool(self._team_preview and self.teamText and not self.isRunning)

    @Slot(result="QStringList")
    def teamLeaders(self):
        if self._read_only_acceptance or not self._verified_session():
            return []
        agent = getattr(self.parent(), "_overtime_agent", None)
        return list(agent.leaders()) if agent else []

    @Slot()
    def clearTeam(self):
        self._team_preview = None
        self._team_text = ""
        self.stateChanged.emit()

    @Slot(str, int, int, bool, bool)
    def runTeam(self, leader, year, month, correction, confirm):
        if self._reject_read_only_execution() or self._shutdown_admission or self.isRunning:
            return
        host = self.parent()
        if (not self._verified_session() or not host._daily_tools_idle()
                or (host._overtime_agent.thread and host._overtime_agent.thread.is_alive())):
            self._set_error("請等值班台其他作業結束後再預覽。")
            return
        auth = host._overtime_agent.leaders().get(leader)
        if not auth or not 100 <= year <= 199 or not 1 <= month <= 12:
            self._set_error("請重新確認幹部及年月。")
            return
        identity = (self._session_state.generation, leader, year, month, correction)
        approved = None
        if confirm:
            if not self.teamReady or self._team_preview[0] != identity:
                self._set_error("選擇或登入狀態已變更，請重新預覽。")
                return
            approved = self._team_preview[1]
        self.clearTeam()
        self._team_generation = identity[0]
        self._status_text = "正在開啟全隊查核…"
        worker = TeamThread(self, identity, auth, approved)
        self._team_worker = worker
        worker.progress.connect(self._team_progress)
        worker.finished.connect(self._team_finished)
        self.stateChanged.emit()
        worker.start()

    @Slot(str)
    def _team_progress(self, message):
        if self._team_worker and self._team_generation == self._session_state.generation:
            self._status_text = message
            self.stateChanged.emit()

    @Slot()
    def _team_finished(self):
        worker, self._team_worker = self._team_worker, None
        if not worker:
            return
        worker.deleteLater()
        if self._team_generation == self._session_state.generation:
            preview, self._team_text = worker.result
            if preview:
                self._team_preview = (worker.identity, preview)
            self._status_text = self._team_text.splitlines()[0]
        self.stateChanged.emit()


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
            or self.isRunning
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
        if self._team_worker:
            self._team_worker.requestInterruption()

    @Slot()
    def shutdown(self) -> None:
        self.prepare_shutdown_admission()
        if self._team_worker:
            self._team_worker.wait()
            self._team_finished()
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


class TeamThread(QThread):
    progress = Signal(str)

    def __init__(self, owner, identity, auth, approved):
        super().__init__(owner)
        self.identity = identity
        self.auth = auth
        self.approved = approved
        self.session_state = owner._session_state
        self.result = ({}, "尚未完成全隊查核。")

    def check(self):
        if self.isInterruptionRequested() or self.identity[0] != self.session_state.generation:
            raise InterruptedError

    def run(self):
        from pathlib import Path
        try:
            from app_core.team_monthly import run_team
            from qt_app.overtime_dialog import fixed_workbook
            _, _, year, month, correction = self.identity
            path = fixed_workbook(year, month)
            if path is None:
                self.result = ({}, "固定目錄找不到該月 Excel 名冊。")
                return
            ledger = Path(__file__).resolve().parents[3] / "local_data/DutyAutomation/team_provisional.sqlite"
            self.result = run_team(self.auth, path, year, month, correction, self.approved,
                                   self.progress.emit, self.check, ledger)
        except Exception:
            self.result = ({}, "全隊作業中止，請核對來源月份、幹部權限與連線。" +
                           ("已送出部分請先回查，勿重送。" if self.approved else "預覽未寫入。"))
        finally:
            self.auth = None
