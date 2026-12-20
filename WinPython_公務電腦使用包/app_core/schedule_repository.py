# -*- coding: utf-8 -*-
"""Read-only access to generated SinpoSmart duty schedule JSON files."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app_core.duty_task_projection import (
    build_schedule_comparisons,
    comparison_dates,
)


class ScheduleLoadError(RuntimeError):
    """Raised when a schedule exists but cannot be safely loaded."""


@dataclass(frozen=True)
class ScheduleSnapshot:
    path: Path | None
    data: dict[str, Any]
    target_roc_date: str
    comparisons: dict[int, dict[str, Any]] = field(default_factory=dict)
    comparison_data: dict[str, dict[str, Any]] = field(default_factory=dict)
    schedule_data_by_date: dict[str, dict[str, Any]] = field(default_factory=dict)
    authenticated_actor_no: str = ""
    authenticated_actor_name: str = ""

    @property
    def found(self) -> bool:
        return self.path is not None


def business_roc_date(now: datetime | None = None) -> str:
    now = now or datetime.now()
    business_date = now.date() if now.hour >= 8 else now.date() - timedelta(days=1)
    return f"{business_date.year - 1911:03d}{business_date.month:02d}{business_date.day:02d}"


class ScheduleRepository:
    def __init__(self, runtime_output_dir: Path) -> None:
        self.runtime_output_dir = Path(runtime_output_dir)
        self.schedule_dir = self.runtime_output_dir / "schedule"
        self.comparison_dir = self.runtime_output_dir / "comparison"
        self.rehearsal_dir = self.runtime_output_dir / "rehearsal"

    def schedule_path(self, target_roc_date: str) -> Path:
        return self.schedule_dir / f"schedule_output_{target_roc_date}.json"

    def rehearsal_path(self, target_roc_date: str) -> Path:
        return self.rehearsal_dir / f"rehearsal_output_{target_roc_date}.json"

    def comparison_path(self, target_roc_date: str) -> Path:
        return self.comparison_dir / f"comparison_output_{target_roc_date}.json"

    def available_dates(self, *, max_roc_date: str = "") -> list[str]:
        """Return legacy audit-date choices from saved schedule artifacts."""

        limit = str(max_roc_date or "").strip()
        values: set[str] = set()
        for directory, pattern in (
            (self.schedule_dir, "schedule_output_*.json"),
            (self.rehearsal_dir, "rehearsal_output_*.json"),
        ):
            if not directory.is_dir():
                continue
            for path in directory.glob(pattern):
                value = path.stem.rsplit("_", 1)[-1]
                if len(value) == 7 and value.isdigit() and (not limit or value <= limit):
                    values.add(value)
        return sorted(values)

    def path_for_date(self, target_roc_date: str) -> Path | None:
        schedule = self.schedule_path(target_roc_date)
        if schedule.is_file():
            return schedule
        rehearsal = self.rehearsal_path(target_roc_date)
        return rehearsal if rehearsal.is_file() else None

    def load_for_date(self, target_roc_date: str) -> ScheduleSnapshot:
        target_roc_date = str(target_roc_date or "").strip()
        path = self.path_for_date(target_roc_date)
        if path is None:
            return ScheduleSnapshot(None, {}, target_roc_date)
        return self._load_path(path, expected_target_date=target_roc_date)

    def load_path(self, path: Path) -> ScheduleSnapshot:
        path = Path(path)
        if not path.is_file():
            raise ScheduleLoadError("選取的預演檔不存在。")
        return self._load_path(path)

    def _load_path(
        self,
        path: Path,
        *,
        expected_target_date: str = "",
        include_comparisons: bool = True,
    ) -> ScheduleSnapshot:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ScheduleLoadError(f"排程資料無法讀取：{path.name}") from exc
        if not isinstance(payload, dict):
            raise ScheduleLoadError(f"排程資料格式錯誤：{path.name}")
        actions = payload.get("actions", [])
        if not isinstance(actions, list):
            raise ScheduleLoadError(f"排程 actions 格式錯誤：{path.name}")
        normalized_actions: list[dict[str, Any]] = []
        for action in actions:
            if not isinstance(action, dict) or not isinstance(action.get("fields", {}), dict):
                raise ScheduleLoadError(f"排程 action 格式錯誤：{path.name}")
            normalized = dict(action)
            normalized.setdefault("kind", "")
            normalized.setdefault("time", "")
            normalized.setdefault("actor", "")
            normalized.setdefault("target", "")
            normalized.setdefault("fields", {})
            normalized_actions.append(normalized)
        actions = normalized_actions
        payload["actions"] = actions
        payload_target = str(payload.get("target_date", "") or "").strip()
        target_roc_date = payload_target or str(expected_target_date or "").strip()
        if not (len(target_roc_date) == 7 and target_roc_date.isdigit()):
            raise ScheduleLoadError(f"排程資料缺少正確日期：{path.name}")
        if expected_target_date and payload_target and payload_target != expected_target_date:
            raise ScheduleLoadError(f"排程日期不一致：{path.name}")
        payload["target_date"] = target_roc_date
        if any(
            isinstance(sheet, dict) and any(
                isinstance(row, dict) and any(name in (row.get("columns") or {}) for name in ("救護2車", "緊急救護"))
                for row in sheet.get("rows", [])
            )
            for sheet in (payload.get("today"), payload.get("yesterday"), payload.get("tomorrow"))
        ):
            from duty_rehearsal import refresh_ambulance_schedule_actions
            try:
                refresh_ambulance_schedule_actions(payload)
            except (KeyError, TypeError, ValueError) as exc:
                raise ScheduleLoadError(f"救護勤務排程無法重建：{path.name}") from exc
        actions = payload["actions"]
        if not include_comparisons:
            return ScheduleSnapshot(path, payload, target_roc_date)
        comparison_data = {
            action_date: self._load_comparison_data(action_date)
            for action_date in comparison_dates(actions, payload["target_date"])
        }
        comparisons = build_schedule_comparisons(payload, actions, comparison_data)
        return ScheduleSnapshot(
            path,
            payload,
            target_roc_date,
            comparisons,
            comparison_data=comparison_data,
            schedule_data_by_date={target_roc_date: payload},
        )

    def load_current(self, now: datetime | None = None) -> ScheduleSnapshot:
        return self.load_for_date(business_roc_date(now))

    def _official_duty_day(self, target: str) -> dict | None:
        if not re.fullmatch(r"[0-9]{7}", target):
            return None
        try:
            base = datetime(int(target[:3]) + 1911, int(target[3:5]), int(target[5:]))
        except ValueError:
            return None
        path = self.schedule_path(target)
        try:
            if path.is_file():
                day = self._load_path(path, expected_target_date=target, include_comparisons=False).data.get("today")
            else:
                previous = base - timedelta(days=1)
                previous_target = f"{previous.year - 1911:03d}{previous.month:02d}{previous.day:02d}"
                previous_path = self.schedule_path(previous_target)
                if not previous_path.is_file():
                    return None
                day = self._load_path(previous_path, expected_target_date=previous_target, include_comparisons=False).data.get("tomorrow")
        except (OSError, ScheduleLoadError):
            return None
        if (not isinstance(day, dict) or day.get("roc_date") != target
                or day.get("staff_complete") is not True):
            return None
        return day

    def vehicle_roster_verified(self, day: dict) -> bool:
        """Cross-check numbered staff for vehicle assignment only, without changing the schedule."""
        target = day.get("roc_date")
        if day.get("staff_complete") is not False or not isinstance(target, str) or not re.fullmatch(r"[0-9]{7}", target):
            return False
        try:
            current = datetime(int(target[:3]) + 1911, int(target[3:5]), int(target[5:]))
        except ValueError:
            return False
        staff, summary, rows = day.get("staff"), day.get("summary"), day.get("rows")
        if (not isinstance(staff, dict) or not staff or not isinstance(summary, dict)
                or not summary.get("在勤") or not isinstance(rows, list) or len(rows) != 24
                or not isinstance(day.get("unit"), str) or not day["unit"].strip()):
            return False
        names = set()
        for number, member in staff.items():
            if not isinstance(number, str) or not re.fullmatch(r"[1-9][0-9]?", number) or not isinstance(member, dict):
                return False
            name = member.get("name")
            role = member.get("role")
            if (not isinstance(name, str) or not name.strip() or role not in ("分隊長", "小隊長", "隊員")
                    or (int(number) > 5) != (role == "隊員")):
                return False
            names.add("".join(name.split()).casefold())
        if len(names) != len(staff):
            return False
        # Each number must have exactly one attendance status, and all 24 slots must agree.
        classified = []
        for label, numbers in summary.items():
            if label not in {"在勤", "輪休", "請休", "補休", "公假", "病假", "事假", "婚假", "喪假", "產假"}:
                return False
            if not isinstance(numbers, list) or any(not isinstance(n, str) for n in numbers):
                return False
            classified.extend(numbers)
        if len(classified) != len(staff) or set(classified) != set(staff):
            return False
        assigned = set()
        for index, row in enumerate(rows):
            hour = (index + 8) % 24
            if not isinstance(row, dict) or row.get("slot") != f"{hour}~{hour + 1}":
                return False
            columns = row.get("columns")
            if not isinstance(columns, dict) or not any(columns.values()):
                return False
            for numbers in columns.values():
                if not isinstance(numbers, list) or any(not isinstance(n, str) for n in numbers):
                    return False
                assigned.update(numbers)
        if assigned != set(summary["在勤"]):
            return False
        # Use only the newest verified identity list. Never import another day's attendance.
        for offset in range(1, 8):
            previous = current - timedelta(days=offset)
            key = f"{previous.year - 1911:03d}{previous:%m%d}"
            path = self.schedule_path(key)
            if not path.is_file():
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            if not isinstance(payload, dict) or payload.get("target_date") != key:
                return False
            for field, expected in (("today", previous), ("yesterday", previous - timedelta(days=1))):
                if (current - expected).days > 7:
                    continue
                reference = payload.get(field)
                if not isinstance(reference, dict) or reference.get("staff_complete") is not True:
                    continue
                return (reference.get("roc_date") == f"{expected.year - 1911:03d}{expected:%m%d}"
                        and reference.get("unit") == day["unit"] and reference.get("staff") == staff)
        return False

    def duty_report_officer(self, target: str, *, commanders: frozenset[int] | None = None) -> str:
        """Choose one report officer from the formal roster for the specified duty day."""
        day = self._official_duty_day(target)
        if day is None:
            return ""
        staff, summary = day.get("staff"), day.get("summary")
        attendance = summary.get("在勤") if isinstance(summary, dict) else None
        if not isinstance(staff, dict) or not isinstance(attendance, list):
            return ""
        if any(not re.fullmatch(r"[0-9]{1,4}", str(number).strip()) for number in attendance):
            return ""
        on_duty = {int(str(number).strip()) for number in attendance}
        squad_leaders, station_chiefs = [], []
        for actor, member in staff.items():
            if not re.fullmatch(r"[0-9]{1,4}", actor) or not isinstance(member, dict):
                continue
            name, title = member.get("name"), member.get("role")
            if not isinstance(name, str) or not name.strip() or not isinstance(title, str):
                continue
            number = int(actor)
            if number not in on_duty:
                continue
            if title.strip() == "小隊長":
                squad_leaders.append((number, f"小隊長{name.strip()}"))
            elif title.strip() == "分隊長":
                station_chiefs.append((number, f"分隊長{name.strip()}"))
        candidates = squad_leaders or station_chiefs
        if len(squad_leaders) > 1 and not station_chiefs:
            if commanders is None:
                return ""
            candidates = [leader for leader in squad_leaders if leader[0] not in commanders]
        return min(candidates)[1] if candidates else ""

    def current_duty_identity(self, now: datetime | None = None) -> dict | None:
        """Identify one current person from a complete, date-matched saved duty sheet."""

        current = now or datetime.now()
        target = business_roc_date(current)
        day = self._official_duty_day(target)
        if day is None:
            return None
        base = datetime(int(target[:3]) + 1911, int(target[3:5]), int(target[5:]))
        staff, rows = day.get("staff"), day.get("rows")
        if not isinstance(staff, dict) or not isinstance(rows, list):
            return None
        periods = []
        for row in rows:
            if not isinstance(row, dict):
                return None
            match = re.fullmatch(r"\s*(\d{1,2})\s*[~～-]\s*(\d{1,2})\s*", str(row.get("slot", "")))
            columns = row.get("columns")
            people = columns.get("值班") if isinstance(columns, dict) else None
            if match is None or not isinstance(people, list):
                return None
            start_hour, end_hour = map(int, match.groups())
            if not (0 <= start_hour <= 24 and 0 <= end_hour <= 24):
                return None
            start_hour += 24 if start_hour < 8 else 0
            end_hour += 24 if end_hour < 8 else 0
            if end_hour <= start_hour:
                end_hour += 24
            if not 8 <= start_hour < end_hour <= 32:
                return None
            numbers = [str(number).strip() for number in people]
            if any(not number for number in numbers):
                return None
            periods.append((base + timedelta(hours=start_hour), base + timedelta(hours=end_hour), numbers))
        active = [period for period in periods if period[0] <= current < period[1]]
        if len(active) != 1 or len(active[0][2]) != 1:
            return None
        start, end, people = active[0]
        actor_no = people[0]
        info = staff.get(actor_no)
        name = str(info.get("name", "") or "").strip() if isinstance(info, dict) else ""
        normalized_name = "".join(name.split())
        if not normalized_name or sum(
            isinstance(person, dict)
            and "".join(str(person.get("name", "") or "").split()) == normalized_name
            for person in staff.values()
        ) != 1:
            return None
        # Hourly rows belonging to the same person form one continuous duty span.
        changed = True
        while changed:
            changed = False
            for row_start, row_end, row_people in periods:
                if row_people != people:
                    continue
                if row_end == start:
                    start, changed = row_start, True
                elif row_start == end:
                    end, changed = row_end, True
        return {"actor_no": actor_no, "actor_name": name, "target_roc_date": target,
                "shift_start": start.isoformat(timespec="seconds"),
                "shift_end": end.isoformat(timespec="seconds")}

    def _load_comparison_data(self, target_roc_date: str) -> dict[str, Any]:
        path = self.comparison_path(target_roc_date)
        if not path.is_file():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ScheduleLoadError(f"比對資料無法讀取：{path.name}") from exc
        if not isinstance(payload, dict):
            raise ScheduleLoadError(f"比對資料格式錯誤：{path.name}")
        return payload
