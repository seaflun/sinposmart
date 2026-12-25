# -*- coding: utf-8 -*-
"""Qt worker for the native duty-sheet tool."""

from __future__ import annotations

from app_core import site_observation as _site
import threading
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, Signal, Slot

from app_core.duty_sheet_service import (BRIGADE_FORM_URL, DutySheetExecutionError, DutySheetValidationError,
                                         DutySheetRequest, DutySheetService, fill_brigade_google_form)


class DutySheetWorker(QObject):
    progress = Signal(int, str)
    succeeded = Signal(int, str)
    failed = Signal(int, str)
    finished = Signal(int)
    prepared = Signal(int, object)
    previewRequested = Signal(int)

    def __init__(self, request_id: int, service: DutySheetService, request: DutySheetRequest, *, prepare_only: bool = False) -> None:
        super().__init__()
        self.request_id = request_id
        self.service = service
        self.request = request
        self.prepare_only = prepare_only
        self.annotation_report: dict = {}
        self.report_commanders: frozenset[int] | None = None
        self.brigade_form_draft: dict | None = None
        self.brigade_form_error = ""
        self.failure_code = "unknown"

    @Slot()
    def run(self) -> None:
        stage = "preflight"
        preview_requested = False
        self.annotation_report = {}
        self.failure_code = "unknown"

        def update_stage(value: str) -> None:
            nonlocal stage, preview_requested
            stage = value
            if value == "duty_form_open" and not preview_requested:
                preview_requested = True
                self.previewRequested.emit(self.request_id)

        try:
            if self.prepare_only:
                prepared = self.service.prepare_automatic_request(
                    self.request.user_id, self.request.password, self.request.target_date
                )
                self.prepared.emit(self.request_id, prepared)
                return
            try:
                result = self.service.execute(
                    self.request,
                    status_callback=lambda message: self.progress.emit(self.request_id, message),
                    stage_callback=update_stage,
                )
            except TypeError as exc:
                if "stage_callback" not in str(exc):
                    raise
                result = self.service.execute(
                    self.request,
                    status_callback=lambda message: self.progress.emit(self.request_id, message),
                )
        except (DutySheetExecutionError, DutySheetValidationError) as exc:
            self.failure_stage = getattr(exc, "failure_stage", stage)
            self.failure_code = "invalid_credentials" if getattr(exc, "error_code", "") == "invalid_credentials" else "unknown"
            report = getattr(exc, "annotation_report", None)
            self.annotation_report = dict(report) if isinstance(report, dict) else {}
            self.failed.emit(self.request_id, str(exc))
        except Exception:
            self.failure_stage = stage
            self.failed.emit(self.request_id, "勤務表登打失敗，請檢查輸入與網站狀態。")
        else:
            report = getattr(result, "annotation_report", None)
            self.annotation_report = dict(report) if isinstance(report, dict) else {}
            self.report_commanders = getattr(result, "report_commanders", None)
            self.report_officer = getattr(result, "report_officer", "")
            self.brigade_form_draft = getattr(result, "brigade_form_draft", None)
            self.brigade_form_error = str(getattr(result, "brigade_form_error", "") or "")
            self.succeeded.emit(self.request_id, result)
        finally:
            self.request = DutySheetRequest("", "", "", "", "", "", "", "", False)
            self.finished.emit(self.request_id)


class BrigadeFormWorker(QObject):
    stateChanged = Signal(str, str, str)
    finished = Signal(str)

    def __init__(self, service: DutySheetService, record_id: str, target_date: str, draft: dict | Future,
                 *, extra_warnings: tuple[str, ...] = (), window_rect: tuple[int, int, int, int] | None = None) -> None:
        super().__init__()
        self.service = service
        self.record_id = record_id
        self.target_date = target_date
        self.draft = draft
        self.extra_warnings = extra_warnings
        self.window_rect = window_rect
        self.stop_requested = threading.Event()

    def stop(self) -> None:
        self.stop_requested.set()

    def _record(self, status: str, message: str) -> None:
        self.service.record_brigade_form_event(self.record_id, self.target_date, status)
        self.stateChanged.emit(self.record_id, status, message)

    @Slot()
    @_site.observed("duty_sheet_worker.run")
    def run(self) -> None:
        driver = None
        quit_browser = None
        pending = False
        layout_warning = ""
        future = self.draft if isinstance(self.draft, Future) else None
        try:
            self._record("preparing", "正在準備大隊表單。")
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support.ui import WebDriverWait
            from duty_rehearsal import build_driver, position_browser_in_rect, quit_driver
            quit_browser = quit_driver
            if self.stop_requested.is_set():
                return
            driver = build_driver(headless=False, prune_profiles=False)
            if self.window_rect and not position_browser_in_rect(driver, self.window_rect):
                layout_warning = "表單視窗無法自動排列，請手動調整至左側。"
                self.stateChanged.emit(self.record_id, "preparing", layout_warning)
            if self.stop_requested.is_set():
                return
            driver.get(BRIGADE_FORM_URL)
            _site.probe(driver, "duty_sheet_worker.run.open.1")
            if self.stop_requested.is_set():
                return
            address = urlsplit(driver.current_url)
            if address.scheme != "https" or address.hostname != "docs.google.com" or "/forms/" not in address.path:
                raise ValueError("無法開啟 Google 表單，請檢查網路或登入狀態。")
            _site.probe(driver, "duty_sheet_worker.run.1")
            WebDriverWait(driver, 25).until(lambda candidate: candidate.find_elements(By.CSS_SELECTOR, "[role=listitem]"))
            if self.stop_requested.is_set():
                return
            if future is not None:
                _site.probe(driver, "duty_sheet_worker.run.2", ('e8f0fe',))
                driver.execute_script("""
                    const form = document.querySelector('form');
                    if (!form) throw new Error('form unavailable');
                    form.inert = true;
                    const banner = document.createElement('div');
                    banner.id = 'sinposmart-duty-waiting';
                    banner.textContent = '勤務表登打中，完成並確認後會自動填入表單；請稍候。';
                    banner.style.cssText = 'padding:14px;background:#e8f0fe;color:#173563;font:600 16px sans-serif;text-align:center';
                    document.body.prepend(banner);
                """)
                self.stateChanged.emit(self.record_id, "preparing", "勤務表登打中；完成後會填入大隊表單。")
                while not self.stop_requested.is_set():
                    try:
                        self.draft = future.result(timeout=0.25)
                        break
                    except FutureTimeoutError:
                        address = urlsplit(driver.current_url)
                        if address.scheme != "https" or address.hostname != "docs.google.com" or "/forms/" not in address.path:
                            raise ValueError("大隊表單視窗已關閉，請在勤務完成後重新開啟。")
                if self.stop_requested.is_set():
                    return
                _site.probe(driver, "duty_sheet_worker.run.3", ('sinposmart-duty-waiting',))
                driver.execute_script("""
                    const form = document.querySelector('form');
                    if (form) form.inert = false;
                    const banner = document.getElementById('sinposmart-duty-waiting');
                    if (banner) banner.remove();
                """)
            if not isinstance(self.draft, dict):
                raise ValueError("勤務表資料未確認，大隊表單未填寫。")
            if self.extra_warnings:
                self.draft = {**self.draft, "warnings": [*self.draft.get("warnings", []), *self.extra_warnings]}
            fill_brigade_google_form(driver, self.draft["values"])
            banner_lines = [f"勤務日期：{self.target_date}。請核對後自行按「提交」。"]
            if layout_warning:
                banner_lines.append(layout_warning)
            banner_lines.extend(
                f"{item['person']}：{item['hours']} 小時；Excel 平均 "
                f"{str(item['average']) + ' 小時' if item['average'] is not None else '未確認'}。"
                for item in self.draft.get("comparisons", [])
            )
            banner_lines.extend(f"請確認：{warning}" for warning in self.draft.get("warnings", []))
            _site.probe(driver, "duty_sheet_worker.run.4", ('e8f0fe',))
            driver.execute_script("""
                const banner = document.createElement('div');
                banner.textContent = arguments[0];
                banner.style.cssText = 'padding:14px;background:#e8f0fe;color:#173563;font:600 16px sans-serif;text-align:center;white-space:pre-wrap';
                document.body.prepend(banner);
            """, "\n".join(banner_lines))
            pending = True
            self._record("pending", "大隊表單已填寫，請確認後自行提交。")
            while not self.stop_requested.wait(1):
                try:
                    address = urlsplit(driver.current_url)
                    if address.scheme != "https" or address.hostname != "docs.google.com" or "/forms/" not in address.path:
                        break
                    _site.probe(driver, "duty_sheet_worker.run.5")
                    questions = driver.find_elements(By.CSS_SELECTOR, "[role=listitem]")
                    if not questions:
                        _site.probe(driver, "duty_sheet_worker.run.6")
                        text = driver.find_element(By.TAG_NAME, "body").text
                        if any(phrase in text for phrase in ("已記錄你的回覆", "已記錄您的回覆", "您的回覆已記錄")):
                            self._record("submitted", "已確認 Google 表單回覆送出。")
                            pending = False
                            self.stop_requested.wait(10)
                            break
                except Exception:
                    break
            if pending:
                current = next((row for row in self.service.load_brigade_form_history()
                                if row["id"] == self.record_id), None)
                if not current or current["status"] not in ("reported", "submitted"):
                    self._record("unknown", "表單視窗已關閉或中斷，是否送出尚未確認。")
        except Exception as exc:
            try:
                detail = str(exc) if isinstance(exc, ValueError) else "大隊表單未能確認送出，請在紀錄中查看並人工處理。"
                self._record("unknown" if pending else "failed",
                             detail)
            except Exception:
                self.stateChanged.emit(self.record_id, "failed", "大隊表單或紀錄無法存取，請人工處理。")
        finally:
            if future is not None and not future.done():
                future.cancel()
            if driver is not None:
                try:
                    quit_browser(driver)
                except Exception:
                    pass
            self.draft = {}
            self.finished.emit(self.record_id)
