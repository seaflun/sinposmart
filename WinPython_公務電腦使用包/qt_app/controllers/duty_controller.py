# -*- coding: utf-8 -*-
"""QML-facing clock and duty task model shell."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any, Mapping

from PySide6.QtCore import QDateTime, QObject, Property, QThread, QTimer, QUrl, Signal, Slot

from compare_rehearsal_records import build_case_work_audits
from app_core.duty_task_projection import (
    AUTO_DUE_CATCH_UP_WINDOW,
    DueTaskSelectionState,
    DutyTaskProjectionState,
    action_completion_key,
    action_return_pair_key,
    action_staff,
    action_summary,
    action_datetime,
    build_schedule_comparisons,
    drowning_patrol_group_indices,
    is_auto_duty_action,
    is_fire_day_closing_action,
    is_external_or_rest_departure,
    is_external_or_rest_entry,
    is_external_or_rest_return,
    next_duty_task_text,
    parse_roc_date,
    person_short_label,
    project_audit_tasks,
    project_duty_tasks,
    select_due_existing_task_indices,
    select_due_task_indices,
    target_short_label,
)
from app_core.schedule_repository import ScheduleRepository, ScheduleSnapshot, business_roc_date
from app_core.duty_submission_service import AUTOMATIC_RETRY_REVIEW_CODES, DutySubmissionRequest
from app_core.unreturned_return_queue import UnreturnedReturnQueue
from app_core.schedule_capture_service import ScheduleCaptureRequest, ScheduleCaptureService
from qt_app.models.duty_task_model import DutyTaskListModel
from qt_app.workers.schedule_load_worker import ScheduleLoadWorker
from qt_app.workers.schedule_capture_worker import ScheduleCaptureWorker


ACTUAL_HANDOFF_RETENTION = timedelta(hours=36)
HANDOFF_BROWSER_PREWARM_WINDOW = timedelta(minutes=1)

QueueActionKey = tuple[str] | tuple[datetime, str, str]


class DutyController(QObject):
    clockChanged = Signal()
    scheduleChanged = Signal()
    dueTasksAvailable = Signal(object)
    dueExistingTasksAvailable = Signal(object)
    handoffPrewarmRequested = Signal(int)
    handoffWorkPrewarmRequested = Signal(int)
    autoLogoutRequested = Signal(str)
    reloginRequired = Signal(str)
    credentialsRejected = Signal(str)
    sessionExpired = Signal(str)
    manualSubmissionConfirmationRequested = Signal()
    externalReturnManualSubmissionConfirmationRequested = Signal()
    manualSubmissionRequested = Signal(object)
    manualWaitingScheduled = Signal(object)
    manualWaitingCancelled = Signal(object)
    externalReturnQueueManualSubmissionRequested = Signal(str)
    externalReturnRecoveryDue = Signal(object)
    unreturnedReturnEvent = Signal(object)
    liveScheduleCaptured = Signal(object)
    liveSnapshotCaptured = Signal(object)
    liveCaptureFailed = Signal(str, str)
    cachedScheduleLoaded = Signal(object)
    fireDayChanged = Signal(str)
    errorOccurred = Signal(str)
    comparisonWarningOccurred = Signal(str)
    comparisonWarningCleared = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        repository: ScheduleRepository | None = None,
        capture_service: ScheduleCaptureService | None = None,
        unreturned_return_queue: UnreturnedReturnQueue | None = None,
        read_only_acceptance: bool = False,
        offline_fixture_acceptance: bool = False,
    ) -> None:
        super().__init__(parent)
        package_root = Path(__file__).resolve().parents[2]
        self._repository = repository or ScheduleRepository(package_root / "runtime_outputs")
        self._capture_service = capture_service or ScheduleCaptureService(package_root)
        self._unreturned_return_queue = unreturned_return_queue or UnreturnedReturnQueue(
            package_root / "runtime_outputs"
        )
        runtime_output_dir = getattr(self._repository, "runtime_output_dir", None) or (
            package_root / "runtime_outputs"
        )
        self._return_policy_state_path = Path(runtime_output_dir) / "duty_return_policy.json"
        self._manual_departure_pair_keys = self._load_return_policy_pair_keys(
            "manual_departure_pair_keys"
        )
        self._background_manual_departure_pair_keys = self._load_return_policy_pair_keys(
            "background_manual_departure_pair_keys"
        )
        self._completed_return_pair_keys = self._load_return_policy_pair_keys(
            "completed_return_pair_keys"
        )
        # A fresh controller has no live background workers. Resume confirmed
        # departures through the scheduled actor after login, without saved credentials.
        self._manual_departure_pair_keys.update(self._background_manual_departure_pair_keys)
        self._manual_departure_pair_keys.difference_update(self._completed_return_pair_keys)
        self._background_manual_departure_pair_keys.clear()
        self._actual_handoff_times = self._load_actual_handoff_times()
        self._current_date_text = ""
        self._current_time_text = ""
        self._observed_fire_day = business_roc_date()
        self._target_date_text = ""
        self._schedule_status = "尚未登入"
        self._preview_loaded = False
        self._actor_no = ""
        self._session_generation = 0
        self._session_user_id = ""
        self._session_closing = False
        self._read_only_acceptance = bool(read_only_acceptance)
        self._offline_fixture_acceptance = bool(offline_fixture_acceptance)
        self._schedule_generation = 0
        self._actions: list[dict[str, Any]] = []
        self._schedule_data: dict[str, Any] = {}
        self._staff: dict[str, dict[str, Any]] = {}
        self._comparisons: dict[int, dict[str, Any]] = {}
        self._notice_live_comparisons = False
        self._notice_comparison_session_generation: int | None = None
        self._notice_official_comparison_data: dict = {}
        self._notice_verified_handoff_keys: set[str] = set()
        self._notice_last_responsibility = self._load_notice_responsibility()
        self._audit_kind_filter = "全部"
        self._audit_status_filter = "需處理"
        self._audit_only_actor = False
        self._audit_summary_counts = {"todo": 0, "review": 0, "ready": 0, "done": 0}
        self._due_task_indices: list[int] = []
        self._due_existing_task_indices: list[int] = []
        self._executed_indices: set[int] = set()
        self._submitting_indices: set[int] = set()
        self._blocked_indices: set[int] = set()
        self._retry_after: dict[int, datetime] = {}
        self._task_errors: dict[int, str] = {}
        self._selected_indices: set[int] = set()
        self._pending_manual_indices: list[int] = []
        self._pending_manual_action_keys: tuple[str, ...] = ()
        self._pending_manual_schedule_generation = 0
        self._manual_confirmation_summary = ""
        self._manual_waiting_action_keys: set[str] = set()
        self._background_manual_waiting_action_keys: set[str] = set()
        self._background_return_actions: dict[tuple[str, str], str] = {}
        self._pending_external_return_indices: list[int] = []
        self._pending_external_return_action_keys: tuple[str, ...] = ()
        self._pending_external_return_schedule_generation = 0
        self._external_return_confirmation_summary = ""
        self._external_return_queue_ids_by_action_index: dict[int, str] = {}
        self._reported_recovery_attempts: dict[str, str] = {}
        self._pending_handoff_actual_times: dict[str, datetime] = {}
        self._handoff_preflight_groups: dict[str, dict[str, Any]] = {}
        self._prewarmed_handoff_group_ids: set[str] = set()
        self._auto_execution_enabled = False
        self._retry_unreturned_return_after_verified_login = False
        self._login_started_at: datetime | None = None
        self._auto_logout_actor_no = ""
        self._auto_logout_handoff_at: datetime | None = None
        self._auto_logout_successor_actor_no = ""
        self._last_auto_logout_successor_actor_no = ""
        self._auto_logout_deadline: datetime | None = None
        self._auto_logout_pending_handoff_queue_id = ""
        self._auto_logout_handoff_completed = False
        self._auto_logout_timer = QTimer(self)
        self._auto_logout_timer.setSingleShot(True)
        self._auto_logout_timer.timeout.connect(self._check_auto_logout)
        self._schedule_request_id = 0
        self._active_schedule_request = 0
        self._schedule_workers: dict[int, tuple[QThread, ScheduleLoadWorker]] = {}
        self._capture_request_id = 0
        self._active_capture_request = 0
        self._capture_workers: dict[int, tuple[QThread, ScheduleCaptureWorker]] = {}
        self._capture_targets: dict[int, str] = {}
        self._capture_contexts: dict[int, tuple[int, str, str]] = {}
        self._capture_lane_owners: dict[int, str] = {}
        self._capture_schedule_ready_ids: set[int] = set()
        self._capture_publish_events: dict[int, bool] = {}
        self._capture_auto_execution: dict[int, bool] = {}
        self._comparison_request_id = 0
        self._comparison_workers: dict[int, tuple[QThread, ScheduleCaptureWorker]] = {}
        self._comparison_targets: dict[int, str] = {}
        self._comparison_contexts: dict[int, tuple[int, str, str]] = {}
        self._comparison_lane_owners: dict[int, str] = {}
        self._capture_lane_owner = ""
        self._task_model = DutyTaskListModel(self)
        self._audit_model = DutyTaskListModel(self)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._update_clock)
        self._clock_timer.timeout.connect(self._refresh_due_tasks)
        self._update_clock()
        self._clock_timer.start()

    @Property(str, notify=clockChanged)
    def currentDateText(self) -> str:
        return self._current_date_text

    @Property(str, notify=clockChanged)
    def currentTimeText(self) -> str:
        return self._current_time_text

    @Property(QObject, constant=True)
    def taskModel(self) -> DutyTaskListModel:
        return self._task_model

    @Property(QObject, constant=True)
    def auditModel(self) -> DutyTaskListModel:
        return self._audit_model

    @Property(str, notify=scheduleChanged)
    def targetDateText(self) -> str:
        return self._target_date_text

    @Property("QVariantMap", notify=scheduleChanged)
    def personnelLabels(self) -> dict[str, str]:
        """Use the duty entry roster for display only, never for submitting a different day."""
        return {number.zfill(2): person_short_label(number, self._staff)
                for number in self._staff if number.isdigit()}

    @Property("QStringList", notify=scheduleChanged)
    def auditDateOptions(self) -> list[str]:
        available_dates = getattr(self._repository, "available_dates", None)
        values = list(available_dates() if callable(available_dates) else [])
        if self._target_date_text and self._target_date_text not in values:
            values.append(self._target_date_text)
        return sorted(set(values))

    @Property(str, notify=scheduleChanged)
    def scheduleStatus(self) -> str:
        return self._schedule_status

    def set_refresh_status(self, message: str) -> None:
        """Expose an immediate query rejection in the existing schedule-status area."""

        self._schedule_status = str(message or "").strip()
        self.scheduleChanged.emit()

    @Property(bool, notify=scheduleChanged)
    def isRefreshing(self) -> bool:
        return bool(
            self._schedule_workers
            or self._capture_workers
            or self._comparison_workers
            or self._capture_lane_owner
        )

    @property
    def session_generation(self) -> int:
        return self._session_generation

    @property
    def schedule_generation(self) -> int:
        return self._schedule_generation

    def claim_capture_lane(self, owner: str) -> bool:
        """Atomically reserve the browser-capture lane for any capture producer."""

        owner = str(owner or "").strip()
        if (
            self._session_closing
            or not owner
            or self._capture_lane_owner
            or self._capture_workers
            or self._comparison_workers
        ):
            return False
        self._capture_lane_owner = owner
        self.scheduleChanged.emit()
        return True

    def release_capture_lane(self, owner: str) -> None:
        owner = str(owner or "").strip()
        if not owner or owner != self._capture_lane_owner:
            return
        self._capture_lane_owner = ""
        self.scheduleChanged.emit()

    @Property(bool, notify=scheduleChanged)
    def isPreviewLoaded(self) -> bool:
        return self._preview_loaded

    @Property(str, notify=clockChanged)
    def nextTaskText(self) -> str:
        return next_duty_task_text(self._actions, self._projection_state())

    @Property(str, notify=scheduleChanged)
    def auditKindFilter(self) -> str:
        return self._audit_kind_filter

    @Property(str, notify=scheduleChanged)
    def auditStatusFilter(self) -> str:
        return self._audit_status_filter

    @Property(bool, notify=scheduleChanged)
    def auditOnlyActor(self) -> bool:
        return self._audit_only_actor

    @Property(int, notify=scheduleChanged)
    def auditTodoCount(self) -> int:
        return self._audit_summary_counts["todo"]

    @Property(int, notify=scheduleChanged)
    def auditReviewCount(self) -> int:
        return self._audit_summary_counts["review"]

    @Property(int, notify=scheduleChanged)
    def auditReadyCount(self) -> int:
        return self._audit_summary_counts["ready"]

    @Property(int, notify=scheduleChanged)
    def auditDoneCount(self) -> int:
        return self._audit_summary_counts["done"]

    @Property(int, notify=scheduleChanged)
    def dueTaskCount(self) -> int:
        return len(self._due_task_indices)

    @Property(int, notify=scheduleChanged)
    def selectedTaskCount(self) -> int:
        return len(self._selected_indices)

    @Property(bool, notify=scheduleChanged)
    def canManualSubmitSelected(self) -> bool:
        """Whether every selected task can be submitted manually."""

        return self._can_manually_submit_selected()

    @Property(str, notify=scheduleChanged)
    def manualConfirmationSummary(self) -> str:
        return self._manual_confirmation_summary

    @Property(bool, notify=scheduleChanged)
    def hasManualWaitingSelected(self) -> bool:
        return any(
            0 <= index < len(self._actions)
            and action_completion_key(self._actions[index]) in self._manual_waiting_action_keys
            for index in self._selected_indices
        )

    @Property(bool, notify=scheduleChanged)
    def canCancelManualWaitingSelected(self) -> bool:
        return bool(self._selected_indices) and all(
            0 <= index < len(self._actions)
            and action_completion_key(self._actions[index]) in self._manual_waiting_action_keys
            for index in self._selected_indices
        )

    @Property(bool, notify=scheduleChanged)
    def hasExternalReturnPauseSelected(self) -> bool:
        return any(
            self._comparisons.get(index, {}).get("group") == "paused"
            for index in self._selected_indices
        )

    @Property(bool, notify=scheduleChanged)
    def canConfirmExternalReturnManualSubmissionSelected(self) -> bool:
        if not self._selected_indices:
            return False
        queue_ids = {
            self._external_return_queue_ids_by_action_index.get(index, "")
            for index in self._selected_indices
        }
        if "" in queue_ids or len(queue_ids) != 1:
            return False
        queue_id = next(iter(queue_ids))
        return self._selected_indices == self._queue_action_indices(queue_id)

    @Property(str, notify=scheduleChanged)
    def externalReturnConfirmationSummary(self) -> str:
        return self._external_return_confirmation_summary

    @Property(str, notify=scheduleChanged)
    def automationStatus(self) -> str:
        if not self._actor_no:
            return "登入後才會監看到點任務"
        if self._capture_workers:
            return "勤務更新中；自動登打暫停"
        if self._schedule_workers:
            return "勤務資料載入中；自動登打暫停"
        if self._preview_loaded:
            return "預演模式；自動登打已停用"
        if self._auto_execution_enabled:
            return f"偵測到 {len(self._due_task_indices)} 筆到點任務；自動登打監看中"
        if self._due_task_indices:
            return f"偵測到 {len(self._due_task_indices)} 筆到點任務；自動登打目前已暫停"
        return "排程監看目前已暫停"

    @Slot(str)
    def setAuditKindFilter(self, value: str) -> None:
        value = value if value in ("全部", "工作", "出入", "案件工作") else "全部"
        if value != self._audit_kind_filter:
            self._audit_kind_filter = value
            self._refresh_projection()

    @Slot(str)
    def setAuditStatusFilter(self, value: str) -> None:
        allowed = (
            "需處理",
            "全部",
            "已登打",
            "手動",
            "尚未到點",
            "疑似異動",
            "時間近似",
            "人工確認",
            "未返隊暫停",
            "外勤休息手動",
        )
        value = value if value in allowed else "全部"
        if value != self._audit_status_filter:
            self._audit_status_filter = value
            self._refresh_projection()

    @Slot(bool)
    def setAuditOnlyActor(self, value: bool) -> None:
        value = bool(value)
        if value != self._audit_only_actor:
            self._audit_only_actor = value
            self._refresh_projection()

    @Slot(int)
    def toggleTaskSelection(self, action_index: int) -> None:
        if not 0 <= action_index < len(self._actions):
            return
        queue_id = self._external_return_queue_ids_by_action_index.get(action_index, "")
        if queue_id:
            group_indices = set(self._queue_action_indices(queue_id))
        else:
            group_indices = set(
                drowning_patrol_group_indices(
                    self._actions,
                    action_index,
                    self._target_date_text,
                )
                or self._handoff_group_indices(action_index)
            )
        if group_indices:
            if group_indices.issubset(self._selected_indices):
                self._selected_indices.difference_update(group_indices)
            else:
                self._selected_indices.update(group_indices)
        elif action_index in self._selected_indices:
            self._selected_indices.remove(action_index)
        else:
            self._selected_indices.add(action_index)
        self._refresh_projection()

    @Slot()
    def prepareManualSubmission(self) -> None:
        if self._reject_read_only_manual_submission():
            return
        if self._session_closing:
            return
        if not self._can_manually_submit_selected():
            self._schedule_status = "選取項目包含已登打或不可手動登打的勤務"
            self._refresh_projection()
            return
        current = datetime.now()
        ready = [
            index
            for index in sorted(self._selected_indices)
            if self._is_manual_submission_available(index, now=current)
        ]
        if not ready:
            self._schedule_status = "選取任務無法手動登打"
            self._refresh_projection()
            return
        waiting_count = sum(
            self._is_early_manual_departure_wait_eligible(index, now=current)
            for index in ready
        )
        summary_lines = []
        for index in ready[:8]:
            action = self._actions[index]
            label = action_summary(action)
            if action.get("staff_roc_date"):
                label = f"{target_short_label(action, action_staff(self._schedule_data, action))} ｜ {label}"
            summary_lines.append(f"• {label}（{self._manual_time_summary(action, current)}）")
        summaries = "\n".join(summary_lines)
        if len(ready) > 8:
            summaries += f"\n…另 {len(ready) - 8} 筆"
        action_keys = tuple(action_completion_key(self._actions[index]) for index in ready)
        if len(set(action_keys)) != len(action_keys):
            self._schedule_status = "選取任務識別重複，請重新更新勤務資料"
            self._refresh_projection()
            return
        self._pending_manual_indices = ready
        self._pending_manual_action_keys = action_keys
        self._pending_manual_schedule_generation = self._schedule_generation
        if waiting_count == len(ready):
            confirmation_intro = f"將安排勤務系統 {len(ready)} 筆到點後自動登打："
        elif waiting_count:
            confirmation_intro = (
                f"將登打勤務系統 {len(ready)} 筆；其中 {waiting_count} 筆將到點後自動登打："
            )
        else:
            confirmation_intro = f"將登打勤務系統 {len(ready)} 筆："
        self._manual_confirmation_summary = (
            f"{confirmation_intro}\n{summaries}\n\n"
            "時間依據如各項括號所示；確認時會再次依規則檢查。"
        )
        self.scheduleChanged.emit()
        self.manualSubmissionConfirmationRequested.emit()

    @Slot()
    def confirmManualSubmission(self) -> None:
        if self._reject_read_only_manual_submission():
            return
        if self._session_closing:
            return
        if not self._pending_manual_indices:
            return
        action_keys = self._pending_manual_action_keys or tuple(
            action_completion_key(self._actions[index])
            for index in self._pending_manual_indices
            if 0 <= index < len(self._actions)
        )
        indices = self._resolve_action_keys(action_keys)
        current = datetime.now()
        if indices is None or not all(
            self._is_manual_submission_available(index, now=current) for index in indices
        ):
            self._pending_manual_indices.clear()
            self._pending_manual_action_keys = ()
            self._manual_confirmation_summary = ""
            self._schedule_status = "勤務資料已變更，請重新選取後再確認"
            self._refresh_projection()
            return
        self._pending_manual_indices.clear()
        self._pending_manual_action_keys = ()
        self._pending_manual_schedule_generation = self._schedule_generation
        self._manual_confirmation_summary = ""
        self._selected_indices.clear()
        waiting_keys = {
            action_completion_key(self._actions[index])
            for index in indices
            if self._is_early_manual_departure_wait_eligible(index, now=current)
        }
        immediate_indices = [
            index
            for index in indices
            if action_completion_key(self._actions[index]) not in waiting_keys
        ]
        if waiting_keys:
            self._manual_waiting_action_keys.update(waiting_keys)
            self._schedule_status = f"已安排 {len(waiting_keys)} 筆勤務到點自動登打"
            self._refresh_projection()
            self.manualWaitingScheduled.emit(sorted(
                index
                for index in indices
                if action_completion_key(self._actions[index]) in waiting_keys
            ))
        else:
            self.scheduleChanged.emit()
        if immediate_indices:
            self.manualSubmissionRequested.emit(immediate_indices)

    @Slot()
    def cancelManualSubmission(self) -> None:
        self._pending_manual_indices.clear()
        self._pending_manual_action_keys = ()
        self._pending_manual_schedule_generation = self._schedule_generation
        self._manual_confirmation_summary = ""
        self._schedule_status = "已取消手動登打"
        self.scheduleChanged.emit()

    @Slot()
    def cancelManualWaitingSubmission(self) -> None:
        if not self.canCancelManualWaitingSelected:
            return
        action_keys = [
            action_completion_key(self._actions[index]) for index in self._selected_indices
        ]
        self._manual_waiting_action_keys.difference_update(action_keys)
        self._background_manual_waiting_action_keys.difference_update(action_keys)
        self._selected_indices.clear()
        self._schedule_status = "已取消等待登打"
        self._refresh_projection()
        self.manualWaitingCancelled.emit(action_keys)

    @Slot()
    def prepareExternalReturnManualSubmission(self) -> None:
        if self._reject_read_only_manual_submission():
            return
        if self._session_closing:
            return
        if not self.canConfirmExternalReturnManualSubmissionSelected:
            self._schedule_status = "請只選取未返隊暫停的退勤項目。"
            self._refresh_projection()
            return
        indices = sorted(self._selected_indices)
        summaries = "\n".join(
            f"• {action_summary(self._actions[index])} ｜ {target_short_label(self._actions[index], self._staff)}"
            for index in indices
        )
        self._pending_external_return_indices = indices
        self._pending_external_return_action_keys = tuple(
            action_completion_key(self._actions[index]) for index in indices
        )
        self._pending_external_return_schedule_generation = self._schedule_generation
        self._external_return_confirmation_summary = (
            "請確認人員已返隊。確認後將以目前時間手動登打下列暫停項目：\n"
            f"{summaries}"
        )
        if any(self._is_rest_checkout(self._actions[index]) for index in indices):
            self._external_return_confirmation_summary += "\n已到排定休息結束時間的項目會以「退勤」登打。"
        self.scheduleChanged.emit()
        self.externalReturnManualSubmissionConfirmationRequested.emit()

    @Slot()
    def confirmExternalReturnManualSubmission(self) -> None:
        if self._reject_read_only_manual_submission():
            return
        if self._session_closing:
            return
        if not self._pending_external_return_indices:
            return
        action_keys = self._pending_external_return_action_keys or tuple(
            action_completion_key(self._actions[index])
            for index in self._pending_external_return_indices
            if 0 <= index < len(self._actions)
        )
        indices = self._resolve_action_keys(action_keys)
        queue_ids = {
            self._external_return_queue_ids_by_action_index.get(index, "")
            for index in (indices or [])
        }
        queue_id = next(iter(queue_ids)) if len(queue_ids) == 1 and "" not in queue_ids else ""
        if indices is None or not queue_id or set(indices) != self._queue_action_indices(queue_id):
            self._pending_external_return_indices.clear()
            self._pending_external_return_action_keys = ()
            self._external_return_confirmation_summary = ""
            self._schedule_status = "勤務資料已變更，請重新選取返隊項目"
            self._refresh_projection()
            return
        self._pending_external_return_indices.clear()
        self._pending_external_return_action_keys = ()
        self._pending_external_return_schedule_generation = self._schedule_generation
        self._external_return_confirmation_summary = ""
        self._selected_indices.clear()
        self.scheduleChanged.emit()
        if queue_id:
            self.externalReturnQueueManualSubmissionRequested.emit(queue_id)

    @Slot()
    def cancelExternalReturnManualSubmission(self) -> None:
        self._pending_external_return_indices.clear()
        self._pending_external_return_action_keys = ()
        self._pending_external_return_schedule_generation = self._schedule_generation
        self._external_return_confirmation_summary = ""
        self._schedule_status = "已取消確認返隊手動登打"
        self.scheduleChanged.emit()

    def _reject_read_only_manual_submission(self) -> bool:
        if not self._read_only_acceptance:
            return False
        self._pending_manual_indices.clear()
        self._pending_manual_action_keys = ()
        self._manual_confirmation_summary = ""
        self._pending_external_return_indices.clear()
        self._pending_external_return_action_keys = ()
        self._external_return_confirmation_summary = ""
        self._schedule_status = "唯讀驗收模式，不可手動登打勤務。"
        self._refresh_projection()
        return True

    def _can_manually_submit_selected(self) -> bool:
        """Require all selected tasks to be manually eligible before enabling the action."""

        return bool(self._selected_indices) and all(
            self._is_manual_submission_available(index) for index in self._selected_indices
        )

    def _is_manual_submission_available(
        self,
        index: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        return self._is_manual_submission_eligible(
            index,
            now=now,
        ) or self._is_early_manual_departure_wait_eligible(index, now=now)

    def _is_manual_submission_eligible(
        self,
        index: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        if not self._is_manual_submission_candidate(index):
            return False
        action = self._actions[index]
        current = now or datetime.now()
        if action.get("staff_roc_date") and is_external_or_rest_return(action) and (
            self._target_date_text != action["staff_roc_date"]
            or action_datetime(action, self._target_date_text, fallback_date=current.date()) > current
        ):
            return False
        if self._manual_submission_uses_scheduled_time(action, current):
            return True
        if is_auto_duty_action(action):
            return self._entry_reason(action) == "到勤"
        return not self._is_early_manual_departure(action, current)

    def _is_early_manual_departure_wait_eligible(
        self,
        index: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        if not self._is_manual_submission_candidate(index):
            return False
        return self._is_early_manual_departure(self._actions[index], now or datetime.now())

    def _is_manual_submission_candidate(self, index: int) -> bool:
        if not 0 <= index < len(self._actions):
            return False
        action = self._actions[index]
        if action.get("staff_roc_date") and not action_staff(self._schedule_data, action).get(
            str(action.get("target", "")), {},
        ).get("name"):
            return False
        if action_completion_key(action) in self._manual_waiting_action_keys:
            return False
        comparison = self._comparisons.get(index, {})
        if comparison.get("cancelled"):
            return False
        is_manual_external_review = (
            comparison.get("group") == "review"
            and str(action.get("source", "") or "").startswith("外勤")
        )
        is_external_or_rest_manual_entry = is_external_or_rest_entry(action)
        if not (
            action.get("kind") in ("work_log", "entry_log")
            and index not in self._submitting_indices
            and index not in self._executed_indices
            and (
                comparison.get("group") not in ("done", "near", "review")
                or is_manual_external_review
                or is_external_or_rest_manual_entry
            )
        ):
            return False
        return True

    def _manual_submission_uses_scheduled_time(
        self,
        action: Mapping[str, Any],
        current: datetime,
    ) -> bool:
        return is_auto_duty_action(action) and action_datetime(
            action,
            self._target_date_text,
            fallback_date=current.date(),
        ) <= current

    @staticmethod
    def _entry_reason(action: Mapping[str, Any]) -> str:
        fields = action.get("fields", {})
        if not isinstance(fields, Mapping):
            return ""
        return str(fields.get("領用事由及地點", "") or "")

    def _is_early_manual_departure(
        self,
        action: Mapping[str, Any],
        current: datetime,
    ) -> bool:
        return is_external_or_rest_departure(action) and action_datetime(
            action,
            self._target_date_text,
            fallback_date=current.date(),
        ) > current

    def _load_return_policy_pair_keys(self, field: str) -> set[str]:
        try:
            payload = json.loads(self._return_policy_state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return set()
        if not isinstance(payload, Mapping):
            return set()
        values = payload.get(field, [])
        if not isinstance(values, list):
            return set()
        return {str(value).strip() for value in values if str(value).strip()}

    @staticmethod
    def _parse_actual_handoff_time(value: Any) -> datetime | None:
        try:
            parsed = datetime.fromisoformat(str(value or "").strip())
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return parsed

    def _load_actual_handoff_times(self) -> dict[str, str]:
        try:
            payload = json.loads(self._return_policy_state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {}
        if not isinstance(payload, Mapping):
            return {}
        values = payload.get("actual_handoff_times", {})
        if not isinstance(values, Mapping):
            return {}
        current = datetime.now()
        retained: dict[str, str] = {}
        for key, value in values.items():
            actual_at = self._parse_actual_handoff_time(value)
            normalized_key = str(key or "").strip()
            if (
                not normalized_key
                or actual_at is None
                or actual_at < current - ACTUAL_HANDOFF_RETENTION
            ):
                continue
            retained[normalized_key] = actual_at.isoformat(timespec="seconds")
        return retained

    def _load_notice_responsibility(self) -> dict | None:
        from app_core.notice_collection_service import NOTICE_RESPONSIBILITY_FIELDS, notice_responsibility_key

        try:
            payload = json.loads(self._return_policy_state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
            return None
        proof = payload.get("notice_responsibility")
        return {key: proof[key] for key in NOTICE_RESPONSIBILITY_FIELDS} if notice_responsibility_key(proof) else None

    def _prune_actual_handoff_times(self, now: datetime | None = None) -> None:
        current = now or datetime.now()
        self._actual_handoff_times = {
            key: actual_at.isoformat(timespec="seconds")
            for key, value in self._actual_handoff_times.items()
            if (actual_at := self._parse_actual_handoff_time(value)) is not None
            and actual_at >= current - ACTUAL_HANDOFF_RETENTION
        }

    def _save_manual_departure_pair_keys(self) -> None:
        if self._read_only_acceptance:
            return
        self._prune_actual_handoff_times()
        payload = {
            "schema_version": 1,
            "manual_departure_pair_keys": sorted(self._manual_departure_pair_keys),
            "background_manual_departure_pair_keys": sorted(
                self._background_manual_departure_pair_keys
            ),
            "completed_return_pair_keys": sorted(self._completed_return_pair_keys),
            "actual_handoff_times": dict(sorted(self._actual_handoff_times.items())),
            "notice_responsibility": getattr(self, "_notice_last_responsibility", None),
        }
        temporary_path = self._return_policy_state_path.with_name(
            f"{self._return_policy_state_path.name}.tmp"
        )
        try:
            self._return_policy_state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary_path.replace(self._return_policy_state_path)
        except OSError:
            return

    def has_saved_departure_for_return(self, action: Mapping[str, Any]) -> bool:
        """Allow an idle restart only when the paired departure is on disk."""

        if not is_external_or_rest_return(action):
            return False
        pair_key = action_return_pair_key(action)
        saved = self._load_return_policy_pair_keys("manual_departure_pair_keys")
        saved.update(self._load_return_policy_pair_keys("background_manual_departure_pair_keys"))
        completed = self._load_return_policy_pair_keys("completed_return_pair_keys")
        return bool(pair_key and pair_key in saved and pair_key not in completed)

    def _auto_return_indices(self) -> set[int]:
        return {
            index
            for index, action in enumerate(self._actions)
            if (
                index not in self._executed_indices
                and is_external_or_rest_return(action)
                and action_return_pair_key(action) in self._manual_departure_pair_keys
            )
        }

    def _manual_time_summary(self, action: Mapping[str, Any], current: datetime) -> str:
        action_at = action_datetime(
            action,
            self._target_date_text,
            fallback_date=current.date(),
        )
        if is_auto_duty_action(action) and current > action_at + AUTO_DUE_CATCH_UP_WINDOW:
            return "表定時間（逾時未補跑）"
        if self._manual_submission_uses_scheduled_time(action, current):
            return "表定時間"
        if self._is_early_manual_departure(action, current):
            return "到點時的當下時間"
        if is_auto_duty_action(action):
            return "確認時的當下時間（提前到勤）"
        return "確認時的當下時間"

    def set_session_context(self, generation: int, user_id: str) -> None:
        """Reset transient duty state when the authenticated identity changes."""

        generation = max(0, int(generation))
        user_id = str(user_id or "").strip()
        if generation == self._session_generation and user_id == self._session_user_id:
            return
        self._session_generation = generation
        self._session_user_id = user_id
        self._notice_comparison_session_generation = None
        self._notice_verified_handoff_keys.clear()
        self._session_closing = not bool(user_id)
        if not user_id:
            self._retry_unreturned_return_after_verified_login = False
        self._auto_execution_enabled = False
        self._due_task_indices.clear()
        self._due_existing_task_indices.clear()
        self._executed_indices.clear()
        self._submitting_indices.clear()
        self._blocked_indices.clear()
        self._retry_after.clear()
        self._task_errors.clear()
        self._selected_indices.clear()
        self._pending_manual_indices.clear()
        self._pending_manual_action_keys = ()
        self._pending_manual_schedule_generation = self._schedule_generation
        self._manual_confirmation_summary = ""
        self._manual_waiting_action_keys.clear()
        self._background_manual_waiting_action_keys.clear()
        self._pending_external_return_indices.clear()
        self._pending_external_return_action_keys = ()
        self._pending_external_return_schedule_generation = self._schedule_generation
        self._external_return_confirmation_summary = ""
        self._handoff_preflight_groups.clear()
        self._login_started_at = datetime.now() if user_id else None
        self._cancel_auto_logout()
        self._refresh_projection()

    def request_matches_current_session(self, request: DutySubmissionRequest) -> bool:
        if request.session_generation != self._session_generation:
            return False
        if self._session_user_id and request.user_id != self._session_user_id:
            return False
        return not request.session_actor_no or request.session_actor_no == self._actor_no

    def _unique_action_indices_by_key(self) -> dict[str, int]:
        grouped: dict[str, list[int]] = {}
        for index, action in enumerate(self._actions):
            grouped.setdefault(action_completion_key(action), []).append(index)
        return {
            key: indices[0]
            for key, indices in grouped.items()
            if key and len(indices) == 1
        }

    def _manual_waiting_indices(self) -> set[int]:
        indices_by_key = self._unique_action_indices_by_key()
        return {
            index
            for key, index in indices_by_key.items()
            if key in self._manual_waiting_action_keys
        }

    def set_background_return_actions(self, actions: Mapping[tuple[str, str], str]) -> None:
        """Display live background returns without adding a second submission owner."""
        updated = dict(actions)
        if updated == self._background_return_actions:
            return
        self._background_return_actions = updated
        self._refresh_projection()

    def _background_return_phases(self) -> dict[int, str]:
        return {
            index: phase
            for key, index in self._unique_action_indices_by_key().items()
            if (phase := self._background_return_actions.get((self._target_date_text, key)))
            and is_external_or_rest_return(self._actions[index])
        }

    def background_manual_waiting_requests(
        self,
        user_id: str,
        password: str,
        indices: list[int],
    ) -> list[DutySubmissionRequest]:
        """Snapshot newly confirmed waits for the app-owned background chain."""

        user_id = str(user_id or "").strip()
        if self._session_closing or not user_id or not password or user_id != self._session_user_id:
            return []
        requests: list[DutySubmissionRequest] = []
        for index in sorted(set(indices)):
            if not 0 <= index < len(self._actions):
                continue
            action = self._actions[index]
            if (
                action_completion_key(action) not in self._manual_waiting_action_keys
                or not is_external_or_rest_departure(action)
            ):
                continue
            actions = []
            for source_action in self._actions:
                snapshot_action = dict(source_action)
                fields = source_action.get("fields", {})
                snapshot_action["fields"] = dict(fields) if isinstance(fields, Mapping) else {}
                actions.append(snapshot_action)
            schedule_data = dict(self._schedule_data)
            schedule_data["actions"] = actions
            requests.append(
                self._submission_request(
                    user_id,
                    password,
                    index,
                    schedule_data,
                    trigger_type="manual",
                )
            )
        return requests

    def mark_background_manual_waiting(self, action_keys: list[str]) -> None:
        self._background_manual_waiting_action_keys.update(
            str(action_key).strip()
            for action_key in action_keys
            if str(action_key).strip() in self._manual_waiting_action_keys
        )

    def release_background_manual_waiting(self, request: DutySubmissionRequest) -> None:
        """Remove a visible wait only while its original GUI session is still current."""

        if not self.request_matches_current_session(request):
            return
        action_key = str(request.action_key or "").strip()
        if not action_key or action_key not in self._manual_waiting_action_keys:
            return
        self._manual_waiting_action_keys.discard(action_key)
        self._background_manual_waiting_action_keys.discard(action_key)
        action_index = self._resolve_request_action_index(request)
        if action_index is None:
            self._refresh_projection()
            return
        self.mark_submission_enqueued(action_index)

    def ui_action_key_for_request(self, request: DutySubmissionRequest) -> str:
        """Build a UI error key only for a task that is still safe to identify."""

        if not self.request_matches_current_session(request):
            return ""
        if (
            str(request.schedule_data.get("target_date", "") or "").strip() != self._target_date_text
            and self._resolve_request_action_index(request) is None
        ):
            return ""
        action_key = str(request.action_key or "").strip()
        if not action_key:
            actions = request.schedule_data.get("actions", [])
            if not isinstance(actions, list) or not 0 <= request.action_index < len(actions):
                return ""
            action = actions[request.action_index]
            if not isinstance(action, Mapping):
                return ""
            action_key = action_completion_key(action)
        if action_key in self._unique_action_indices_by_key():
            return action_key
        if request.schedule_generation != self._schedule_generation:
            return ""
        action_index = request.action_index
        if (
            not 0 <= action_index < len(self._actions)
            or action_completion_key(self._actions[action_index]) != action_key
        ):
            return ""
        return f"slot:{self._schedule_generation}:{action_index}:{action_key}"

    def _resolve_action_keys(self, action_keys: tuple[str, ...]) -> list[int] | None:
        indices_by_key = self._unique_action_indices_by_key()
        indices = [indices_by_key.get(key, -1) for key in action_keys]
        if not indices or any(index < 0 for index in indices) or len(set(indices)) != len(indices):
            return None
        return indices

    def _resolve_request_action_index(
        self,
        request: DutySubmissionRequest,
        *,
        allow_background_result: bool = False,
    ) -> int | None:
        if not (allow_background_result and request.background):
            if not self.request_matches_current_session(request):
                return None
        request_target_date = str(request.schedule_data.get("target_date", "") or "").strip()
        action_key = str(request.action_key or "").strip()
        if not action_key:
            actions = request.schedule_data.get("actions", [])
            if not isinstance(actions, list) or not 0 <= request.action_index < len(actions):
                return None
            action = actions[request.action_index]
            if not isinstance(action, Mapping):
                return None
            action_key = action_completion_key(action)
        if request_target_date != str(self._target_date_text or "").strip():
            if not request.background or not self.request_matches_current_session(request):
                return None
            actions = request.schedule_data.get("actions", [])
            action_index = self._unique_action_indices_by_key().get(action_key)
            if not isinstance(actions, list) or not 0 <= request.action_index < len(actions) or action_index is None:
                return None
            requested_action = actions[request.action_index]
            current_action = self._actions[action_index]
            if (
                not isinstance(requested_action, Mapping)
                or action_completion_key(requested_action) != action_key
                or requested_action.get("staff_roc_date") != request_target_date
                or current_action.get("staff_roc_date") != request_target_date
                or requested_action.get("source") not in ("外勤簽出", "外勤簽入")
                or requested_action.get("source") != current_action.get("source")
            ):
                return None
            try:
                request_date = str(requested_action.get("submit_target_date") or request_target_date)
                actual_at = action_datetime(requested_action, request_date)
                original_at = action_datetime(current_action, self._target_date_text)
                scheduled_at = requested_action.get("scheduled_at")
                if scheduled_at and requested_action.get("source") == "外勤簽出":
                    planned_at = datetime.fromisoformat(str(scheduled_at))
                    if planned_at != original_at or not planned_at <= actual_at <= planned_at + AUTO_DUE_CATCH_UP_WINDOW:
                        return None
                elif actual_at != original_at:
                    return None
            except (TypeError, ValueError, OverflowError):
                return None
            return action_index
        if request.schedule_generation == self._schedule_generation:
            action_index = request.action_index
            if (
                0 <= action_index < len(self._actions)
                and action_completion_key(self._actions[action_index]) == action_key
            ):
                return action_index
        return self._unique_action_indices_by_key().get(action_key)

    def _submission_request(
        self,
        user_id: str,
        password: str,
        action_index: int,
        schedule_data: Mapping[str, Any],
        *,
        trigger_type: str,
        action_key: str = "",
    ) -> DutySubmissionRequest:
        actions = schedule_data.get("actions", [])
        action = actions[action_index]
        return DutySubmissionRequest(
            user_id=user_id,
            password=password,
            action_index=action_index,
            schedule_data=schedule_data,
            trigger_type=trigger_type,
            session_generation=self._session_generation,
            schedule_generation=self._schedule_generation,
            action_key=str(action_key or action_completion_key(action)),
            session_actor_no=self._actor_no,
        )

    def set_actor_no(self, actor_no: str) -> None:
        actor_no = str(actor_no or "").strip()
        if actor_no == self._actor_no:
            return
        previous_actor = self._actor_no
        self._actor_no = actor_no
        if actor_no != previous_actor:
            self._handoff_preflight_groups.clear()
            self._prewarmed_handoff_group_ids.clear()
        if actor_no and actor_no != previous_actor:
            self._login_started_at = datetime.now()
        if not actor_no:
            self._auto_execution_enabled = False
            self._schedule_status = "尚未登入"
            self._selected_indices.clear()
            self._task_errors.clear()
            self._login_started_at = None
            self._cancel_auto_logout()
        self._refresh_projection()

    def record_verified_notice_handoff(self, request: DutySubmissionRequest, status: str) -> None:
        """Keep only current terminal callbacks, separate from restored queue markers."""
        if status not in {"submitted", "skipped_duplicate"} or not self.request_matches_current_session(request):
            return
        index = self._resolve_request_action_index(request)
        if index is None:
            return
        action = self._actions[index]
        if (action.get("kind") == "entry_log" and action.get("source") == "值班交接"
                and action.get("fields", {}).get("出或入") in {"值班", "值退"}):
            self._notice_verified_handoff_keys.add(action_completion_key(action))

    def notice_handoff_pending(self, now: datetime) -> bool:
        """Let due handoffs reach a result before freezing a notice recipient."""
        if (not self._auto_execution_enabled or not self._actor_no
                or self._session_closing or self._preview_loaded):
            return False
        current = (now.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                   if now.tzinfo is not None else now)
        for index, action in enumerate(self._actions):
            if (action.get("kind") != "entry_log" or action.get("source") != "值班交接"
                    or str(action.get("actor", "")) != self._actor_no
                    or action.get("fields", {}).get("出或入") != "值退"):
                continue
            at = action_datetime(action, self._target_date_text)
            if not at <= current < at + AUTO_DUE_CATCH_UP_WINDOW:
                continue
            indices = self._handoff_group_indices(index)
            entries = [i for i in indices if self._actions[i].get("kind") == "entry_log"]
            if len(entries) != 2:
                continue
            state = self._handoff_preflight_groups.get(self._handoff_group_id(indices), {})
            if state.get("paused") or any(
                    self._comparisons.get(i, {}).get("group") in {"paused", "near", "review"}
                    or self._comparisons.get(i, {}).get("cancelled")
                    or i in self._external_return_queue_ids_by_action_index for i in indices):
                continue
            if any(i not in self._executed_indices and self._comparisons.get(i, {}).get("group") != "done"
                   for i in entries):
                return True
        return False

    def notice_responsibility(self, now: datetime) -> dict:
        from app_core.notice_collection_service import confirmed_notice_responsibility

        previous = self._notice_last_responsibility
        proof = confirmed_notice_responsibility(
            {} if self._preview_loaded else self._schedule_data,
            self._comparisons, self._executed_indices, now, live=self._notice_live_comparisons,
            previous=previous, actual_handoff_times=self._actual_handoff_times,
            verified_handoff_keys=self._notice_verified_handoff_keys,
            official_comparison_data=self._notice_official_comparison_data)
        if proof.get("status") == "confirmed":
            self._notice_last_responsibility = proof
            if not previous or any(previous.get(key) != value for key, value in proof.items() if key != "capturedAt"):
                self._save_manual_departure_pair_keys()
        elif self._notice_live_comparisons and not self._preview_loaded and previous is not None:
            self._notice_last_responsibility = None
            self._save_manual_departure_pair_keys()
        return proof

    def notice_signing_backfill(self, actor_no: str, logged_at: datetime, current_proof: dict) -> dict | None:
        from app_core.notice_collection_service import confirmed_notice_signing_backfill

        if (not actor_no or self._preview_loaded or not self._notice_live_comparisons
                or self._notice_comparison_session_generation != self._session_generation):
            return None
        return confirmed_notice_signing_backfill(
            self._schedule_data, self._notice_official_comparison_data, logged_at, actor_no, current_proof,
        )

    def _capture_context_is_current(
        self,
        contexts: Mapping[int, tuple[int, str, str]],
        request_id: int,
    ) -> bool:
        context = contexts.get(request_id)
        if context is None:
            return self._session_generation == 0 and not self._session_user_id
        generation, user_id, actor_no = context
        if generation != self._session_generation:
            return False
        if self._session_generation == 0 and not self._session_user_id:
            return True
        return (
            user_id == self._session_user_id
            and (not actor_no or actor_no == self._actor_no)
        )

    def _invalidate_capture_callbacks(self) -> None:
        self._active_capture_request = 0
        self._capture_contexts.clear()
        self._comparison_contexts.clear()

    def enable_auto_execution(self) -> None:
        if self._read_only_acceptance:
            return
        if self._auto_execution_enabled:
            return
        self._auto_execution_enabled = True
        self._make_unreturned_return_due_after_verified_login()
        self._refresh_due_tasks(force_emit=True)
        self.scheduleChanged.emit()

    def disable_auto_execution(self) -> None:
        if not self._auto_execution_enabled:
            return
        self._auto_execution_enabled = False
        self.scheduleChanged.emit()

    def resume_unreturned_return_recovery_after_verified_login(self) -> None:
        """Retry paused return records only after the current verified login is safe to execute."""

        self._retry_unreturned_return_after_verified_login = True
        if not self._auto_execution_enabled or not self._actor_no:
            return
        self._make_unreturned_return_due_after_verified_login()
        self._refresh_due_tasks(force_emit=True)
        self.scheduleChanged.emit()

    def _make_unreturned_return_due_after_verified_login(self) -> None:
        if (
            not self._retry_unreturned_return_after_verified_login
            or not self._auto_execution_enabled
            or not self._actor_no
        ):
            return
        self._unreturned_return_queue.make_active_records_due()
        self._retry_unreturned_return_after_verified_login = False

    def refresh_live_schedule(
        self,
        user_id: str,
        password: str,
        actor_no: str,
        target_roc_date: str = "",
        actor_name: str = "",
        *,
        publish_events: bool = True,
        allow_auto_execution: bool = True,
    ) -> bool:
        if self._offline_fixture_acceptance:
            self._schedule_status = "離線審核 fixture 不會執行即時勤務查詢。"
            self.scheduleChanged.emit()
            return False
        if not user_id or not password:
            return False
        if ((target_roc_date or business_roc_date()) != self._target_date_text
                and self.has_pending_fire_day_closing_tasks()):
            self._schedule_status = "08:00 交接退勤尚未收尾，完成後再更新消防日。"
            self.scheduleChanged.emit()
            return False
        self._capture_request_id += 1
        request_id = self._capture_request_id
        lane_owner = f"duty-schedule:{request_id}"
        if not self.claim_capture_lane(lane_owner):
            return False
        self.disable_auto_execution()
        self._preview_loaded = False
        self._active_capture_request = request_id
        request = (
            ScheduleCaptureRequest(user_id, password, actor_no, target_roc_date, actor_name)
            if target_roc_date
            else self._capture_service.current_request(user_id, password, actor_no, actor_name)
        )
        worker = ScheduleCaptureWorker(request_id, self._capture_service, request)
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._capture_progress)
        worker.scheduleReady.connect(self._capture_schedule_ready)
        worker.succeeded.connect(self._capture_succeeded)
        worker.failed.connect(self._capture_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._capture_worker_finished)
        self._capture_workers[request_id] = (thread, worker)
        self._capture_targets[request_id] = request.target_roc_date
        self._capture_contexts[request_id] = (
            self._session_generation,
            str(user_id).strip(),
            str(actor_no or "").strip(),
        )
        self._capture_lane_owners[request_id] = lane_owner
        self._capture_publish_events[request_id] = bool(publish_events)
        self._capture_auto_execution[request_id] = bool(allow_auto_execution)
        self._schedule_status = "正在即時更新勤務與比對資料…"
        self.scheduleChanged.emit()
        thread.start()
        return True

    def refresh_live_comparisons(
        self,
        user_id: str,
        password: str,
        actor_no: str,
        target_roc_date: str = "",
        actor_name: str = "",
    ) -> bool:
        """Refresh saved-record comparisons without replacing the loaded duty schedule."""

        if self._offline_fixture_acceptance:
            self._schedule_status = "離線審核 fixture 不會執行即時比對查詢。"
            self.scheduleChanged.emit()
            return False
        if not user_id or not password:
            return False
        target = str(target_roc_date or business_roc_date()).strip()
        self._comparison_request_id += 1
        request_id = self._comparison_request_id
        lane_owner = f"duty-comparison:{request_id}"
        if not self.claim_capture_lane(lane_owner):
            return False
        request = ScheduleCaptureRequest(user_id, password, actor_no, target, actor_name)
        worker = ScheduleCaptureWorker(
            request_id,
            self._capture_service,
            request,
            include_schedule=False,
            include_comparisons=True,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._comparison_capture_progress)
        worker.comparisonsReady.connect(self._comparisons_ready)
        worker.failed.connect(self._comparisons_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._comparison_worker_finished)
        self._comparison_workers[request_id] = (thread, worker)
        self._comparison_targets[request_id] = target
        self._comparison_contexts[request_id] = (
            self._session_generation,
            str(user_id).strip(),
            str(actor_no or "").strip(),
        )
        self._comparison_lane_owners[request_id] = lane_owner
        self._schedule_status = "正在更新已登打比對資料…"
        self.scheduleChanged.emit()
        thread.start()
        return True

    def due_submission_requests(
        self,
        user_id: str,
        password: str,
        indices: list[int],
    ) -> list[DutySubmissionRequest]:
        if self._session_closing or not self._auto_execution_enabled or not user_id or not password:
            return []
        requests: list[DutySubmissionRequest] = []
        handled_group_ids: set[str] = set()
        current = datetime.now()
        ordered_indices = self._ordered_drowning_patrol_indices(indices)
        handoff_priority_times = self._due_handoff_priority_times(ordered_indices, current)
        for index in ordered_indices:
            if index not in self._due_task_indices or not 0 <= index < len(self._actions):
                continue
            action_at = action_datetime(
                self._actions[index],
                self._target_date_text,
                fallback_date=current.date(),
            )
            if not action_at <= current <= action_at + AUTO_DUE_CATCH_UP_WINDOW:
                continue
            group_indices = self._handoff_group_indices(index)
            if not group_indices:
                if self._is_handoff_priority_checkout(
                    self._actions[index],
                    current,
                    handoff_priority_times,
                ):
                    continue
                requests.append(
                    self._submission_request(
                        user_id,
                        password,
                        index,
                        self._schedule_data,
                        trigger_type="due",
                    )
                )
                continue
            group_id = self._handoff_group_id(group_indices)
            if group_id in handled_group_ids or group_id in self._handoff_preflight_groups:
                continue
            handled_group_ids.add(group_id)
            preflight_requests = self._handoff_preflight_requests(
                user_id,
                password,
                [self._actions[group_index] for group_index in group_indices],
                group_id=group_id,
                group_indices=group_indices,
                trigger_type="due",
            )
            if preflight_requests:
                requests.extend(preflight_requests)
                continue
            requests.extend(
                self._submission_request(
                    user_id,
                    password,
                    group_index,
                    self._schedule_data,
                    trigger_type="due",
                )
                for group_index in group_indices
            )
        return requests

    def due_existing_submission_requests(
        self,
        user_id: str,
        password: str,
        indices: list[int],
    ) -> list[DutySubmissionRequest]:
        if self._session_closing or not self._auto_execution_enabled or not user_id or not password:
            return []
        requests: list[DutySubmissionRequest] = []
        current = datetime.now()
        for index in indices:
            if index not in self._due_existing_task_indices or not 0 <= index < len(self._actions):
                continue
            action_at = action_datetime(
                self._actions[index],
                self._target_date_text,
                fallback_date=current.date(),
            )
            if not action_at <= current <= action_at + AUTO_DUE_CATCH_UP_WINDOW:
                continue
            requests.append(
                self._submission_request(
                    user_id,
                    password,
                    index,
                    self._schedule_data,
                    trigger_type="due",
                )
            )
        return requests

    def mark_due_existing_submission(self, request: DutySubmissionRequest) -> bool:
        """Mark a confirmed existing due task without reporting a fake submission."""

        action_index = self._resolve_request_action_index(request)
        if action_index is None or action_index not in self._due_existing_task_indices:
            return False
        comparison = self._comparisons.get(action_index, {})
        if comparison.get("group") != "done":
            return False
        return self.handle_submission_request_result(
            request,
            "skipped_duplicate",
            "已有資料，略過自動登打。",
            "",
            comparison,
        )

    def handoff_prewarm_request(
        self,
        user_id: str,
        password: str,
        action_index: int,
    ) -> DutySubmissionRequest | None:
        if self._session_closing or not self._auto_execution_enabled or not user_id or not password:
            return None
        if not 0 <= action_index < len(self._actions):
            return None
        action = self._actions[action_index]
        if action.get("kind") != "entry_log" or action.get("source") != "值班交接":
            return None
        incoming_actions = self._handoff_incoming_actions(
            [self._actions[index] for index in self._handoff_group_indices(action_index)]
        )
        return self._submission_request(
            user_id,
            password,
            action_index,
            {
                **self._schedule_data,
                "_handoff_entry_prewarm": True,
                "_handoff_entry_prewarm_targets": [str(item.get("target") or "") for item in incoming_actions],
                "_handoff_entry_prewarm_actions": incoming_actions,
            },
            trigger_type="due",
        )

    def handoff_work_prewarm_request(
        self,
        user_id: str,
        password: str,
        action_index: int,
    ) -> DutySubmissionRequest | None:
        if self._session_closing or not self._auto_execution_enabled or not user_id or not password:
            return None
        if not 0 <= action_index < len(self._actions):
            return None
        action = self._actions[action_index]
        if action.get("kind") != "work_log" or action.get("source") != "值班交接":
            return None
        return self._submission_request(
            user_id,
            password,
            action_index,
            self._schedule_data,
            trigger_type="due",
        )

    @staticmethod
    def is_handoff_preflight_request(request: DutySubmissionRequest) -> bool:
        if request.schedule_data.get("_handoff_preflight_group_id"):
            return True
        actions = request.schedule_data.get("actions", [])
        if not isinstance(actions, list) or not 0 <= request.action_index < len(actions):
            return False
        action = actions[request.action_index]
        return isinstance(action, Mapping) and action.get("kind") == "handoff_preflight"

    def _due_handoff_priority_times(
        self,
        indices: list[int],
        current: datetime,
    ) -> set[datetime]:
        times: set[datetime] = set()
        for state in self._handoff_preflight_groups.values():
            if state.get("paused"):
                continue
            for action in state.get("actions", []):
                if not isinstance(action, Mapping):
                    continue
                action_at = action_datetime(
                    action,
                    self._target_date_text,
                    fallback_date=current.date(),
                )
                if action_at <= current:
                    times.add(action_at.replace(second=0, microsecond=0))
                    break
        for index in indices:
            if index not in self._due_task_indices or not 0 <= index < len(self._actions):
                continue
            group_indices = self._handoff_group_indices(index)
            if not group_indices:
                continue
            group_id = self._handoff_group_id(group_indices)
            state = self._handoff_preflight_groups.get(group_id)
            if state is not None and state.get("paused"):
                continue
            action_at = action_datetime(
                self._actions[index],
                self._target_date_text,
                fallback_date=current.date(),
            )
            if action_at <= current:
                times.add(action_at.replace(second=0, microsecond=0))
        return times

    def _is_handoff_priority_checkout(
        self,
        action: Mapping[str, Any],
        current: datetime,
        handoff_priority_times: set[datetime],
    ) -> bool:
        if not handoff_priority_times or action.get("kind") != "entry_log":
            return False
        fields = action.get("fields", {})
        if not isinstance(fields, Mapping) or fields.get("領用事由及地點", "") != "退勤":
            return False
        start_minutes = self._clock_minutes(fields.get("登打時間") or action.get("time", ""))
        write_minutes = self._clock_minutes(fields.get("系統寫入時間"))
        if (
            start_minutes is None
            or write_minutes is None
            or not start_minutes < write_minutes <= start_minutes + 5
        ):
            return False
        action_at = action_datetime(
            action,
            self._target_date_text,
            fallback_date=current.date(),
        ).replace(second=0, microsecond=0)
        return action_at in handoff_priority_times

    @staticmethod
    def _clock_minutes(value: Any) -> int | None:
        try:
            hour, minute = [int(part) for part in str(value or "").split(":", 1)]
        except (TypeError, ValueError):
            return None
        if not 0 <= hour < 24 or not 0 <= minute < 60:
            return None
        return hour * 60 + minute

    def _handoff_group_indices(self, action_index: int) -> tuple[int, ...]:
        if not 0 <= action_index < len(self._actions):
            return ()
        action = self._actions[action_index]
        if action.get("source") != "值班交接":
            return ()
        action_time = action_datetime(action, self._target_date_text)
        actor = str(action.get("actor", "") or "")
        return tuple(
            index
            for index, candidate in enumerate(self._actions)
            if candidate.get("source") == "值班交接"
            and str(candidate.get("actor", "") or "") == actor
            and action_datetime(candidate, self._target_date_text) == action_time
        )

    def _handoff_group_id(self, indices: tuple[int, ...]) -> str:
        return "handoff:" + "|".join(
            sorted(action_completion_key(self._actions[index]) for index in indices)
        )

    def _ordered_drowning_patrol_indices(self, indices: list[int]) -> list[int]:
        pending = {
            index
            for index in indices
            if 0 <= index < len(self._actions)
        }
        ordered: list[int] = []
        for index in indices:
            if index not in pending:
                continue
            group_indices = drowning_patrol_group_indices(
                self._actions,
                index,
                self._target_date_text,
            )
            if group_indices:
                ordered.extend(
                    group_index
                    for group_index in group_indices
                    if group_index in pending
                )
                pending.difference_update(group_indices)
                continue
            ordered.append(index)
            pending.discard(index)
        return ordered

    def _handoff_state_indices(self, state: Mapping[str, Any]) -> tuple[int, ...]:
        action_keys = tuple(str(key or "") for key in state.get("action_keys", ()))
        if action_keys:
            indices = self._resolve_action_keys(action_keys)
            return tuple(indices or ())
        return tuple(
            int(index)
            for index in state.get("indices", ())
            if 0 <= int(index) < len(self._actions)
        )

    @staticmethod
    def _handoff_incoming_actions(actions: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        incoming: list[dict[str, Any]] = []
        for action in actions:
            fields = action.get("fields", {})
            if (
                action.get("kind") == "entry_log"
                and isinstance(fields, Mapping)
                and fields.get("出或入") == "值班"
            ):
                incoming.append(dict(action))
        return incoming

    def _scheduled_bridge_incoming_actions(
        self,
        current: datetime,
    ) -> tuple[datetime, list[dict[str, Any]]] | None:
        """Return the current actor's latest scheduled value-handoff arrival group."""

        if not self._actor_no:
            return None
        candidates: list[tuple[datetime, int]] = []
        for index, action in enumerate(self._actions):
            fields = action.get("fields", {})
            if (
                action.get("kind") != "entry_log"
                or action.get("source") != "值班交接"
                or not isinstance(fields, Mapping)
                or fields.get("出或入") != "值班"
                or str(action.get("target", "") or "") != self._actor_no
            ):
                continue
            action_at = action_datetime(
                action,
                self._target_date_text,
                fallback_date=current.date(),
            )
            if action_at <= current:
                candidates.append((action_at, index))
        if not candidates:
            return None
        handoff_at, anchor_index = max(candidates, key=lambda item: item[0])
        group_indices = self._handoff_group_indices(anchor_index)
        incoming_actions = self._handoff_incoming_actions(
            [self._actions[index] for index in group_indices]
        )
        return (handoff_at, incoming_actions) if incoming_actions else None

    def _scheduled_future_bridge_incoming_actions(
        self,
        original_at: datetime,
        current: datetime,
    ) -> tuple[datetime, list[dict[str, Any]]] | None:
        """Return the latest scheduled value-handoff arrival after a missed group."""

        candidates: list[tuple[datetime, int]] = []
        for index, action in enumerate(self._actions):
            fields = action.get("fields", {})
            if (
                action.get("kind") != "entry_log"
                or action.get("source") != "值班交接"
                or not isinstance(fields, Mapping)
                or fields.get("出或入") != "值班"
            ):
                continue
            action_at = action_datetime(
                action,
                self._target_date_text,
                fallback_date=current.date(),
            )
            if original_at < action_at <= current:
                candidates.append((action_at, index))
        if not candidates:
            return None
        handoff_at, anchor_index = max(candidates, key=lambda item: item[0])
        group_indices = self._handoff_group_indices(anchor_index)
        incoming_actions = self._handoff_incoming_actions(
            [self._actions[index] for index in group_indices]
        )
        return (handoff_at, incoming_actions) if incoming_actions else None

    def _recovery_cross_shift_bridge(
        self,
        record: Mapping[str, Any],
        actions: list[Mapping[str, Any]],
        current: datetime,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        """Replace missed handoff arrivals with the current scheduled duty group."""

        if record.get("completed_keys") or record.get("handoff_attempt_at"):
            return None
        original_incoming = self._handoff_incoming_actions(actions)
        if not original_incoming:
            return None
        source_target_date = str(record.get("source_target_date") or self._target_date_text)
        original_at = min(
            action_datetime(action, source_target_date, fallback_date=current.date())
            for action in actions
        )
        scheduled = self._scheduled_bridge_incoming_actions(current)
        if scheduled is None or scheduled[0] <= original_at:
            scheduled = self._scheduled_future_bridge_incoming_actions(original_at, current)
        if scheduled is None:
            return None
        scheduled_at, scheduled_incoming = scheduled
        if scheduled_at <= original_at:
            return None
        original_targets = {
            str(action.get("target", "") or "") for action in original_incoming
        }
        scheduled_targets = {
            str(action.get("target", "") or "") for action in scheduled_incoming
        }
        if not scheduled_targets or scheduled_targets == original_targets:
            return None

        bridge_actor_no = next(
            (str(action.get("actor", "") or "") for action in actions if action.get("actor")),
            "",
        )
        bridge_incoming = []
        for action in scheduled_incoming:
            bridge_action = dict(action)
            if bridge_actor_no:
                bridge_action["actor"] = bridge_actor_no
            bridge_incoming.append(bridge_action)
        outgoing_actions = [
            dict(action)
            for action in actions
            if action not in original_incoming and action.get("kind") != "work_log"
        ]
        work_actions = [dict(action) for action in actions if action.get("kind") == "work_log"]
        bridge_actions = outgoing_actions + bridge_incoming + work_actions
        for action in bridge_actions:
            action["_bridge_handoff_at"] = scheduled_at.isoformat(timespec="seconds")
        bridge_action_keys = {action_completion_key(action) for action in bridge_actions}
        skipped_action_keys = {action_completion_key(action) for action in original_incoming}
        skipped_actor_nos = set(original_targets)
        for action in self._actions:
            if action.get("source") != "值班交接":
                continue
            action_at = action_datetime(
                action,
                self._target_date_text,
                fallback_date=current.date(),
            )
            if not original_at <= action_at <= scheduled_at:
                continue
            completion_key = action_completion_key(action)
            if completion_key in bridge_action_keys:
                continue
            skipped_action_keys.add(completion_key)
            fields = action.get("fields", {})
            if (
                action.get("kind") == "entry_log"
                and isinstance(fields, Mapping)
                and fields.get("出或入") == "值班"
            ):
                skipped_actor_nos.add(str(action.get("target", "") or ""))
        return bridge_actions, {
            "bridge_at": current,
            "skipped_actor_nos": tuple(sorted(actor_no for actor_no in skipped_actor_nos if actor_no)),
            "incoming_actor_nos": tuple(sorted(actor_no for actor_no in scheduled_targets if actor_no)),
            "skipped_action_keys": tuple(sorted(skipped_action_keys)),
        }

    def _handoff_preflight_requests(
        self,
        user_id: str,
        password: str,
        actions: list[Mapping[str, Any]],
        *,
        group_id: str,
        group_indices: tuple[int, ...] = (),
        trigger_type: str,
        queue_id: str = "",
        submit_at: datetime | None = None,
        bridge: Mapping[str, Any] | None = None,
    ) -> list[DutySubmissionRequest]:
        incoming_actions = self._handoff_incoming_actions(actions)
        if not incoming_actions:
            return []
        pending_keys = {action_completion_key(action) for action in incoming_actions}
        if len(pending_keys) != len(incoming_actions):
            return []
        self._handoff_preflight_groups[group_id] = {
            "indices": tuple(group_indices),
            "action_keys": tuple(action_completion_key(action) for action in actions),
            "actions": [dict(action) for action in actions],
            "pending_keys": pending_keys,
            "paused": False,
            "queue_id": queue_id,
            "bridge": dict(bridge or {}),
        }
        current = submit_at or datetime.now()
        target_date = f"{current.year - 1911:03d}{current.month:02d}{current.day:02d}"
        requests: list[DutySubmissionRequest] = []
        for incoming in incoming_actions:
            preflight = dict(incoming)
            preflight["kind"] = "handoff_preflight"
            schedule_data = dict(self._schedule_data if not queue_id or bridge else {})
            if queue_id:
                record = self._unreturned_return_queue.get(queue_id) or {}
                if not bridge:
                    schedule_data.update(record.get("schedule_context", {}))
                schedule_data["target_date"] = target_date
                schedule_data["actions"] = [preflight]
                schedule_data["_unreturned_return_query_start_at"] = self._unreturned_query_start_at(record)
                schedule_data["_unreturned_return_known_departures"] = self._unreturned_known_departures(record, incoming)
                action_index = 0
            else:
                schedule_actions = [dict(action) for action in self._actions]
                action_index = self._unique_action_indices_by_key().get(
                    action_completion_key(incoming),
                    -1,
                )
                if action_index < 0:
                    self._handoff_preflight_groups.pop(group_id, None)
                    return []
                schedule_actions[action_index] = preflight
                schedule_data["actions"] = schedule_actions
            schedule_data["_handoff_preflight_group_id"] = group_id
            schedule_data["_handoff_preflight_component_key"] = action_completion_key(incoming)
            schedule_data["_handoff_preflight_source_index"] = action_index if not queue_id else -1
            if queue_id:
                schedule_data["_unreturned_return_queue_id"] = queue_id
            requests.append(
                self._submission_request(
                    user_id,
                    password,
                    action_index,
                    schedule_data,
                    trigger_type=trigger_type,
                    action_key=action_completion_key(incoming),
                )
            )
        return requests

    def manual_submission_requests(
        self,
        user_id: str,
        password: str,
        indices: list[int],
        *,
        submit_at: datetime | None = None,
    ) -> list[DutySubmissionRequest]:
        if not user_id or not password:
            return []
        current = submit_at or datetime.now()
        requests: list[DutySubmissionRequest] = []
        handled_handoff_group_ids: set[str] = set()
        for index in self._ordered_drowning_patrol_indices(indices):
            if not 0 <= index < len(self._actions):
                continue
            if not self._is_manual_submission_eligible(index, now=current):
                continue
            original_action = self._actions[index]
            group_indices = self._handoff_group_indices(index)
            if group_indices:
                group_id = self._handoff_group_id(group_indices)
                if group_id in handled_handoff_group_ids:
                    continue
                handled_handoff_group_ids.add(group_id)
                if any(group_index not in indices for group_index in group_indices):
                    continue
                requests.extend(
                    self._handoff_preflight_requests(
                        user_id,
                        password,
                        [self._actions[group_index] for group_index in group_indices],
                        group_id=group_id,
                        group_indices=group_indices,
                        trigger_type="manual",
                    )
                )
                continue
            action = (
                dict(original_action)
                if self._manual_submission_uses_scheduled_time(original_action, current)
                else self._stamped_submission_action(original_action, current)
            )
            if action is None:
                continue
            actions = [dict(item) for item in self._actions]
            actions[index] = action
            schedule_data = dict(self._schedule_data)
            schedule_data["actions"] = actions
            requests.append(
                self._submission_request(
                    user_id,
                    password,
                    index,
                    schedule_data,
                    trigger_type="manual",
                )
            )
        return requests

    def queued_external_return_manual_submission_requests(
        self,
        user_id: str,
        password: str,
        queue_id: str,
        *,
        submit_at: datetime | None = None,
    ) -> list[DutySubmissionRequest]:
        current = submit_at or datetime.now()
        record = self._unreturned_return_queue.claim_manual(queue_id, self._actor_no, now=current)
        if record is None:
            return []
        return self._queue_submission_requests(
            user_id,
            password,
            record,
            trigger_type="manual",
            submit_at=current,
        )

    def queued_external_return_manual_submission_request(
        self,
        user_id: str,
        password: str,
        queue_id: str,
        *,
        submit_at: datetime | None = None,
    ) -> DutySubmissionRequest | None:
        requests = self.queued_external_return_manual_submission_requests(
            user_id,
            password,
            queue_id,
            submit_at=submit_at,
        )
        return requests[0] if requests else None

    def recovery_submission_requests(
        self,
        user_id: str,
        password: str,
        record: Mapping[str, Any],
        *,
        submit_at: datetime | None = None,
    ) -> list[DutySubmissionRequest]:
        current = submit_at or datetime.now()
        if record.get("record_type") == "handoff_group":
            actions = self._unreturned_return_queue.record_actions(record)
            bridge = self._recovery_cross_shift_bridge(record, actions, current)
            bridge_actions, bridge_metadata = bridge if bridge is not None else (actions, None)
            group_id = "queue:" + str(record.get("queue_id") or "")
            queue_id = str(record.get("queue_id") or "")
            if bridge_metadata and queue_id == self._auto_logout_pending_handoff_queue_id:
                incoming_actor_nos = {
                    str(actor_no or "").strip()
                    for actor_no in bridge_metadata.get("incoming_actor_nos", ())
                    if str(actor_no or "").strip()
                }
                self._auto_logout_successor_actor_no = (
                    next(iter(incoming_actor_nos))
                    if len(incoming_actor_nos) == 1
                    else ""
                )
            return self._handoff_preflight_requests(
                user_id,
                password,
                bridge_actions,
                group_id=group_id,
                trigger_type="recovery",
                queue_id=queue_id,
                submit_at=current,
                bridge=bridge_metadata,
            )
        return self._queue_submission_requests(
            user_id,
            password,
            record,
            trigger_type="recovery",
            submit_at=current,
        )

    def recovery_submission_request(
        self,
        user_id: str,
        password: str,
        record: Mapping[str, Any],
        *,
        submit_at: datetime | None = None,
    ) -> DutySubmissionRequest | None:
        requests = self.recovery_submission_requests(
            user_id,
            password,
            record,
            submit_at=submit_at,
        )
        return requests[0] if requests else None

    def release_external_return_recovery(self, queue_id: str) -> None:
        record = self._unreturned_return_queue.defer(queue_id, self._actor_no)
        if record is not None:
            self._publish_unreturned_return_event("pending", record, trigger_type="recovery")
            self.scheduleChanged.emit()

    def handle_external_return_queue_result(
        self,
        queue_id: str,
        action: Mapping[str, Any],
        status: str,
        completion_key: str = "",
        *,
        trigger_type: str = "recovery",
        comparison: Mapping[str, Any] | None = None,
    ) -> bool:
        if status == "paused_external" and isinstance(comparison, Mapping):
            self._unreturned_return_queue.remember_departure(
                queue_id,
                str(action.get("target") or ""),
                str(comparison.get("unreturned_entry_at") or ""),
                str(comparison.get("incident_kind") or ""),
            )
        record, resolved = self._unreturned_return_queue.complete_action(
            queue_id,
            action,
            status,
            completion_key=completion_key,
        )
        action_index = self._queue_component_action_index(queue_id, action, completion_key, record)
        if record is not None and action_index is not None and status in ("submitted", "skipped_duplicate"):
            # Resolving the last component removes the queue before its next refresh.
            self._executed_indices.add(action_index)
            self._submitting_indices.discard(action_index)
            self._retry_after.pop(action_index, None)
            self._task_errors.pop(action_index, None)
            self._comparisons[action_index] = {
                "compare": "已登打" if status == "submitted" else "已存在",
                "group": "done",
                "matched": [],
                "submission_trigger": trigger_type,
            }
        if (
            record is not None
            and status in ("submitted", "skipped_duplicate")
            and action.get("kind") == "work_log"
            and action.get("source") == "值班交接"
        ):
            actual_at = self._submission_action_datetime(action)
            if actual_at is not None:
                self._pending_handoff_actual_times[queue_id] = actual_at
        if record is not None and resolved:
            actual_at = self._pending_handoff_actual_times.pop(queue_id, None)
            if actual_at is None:
                actual_at = self._submission_action_datetime(action)
            self._record_resolved_handoff_time(record, actual_at)
            self._publish_unreturned_return_event("resolved", record, trigger_type=trigger_type)
            self._resume_auto_logout_after_handoff_resolution(record)
        elif record is not None and status not in ("submitted", "skipped_duplicate"):
            self._publish_unreturned_return_event("pending", record, trigger_type=trigger_type)
        self._refresh_queue_action_indices()
        self._refresh_projection()
        return action_index is not None

    def handle_external_return_queue_failure(
        self,
        queue_id: str,
        action: Mapping[str, Any] | None = None,
        message: str = "",
        completion_key: str = "",
        *,
        trigger_type: str = "recovery",
        error_code: str = "",
    ) -> bool:
        if error_code in AUTOMATIC_RETRY_REVIEW_CODES and action is not None:
            record, _resolved = self._unreturned_return_queue.complete_action(
                queue_id, action, "review_required", completion_key=completion_key,
            )
        else:
            record = self._unreturned_return_queue.defer(queue_id, self._actor_no)
        action_index = self._queue_component_action_index(queue_id, action, completion_key, record)
        if action_index is not None and message:
            self._task_errors[action_index] = str(message).strip()
        if record is not None:
            self._publish_unreturned_return_event("pending", record, trigger_type=trigger_type)
        self._refresh_queue_action_indices()
        self._refresh_projection()
        return action_index is not None

    def mark_submission_enqueued(self, action_index: int) -> None:
        if not 0 <= action_index < len(self._actions):
            return
        self._submitting_indices.add(action_index)
        self._task_errors.pop(action_index, None)
        self._refresh_projection()

    @Slot(int, str, str, str)
    def handle_submission_result(
        self,
        action_index: int,
        status: str,
        message: str,
        _result_path: str,
        comparison: Mapping[str, Any] | None = None,
        *,
        trigger_type: str = "",
        allow_manual_departure_return: bool = True,
    ) -> None:
        self._submitting_indices.discard(action_index)
        if not 0 <= action_index < len(self._actions):
            return
        self._task_errors.pop(action_index, None)
        if status in ("submitted", "skipped_duplicate"):
            self._executed_indices.add(action_index)
            completed_comparison = dict(comparison) if isinstance(comparison, Mapping) else {}
            completed_comparison.update(
                {
                    "compare": "已登打" if status == "submitted" else "已存在",
                    "group": "done",
                }
            )
            completed_comparison.setdefault("matched", [])
            if trigger_type:
                completed_comparison["submission_trigger"] = trigger_type
            self._comparisons[action_index] = completed_comparison
            self._retry_after.pop(action_index, None)
            if status in ("submitted", "skipped_duplicate"):
                action = self._actions[action_index]
                pair_key = action_return_pair_key(action)
                if (
                    trigger_type == "manual"
                    and is_external_or_rest_departure(action)
                    and pair_key
                ):
                    if allow_manual_departure_return:
                        self._manual_departure_pair_keys.add(pair_key)
                    else:
                        self._background_manual_departure_pair_keys.add(pair_key)
                    self._completed_return_pair_keys.discard(pair_key)
                    self._save_manual_departure_pair_keys()
                elif is_external_or_rest_return(action) and pair_key:
                    was_manual_departure = (
                        pair_key in self._manual_departure_pair_keys
                        or pair_key in self._background_manual_departure_pair_keys
                    )
                    self._manual_departure_pair_keys.discard(pair_key)
                    self._background_manual_departure_pair_keys.discard(pair_key)
                    if was_manual_departure:
                        self._completed_return_pair_keys.add(pair_key)
                    self._save_manual_departure_pair_keys()
            self._schedule_auto_logout_if_needed(action_index)
        elif status == "review_required":
            self._blocked_indices.add(action_index)
            review_comparison = dict(comparison) if isinstance(comparison, Mapping) else {}
            review_comparison.update({"compare": "人工確認", "group": "review"})
            review_comparison.setdefault("matched", [])
            self._comparisons[action_index] = review_comparison
        elif status == "paused_external":
            unreturned_entry_at = (
                str(comparison.get("unreturned_entry_at") or "").strip()
                if isinstance(comparison, Mapping)
                else ""
            )
            action = self._actions[action_index]
            rest_end = self._queued_rest_checkout_end_at(action, self._target_date_text)
            if rest_end is not None:
                action = {**action, "rest_checkout_end_at": rest_end.isoformat(timespec="minutes")}
            record, created = self._unreturned_return_queue.pause(
                action,
                self._schedule_data,
                owner_actor_no=self._actor_no,
                unreturned_entry_at=unreturned_entry_at,
                unreturned_actor_no=str(action.get("target") or ""),
                incident_kind=str(comparison.get("incident_kind") or "") if isinstance(comparison, Mapping) else "",
            )
            self._external_return_queue_ids_by_action_index[action_index] = str(record["queue_id"])
            self._retry_after[action_index] = datetime.now() + timedelta(minutes=5)
            paused_comparison = dict(comparison) if isinstance(comparison, Mapping) else {}
            paused_comparison.update({"compare": "未返隊，暫停登打", "group": "paused"})
            paused_comparison.setdefault("matched", [])
            self._comparisons[action_index] = paused_comparison
            if created:
                self._publish_unreturned_return_event("pending", record, trigger_type="due")
        else:
            self._retry_after[action_index] = datetime.now() + timedelta(seconds=30)
        self._schedule_status = message
        self._refresh_projection()

    @Slot(int, str, str)
    def handle_submission_failure(self, action_index: int, message: str, error_code: str) -> None:
        self._submitting_indices.discard(action_index)
        if error_code in {"login_failed", "invalid_credentials", "session_expired"}:
            self._retry_after.clear()
            self._schedule_status = message
            self._refresh_projection()
            self.errorOccurred.emit(message)
            if error_code == "invalid_credentials":
                self.credentialsRejected.emit(message)
            elif error_code == "session_expired":
                self.disable_auto_execution()
                self.sessionExpired.emit(message)
            else:
                self.reloginRequired.emit(message)
            return
        if 0 <= action_index < len(self._actions):
            if error_code in AUTOMATIC_RETRY_REVIEW_CODES:
                self._blocked_indices.add(action_index)
                self._retry_after.pop(action_index, None)
                self._comparisons[action_index] = {"compare": "人工確認", "group": "review", "matched": []}
            else:
                self._retry_after[action_index] = datetime.now() + timedelta(minutes=1)
            self._task_errors[action_index] = str(message).strip()
        self._schedule_status = message
        self._refresh_projection()
        self.errorOccurred.emit(message)

    def handle_submission_request_result(
        self,
        request: DutySubmissionRequest,
        status: str,
        message: str,
        result_path: str,
        comparison: Mapping[str, Any] | None = None,
    ) -> bool:
        action_index = self._resolve_request_action_index(
            request,
            allow_background_result=status in {"submitted", "skipped_duplicate"},
        )
        if action_index is None:
            return False
        self.handle_submission_result(
            action_index,
            status,
            message,
            result_path,
            comparison,
            trigger_type=request.trigger_type,
            allow_manual_departure_return=not request.background,
        )
        return True

    def handle_submission_request_failure(
        self,
        request: DutySubmissionRequest,
        message: str,
        error_code: str,
    ) -> bool:
        action_index = self._resolve_request_action_index(request)
        if action_index is None:
            return False
        self.handle_submission_failure(action_index, message, error_code)
        return True

    def load_current_schedule(self) -> None:
        if self._offline_fixture_acceptance:
            return
        if self._schedule_workers:
            return
        self._start_schedule_load()

    def load_audit_schedule(self, target_roc_date: str) -> None:
        """Load a saved schedule and comparison snapshot without a web login."""

        self.disable_auto_execution()
        self._invalidate_capture_callbacks()
        if self._schedule_workers:
            return
        self._start_schedule_load(target_roc_date=target_roc_date)

    @Slot(QUrl)
    def loadPreviewFile(self, selected_file: QUrl) -> None:
        if self._schedule_workers:
            return
        if not selected_file.isLocalFile():
            self._schedule_status = "請選擇本機的 JSON 預演檔。"
            self.scheduleChanged.emit()
            self.errorOccurred.emit(self._schedule_status)
            return
        self._load_preview_path(Path(selected_file.toLocalFile()))

    @Slot(str)
    def loadPreviewPath(self, value: str) -> None:
        if self._schedule_workers:
            return
        preview_value = str(value or "").strip()
        if not preview_value:
            self._schedule_status = "請選擇本機的 JSON 預演檔。"
            self.scheduleChanged.emit()
            self.errorOccurred.emit(self._schedule_status)
            return
        self._load_preview_path(Path(preview_value).expanduser())

    @Slot(QUrl, result=str)
    def localPath(self, selected_file: QUrl) -> str:
        return selected_file.toLocalFile() if selected_file.isLocalFile() else ""

    def _load_preview_path(self, preview_path: Path) -> None:
        self.disable_auto_execution()
        self._invalidate_capture_callbacks()
        self._start_schedule_load(preview_path)

    def _start_schedule_load(
        self,
        preview_path: Path | None = None,
        target_roc_date: str = "",
    ) -> None:
        self._schedule_request_id += 1
        request_id = self._schedule_request_id
        self._active_schedule_request = request_id

        worker = ScheduleLoadWorker(
            request_id,
            self._repository,
            preview_path,
            target_roc_date,
        )
        thread = QThread(self)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._schedule_loaded)
        worker.failed.connect(self._schedule_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(self._schedule_worker_finished)
        self._schedule_workers[request_id] = (thread, worker)
        self._schedule_status = (
            "正在載入預演檔…"
            if preview_path is not None
            else f"正在載入 {target_roc_date} 審核資料…"
            if target_roc_date
            else "正在載入今日排程…"
        )
        self.scheduleChanged.emit()
        thread.start()

    @Slot()
    def shutdown(self) -> None:
        self._session_closing = True
        for request_id, (thread, _worker) in tuple(self._schedule_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(10_000):
                thread.wait()
            self._schedule_thread_finished(request_id)
            thread.deleteLater()
        for request_id, (thread, _worker) in tuple(self._capture_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(120_000):
                thread.wait()
            self._capture_thread_finished(request_id)
            thread.deleteLater()
        for request_id, (thread, _worker) in tuple(self._comparison_workers.items()):
            thread.requestInterruption()
            thread.quit()
            if not thread.wait(120_000):
                thread.wait()
            self._comparison_thread_finished(request_id)
            thread.deleteLater()
        self._capture_lane_owner = ""

    def prepare_session_end(self) -> bool:
        """Stop admitting capture or submission work before logout or update."""

        self.notice_responsibility(datetime.now())
        self._session_closing = True
        self.disable_auto_execution()
        self._pending_manual_indices.clear()
        self._pending_manual_action_keys = ()
        self._manual_confirmation_summary = ""
        self._manual_waiting_action_keys.clear()
        self._background_manual_waiting_action_keys.clear()
        self._pending_external_return_indices.clear()
        self._pending_external_return_action_keys = ()
        self._external_return_confirmation_summary = ""
        self.scheduleChanged.emit()
        return not self.isRefreshing

    def replace_schedule_data(
        self,
        data: Mapping[str, Any],
        *,
        comparisons: Mapping[int, Mapping[str, Any]] | None = None,
        comparison_data: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        self._notice_verified_handoff_keys.clear()
        self._notice_live_comparisons = False
        next_target_date = str(data.get("target_date", "") or "")
        same_schedule_date = bool(next_target_date) and next_target_date == self._target_date_text
        target_date_changed = bool(self._target_date_text) and next_target_date != self._target_date_text
        preserve_auto_logout = bool(
            target_date_changed
            and self._auto_logout_actor_no
            and self._auto_logout_actor_no == self._actor_no
            and self._auto_logout_handoff_at is not None
            and (
                self._auto_logout_pending_handoff_queue_id
                or self._auto_logout_handoff_completed
                or self._auto_logout_handoff_is_complete()
            )
        )
        previous_unique_indices = self._unique_action_indices_by_key()
        previous_executed_keys = {
            key for key, index in previous_unique_indices.items() if index in self._executed_indices
        }
        previous_submitting_keys = {
            key for key, index in previous_unique_indices.items() if index in self._submitting_indices
        } if same_schedule_date else set()
        previous_blocked_keys = {
            key for key, index in previous_unique_indices.items() if index in self._blocked_indices
        } if same_schedule_date else set()
        previous_completed_by_key = {
            key: {
                **dict(self._comparisons.get(index, {})),
                "compare": str(self._comparisons.get(index, {}).get("compare", "已登打") or "已登打"),
                "group": "done",
            }
            for key, index in previous_unique_indices.items()
            if key in previous_executed_keys
        }
        previous_retry_by_key = {
            key: self._retry_after[index]
            for key, index in previous_unique_indices.items()
            if index in self._retry_after
        } if same_schedule_date else {}
        previous_errors_by_key = {
            key: self._task_errors[index]
            for key, index in previous_unique_indices.items()
            if index in self._task_errors
        } if same_schedule_date else {}
        actions = data.get("actions", [])
        today = data.get("today", {})
        yesterday = data.get("yesterday", {})
        today_staff = today.get("staff", {}) if isinstance(today, Mapping) else {}
        yesterday_staff = yesterday.get("staff", {}) if isinstance(yesterday, Mapping) else {}
        scheduled_actions = [dict(action) for action in actions] if isinstance(actions, list) else []
        existing_duplicate_keys = {
            str(action.get("duplicate_key", "") or "")
            for action in scheduled_actions
        }
        case_work_actions = [
            action
            for action in build_case_work_audits(dict(data))
            if str(action.get("duplicate_key", "") or "") not in existing_duplicate_keys
        ]
        self._actions = scheduled_actions + case_work_actions
        self._schedule_data = dict(data)
        self._notice_official_comparison_data = dict(comparison_data or {})
        self._schedule_data["actions"] = self._actions
        self._staff = {
            str(number): dict(info)
            for number, info in {**yesterday_staff, **today_staff}.items()
            if isinstance(info, Mapping)
        }
        self._target_date_text = next_target_date
        if (
            same_schedule_date
            and self._auto_logout_actor_no
            and self._auto_logout_handoff_at is not None
            and not self._auto_logout_pending_handoff_queue_id
            and not self._auto_logout_handoff_completed
        ):
            self._auto_logout_successor_actor_no = self._successor_actor_no_for_auto_logout(
                self._auto_logout_handoff_at
            )
        # At rollover, preserve an already verified departure only for a rest return carried into the new day.
        current_pair_keys = {
            action_return_pair_key(action)
            for action in self._actions
            if action_return_pair_key(action)
            and (
                not target_date_changed
                or (action.get("source") == "休息結束" and not action.get("date_offset"))
            )
        }
        self._manual_departure_pair_keys.intersection_update(current_pair_keys)
        self._background_manual_departure_pair_keys.intersection_update(current_pair_keys)
        self._completed_return_pair_keys.intersection_update(current_pair_keys)
        self._save_manual_departure_pair_keys()
        if not same_schedule_date:
            self._pending_manual_indices.clear()
            self._pending_manual_action_keys = ()
            self._manual_confirmation_summary = ""
            self._manual_waiting_action_keys.clear()
            self._background_manual_waiting_action_keys.clear()
            self._pending_external_return_indices.clear()
            self._pending_external_return_action_keys = ()
            self._external_return_confirmation_summary = ""
            self._handoff_preflight_groups.clear()
            self._prewarmed_handoff_group_ids.clear()
            if preserve_auto_logout:
                if not self._auto_logout_pending_handoff_queue_id:
                    self._auto_logout_handoff_completed = True
            else:
                self._cancel_auto_logout()
        self._append_active_queue_actions()
        self._apply_actual_handoff_time_adjustments()
        self._schedule_generation += 1
        incoming_comparisons = {
            int(index): dict(comparison)
            for index, comparison in (comparisons or {}).items()
        }
        if comparison_data:
            incoming_comparisons = build_schedule_comparisons(
                self._schedule_data,
                self._actions,
                comparison_data,
            )
        elif case_work_actions:
            case_comparisons = build_schedule_comparisons(
                self._schedule_data,
                case_work_actions,
                {},
            )
            incoming_comparisons.update(
                {
                    len(scheduled_actions) + index: comparison
                    for index, comparison in case_comparisons.items()
                }
            )
        next_unique_indices = self._unique_action_indices_by_key()
        if same_schedule_date:
            self._manual_waiting_action_keys.intersection_update(next_unique_indices)
        carried_completed_indices = {
            next_unique_indices[key]
            for key in previous_executed_keys
            if key in next_unique_indices
        }
        incoming_comparisons.update(
            {
                next_unique_indices[key]: previous_completed_by_key[key]
                for key in previous_completed_by_key
                if key in next_unique_indices
            }
        )
        self._comparisons = incoming_comparisons
        self._selected_indices.clear()
        self._executed_indices = carried_completed_indices
        self._submitting_indices = {
            next_unique_indices[key]
            for key in previous_submitting_keys
            if key in next_unique_indices
        }
        self._blocked_indices = {
            next_unique_indices[key]
            for key in previous_blocked_keys
            if key in next_unique_indices
        }
        self._retry_after = {
            next_unique_indices[key]: retry_at
            for key, retry_at in previous_retry_by_key.items()
            if key in next_unique_indices
        }
        self._task_errors = {
            next_unique_indices[key]: message
            for key, message in previous_errors_by_key.items()
            if key in next_unique_indices
        }
        self._refresh_queue_action_indices()
        self._remap_pending_confirmations()
        self._refresh_projection()

    def _remap_pending_confirmations(self) -> None:
        if self._pending_manual_action_keys:
            indices = self._resolve_action_keys(self._pending_manual_action_keys)
            if indices is None:
                self._pending_manual_indices.clear()
                self._pending_manual_action_keys = ()
                self._manual_confirmation_summary = ""
            else:
                self._pending_manual_indices = indices
                self._pending_manual_schedule_generation = self._schedule_generation
        if self._pending_external_return_action_keys:
            indices = self._resolve_action_keys(self._pending_external_return_action_keys)
            if indices is None:
                self._pending_external_return_indices.clear()
                self._pending_external_return_action_keys = ()
                self._external_return_confirmation_summary = ""
            else:
                self._pending_external_return_indices = indices
                self._pending_external_return_schedule_generation = self._schedule_generation

    def _projection_state(self) -> DutyTaskProjectionState:
        return DutyTaskProjectionState(
            actor_no=self._actor_no,
            target_roc_date=self._target_date_text,
            staff=self._staff,
            comparisons=self._comparisons,
            submitting_indices=frozenset(self._submitting_indices),
            paused_indices=frozenset(
                set(self._blocked_indices) | set(self._external_return_queue_ids_by_action_index)
            ),
            executed_indices=frozenset(self._executed_indices),
            selected_indices=frozenset(self._selected_indices),
            forced_visible_indices=frozenset(self._external_return_queue_ids_by_action_index),
            task_errors=self._task_errors,
            auto_return_indices=frozenset(self._auto_return_indices()),
            manual_waiting_indices=frozenset(self._manual_waiting_indices()),
            background_return_phases=self._background_return_phases(),
            completed_return_pair_keys=frozenset(self._completed_return_pair_keys),
            schedule_data=self._schedule_data,
        )

    def _decorate_unreturned_rows(self, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            if row.get("statusText") != "未返隊暫停":
                continue
            index = row["taskIndex"]
            queue_id = self._external_return_queue_ids_by_action_index.get(index)
            if not queue_id:
                continue
            record = self._unreturned_return_queue.get(queue_id)
            if not record:
                continue
            action = self._actions[index]
            actor = str(record.get("blocked_actor_no") or "")
            departures = record.get("known_departures", {})
            if not actor or not departures.get(actor):
                continue
            kind = record.get("departure_kinds", {}).get(actor)
            if kind not in ("救護", "火警", "救災"):
                kind = ""
            handoff = record.get("record_type") == "handoff_group"
            incoming = action.get("kind") == "entry_log" and action.get("fields", {}).get("出或入") == "值班"
            if handoff and (not incoming or str(action.get("target")) != actor):
                row["statusText"] = f"等待{actor}番返隊"
            elif kind:
                row["statusText"] = f"{kind}未返隊"
            hint = [f"{actor}番 · {kind or '案件類別待確認'}"]
            for label, value in (("出勤時間", departures[actor]), ("下次查詢", record.get("next_retry_at"))):
                try:
                    at = datetime.fromisoformat(str(value))
                except ValueError:
                    continue
                hint.append(f"{label}　{at:%m/%d %H:%M}")
            row["statusHint"] = "\n".join(hint)

    def _refresh_projection(self) -> None:
        rows = project_duty_tasks(self._actions, self._projection_state())
        self._decorate_unreturned_rows(rows)
        self._task_model.replace_tasks(rows)
        summary_rows = project_audit_tasks(
            self._actions,
            target_roc_date=self._target_date_text,
            staff=self._staff,
            comparisons=self._comparisons,
            actor_no=self._actor_no if self._audit_only_actor else "",
            kind_filter=self._audit_kind_filter,
            status_filter="全部",
            schedule_data=self._schedule_data,
        )
        counts = {"todo": 0, "review": 0, "ready": 0, "done": 0}
        for row in summary_rows:
            group = row.get("group", "")
            if group == "todo":
                counts["todo"] += 1
            elif group in ("review", "adjust", "manual"):
                counts["review"] += 1
            elif group == "future":
                counts["ready"] += 1
            elif group == "done":
                counts["done"] += 1
        self._audit_summary_counts = counts
        audit_rows = project_audit_tasks(
            self._actions,
            target_roc_date=self._target_date_text,
            staff=self._staff,
            comparisons=self._comparisons,
            actor_no=self._actor_no if self._audit_only_actor else "",
            kind_filter=self._audit_kind_filter,
            status_filter=self._audit_status_filter,
            schedule_data=self._schedule_data,
        )
        self._decorate_unreturned_rows(audit_rows)
        self._audit_model.replace_tasks(audit_rows)
        self._refresh_due_tasks(emit_signal=False)
        self.scheduleChanged.emit()

    def _refresh_due_tasks(self, *, emit_signal: bool = True, force_emit: bool = False) -> None:
        self._release_due_manual_waiting()
        self._refresh_handoff_prewarm()
        state = DueTaskSelectionState(
            actor_no=self._actor_no,
            target_roc_date=self._target_date_text,
            comparisons=self._comparisons,
            executed_indices=frozenset(self._executed_indices),
            submitting_indices=frozenset(self._submitting_indices),
            blocked_indices=frozenset(
                set(self._blocked_indices)
                | set(self._external_return_queue_ids_by_action_index)
                | self._handoff_preflight_blocked_indices()
            ),
            retry_after=self._retry_after,
            auto_return_indices=frozenset(self._auto_return_indices()),
        )
        due = select_due_task_indices(
            self._actions,
            state,
        )
        existing_due = select_due_existing_task_indices(
            self._actions,
            state,
        )
        due_changed = due != self._due_task_indices or force_emit
        existing_due_changed = existing_due != self._due_existing_task_indices or force_emit
        self._due_task_indices = due
        self._due_existing_task_indices = existing_due
        if due_changed or existing_due_changed:
            if emit_signal:
                self.scheduleChanged.emit()
            if self._auto_execution_enabled and due and due_changed:
                self.dueTasksAvailable.emit(list(due))
        if self._auto_execution_enabled and existing_due:
            self.dueExistingTasksAvailable.emit(list(existing_due))
        self._refresh_unreturned_return_queue()

    def _release_due_manual_waiting(self, current: datetime | None = None) -> None:
        unmanaged_waiting = self._manual_waiting_action_keys.difference(
            self._background_manual_waiting_action_keys
        )
        if self._session_closing or not self._session_user_id or not unmanaged_waiting:
            return
        current = current or datetime.now()
        indices_by_key = self._unique_action_indices_by_key()
        released_indices: list[int] = []
        discarded_waiting = False
        for action_key in tuple(unmanaged_waiting):
            index = indices_by_key.get(action_key)
            if index is None:
                self._manual_waiting_action_keys.discard(action_key)
                discarded_waiting = True
                continue
            action = self._actions[index]
            if not is_external_or_rest_departure(action):
                self._manual_waiting_action_keys.discard(action_key)
                discarded_waiting = True
                continue
            action_at = action_datetime(
                action,
                self._target_date_text,
                fallback_date=current.date(),
            )
            if action_at > current:
                continue
            self._manual_waiting_action_keys.discard(action_key)
            if self._is_manual_submission_eligible(index, now=current):
                released_indices.append(index)
            else:
                discarded_waiting = True
        if not released_indices and not discarded_waiting:
            return
        released_indices.sort()
        self._schedule_status = (
            "等待項目已到點，正在登打"
            if released_indices
            else "等待登打項目已變更，未自動送出"
        )
        self._refresh_projection()
        if released_indices:
            self.manualSubmissionRequested.emit(released_indices)

    def _refresh_handoff_prewarm(self, current: datetime | None = None) -> None:
        if self._session_closing or not self._auto_execution_enabled or not self._actor_no:
            return
        current = current or datetime.now()
        handled_group_ids: set[str] = set()
        for index, action in enumerate(self._actions):
            if action.get("source") != "值班交接" or str(action.get("actor") or "") != self._actor_no:
                continue
            group_indices = self._handoff_group_indices(index)
            if not group_indices:
                continue
            group_id = self._handoff_group_id(group_indices)
            if (
                group_id in handled_group_ids
                or group_id in self._prewarmed_handoff_group_ids
                or group_id in self._handoff_preflight_groups
            ):
                continue
            handled_group_ids.add(group_id)
            action_at = action_datetime(
                action,
                self._target_date_text,
                fallback_date=current.date(),
            )
            remaining = action_at - current
            if not timedelta() < remaining <= HANDOFF_BROWSER_PREWARM_WINDOW:
                continue
            entry_index = next(
                (
                    candidate_index
                    for candidate_index in group_indices
                    if self._actions[candidate_index].get("kind") == "entry_log"
                ),
                None,
            )
            work_index = next(
                (
                    candidate_index
                    for candidate_index in group_indices
                    if self._actions[candidate_index].get("kind") == "work_log"
                ),
                None,
            )
            if entry_index is None and work_index is None:
                continue
            self._prewarmed_handoff_group_ids.add(group_id)
            if entry_index is not None:
                self.handoffPrewarmRequested.emit(entry_index)
            if work_index is not None:
                self.handoffWorkPrewarmRequested.emit(work_index)

    @Slot(object)
    def cancel_unreturned_records(self, commands) -> None:
        if self._read_only_acceptance or not isinstance(commands, list):
            return
        for command in commands:
            if not isinstance(command, dict) or command.get("status") != "pending":
                continue
            queue_id = str(command.get("queue_id") or "")
            cancellation_id = str(command.get("request_id") or "")
            if not queue_id or not cancellation_id:
                continue
            record = self._unreturned_return_queue.cancel(queue_id, cancellation_id)
            if record is not None:
                self._refresh_queue_action_indices()
                self._refresh_projection()
                self._publish_unreturned_return_event("cancelled", record, trigger_type="admin_cancel")
                self.scheduleChanged.emit()

    def report_external_return_recovery_started(
        self,
        queue_id: str,
        *,
        trigger_type: str = "recovery",
    ) -> None:
        queue_key = str(queue_id or "").strip()
        if not queue_key:
            return
        record = self._unreturned_return_queue.get(queue_key)
        if record is None or record.get("cancelled_at"):
            return
        attempt_at = str(record.get("last_attempt_at") or "").strip()
        if not attempt_at or self._reported_recovery_attempts.get(queue_key) == attempt_at:
            return
        self._reported_recovery_attempts[queue_key] = attempt_at
        self._publish_unreturned_return_event("retrying", record, trigger_type=trigger_type)

    def _refresh_unreturned_return_queue(self) -> None:
        if self._read_only_acceptance:
            return
        self._unreturned_return_queue.prune_bridge_history()
        expired = self._unreturned_return_queue.expire_due()
        for record in expired:
            self._mark_expired_unreturned_return(record)
            self._publish_unreturned_return_event("expired", record, trigger_type="recovery")
        if expired:
            self._refresh_queue_action_indices()
            self._refresh_projection()
        if not self._auto_execution_enabled or not self._actor_no:
            return
        record = self._unreturned_return_queue.claim_due(self._actor_no)
        if record is None:
            return
        self.scheduleChanged.emit()
        self.externalReturnRecoveryDue.emit(record)

    @staticmethod
    def _stamped_submission_action(
        original_action: Mapping[str, Any],
        submit_at: datetime,
    ) -> dict[str, Any] | None:
        action = dict(original_action)
        fields = dict(action.get("fields", {}))
        current_time = submit_at.strftime("%H:%M")
        if action.get("kind") == "work_log":
            fields["工作時間"] = current_time
            if action.get("source") == "值班交接":
                fields["處理情形"] = DutyController._handoff_status_with_actual_end(
                    fields.get("處理情形", ""),
                    current_time,
                )
        elif action.get("kind") == "entry_log":
            fields["登打時間"] = current_time
            fields["系統寫入時間"] = current_time
        else:
            return None
        target_date = f"{submit_at.year - 1911:03d}{submit_at.month:02d}{submit_at.day:02d}"
        action["fields"] = fields
        action["time"] = current_time
        action["date_offset"] = 0
        action["submit_target_date"] = target_date
        return action

    @staticmethod
    def _handoff_status_with_actual_end(value: Any, actual_end: str) -> str:
        lines = str(value or "").splitlines()
        if not lines:
            return str(value or "")
        matched = re.match(r"^(一、時間:)\s*(.+?)\s*-\s*.*$", lines[0])
        if matched is None:
            return str(value or "")
        start = matched.group(2).strip()
        if start.isdigit() and len(start) == 2:
            start = f"{start}:00"
        elif start.isdigit() and len(start) == 4:
            start = f"{start[:2]}:{start[2:]}"
        lines[0] = f"{matched.group(1)}{start}-{actual_end}"
        return "\n".join(lines)

    @staticmethod
    def _handoff_status_with_actual_start(value: Any, actual_start: str) -> str:
        lines = str(value or "").splitlines()
        if not lines:
            return str(value or "")
        matched = re.match(r"^(一、時間:)\s*.*?\s*-\s*(.+?)\s*$", lines[0])
        if matched is None:
            return str(value or "")
        end = matched.group(2).strip()
        if end.isdigit() and len(end) == 2:
            end = f"{end}:00"
        elif end.isdigit() and len(end) == 4:
            end = f"{end[:2]}:{end[2:]}"
        lines[0] = f"{matched.group(1)}{actual_start}-{end}"
        return "\n".join(lines)

    def _submission_action_datetime(self, action: Mapping[str, Any]) -> datetime:
        target_date = str(action.get("submit_target_date") or self._target_date_text or "").strip()
        return action_datetime(action, target_date, fallback_date=datetime.now().date())

    def _record_resolved_handoff_time(
        self,
        record: Mapping[str, Any],
        actual_at: datetime | None,
    ) -> None:
        if (
            record.get("record_type") not in ("handoff_group", "bridge_history")
            or actual_at is None
        ):
            return
        actual_text = actual_at.isoformat(timespec="seconds")
        work_keys = {
            action_completion_key(action)
            for action in self._unreturned_return_queue.record_actions(record)
            if action.get("kind") == "work_log"
            and action.get("source") == "值班交接"
        }
        if not work_keys:
            return
        self._actual_handoff_times.update(
            {key: actual_text for key in work_keys if key}
        )
        self._save_manual_departure_pair_keys()
        self._apply_actual_handoff_time_adjustments()

    def _apply_actual_handoff_time_adjustments(self) -> None:
        self._prune_actual_handoff_times()
        if not self._actual_handoff_times or not self._target_date_text:
            return
        work_actions: list[tuple[datetime, str, dict[str, Any]]] = []
        for action in self._actions:
            if action.get("kind") != "work_log" or action.get("source") != "值班交接":
                continue
            work_actions.append(
                (
                    action_datetime(
                        action,
                        self._target_date_text,
                        fallback_date=datetime.now().date(),
                    ),
                    action_completion_key(action),
                    action,
                )
            )
        actions_by_key = {
            completion_key: (action_at, action)
            for action_at, completion_key, action in work_actions
            if completion_key
        }
        for source_key, actual_text in sorted(self._actual_handoff_times.items()):
            actual_at = self._parse_actual_handoff_time(actual_text)
            source_entry = actions_by_key.get(source_key)
            if actual_at is None:
                continue
            if source_entry is not None:
                _source_at, source_action = source_entry
                source_fields = source_action.get("fields", {})
                if isinstance(source_fields, Mapping):
                    updated_status = self._handoff_status_with_actual_end(
                        source_fields.get("處理情形", ""),
                        actual_at.strftime("%H:%M"),
                    )
                    if updated_status != str(source_fields.get("處理情形", "") or ""):
                        source_action["fields"] = {
                            **dict(source_fields),
                            "處理情形": updated_status,
                        }
                        source_action["_actual_handoff_adjusted"] = True
            future_actions = [
                item
                for item in work_actions
                if item[0] > actual_at
                and (source_entry is None or item[1] != source_key)
            ]
            if not future_actions:
                continue
            next_at = min(item[0] for item in future_actions)
            for candidate_at, _candidate_key, candidate in future_actions:
                if candidate_at != next_at:
                    continue
                candidate_fields = candidate.get("fields", {})
                if not isinstance(candidate_fields, Mapping):
                    continue
                updated_status = self._handoff_status_with_actual_start(
                    candidate_fields.get("處理情形", ""),
                    actual_at.strftime("%H:%M"),
                )
                if updated_status != str(candidate_fields.get("處理情形", "") or ""):
                    candidate["fields"] = {
                        **dict(candidate_fields),
                        "處理情形": updated_status,
                    }
                    candidate["_actual_handoff_adjusted"] = True

    def _duty_sheet_for_date(self, roc_date: str) -> Mapping[str, Any]:
        for key in ("yesterday", "today", "tomorrow"):
            day = self._schedule_data.get(key)
            if isinstance(day, Mapping) and str(day.get("roc_date") or "") == roc_date:
                return day
        return {}

    def _scheduled_on_duty(self, target: str, roc_date: str) -> bool:
        from duty_rehearsal import is_active_checkout_column

        day = self._duty_sheet_for_date(roc_date)
        rows = day.get("rows")
        if isinstance(rows, list) and rows:
            for row in rows:
                columns = row.get("columns") if isinstance(row, Mapping) else None
                if isinstance(columns, Mapping) and any(
                    target in values for name, values in columns.items()
                    if is_active_checkout_column(name) and isinstance(values, list)
                ):
                    return True
            return False
        summary = day.get("summary")
        on_duty = summary.get("在勤") if isinstance(summary, Mapping) else None
        return isinstance(on_duty, list) and target in on_duty

    def _queued_rest_checkout_end_at(self, action: Mapping[str, Any], source_date: str) -> datetime | None:
        if not self._is_rest_checkout(action):
            return None
        try:
            parse_roc_date(source_date)
            start_at = action_datetime(action, source_date)
        except (TypeError, ValueError):
            return None
        saved_end = self._parse_actual_handoff_time(action.get("rest_checkout_end_at"))
        if saved_end is not None and saved_end > start_at:
            return saved_end

        # Older queue records have no end time. Read the actual dated rest block from the loaded schedule.
        from duty_rehearsal import slot_end, slot_start

        target = str(action.get("target") or "")
        if not target:
            return None
        at = start_at
        while True:
            rows = self._duty_sheet_for_date(business_roc_date(at)).get("rows")
            if not isinstance(rows, list):
                return None
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                slot = str(row.get("slot") or "")
                start, end = slot_start(slot), slot_end(slot)
                if start is None or end is None or not start <= at.hour < end:
                    continue
                columns = row.get("columns", {})
                rest = columns.get("休息", []) if isinstance(columns, Mapping) else None
                if not isinstance(rest, list):
                    return None
                if target not in rest:
                    return at if at > start_at else None
                boundary = min(end, 8) if at.hour < 8 else end
                at = at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=boundary - at.hour)
                break
            else:
                return None

    def _queue_submission_requests(
        self,
        user_id: str,
        password: str,
        record: Mapping[str, Any],
        *,
        trigger_type: str,
        submit_at: datetime,
    ) -> list[DutySubmissionRequest]:
        queue_id = str(record.get("queue_id") or "")
        requests: list[DutySubmissionRequest] = []
        if record.get("record_type") == "handoff_group":
            record = self._unreturned_return_queue.begin_handoff_attempt(queue_id, submit_at) or record
        attempted_at = self._parse_actual_handoff_time(record.get("handoff_attempt_at"))
        source_date = str(record.get("source_target_date") or "")
        for original_action in self._unreturned_return_queue.incomplete_actions(record):
            handoff_at = self._parse_actual_handoff_time(original_action.get("_bridge_handoff_at"))
            write_at = handoff_at or attempted_at or submit_at
            action = self._stamped_submission_action(original_action, write_at)
            if action is None:
                continue
            if self._is_rest_checkout(original_action) and source_date:
                cutoff = action_datetime(original_action, source_date).replace(hour=8, minute=0)
                rest_end = self._queued_rest_checkout_end_at(original_action, source_date)
                if (rest_end is not None and rest_end != cutoff) or self._scheduled_on_duty(
                    str(original_action.get("target") or ""), business_roc_date(cutoff),
                ):
                    self.handle_external_return_queue_failure(
                        queue_id, original_action, "班表已不符合休息後退勤，請依排定時間登打。",
                        trigger_type=trigger_type, error_code="unreturned_evidence_invalid",
                    )
                    continue
                if rest_end is not None and write_at >= rest_end:
                    action["fields"]["領用事由及地點"] = "退勤"
            schedule_data = dict(record.get("schedule_context", {}))
            schedule_data["target_date"] = action["submit_target_date"]
            schedule_data["actions"] = [action]
            schedule_data["_unreturned_return_queue_id"] = queue_id
            schedule_data["_unreturned_return_component_key"] = action_completion_key(original_action)
            schedule_data["_unreturned_return_query_start_at"] = self._unreturned_query_start_at(record)
            schedule_data["_unreturned_return_known_departures"] = self._unreturned_known_departures(record, action)
            requests.append(
                self._submission_request(
                    user_id,
                    password,
                    0,
                    schedule_data,
                    trigger_type=trigger_type,
                    action_key=action_completion_key(original_action),
                )
            )
        return requests

    @staticmethod
    def _unreturned_query_start_at(record: Mapping[str, Any]) -> str:
        departures = record.get("known_departures", {})
        candidates = [str(record.get("unreturned_entry_at") or "").strip()]
        if isinstance(departures, Mapping):
            candidates.extend(str(value or "").strip() for value in departures.values())
        valid_dates: list[datetime] = []
        for value in candidates:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                continue
            if parsed.tzinfo is None:
                valid_dates.append(parsed)
        if valid_dates:
            return min(valid_dates).isoformat(timespec="seconds")
        source_target_date = str(record.get("source_target_date") or "").strip()
        if len(source_target_date) != 7 or not source_target_date.isdigit():
            return ""
        try:
            source_at = datetime(
                int(source_target_date[:3]) + 1911,
                int(source_target_date[3:5]),
                int(source_target_date[5:7]),
            )
        except ValueError:
            return ""
        return source_at.isoformat(timespec="seconds")

    @staticmethod
    def _unreturned_known_departures(record: Mapping[str, Any], action: Mapping[str, Any]) -> dict[str, str] | None:
        target = str(action.get("target") or "").strip()
        departures = record.get("known_departures", {})
        if "known_departures" in record:
            if not isinstance(departures, Mapping):
                return None
            if target not in departures:
                return {}
            entry_at = departures[target]
            return {target: entry_at} if isinstance(entry_at, str) and entry_at.strip() else None
        if record.get("bridge_history"):
            return {}
        saved_entry_at = str(record.get("unreturned_entry_at") or "").strip()
        if not saved_entry_at:
            return {}
        actions = UnreturnedReturnQueue.record_actions(record)
        if record.get("record_type") == "handoff_group":
            actions = DutyController._handoff_incoming_actions(actions)
        targets = {str(item.get("target") or "").strip() for item in actions}
        return {target: saved_entry_at} if target and targets == {target} else {}

    def handoff_group_submission_requests(
        self,
        user_id: str,
        password: str,
        preflight_request: DutySubmissionRequest,
        *,
        submit_at: datetime | None = None,
    ) -> list[DutySubmissionRequest]:
        if not self.request_matches_current_session(preflight_request):
            return []
        group_id = str(preflight_request.schedule_data.get("_handoff_preflight_group_id") or "")
        state = self._handoff_preflight_groups.get(group_id)
        if state is None or state.get("paused"):
            return []
        current = submit_at or datetime.now()
        queue_id = str(state.get("queue_id") or "")
        if queue_id:
            record = self._unreturned_return_queue.get(queue_id)
            if record is None:
                return []
            return self._queue_submission_requests(
                user_id,
                password,
                record,
                trigger_type=preflight_request.trigger_type,
                submit_at=current,
            )

        actions = [dict(action) for action in self._actions]
        group_indices = self._handoff_state_indices(state)
        if not group_indices:
            return []
        for index in group_indices:
            if not 0 <= index < len(actions) or str(actions[index].get("actor", "") or "") != self._actor_no:
                return []
            action_at = action_datetime(
                actions[index],
                self._target_date_text,
                fallback_date=current.date(),
            )
            if action_at > current or (
                preflight_request.trigger_type == "due"
                and current > action_at + AUTO_DUE_CATCH_UP_WINDOW
            ):
                return []
        schedule_data = dict(self._schedule_data)
        schedule_data["actions"] = actions
        return [
            self._submission_request(
                user_id,
                password,
                index,
                schedule_data,
                trigger_type=preflight_request.trigger_type,
            )
            for index in group_indices
        ]

    def handle_handoff_preflight_ready(self, request: DutySubmissionRequest) -> bool:
        if not self.request_matches_current_session(request):
            return False
        group_id = str(request.schedule_data.get("_handoff_preflight_group_id") or "")
        state = self._handoff_preflight_groups.get(group_id)
        if state is None:
            return False
        component_key = str(request.schedule_data.get("_handoff_preflight_component_key") or "")
        pending_keys = set(state.get("pending_keys", set()))
        if component_key not in pending_keys:
            return False
        queue_id = str(state.get("queue_id") or "")
        if queue_id and request.trigger_type in ("due", "recovery"):
            action = request.schedule_data["actions"][request.action_index]
            self._unreturned_return_queue.forget_departure(queue_id, str(action.get("target") or ""))
        if state.get("paused"):
            pending_keys.discard(component_key)
            state["pending_keys"] = pending_keys
            return False
        source_index = self._unique_action_indices_by_key().get(component_key)
        if source_index is not None:
            self._submitting_indices.discard(source_index)
        pending_keys.discard(component_key)
        state["pending_keys"] = pending_keys
        if not pending_keys:
            bridge = state.get("bridge", {})
            queue_id = str(state.get("queue_id") or "")
            if bridge and queue_id:
                record = self._unreturned_return_queue.bridge_handoff_group(
                    queue_id,
                    state.get("actions", []),
                    self._schedule_data,
                    bridge_at=bridge.get("bridge_at", datetime.now()),
                    skipped_actor_nos=bridge.get("skipped_actor_nos", ()),
                    incoming_actor_nos=bridge.get("incoming_actor_nos", ()),
                    skipped_action_keys=bridge.get("skipped_action_keys", ()),
                )
                if record is None:
                    self._handoff_preflight_groups.pop(group_id, None)
                    self._unreturned_return_queue.defer(queue_id, self._actor_no)
                    self._schedule_status = "跨班交接資料已變更，將重新確認。"
                    self._refresh_queue_action_indices()
                    self._refresh_projection()
                    return False
                self._refresh_queue_action_indices()
        self._refresh_projection()
        return not pending_keys

    def finish_handoff_preflight_group(self, request: DutySubmissionRequest) -> None:
        if not self.request_matches_current_session(request):
            return
        group_id = str(request.schedule_data.get("_handoff_preflight_group_id") or "")
        if self._handoff_preflight_groups.pop(group_id, None) is not None:
            self._refresh_due_tasks(force_emit=True)

    def handle_handoff_preflight_paused(
        self,
        request: DutySubmissionRequest,
        comparison: Mapping[str, Any] | None = None,
    ) -> None:
        if not self.request_matches_current_session(request):
            return
        group_id = str(request.schedule_data.get("_handoff_preflight_group_id") or "")
        state = self._handoff_preflight_groups.get(group_id)
        if state is None:
            return
        component_key = str(request.schedule_data.get("_handoff_preflight_component_key") or "")
        source_index = self._unique_action_indices_by_key().get(component_key)
        if source_index is not None:
            self._submitting_indices.discard(source_index)
        state["paused"] = True
        queue_id = str(state.get("queue_id") or "")
        unreturned_entry_at = (
            str(comparison.get("unreturned_entry_at") or "").strip()
            if isinstance(comparison, Mapping)
            else ""
        )
        action = request.schedule_data["actions"][request.action_index]
        blocked_actor_no = str(action.get("target") or "").strip()
        incident_kind = str(comparison.get("incident_kind") or "") if isinstance(comparison, Mapping) else ""
        if queue_id:
            self._unreturned_return_queue.remember_departure(queue_id, blocked_actor_no, unreturned_entry_at, incident_kind)
            record = self._unreturned_return_queue.defer(queue_id, self._actor_no)
        else:
            record, created = self._unreturned_return_queue.pause_group(
                state.get("actions", []),
                self._schedule_data,
                owner_actor_no=self._actor_no,
                unreturned_entry_at=unreturned_entry_at,
                unreturned_actor_no=blocked_actor_no,
                incident_kind=incident_kind,
            )
            queue_id = str(record.get("queue_id") or "")
            if created:
                self._publish_unreturned_return_event("pending", record, trigger_type="due")
        if record is not None:
            handoff_indices = set(self._handoff_state_indices(state))
            for index in self._queue_action_indices(queue_id) | handoff_indices:
                self._comparisons[index] = {
                    "compare": "未返隊，暫停登打",
                    "group": "paused",
                    "matched": [],
                }
            self._schedule_auto_logout_for_handoff_indices(handoff_indices)
            self._pause_auto_logout_for_handoff_queue(queue_id, handoff_indices)
        self._refresh_queue_action_indices()
        self._refresh_projection()
        self._refresh_due_tasks(force_emit=True)

    def handle_handoff_preflight_failure(
        self,
        request: DutySubmissionRequest,
        message: str,
        error_code: str,
    ) -> None:
        if not self.request_matches_current_session(request):
            return
        group_id = str(request.schedule_data.get("_handoff_preflight_group_id") or "")
        state = self._handoff_preflight_groups.pop(group_id, None)
        if state is None:
            return
        queue_id = str(state.get("queue_id") or "")
        if queue_id:
            component_key = str(request.schedule_data.get("_handoff_preflight_component_key") or "")
            action = next((item for item in state.get("actions", [])
                           if action_completion_key(item) == component_key), None)
            self.handle_external_return_queue_failure(queue_id, action, message, component_key, error_code=error_code)
            return
        for index in self._handoff_state_indices(state):
            self._submitting_indices.discard(index)
            if error_code in AUTOMATIC_RETRY_REVIEW_CODES:
                self._blocked_indices.add(index)
                self._retry_after.pop(index, None)
                self._comparisons[index] = {"compare": "人工確認", "group": "review", "matched": []}
            else:
                self._retry_after[index] = datetime.now() + timedelta(minutes=1)
        self._schedule_status = message
        self._refresh_projection()
        if error_code == "invalid_credentials":
            self.disable_auto_execution()
        self._refresh_due_tasks(force_emit=True)
        if error_code in {"login_failed", "invalid_credentials", "session_expired"}:
            login_failure_message = (
                f"交接預檢登入失敗，尚未執行正式交接：{message}"
            )
            self.errorOccurred.emit(login_failure_message)
            if error_code == "invalid_credentials":
                self.credentialsRejected.emit(login_failure_message)
            elif error_code == "session_expired":
                self.disable_auto_execution()
                self.sessionExpired.emit(login_failure_message)
            else:
                self.reloginRequired.emit(login_failure_message)

    def _handoff_preflight_blocked_indices(self) -> set[int]:
        return {
            index
            for state in self._handoff_preflight_groups.values()
            for index in self._handoff_state_indices(state)
        }

    def _queue_action_indices(self, queue_id: str) -> set[int]:
        return {
            index
            for index, current_queue_id in self._external_return_queue_ids_by_action_index.items()
            if current_queue_id == queue_id
        }

    def _queue_component_action_index(
        self,
        queue_id: str,
        action: Mapping[str, Any] | None,
        completion_key: str = "",
        record: Mapping[str, Any] | None = None,
    ) -> int | None:
        if not action:
            return None
        component_key = str(completion_key or action_completion_key(action))
        stored_record = record or {}
        source_date = str(stored_record.get("source_target_date") or "")
        queue_key = next((
            self._queue_action_key(item, source_date)
            for item in self._unreturned_return_queue.record_actions(stored_record)
            if action_completion_key(item) == component_key
        ), None)
        for index in self._queue_action_indices(queue_id):
            current_action = self._actions[index]
            if action_completion_key(current_action) == component_key or (
                self._queue_action_key(current_action, self._target_date_text) == queue_key
            ):
                return index
        return None

    @staticmethod
    def _is_checkout(action: Mapping[str, Any]) -> bool:
        fields = action.get("fields", {})
        return (
            action.get("kind") == "entry_log"
            and isinstance(fields, Mapping)
            and fields.get("出或入") == "出"
            and fields.get("領用事由及地點") in ("退勤", "休息後退勤")
        )

    def _is_rest_checkout(self, action: Mapping[str, Any]) -> bool:
        return self._is_checkout(action) and action["fields"]["領用事由及地點"] == "休息後退勤"

    def _queue_action_key(self, action: Mapping[str, Any], source_date: str) -> QueueActionKey:
        # The same checkout can be generated by both sheets with different completion keys.
        if self._is_checkout(action):
            return (
                action_datetime(action, source_date or self._target_date_text),
                str(action.get("target") or ""),
                str(action["fields"]["領用事由及地點"]),
            )
        return (action_completion_key(action),)

    def _append_active_queue_actions(self) -> None:
        existing_keys = {self._queue_action_key(action, self._target_date_text) for action in self._actions}
        for record in self._unreturned_return_queue.active_records():
            source_target_date = str(record.get("source_target_date") or "")
            if source_target_date and source_target_date > self._target_date_text:
                continue
            for action in self._unreturned_return_queue.record_actions(record):
                queue_key = self._queue_action_key(action, source_target_date)
                if queue_key in existing_keys:
                    continue
                if self._is_checkout(action) and source_target_date != self._target_date_text:
                    try:
                        offset = (parse_roc_date(source_target_date) - parse_roc_date(self._target_date_text)).days
                    except ValueError:
                        offset = 0
                    action["date_offset"] = int(action.get("date_offset", 0) or 0) + offset
                self._actions.append(action)
                existing_keys.add(queue_key)
        self._schedule_data["actions"] = self._actions

    def _refresh_queue_action_indices(self) -> None:
        queue_ids_by_key: dict[QueueActionKey, str] = {}
        completed_statuses: dict[QueueActionKey, str] = {}
        pending_statuses: dict[QueueActionKey, str] = {}
        for record in self._unreturned_return_queue.active_records():
            source_target_date = str(record.get("source_target_date") or "")
            record_pending = record.get("pending_statuses", {})
            record_completed = record.get("completed_statuses", {})
            for action in self._unreturned_return_queue.record_actions(record):
                completion_key = action_completion_key(action)
                queue_key = self._queue_action_key(action, source_target_date)
                if completion_key in record_completed:
                    completed_statuses[queue_key] = str(record_completed[completion_key])
                else:
                    queue_ids_by_key[queue_key] = str(record.get("queue_id") or "")
                    pending_statuses[queue_key] = str(record_pending.get(completion_key, ""))
        action_keys = [self._queue_action_key(action, self._target_date_text) for action in self._actions]
        self._external_return_queue_ids_by_action_index = {
            index: queue_ids_by_key[key] for index, key in enumerate(action_keys) if key in queue_ids_by_key
        }
        for index in self._external_return_queue_ids_by_action_index:
            pending_status = pending_statuses.get(action_keys[index], "")
            self._comparisons[index] = {
                "compare": "登打待確認" if pending_status == "review_required" else "未返隊，暫停登打",
                "group": "paused",
                "matched": [],
                "recovery_status": pending_status,
            }
        for index, key in enumerate(action_keys):
            status = completed_statuses.get(key)
            if not status:
                continue
            self._executed_indices.add(index)
            self._comparisons[index] = {
                "compare": "已登打" if status == "submitted" else "已存在",
                "group": "done",
                "matched": [],
            }
        for index, action in enumerate(self._actions):
            if not (
                is_external_or_rest_departure(action)
                and action_return_pair_key(action)
                in (
                    self._manual_departure_pair_keys
                    | self._background_manual_departure_pair_keys
                )
            ):
                continue
            self._executed_indices.add(index)
            completed_comparison = dict(self._comparisons.get(index, {}))
            completed_comparison.update(
                {
                    "compare": "已登打",
                    "group": "done",
                    "submission_trigger": "manual",
                }
            )
            completed_comparison.setdefault("matched", [])
            self._comparisons[index] = completed_comparison
        for index, action in enumerate(self._actions):
            if action_return_pair_key(action) not in self._completed_return_pair_keys:
                continue
            self._executed_indices.add(index)
            completed_comparison = dict(self._comparisons.get(index, {}))
            completed_comparison.update({"compare": "已登打", "group": "done"})
            if is_external_or_rest_departure(action):
                completed_comparison["submission_trigger"] = "manual"
            completed_comparison.setdefault("matched", [])
            self._comparisons[index] = completed_comparison
        unique_indices = self._unique_action_indices_by_key()
        for record in self._unreturned_return_queue.bridge_history_records():
            for action in self._unreturned_return_queue.record_actions(record):
                index = unique_indices.get(action_completion_key(action))
                if index is None:
                    continue
                self._executed_indices.add(index)
                self._comparisons[index] = {
                    "compare": "已由跨班接續登打",
                    "group": "done",
                    "matched": [],
                }
            for bridge in record.get("bridge_history", []):
                if not isinstance(bridge, Mapping):
                    continue
                for completion_key in bridge.get("skipped_action_keys", []):
                    index = unique_indices.get(str(completion_key or ""))
                    if index is None:
                        continue
                    self._blocked_indices.add(index)
                    self._comparisons[index] = {
                        "compare": "跨班接續已略過未返隊人員",
                        "group": "skipped",
                        "matched": [],
                    }

        for record in self._unreturned_return_queue.cancelled_records():
            source_target_date = str(record.get("source_target_date") or "")
            keys = {
                self._queue_action_key(action, source_target_date)
                for action in self._unreturned_return_queue.incomplete_actions(record)
                if source_target_date == self._target_date_text or self._is_checkout(action)
            }
            for index, key in enumerate(action_keys):
                if key in keys:
                    self._blocked_indices.add(index)
                    self._selected_indices.discard(index)
                    self._comparisons[index] = {"compare": "已人工取消，停止重查與補登", "group": "review", "matched": [], "cancelled": True}

    def _mark_expired_unreturned_return(self, record: Mapping[str, Any]) -> None:
        source_target_date = str(record.get("source_target_date") or "")
        expired_keys = {
            self._queue_action_key(action, source_target_date)
            for action in self._unreturned_return_queue.record_actions(record)
        }
        for index, action in enumerate(self._actions):
            if self._queue_action_key(action, self._target_date_text) not in expired_keys:
                continue
            self._blocked_indices.add(index)
            self._comparisons[index] = {
                "compare": "未返隊暫停已逾 18 小時，請人工確認",
                "group": "review",
                "matched": [],
            }

    def _publish_unreturned_return_event(
        self,
        status: str,
        record: Mapping[str, Any],
        *,
        trigger_type: str,
    ) -> None:
        self.unreturnedReturnEvent.emit(
            {
                "status": status,
                "trigger_type": trigger_type,
                "record": dict(record),
            }
        )

    def _schedule_auto_logout_if_needed(self, action_index: int) -> None:
        action = self._actions[action_index]
        fields = action.get("fields", {})
        if not (
            action.get("kind") == "entry_log"
            and action.get("source") == "值班交接"
            and isinstance(fields, Mapping)
            and fields.get("出或入", "") == "值退"
        ):
            return
        handoff_at = action_datetime(action, self._target_date_text)
        if self._login_started_at is None or handoff_at < self._login_started_at:
            return
        self._auto_logout_actor_no = self._actor_no
        self._auto_logout_handoff_at = handoff_at
        self._auto_logout_successor_actor_no = self._successor_actor_no_for_auto_logout(
            handoff_at
        )
        self._last_auto_logout_successor_actor_no = ""
        self._auto_logout_deadline = handoff_at + timedelta(minutes=10)
        delay_ms = max(0, int((self._auto_logout_deadline - datetime.now()).total_seconds() * 1000))
        self._auto_logout_timer.start(delay_ms)

    def _schedule_auto_logout_for_handoff_indices(self, indices: set[int]) -> None:
        for index in indices:
            if not 0 <= index < len(self._actions):
                continue
            self._schedule_auto_logout_if_needed(index)

    def _pause_auto_logout_for_handoff_queue(
        self,
        queue_id: str,
        handoff_indices: set[int],
    ) -> None:
        if not queue_id or not self._auto_logout_actor_no:
            return
        if not any(
            0 <= index < len(self._actions)
            and str(self._actions[index].get("actor", "") or "")
            == self._auto_logout_actor_no
            for index in handoff_indices
        ):
            return
        self._auto_logout_pending_handoff_queue_id = queue_id
        self._auto_logout_handoff_completed = False
        self._auto_logout_deadline = None
        self._auto_logout_timer.stop()

    def _resume_auto_logout_after_handoff_resolution(
        self,
        record: Mapping[str, Any],
    ) -> None:
        queue_id = str(record.get("queue_id") or "")
        if queue_id != self._auto_logout_pending_handoff_queue_id:
            return
        if self._actor_no != self._auto_logout_actor_no:
            self._cancel_auto_logout()
            return
        self._auto_logout_pending_handoff_queue_id = ""
        self._auto_logout_handoff_completed = True
        self._auto_logout_deadline = datetime.now() + timedelta(minutes=10)
        self._auto_logout_timer.start(10 * 60 * 1000)
        self._schedule_status = "未返隊交接已完成，10 分鐘後自動登出"
        self.scheduleChanged.emit()

    @Slot()
    def _check_auto_logout(self) -> None:
        if not self._auto_logout_actor_no or self._auto_logout_handoff_at is None:
            return
        if self._actor_no != self._auto_logout_actor_no:
            self._cancel_auto_logout()
            return
        if self._auto_logout_pending_handoff_queue_id:
            self._auto_logout_timer.stop()
            self._auto_logout_deadline = None
            self._schedule_status = "未返隊交接尚未完成，暫停自動登出"
            self.scheduleChanged.emit()
            return
        if self._auto_logout_handoff_completed:
            if self._submitting_indices:
                self._auto_logout_deadline = datetime.now() + timedelta(minutes=10)
                self._auto_logout_timer.start(10 * 60 * 1000)
                self._schedule_status = "交接登打仍在進行，10 分鐘後再檢查自動登出"
                self.scheduleChanged.emit()
                return
            actor_no = self._auto_logout_actor_no
            self._emit_auto_logout_request(actor_no)
            return
        group = [
            index
            for index, action in enumerate(self._actions)
            if action.get("kind") in ("entry_log", "work_log")
            and is_auto_duty_action(action)
            and str(action.get("actor", "") or "") == self._auto_logout_actor_no
            and action_datetime(action, self._target_date_text) == self._auto_logout_handoff_at
        ]
        incomplete = [
            index
            for index in group
            if (
                index not in self._executed_indices
                and self._comparisons.get(index, {}).get("group") != "done"
                and not self._is_paused_handoff_group_index(index)
            )
        ]
        if self._submitting_indices or not group or incomplete:
            self._auto_logout_deadline = datetime.now() + timedelta(minutes=10)
            self._auto_logout_timer.start(10 * 60 * 1000)
            self._schedule_status = f"交接仍有 {len(incomplete)} 筆未完成，10 分鐘後再檢查自動登出"
            self.scheduleChanged.emit()
            return
        actor_no = self._auto_logout_actor_no
        self._emit_auto_logout_request(actor_no)

    def _auto_logout_handoff_is_complete(self) -> bool:
        group = [
            index
            for index, action in enumerate(self._actions)
            if action.get("kind") in ("entry_log", "work_log")
            and is_auto_duty_action(action)
            and str(action.get("actor", "") or "") == self._auto_logout_actor_no
            and action_datetime(action, self._target_date_text) == self._auto_logout_handoff_at
        ]
        return bool(group) and all(
            index in self._executed_indices
            or self._comparisons.get(index, {}).get("group") == "done"
            for index in group
        )

    def _is_paused_handoff_group_index(self, index: int) -> bool:
        queue_id = self._external_return_queue_ids_by_action_index.get(index, "")
        record = self._unreturned_return_queue.get(queue_id)
        return bool(record is not None and record.get("record_type") == "handoff_group")

    def _successor_actor_no_for_auto_logout(self, handoff_at: datetime) -> str:
        actor_no = str(self._auto_logout_actor_no or "").strip()
        if not actor_no:
            return ""
        successor_actor_nos = {
            str(action.get("target", "") or "").strip()
            for action in self._actions
            if (
                action.get("kind") == "entry_log"
                and action.get("source") == "值班交接"
                and str(action.get("actor", "") or "").strip() == actor_no
                and action_datetime(action, self._target_date_text) == handoff_at
                and isinstance(action.get("fields", {}), Mapping)
                and action.get("fields", {}).get("出或入") == "值班"
                and str(action.get("target", "") or "").strip()
                and str(action.get("target", "") or "").strip() != actor_no
            )
        }
        return next(iter(successor_actor_nos)) if len(successor_actor_nos) == 1 else ""

    def _emit_auto_logout_request(self, actor_no: str) -> None:
        successor_actor_no = self._auto_logout_successor_actor_no
        self._cancel_auto_logout(preserve_successor=True)
        self._last_auto_logout_successor_actor_no = successor_actor_no
        self.autoLogoutRequested.emit(actor_no)

    def take_auto_logout_successor_actor_no(self) -> str:
        successor_actor_no = self._last_auto_logout_successor_actor_no
        self._last_auto_logout_successor_actor_no = ""
        return successor_actor_no

    def _cancel_auto_logout(self, *, preserve_successor: bool = False) -> None:
        self._auto_logout_timer.stop()
        self._auto_logout_actor_no = ""
        self._auto_logout_handoff_at = None
        self._auto_logout_successor_actor_no = ""
        self._auto_logout_deadline = None
        self._auto_logout_pending_handoff_queue_id = ""
        self._auto_logout_handoff_completed = False
        if not preserve_successor:
            self._last_auto_logout_successor_actor_no = ""

    @Slot(int, object)
    def _schedule_loaded(self, request_id: int, snapshot: ScheduleSnapshot) -> None:
        if request_id != self._active_schedule_request:
            return
        worker_pair = self._schedule_workers.get(request_id)
        is_preview = bool(worker_pair and worker_pair[1].preview_path is not None)
        self._preview_loaded = is_preview
        if not snapshot.found:
            self.replace_schedule_data(
                {"target_date": snapshot.target_roc_date, "actions": []}
            )
            self._schedule_status = f"{snapshot.target_roc_date} 尚無排程資料"
        else:
            self.replace_schedule_data(
                snapshot.data,
                comparisons=snapshot.comparisons,
                comparison_data=snapshot.comparison_data,
            )
            if not is_preview:
                self.cachedScheduleLoaded.emit(dict(snapshot.data))
            self._schedule_status = (
                f"已載入預演檔 {snapshot.path.name}"
                if is_preview
                else f"已載入 {snapshot.path.name}"
            )
        self.scheduleChanged.emit()

    @Slot(int, str)
    def _schedule_failed(self, request_id: int, message: str) -> None:
        if request_id != self._active_schedule_request:
            return
        self._schedule_status = message
        self.scheduleChanged.emit()
        self.errorOccurred.emit(message)

    @Slot(int)
    def _schedule_worker_finished(self, request_id: int) -> None:
        worker_pair = self._schedule_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_owned_thread_finished("schedule", request_id)
            return
        self._schedule_thread_finished(request_id)
        thread.deleteLater()

    def _schedule_thread_finished(self, request_id: int) -> None:
        worker_pair = self._schedule_workers.pop(request_id, None)
        if worker_pair is None:
            return
        self.scheduleChanged.emit()

    @Slot(int, str)
    def _capture_progress(self, request_id: int, message: str) -> None:
        if (
            request_id == self._active_capture_request
            and self._capture_context_is_current(self._capture_contexts, request_id)
        ):
            self._schedule_status = message
            self.scheduleChanged.emit()

    @Slot(int, str, object)
    def _capture_schedule_ready(self, request_id: int, actor_no: str, snapshot: ScheduleSnapshot) -> None:
        if (
            request_id != self._active_capture_request
            or not self._capture_context_is_current(self._capture_contexts, request_id)
        ):
            return
        self._capture_schedule_ready_ids.add(request_id)
        self._active_schedule_request = 0
        self._preview_loaded = False
        self.replace_schedule_data(
            snapshot.data,
            comparisons=snapshot.comparisons,
            comparison_data=snapshot.comparison_data,
        )
        captured_data = dict(snapshot.data)
        if snapshot.authenticated_actor_no:
            captured_data["_authenticated_actor"] = {
                "actor_no": snapshot.authenticated_actor_no,
                "actor_name": snapshot.authenticated_actor_name,
            }
        if self._capture_publish_events.get(request_id, True):
            self.liveScheduleCaptured.emit(captured_data)
            self.liveSnapshotCaptured.emit(snapshot)
        self._schedule_status = f"即時勤務資料已更新：{snapshot.path.name}；正在背景比對已登打資料…"
        if (
            self._capture_auto_execution.get(request_id, True)
            and snapshot.target_roc_date == business_roc_date()
            and self._actor_no
        ):
            self.enable_auto_execution()
        else:
            self.disable_auto_execution()
            self.scheduleChanged.emit()

    @Slot(int, str, object)
    def _capture_succeeded(self, request_id: int, actor_no: str, snapshot: ScheduleSnapshot) -> None:
        if (
            request_id != self._active_capture_request
            or not self._capture_context_is_current(self._capture_contexts, request_id)
        ):
            return
        self.comparisonWarningCleared.emit()
        schedule_was_ready = request_id in self._capture_schedule_ready_ids
        self._active_schedule_request = 0
        self._preview_loaded = False
        self.replace_schedule_data(
            snapshot.data,
            comparisons=snapshot.comparisons,
            comparison_data=snapshot.comparison_data,
        )
        self._notice_live_comparisons = True
        self._notice_comparison_session_generation = self._session_generation
        self.notice_responsibility(datetime.now())
        publish_events = self._capture_publish_events.get(request_id, True)
        if not schedule_was_ready and publish_events:
            captured_data = dict(snapshot.data)
            if snapshot.authenticated_actor_no:
                captured_data["_authenticated_actor"] = {
                    "actor_no": snapshot.authenticated_actor_no,
                    "actor_name": snapshot.authenticated_actor_name,
                }
            self.liveScheduleCaptured.emit(captured_data)
            self.liveSnapshotCaptured.emit(snapshot)
        elif schedule_was_ready and publish_events:
            self.liveSnapshotCaptured.emit(
                ScheduleSnapshot(
                    snapshot.path,
                    snapshot.data,
                    snapshot.target_roc_date,
                    snapshot.comparisons,
                    comparison_data=snapshot.comparison_data,
                    authenticated_actor_no=snapshot.authenticated_actor_no,
                    authenticated_actor_name=snapshot.authenticated_actor_name,
                )
            )
        self._schedule_status = f"即時勤務資料已更新：{snapshot.path.name}"
        if (
            self._capture_auto_execution.get(request_id, True)
            and snapshot.target_roc_date == business_roc_date()
            and self._actor_no
        ):
            self.enable_auto_execution()
        else:
            self.disable_auto_execution()
            self.scheduleChanged.emit()

    @Slot(int, str)
    def _comparison_capture_progress(self, request_id: int, message: str) -> None:
        if not self._capture_context_is_current(self._comparison_contexts, request_id):
            return
        self._schedule_status = message
        self.scheduleChanged.emit()

    @Slot(int, str, object)
    def _comparisons_ready(self, request_id: int, _actor_no: str, comparison_data: object) -> None:
        target = self._comparison_targets.get(request_id, "")
        if (
            not self._capture_context_is_current(self._comparison_contexts, request_id)
            or target != self._target_date_text
        ):
            return
        self.comparisonWarningCleared.emit()
        payload = comparison_data if isinstance(comparison_data, Mapping) else {}
        comparisons = build_schedule_comparisons(self._schedule_data, self._actions, payload)
        comparisons.update(
            {
                index: dict(self._comparisons[index])
                for index in self._executed_indices
                if index in self._comparisons and index < len(self._actions)
            }
        )
        self._comparisons = comparisons
        self._notice_official_comparison_data = dict(payload)
        self._notice_live_comparisons = True
        self._notice_comparison_session_generation = self._session_generation
        self.notice_responsibility(datetime.now())
        self._schedule_status = "已更新已登打比對資料。"
        self._refresh_projection()

    @Slot(int, str, str, str)
    def _comparisons_failed(
        self,
        request_id: int,
        _actor_no: str,
        message: str,
        error_code: str,
    ) -> None:
        if not self._capture_context_is_current(self._comparison_contexts, request_id):
            return
        self._notice_live_comparisons = False
        self._schedule_status = message
        self.scheduleChanged.emit()
        if error_code in {"invalid_credentials", "comparison_invalid_credentials"}:
            self.disable_auto_execution()
            self.errorOccurred.emit(message)
            self.credentialsRejected.emit(message)
        elif error_code in {"session_expired", "comparison_session_expired"}:
            self.disable_auto_execution()
            self.errorOccurred.emit(message)
            self.sessionExpired.emit(message)
        elif error_code in {"login_failed", "comparison_login_failed"}:
            self.errorOccurred.emit(message)
            self.reloginRequired.emit(message)
        else:
            self.comparisonWarningOccurred.emit(message)

    @Slot(int)
    def _comparison_worker_finished(self, request_id: int) -> None:
        worker_pair = self._comparison_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_owned_thread_finished("comparison", request_id)
            return
        self._comparison_thread_finished(request_id)
        thread.deleteLater()

    def _comparison_thread_finished(self, request_id: int) -> None:
        worker_pair = self._comparison_workers.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        self._comparison_targets.pop(request_id, None)
        self._comparison_contexts.pop(request_id, None)
        lane_owner = self._comparison_lane_owners.pop(request_id, "")
        self.release_capture_lane(lane_owner)
        self.scheduleChanged.emit()

    @Slot(int, str, str, str)
    def _capture_failed(
        self,
        request_id: int,
        actor_no: str,
        message: str,
        error_code: str,
    ) -> None:
        if (
            request_id != self._active_capture_request
            or not self._capture_context_is_current(self._capture_contexts, request_id)
        ):
            return
        comparison_failure = (
            request_id in self._capture_schedule_ready_ids
            and error_code.startswith("comparison_")
        )
        self._notice_live_comparisons = False
        if not comparison_failure:
            self.disable_auto_execution()
        self._schedule_status = message
        self.scheduleChanged.emit()
        credentials_rejected = error_code in {"invalid_credentials", "comparison_invalid_credentials"}
        session_expired = error_code in {"session_expired", "comparison_session_expired"}
        is_login_failure = error_code in {"login_failed", "comparison_login_failed"} or credentials_rejected or session_expired
        if comparison_failure and not is_login_failure:
            self.comparisonWarningOccurred.emit(message)
        else:
            self.errorOccurred.emit(message)
        if self._capture_publish_events.get(request_id, True):
            self.liveCaptureFailed.emit(message, error_code)
        if is_login_failure:
            if credentials_rejected:
                self.credentialsRejected.emit(message)
            elif session_expired:
                self.disable_auto_execution()
                self.sessionExpired.emit(message)
            else:
                self.reloginRequired.emit(message)
            return
        if comparison_failure:
            return
        if self._capture_targets.get(request_id) == business_roc_date():
            self.load_current_schedule()

    @Slot(int)
    def _capture_worker_finished(self, request_id: int) -> None:
        worker_pair = self._capture_workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        thread.quit()
        if not thread.wait(5_000):
            self._poll_owned_thread_finished("capture", request_id)
            return
        self._capture_thread_finished(request_id)
        thread.deleteLater()

    def _poll_owned_thread_finished(self, cleanup_kind: str, request_id: int) -> None:
        workers = {
            "schedule": self._schedule_workers,
            "capture": self._capture_workers,
            "comparison": self._comparison_workers,
        }.get(cleanup_kind)
        if workers is None:
            return
        worker_pair = workers.get(request_id)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        if not thread.isFinished():
            QTimer.singleShot(
                50,
                lambda: self._poll_owned_thread_finished(cleanup_kind, request_id),
            )
            return
        if cleanup_kind == "schedule":
            self._schedule_thread_finished(request_id)
        elif cleanup_kind == "capture":
            self._capture_thread_finished(request_id)
        else:
            self._comparison_thread_finished(request_id)
        thread.deleteLater()

    def _capture_thread_finished(self, request_id: int) -> None:
        worker_pair = self._capture_workers.pop(request_id, None)
        if worker_pair is None:
            return
        thread, _worker = worker_pair
        self._capture_targets.pop(request_id, None)
        self._capture_contexts.pop(request_id, None)
        lane_owner = self._capture_lane_owners.pop(request_id, "")
        self._capture_schedule_ready_ids.discard(request_id)
        self._capture_publish_events.pop(request_id, None)
        self._capture_auto_execution.pop(request_id, None)
        self.release_capture_lane(lane_owner)
        self.scheduleChanged.emit()

    def has_pending_fire_day_closing_tasks(self) -> bool:
        if not self._auto_execution_enabled or self._session_closing or not self._actor_no:
            return False
        current = datetime.now()
        auto_return_indices = self._auto_return_indices()
        return any(
            str(action.get("actor") or "") == self._actor_no
            and is_fire_day_closing_action(action, self._target_date_text, current)
            and (is_auto_duty_action(action) or index in auto_return_indices)
            and index not in self._executed_indices
            and index not in self._blocked_indices
            and index not in self._external_return_queue_ids_by_action_index
            and not self._is_paused_handoff_group_index(index)
            and self._comparisons.get(index, {}).get("group") not in (
                "done", "manual", "near", "adjust", "review", "skipped"
            )
            for index, action in enumerate(self._actions)
        )

    def _update_clock(self) -> None:
        now = QDateTime.currentDateTime()
        weekdays = "一二三四五六日"
        date_text = f'{now.toString("yyyy/MM/dd")}（{weekdays[now.date().dayOfWeek() - 1]}）'
        time_text = now.toString("HH:mm:ss")
        if date_text == self._current_date_text and time_text == self._current_time_text:
            return
        self._current_date_text = date_text
        self._current_time_text = time_text
        self.clockChanged.emit()
        current_fire_day = business_roc_date()
        if current_fire_day != self._observed_fire_day:
            if self.has_pending_fire_day_closing_tasks():
                self._refresh_due_tasks()
                return
            self._observed_fire_day = current_fire_day
            self.disable_auto_execution()
            self.fireDayChanged.emit(current_fire_day)
