# -*- coding: utf-8 -*-
"""QML-facing state and confirmation flow for duty-sheet automation."""

from __future__ import annotations

import re
from concurrent.futures import Future, InvalidStateError
from dataclasses import replace
from datetime import datetime
from uuid import uuid4
from threading import Thread

from PySide6.QtCore import QObject, Property, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QCursor, QGuiApplication

from app_core.duty_sheet_service import (
    DutySheetExecutionError,
    DutySheetRequest,
    DutySheetService,
    DutySheetValidationError,
    brigade_form_date_warning,
    brigade_prior_submission_warning,
    duty_sheet_report_date,
)
from app_core.schedule_repository import ScheduleRepository
from app_core.session import SessionState
from qt_app.workers.duty_sheet_worker import BrigadeFormWorker, DutySheetWorker


VEHICLE_GROUP_LABELS = {
    "attack": "消防車（攻擊車）",
    "stop": "消防車（中繼車）",
    "amb": "救護車",
}

BRIGADE_FORM_STATUS_LABELS = {
    "queued": "等待前一份表單", "superseded": "已有更新資料", "preparing": "準備中",
    "pending": "待人工確認及提交", "submitted": "已確認送出", "unknown": "送出狀態未確認",
    "failed": "準備失敗", "reported": "人員回報已送出",
}


def duty_browser_window_rectangles(area: tuple[int, int, int, int]) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Split the usable screen into non-overlapping form and duty windows."""
    x, y, width, height = area
    if width < 2 or height < 1:
        raise ValueError("無法確認螢幕可用範圍。")
    left_width = width // 2
    return (x, y, left_width, height), (x + left_width, y, width - left_width, height)


def personnel_display_lines(record):
    """Format list rows without changing the stored or submitted reasons."""
    people = record["people"]
    plan = record.get("plan")
    lines = []

    def add(kind, numbers, reason, first, last, dates=None):
        fmt = "%Y/%m/%d" if first[:4] != last[:4] else "%m/%d"
        spans = []
        if dates is None:
            start, end = (datetime.strptime(value, "%Y/%m/%d") for value in (first, last))
            spans.append((start, end))
            count = (end - start).days + 1
        else:
            count = len(dates)
            for value in sorted(dates):
                day = datetime.strptime(value, "%Y/%m/%d")
                if spans and (day - spans[-1][1]).days == 1:
                    spans[-1] = (spans[-1][0], day)
                else:
                    spans.append((day, day))
        period = "、".join(f"{a:{fmt}}–{b:{fmt}}" if a != b else f"{a:{fmt}}" for a, b in spans)
        if kind == "扣除人力":
            reason = re.sub(r"請假達7日以上", "請假達七日以上", reason)
        if kind == "扣除人力" and re.fullmatch(r"請假(?:達七日以上)?", reason):
            kind = "請假"
        lines.append(dict(kind=kind, people=list(numbers), reason=reason or "",
                          period=period, count=f"{count} 天"))

    if not plan:
        match = re.fullmatch(r"(公假|輪休公假|搶演停休|停休)(?:[\s：:]+(.*))?", record["reason"])
        kind, reason = match.groups() if match else ("扣除人力", record["reason"])
        add(kind, people, reason, record["start_date"], record["end_date"])
        return lines

    data = plan["input"]
    if data["deduct"]:
        add("扣除人力", people, plan["reason"], data["ds"], data["de"])
    if data["training"]:
        first, last = data["start"], data["end"]
        for kind in ("公假", "輪休公假"):
            grouped = {}
            for no in people:
                dates = tuple(sorted(d for d, value in plan["days"][no].items() if value == kind))
                if dates:
                    grouped.setdefault(dates, []).append(no)
            for dates, numbers in grouped.items():
                add(kind, numbers, data["training"], first, last, dates)
    return lines


class DutySheetController(QObject):
    stateChanged = Signal()
    trainingReady = Signal(str, str)
    previewReady = Signal(str, str)
    _previewResult = Signal(int, str, str)
    _training_result = Signal(str, object, str)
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
        self._brigade_workers: dict[str, tuple[QThread, BrigadeFormWorker]] = {}
        self._brigade_queued: tuple[str, str, dict | Future] | None = None
        self._brigade_window_rects: dict[str, tuple[int, int, int, int] | None] = {}
        self._brigade_run_previews: dict[int, tuple[str, Future]] = {}
        self._run_form_left_rect: tuple[int, int, int, int] | None = None
        self._brigade_form_status = ""
        self._brigade_form_details = ""
        self._brigade_form_history: list[dict] = []
        self._shutdown_admission = False
        self._read_only_acceptance = bool(read_only_acceptance)
        self._automatic_preparing = False
        self._personnel_deductions: list[dict] = []
        self._training_result.connect(self._finish_training)
        self._previewResult.connect(self._finish_preview)
        self._preview_pending = False
        self._training_pending = False
        self._training_cache = None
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

    @Slot("QVariantMap", result="QVariantList")
    def personnelDisplayLines(self, record):
        lines = personnel_display_lines(record)
        if not lines:
            return [dict(kind="待核對", people=record["people"],
                         reason=record["reason"], period=record["start_date"] + "–" + record["end_date"], count="")]
        return sorted(lines, key=lambda line: line["kind"] == "扣除人力")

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

    @Property(str, notify=stateChanged)
    def brigadeFormStatus(self) -> str:
        return self._brigade_form_status or ("" if self._brigade_form_history else "尚無大隊表單紀錄。")

    @Property(str, notify=stateChanged)
    def brigadeFormDetails(self) -> str:
        return self._brigade_form_details

    @Property("QVariantList", notify=stateChanged)
    def brigadeFormHistory(self) -> list[dict]:
        return self._brigade_form_history

    @Property(bool, notify=stateChanged)
    def completionReportPending(self) -> bool:
        return bool(self._completed_duty_date and not self._completion_report)

    @Slot()
    def copyCompletionReport(self) -> None:
        if self._completion_report:
            QGuiApplication.clipboard().setText(self._completion_report)

    def _refresh_completion_report(self, workbook_officer: str = "") -> None:
        if not self.completionReportPending:
            return
        officer = ""
        if self._schedule_repository is not None:
            officer = self._schedule_repository.duty_report_officer(
                self._completed_duty_date, commanders=self._report_commanders
            )
        officer = officer or workbook_officer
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
        self._refresh_brigade_form_history()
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

    @Slot(str, str, str)
    def previewOutputs(self, path, target, record_id):
        if self._preview_pending or not self.canEditPersonnelDeductions:
            self.previewReady.emit("前次作業尚未結束，請稍後再預覽。", "")
            return
        generation = self._session_state.generation
        self._preview_pending = True

        def read():
            try:
                duty, form = self._service.preview_outputs(path, target, record_id)
            except DutySheetValidationError as exc:
                duty, form = str(exc), ""
            except Exception:
                duty, form = "無法讀取勤務表，請確認檔案、日期及公式後重試。", ""
            try:
                self._previewResult.emit(generation, duty, form)
            except RuntimeError:
                pass

        Thread(target=read, daemon=True).start()

    @Slot(int, str, str)
    def _finish_preview(self, generation, duty, form):
        self._preview_pending = False
        if not self._shutdown_admission and self._session_state.generation == generation and not self.isRunning:
            self.previewReady.emit(duty, form)
        else:
            self.previewReady.emit("值班身分或作業狀態已變更，請重新預覽。", "")

    @Slot(str)
    def previewTraining(self, key):
        import json

        if self._training_pending or not self.canEditPersonnelDeductions:
            self.trainingReady.emit(key, "正在讀取前一筆設定，請稍後重試。")
            return
        self._training_cache = None
        self._training_pending = True

        def read():
            plan, error = None, ""
            try:
                data = json.loads(key)
                path = data.pop("path")
                plan = self._service.preview_training(data, path)
            except ValueError as exc:
                error = str(exc)
            except Exception:
                error = "無法讀取勤務表或 Google 輪休基準表，請確認檔案與網路後重試。"
            try:
                self._training_result.emit(key, plan, error)
            except RuntimeError:
                pass  # Window was closed during the download.

        Thread(target=read, daemon=True).start()

    @Slot(str, object, str)
    def _finish_training(self, key, plan, error):
        self._training_pending = False
        self._training_cache = (key, plan) if plan else None
        self.trainingReady.emit(key, error)

    @Slot(str, result=str)
    def trainingPreviewText(self, key):
        if self._training_cache and self._training_cache[0] == key:
            return self._training_cache[1]["preview"]
        return ""

    @Slot(str, str, result=bool)
    def saveTraining(self, key, record_id):
        if self._reject_read_only_execution() or not self.canEditPersonnelDeductions:
            return False
        if not self.trainingPreviewText(key):
            self._set_error("設定已變更，請重新預覽。")
            return False
        try:
            self._personnel_deductions = self._service.save_training(self._training_cache[1], record_id)
        except (ValueError, DutySheetExecutionError) as exc:
            self._set_error(str(exc))
            return False
        self._training_cache = None
        self._status_text = "已儲存人力及假別設定。"
        self.stateChanged.emit()
        return True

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
        self._status_text = "已儲存人力及假別設定。" if record_id else "已新增人力及假別設定。"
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
        self._status_text = "已移除人力及假別設定。"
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
        self._run_form_left_rect = None
        app = QGuiApplication.instance()
        if isinstance(app, QGuiApplication):
            screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                try:
                    self._run_form_left_rect, right_rect = duty_browser_window_rectangles(
                        (area.x(), area.y(), area.width(), area.height()))
                    request = replace(request, browser_window_rect=right_rect)
                except ValueError:
                    pass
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
        worker.previewRequested.connect(self._open_brigade_preview)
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

    @Slot(int)
    def _open_brigade_preview(self, request_id: int) -> None:
        if request_id != self._request_id or self._shutdown_admission or request_id in self._brigade_run_previews:
            return
        future = Future()
        try:
            record_id = self._schedule_brigade_form(self._run_target_date, future)
            if record_id:
                self._brigade_run_previews[request_id] = (record_id, future)
            else:
                future.cancel()
        except Exception:
            self._brigade_form_status = "大隊表單無法啟動，勤務完成後會再次嘗試。"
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
            worker = worker_pair[1] if worker_pair else None
            self._refresh_completion_report(getattr(worker, "report_officer", ""))
            draft = getattr(worker, "brigade_form_draft", None)
            form_error = str(getattr(worker, "brigade_form_error", "") or "")
            preview = self._brigade_run_previews.pop(request_id, None)
            handled = False
            if preview is not None:
                record_id, future = preview
                queued = self._brigade_queued is not None and self._brigade_queued[0] == record_id
                if (record_id in self._brigade_workers or queued) and not future.done():
                    if isinstance(draft, dict):
                        previous_details = self._brigade_form_details
                        self._set_brigade_form_details(draft)
                        self._brigade_form_details = "\n".join(filter(None, (self._brigade_form_details, previous_details)))
                        try:
                            future.set_result(draft)
                            handled = True
                        except InvalidStateError:
                            pass
                    elif queued:
                        self._brigade_queued = None
                        self._brigade_window_rects.pop(record_id, None)
                        future.cancel()
                        try:
                            self._service.record_brigade_form_event(record_id, self._run_target_date, "failed")
                            self._brigade_form_status = f"大隊表單未開啟：{form_error or '勤務表資料未確認。'}"
                            self._refresh_brigade_form_history()
                        except DutySheetValidationError:
                            self._brigade_form_status = "大隊表單紀錄無法儲存，請人工確認。"
                        handled = True
                    else:
                        try:
                            future.set_exception(DutySheetValidationError(form_error or "勤務表資料未確認。"))
                            handled = True
                        except InvalidStateError:
                            pass
            if not handled and isinstance(draft, dict):
                try:
                    self._schedule_brigade_form(self._run_target_date, draft)
                except Exception:
                    self._brigade_form_status = "大隊表單無法啟動，請人工處理。"
                    self.errorOccurred.emit(self._brigade_form_status)
            elif not handled and form_error:
                self._brigade_form_status = f"大隊表單未開啟：{form_error}"
                recorder = getattr(self._service, "record_brigade_form_event", None)
                if callable(recorder):
                    try:
                        recorder(str(uuid4()), self._run_target_date, "failed")
                        self._refresh_brigade_form_history()
                    except DutySheetValidationError:
                        self._brigade_form_status += "；表單紀錄無法儲存。"
                self.errorOccurred.emit(self._brigade_form_status)
        self.stateChanged.emit()
        self.runSucceeded.emit(message)

    def _refresh_brigade_form_history(self) -> None:
        loader = getattr(self._service, "load_brigade_form_history", None)
        if not callable(loader):
            return
        try:
            rows = loader()
            history = []
            for row in rows:
                active = row["id"] in self._brigade_workers
                queued = self._brigade_queued is not None and row["id"] == self._brigade_queued[0]
                text = BRIGADE_FORM_STATUS_LABELS.get(row["status"], "狀態未確認")
                if row["status"] in ("preparing", "pending") and not active:
                    text = "視窗已中斷，送出狀態未確認"
                elif row["status"] == "queued" and not queued:
                    text = "程式已重啟，表單尚未開啟"
                history.append({**row, "status_text": text})
            self._brigade_form_history = history
        except (DutySheetValidationError, KeyError, TypeError):
            self._brigade_form_status = "大隊表單紀錄無法讀取，請確認共用資料夾。"

    def _set_brigade_form_details(self, draft: dict) -> None:
        comparisons = draft.get("comparisons", [])
        lines = [f"{item['person']}：{item['hours']} 小時；Excel 平均 "
                 f"{str(item['average']) + ' 小時' if item['average'] is not None else '未確認'}。"
                 for item in comparisons]
        lines.extend(str(item) for item in draft.get("warnings", []))
        self._brigade_form_details = "\n".join(lines)

    def _schedule_brigade_form(self, target_date: str, draft: dict | Future) -> str | None:
        record_id = str(uuid4())
        self._brigade_window_rects[record_id] = self._run_form_left_rect
        if isinstance(draft, dict):
            self._set_brigade_form_details(draft)
        else:
            self._brigade_form_details = ""
        if self._brigade_workers:
            previous = self._brigade_queued
            new_recorded = False
            try:
                self._service.record_brigade_form_event(record_id, target_date, "queued")
                new_recorded = True
                self._brigade_queued = (record_id, target_date, draft)
                if previous is not None:
                    old_id, old_date, _old_draft = previous
                    self._service.record_brigade_form_event(old_id, old_date, "superseded")
                    self._brigade_window_rects.pop(old_id, None)
                    if isinstance(_old_draft, Future) and not _old_draft.done():
                        _old_draft.cancel()
                self._brigade_form_status = "已有表單待確認；關閉或送出後將開啟最新資料。"
                self._refresh_brigade_form_history()
            except DutySheetValidationError as exc:
                if not new_recorded:
                    self._brigade_queued = previous
                    self._brigade_window_rects.pop(record_id, None)
                self._brigade_form_status = str(exc)
                return record_id if new_recorded else None
            return record_id
        self._start_brigade_form(record_id, target_date, draft)
        return record_id

    def _start_brigade_form(self, record_id: str, target_date: str, draft: dict | Future) -> None:
        date_warning = brigade_form_date_warning(target_date, datetime.now().date())
        try:
            history = self._service.load_brigade_form_history()
            prior_warning = brigade_prior_submission_warning(history, target_date, record_id)
        except DutySheetValidationError:
            prior_warning = "無法讀取先前的表單紀錄，請先確認是否已提交。"
        extra_warnings = [warning for warning in (date_warning, prior_warning) if warning]
        if extra_warnings and isinstance(draft, dict):
            draft = {**draft, "warnings": [*draft.get("warnings", []), *extra_warnings]}
        if extra_warnings:
            self._brigade_form_details = "\n".join(filter(None, (self._brigade_form_details, *extra_warnings)))
        worker = BrigadeFormWorker(self._service, record_id, target_date, draft,
                                   extra_warnings=tuple(extra_warnings) if isinstance(draft, Future) else (),
                                   window_rect=self._brigade_window_rects.get(record_id))
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.stateChanged.connect(self._brigade_form_state_changed)
        worker.finished.connect(self._brigade_form_worker_finished)
        worker.finished.connect(worker.deleteLater)
        self._brigade_workers[record_id] = (thread, worker)
        self._brigade_form_status = "正在準備大隊表單。"
        thread.start()

    @Slot(str, str, str)
    def _brigade_form_state_changed(self, _record_id: str, status: str, message: str) -> None:
        self._brigade_form_status = message
        self._refresh_brigade_form_history()
        self.stateChanged.emit()
        if status == "failed":
            self.errorOccurred.emit(f"大隊表單：{message}")

    @Slot(str)
    def _brigade_form_worker_finished(self, record_id: str) -> None:
        pair = self._brigade_workers.get(record_id)
        if pair is None:
            return
        thread, _worker = pair
        thread.quit()
        if not thread.wait(5_000):
            QTimer.singleShot(50, lambda: self._brigade_form_worker_finished(record_id))
            return
        self._brigade_form_finished(record_id)

    def _brigade_form_finished(self, record_id: str) -> None:
        self._brigade_window_rects.pop(record_id, None)
        pair = self._brigade_workers.pop(record_id, None)
        if pair:
            pair[0].deleteLater()
        if self._brigade_queued is not None and not self._shutdown_admission:
            queued = self._brigade_queued
            self._brigade_queued = None
            self._start_brigade_form(*queued)
        self.stateChanged.emit()

    @Slot(int, str)
    def _failed(self, request_id: int, message: str) -> None:
        if request_id != self._request_id:
            return
        preview = self._brigade_run_previews.pop(request_id, None)
        if preview is not None:
            record_id, future = preview
            if self._brigade_queued is not None and self._brigade_queued[0] == record_id:
                self._brigade_queued = None
                self._brigade_window_rects.pop(record_id, None)
                future.cancel()
                try:
                    self._service.record_brigade_form_event(record_id, self._run_target_date, "failed")
                    self._refresh_brigade_form_history()
                except DutySheetValidationError:
                    self._brigade_form_status = "大隊表單紀錄無法儲存，請人工確認。"
            elif not future.done():
                try:
                    future.set_exception(DutySheetValidationError("勤務表登打未完成，大隊表單未填寫。"))
                except InvalidStateError:
                    pass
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
        for _thread, worker in self._brigade_workers.values():
            worker.stop()

    @Slot()
    def shutdown(self) -> None:
        self.prepare_shutdown_admission()
        for record_id, (thread, worker) in tuple(self._brigade_workers.items()):
            worker.stop()
            thread.quit()
            if not thread.wait(120_000):
                thread.wait()
            self._brigade_form_finished(record_id)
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
