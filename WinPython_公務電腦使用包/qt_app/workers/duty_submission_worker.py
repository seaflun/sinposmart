# -*- coding: utf-8 -*-
"""Qt worker for one duty-system submission request."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from itertools import count
from queue import PriorityQueue
from threading import Event, Lock
from typing import Callable
from PySide6.QtCore import QObject, QThread, Signal, Slot

from app_core.duty_submission_service import (
    DutySubmissionExecutionError,
    DutySubmissionBrowserSession,
    DutySubmissionRequest,
    DutySubmissionResult,
    DutySubmissionService,
)
from app_core.duty_task_projection import is_drowning_patrol_action


ENTRY_BROWSER_SESSION_IDLE_LIMIT = timedelta(minutes=25)


def _browser_retry_message(error: DutySubmissionExecutionError, lane_label: str) -> str:
    if error.retry_with_fresh_browser:
        return f"{lane_label}登打前查詢逾時，正在重開瀏覽器後自動重試一次。"
    if error.error_code == "browser_startup":
        return f"{lane_label}瀏覽器啟動失敗，正在重新登入後重試一次。"
    return ""


class DutySubmissionWorker(QObject):
    progress = Signal(int, str)
    succeeded = Signal(int, object)
    failed = Signal(int, int, str, str, str)
    finished = Signal(int)

    def __init__(
        self,
        request_id: int,
        service: DutySubmissionService,
        request: DutySubmissionRequest,
    ) -> None:
        super().__init__()
        self.request_id = request_id
        self.service = service
        self.request = request

    @Slot()
    def run(self) -> None:
        action_index = self.request.action_index
        try:
            result = self._execute_with_browser_start_retry()
        except DutySubmissionExecutionError as exc:
            self.failed.emit(
                self.request_id,
                action_index,
                str(exc),
                exc.error_code,
                str(exc.result_path or ""),
            )
        except Exception:
            self.failed.emit(
                self.request_id,
                action_index,
                "勤務系統登打失敗。",
                "unknown_error",
                "",
            )
        else:
            self.succeeded.emit(self.request_id, result)
        finally:
            self.request = DutySubmissionRequest("", "", 0, {"target_date": "", "actions": []})
            self.finished.emit(self.request_id)

    def _execute_with_browser_start_retry(self) -> DutySubmissionResult:
        for attempt in range(2):
            try:
                return self.service.execute(
                    self.request,
                    status_callback=lambda message: self.progress.emit(self.request_id, message),
                )
            except DutySubmissionExecutionError as exc:
                retry_message = _browser_retry_message(exc, "工作")
                if not retry_message or attempt:
                    raise
                self.progress.emit(self.request_id, retry_message)
        raise DutySubmissionExecutionError("工作瀏覽器重試流程未能完成。", "browser_startup")


class DutyEntryQueueWorker(QObject):
    """One persistent browser worker for a single duty-submission lane."""

    progress = Signal(int, str)
    requestStarted = Signal(int, int)
    succeeded = Signal(int, object)
    failed = Signal(int, int, str, str, str)
    requestFinished = Signal(int)
    requestCancelled = Signal(int, int, str, str)
    prewarmFailed = Signal(object, str, str)
    stopped = Signal()

    _STOP_PRIORITY = -1
    _MANUAL_PRIORITY = 0
    _HANDOFF_PRIORITY = 1
    _NORMAL_PRIORITY = 2
    _WARM_PRIORITY = 3
    _IDLE_CLEANUP_PRIORITY = 4
    _WARM_REQUEST_ID = -2
    _IDLE_CLEANUP_REQUEST_ID = -3

    def __init__(
        self,
        service: DutySubmissionService,
        *,
        now_factory: Callable[[], datetime] = datetime.now,
        lane_label: str = "出入",
    ) -> None:
        super().__init__()
        self._service = service
        self._now_factory = now_factory
        self._lane_label = str(lane_label or "勤務").strip() or "勤務"
        self._queue: PriorityQueue[
            tuple[int, int, int, DutySubmissionRequest | None, bool]
        ] = PriorityQueue()
        self._sequence = count()
        self._sequence_lock = Lock()
        self._stop_requested = Event()
        self._automatic_execution_lock = Lock()
        self._automatic_execution_enabled = True
        self._pending_automatic_request_ids: set[int] = set()
        self._paused_request_ids: set[int] = set()
        self._cancelled_request_ids: set[int] = set()
        self._cancelled_request_ids_lock = Lock()
        self._browser_session: DutySubmissionBrowserSession | None = None
        self._rejected_credentials_session: tuple[int, str] | None = None

    def enqueue(self, request_id: int, request: DutySubmissionRequest) -> bool:
        """Thread-safe; the controller may call it while this worker is running."""

        if self._stop_requested.is_set():
            return False
        priority = self._priority_for_request(request)
        with self._sequence_lock:
            sequence = next(self._sequence)
        with self._automatic_execution_lock:
            if request.trigger_type != "manual":
                if not self._automatic_execution_enabled:
                    return False
                self._pending_automatic_request_ids.add(request_id)
            self._queue.put((priority, sequence, request_id, request, False))
        return True

    def set_automatic_execution_enabled(self, enabled: bool) -> None:
        """Cancel unstarted automatic jobs permanently, retaining active/manual work."""

        with self._automatic_execution_lock:
            self._automatic_execution_enabled = bool(enabled)
            if not enabled:
                self._paused_request_ids.update(self._pending_automatic_request_ids)

    def prewarm_browser_session(
        self,
        request: DutySubmissionRequest,
        *,
        preserve_incompatible_session: bool = False,
    ) -> bool:
        """Open this lane's browser early without running a submission."""

        if self._stop_requested.is_set() or not self._supports_browser_sessions():
            return False
        with self._sequence_lock:
            sequence = next(self._sequence)
        self._queue.put(
            (
                self._WARM_PRIORITY,
                sequence,
                self._WARM_REQUEST_ID,
                request,
                bool(preserve_incompatible_session),
            )
        )
        return True

    def request_idle_cleanup(self) -> bool:
        """Close a stale browser in this worker's own thread when it is idle."""

        if self._stop_requested.is_set() or not self._supports_browser_sessions():
            return False
        with self._sequence_lock:
            sequence = next(self._sequence)
        self._queue.put(
            (
                self._IDLE_CLEANUP_PRIORITY,
                sequence,
                self._IDLE_CLEANUP_REQUEST_ID,
                None,
                False,
            )
        )
        return True

    def cancel_queued_requests(self, request_ids: set[int]) -> bool:
        """Skip selected requests when they reach this lane without stopping others."""

        if not request_ids:
            return False
        with self._cancelled_request_ids_lock:
            self._cancelled_request_ids.update(request_ids)
        return True

    def _priority_for_request(self, request: DutySubmissionRequest) -> int:
        if request.trigger_type == "manual":
            return self._MANUAL_PRIORITY
        actions = request.schedule_data.get("actions", [])
        action = actions[request.action_index] if isinstance(actions, list) else {}
        if (
            isinstance(action, Mapping)
            and (
                action.get("kind") == "handoff_preflight"
                or action.get("source") == "值班交接"
                or is_drowning_patrol_action(action)
            )
        ):
            return self._HANDOFF_PRIORITY
        return self._NORMAL_PRIORITY

    def stop(self) -> None:
        """Finish the active action, then cancel all queued entry actions."""

        if self._stop_requested.is_set():
            return
        self._stop_requested.set()
        with self._sequence_lock:
            sequence = next(self._sequence)
        self._queue.put((self._STOP_PRIORITY, sequence, -1, None, False))

    @Slot()
    def run(self) -> None:
        try:
            while True:
                _priority, _sequence, request_id, request, preserve_incompatible_session = self._queue.get()
                if request_id == self._IDLE_CLEANUP_REQUEST_ID:
                    self.close_idle_browser_session()
                    continue
                if request is None:
                    break
                if request_id == self._WARM_REQUEST_ID:
                    self._prewarm_browser_session(
                        request,
                        preserve_incompatible_session=preserve_incompatible_session,
                    )
                    continue
                if self._take_cancelled_request(request_id):
                    self._emit_request_cancelled(request_id, request)
                    continue
                if self._stop_requested.is_set():
                    self._emit_request_cancelled(request_id, request)
                    continue
                with self._automatic_execution_lock:
                    self._pending_automatic_request_ids.discard(request_id)
                    paused = request_id in self._paused_request_ids or (
                        request.trigger_type != "manual" and not self._automatic_execution_enabled
                    )
                    self._paused_request_ids.discard(request_id)
                if paused:
                    self._emit_request_cancelled(request_id, request, "automation_paused")
                    continue
                self.requestStarted.emit(request_id, request.action_index)
                try:
                    result = self._execute(request_id, request)
                except DutySubmissionExecutionError as exc:
                    if exc.error_code == "invalid_credentials":
                        self._rejected_credentials_session = (request.session_generation, request.user_id)
                    self.failed.emit(
                        request_id,
                        request.action_index,
                        str(exc),
                        exc.error_code,
                        str(exc.result_path or ""),
                    )
                except Exception:
                    self.failed.emit(
                        request_id,
                        request.action_index,
                        "勤務系統登打發生未預期錯誤。",
                        "unknown_error",
                        "",
                    )
                else:
                    self.succeeded.emit(request_id, result)
                finally:
                    request = DutySubmissionRequest("", "", 0, {"target_date": "", "actions": []})
                    self.requestFinished.emit(request_id)
        finally:
            try:
                self._cancel_remaining()
                self._close_browser_session()
            finally:
                self.stopped.emit()
                QThread.currentThread().quit()

    def _execute(self, request_id: int, request: DutySubmissionRequest) -> DutySubmissionResult:
        if self._rejected_credentials_session == (request.session_generation, request.user_id):
            raise DutySubmissionExecutionError("帳號或密碼錯誤，已停止登入。", "invalid_credentials")
        if not self._supports_browser_sessions():
            return self._execute_without_browser_session(request_id, request)
        stale_checker = getattr(self._service, "is_stale_due_request", None)
        if callable(stale_checker) and stale_checker(request):
            return self._execute_without_browser_session(request_id, request)
        had_compatible_session = self._has_compatible_session(request)
        try:
            if not had_compatible_session:
                self._close_browser_session()
                self._browser_session = self._service.open_browser_session(
                    request,
                    status_callback=lambda message: self.progress.emit(request_id, message),
                )
            result = self._service.execute_with_browser_session(
                request,
                self._browser_session,
                status_callback=lambda message: self.progress.emit(request_id, message),
            )
        except DutySubmissionExecutionError as exc:
            if exc.error_code == "invalid_credentials":
                self._rejected_credentials_session = (request.session_generation, request.user_id)
            session_expired = exc.error_code in {"login_failed", "session_expired"} and had_compatible_session
            retry_message = (
                f"{self._lane_label}登入狀態已失效，正在重新登入後重試一次。"
                if session_expired else _browser_retry_message(exc, self._lane_label)
            )
            if not retry_message:
                self._close_browser_session()
                raise
        else:
            if not (
                request.trigger_type == "due" and request.save and result.status == "review_required"
                and result.comparison.get("confirmation_state") == "form_not_submitted"
                and result.comparison.get("confirmation_error_code") == "work_form_incomplete"
            ):
                self._mark_browser_session_active()
                return result
            retry_message = "工作表單未完成且尚未送出，重開瀏覽器後自動重試一次。"
        self._close_browser_session()
        self.progress.emit(request_id, retry_message)
        try:
            self._browser_session = self._service.open_browser_session(
                request,
                status_callback=lambda message: self.progress.emit(request_id, message),
            )
            result = self._service.execute_with_browser_session(
                request,
                self._browser_session,
                status_callback=lambda message: self.progress.emit(request_id, message),
            )
        except Exception:
            self._close_browser_session()
            raise
        self._mark_browser_session_active()
        return result

    def _execute_without_browser_session(
        self,
        request_id: int,
        request: DutySubmissionRequest,
    ) -> DutySubmissionResult:
        for attempt in range(2):
            try:
                return self._service.execute(
                    request,
                    status_callback=lambda message: self.progress.emit(request_id, message),
                )
            except DutySubmissionExecutionError as exc:
                retry_message = _browser_retry_message(exc, self._lane_label)
                if not retry_message or attempt:
                    raise
                self.progress.emit(request_id, retry_message)
        raise DutySubmissionExecutionError("勤務登打瀏覽器重試流程未能完成。", "browser_startup")

    def _prewarm_browser_session(
        self,
        request: DutySubmissionRequest,
        *,
        preserve_incompatible_session: bool = False,
    ) -> None:
        if (self._stop_requested.is_set()
                or self._rejected_credentials_session == (request.session_generation, request.user_id)):
            return
        compatible = self._has_compatible_session(request)
        session = self._browser_session
        if (
            preserve_incompatible_session
            and session is not None
            and (session.user_id != request.user_id or session.visible != request.visible)
        ):
            return
        if not compatible:
            self._close_browser_session()
        try:
            if compatible:
                precheck = getattr(self._service, "precheck_browser_session", None)
                if callable(precheck):
                    precheck(request, session)
            else:
                self._browser_session = self._service.open_browser_session(request)
        except DutySubmissionExecutionError as exc:
            self._close_browser_session()
            if exc.error_code == "invalid_credentials":
                self._rejected_credentials_session = (request.session_generation, request.user_id)
                self.prewarmFailed.emit(request, "帳號或密碼錯誤，已停止登入。", exc.error_code)
            return
        except Exception:
            self._close_browser_session()
            return
        self._mark_browser_session_active()

    def _has_compatible_session(self, request: DutySubmissionRequest) -> bool:
        session = self._browser_session
        if not (
            session is not None
            and session.user_id == request.user_id
            and session.visible == request.visible
        ):
            return False
        last_activity_at = getattr(session, "last_activity_at", None)
        if not isinstance(last_activity_at, datetime):
            return True
        return self._now_factory() - last_activity_at < ENTRY_BROWSER_SESSION_IDLE_LIMIT

    def _mark_browser_session_active(self) -> None:
        if self._browser_session is not None:
            self._browser_session.last_activity_at = self._now_factory()

    def close_idle_browser_session(self) -> bool:
        """Release an unused browser after the configured session idle limit."""

        session = self._browser_session
        if session is None:
            return False
        last_activity_at = getattr(session, "last_activity_at", None)
        if not isinstance(last_activity_at, datetime):
            return False
        if self._now_factory() - last_activity_at < ENTRY_BROWSER_SESSION_IDLE_LIMIT:
            return False
        self._close_browser_session()
        return True

    def _supports_browser_sessions(self) -> bool:
        return all(
            callable(getattr(self._service, name, None))
            for name in (
                "open_browser_session",
                "execute_with_browser_session",
                "close_browser_session",
            )
        )

    def _close_browser_session(self) -> None:
        if self._browser_session is None:
            return
        self._service.close_browser_session(self._browser_session)
        self._browser_session = None

    def _take_cancelled_request(self, request_id: int) -> bool:
        with self._cancelled_request_ids_lock:
            if request_id not in self._cancelled_request_ids:
                return False
            self._cancelled_request_ids.discard(request_id)
            return True

    def _emit_request_cancelled(
        self,
        request_id: int,
        request: DutySubmissionRequest,
        error_code: str = "session_ended",
    ) -> None:
        with self._automatic_execution_lock:
            self._pending_automatic_request_ids.discard(request_id)
            self._paused_request_ids.discard(request_id)
        self.requestCancelled.emit(
            request_id,
            request.action_index,
            f"{self._lane_label}登打因自動執行暫停而取消。" if error_code == "automation_paused"
            else f"{self._lane_label}登打因登入階段結束而取消。",
            error_code,
        )
        self.requestFinished.emit(request_id)

    def _cancel_remaining(self) -> None:
        while not self._queue.empty():
            _priority, _sequence, request_id, request, _preserve = self._queue.get_nowait()
            if request is None:
                continue
            self._take_cancelled_request(request_id)
            self._emit_request_cancelled(request_id, request)
