# -*- coding: utf-8 -*-
"""Compare planned rehearsal actions with records currently visible in TYFD pages."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any, Mapping


INCIDENT_ASSIGNMENT_TYPES = ("緊急救護", "救護", "救災", "災害搶救", "其他類災害", "火警", "火災")
_ENTRY_REASON_KEYWORDS = (*INCIDENT_ASSIGNMENT_TYPES, "外勤")
_CASE_CATEGORY = re.compile(r"^案件類別[：:](.*?)(?=案發地點[：:]|梯次[：:]|$)")


class _EntryRowText(str):
    """Keep reader evidence attached while legacy callers continue to consume text rows."""

    def __new__(cls, value: str, metadata: Mapping[str, Any]):
        instance = super().__new__(cls, value)
        instance.entry_metadata = metadata
        return instance


# Normalization helpers

def clean(value: str) -> str:
    return re.sub(r"\s+", "", (value or "").replace("\xa0", ""))


def is_incident_assignment_reason(reason: str) -> bool:
    normalized = clean(unescape(reason))
    case = _CASE_CATEGORY.match(normalized)
    if case:
        return bool(case.group(1))
    return any(normalized in (kind, kind + "外勤", kind + "出勤", kind + "返隊")
               for kind in INCIDENT_ASSIGNMENT_TYPES)


def work_log_item_variants(value: str) -> tuple[str, ...]:
    """Match the portal's work-log label and the planned overnight-duty labels."""
    item = str(value or "").strip()
    duty_items = ("值班", "值班(宿)", "值班（宿）")
    normalized = clean(item)
    if normalized in duty_items:
        return (normalized, *(label for label in duty_items if label != normalized))
    return (item,)


def work_log_reason_variants(value: str) -> tuple[str, ...]:
    """Accept the official physical-training label and existing planned spelling."""

    training = ("體技能訓練", "體(技)能訓練", "體（技）能訓練")
    return training if clean(value) in training else (str(value or "").strip(),)


def hhmm(value: str) -> str:
    return value.replace(":", "")


def person_label(staff: dict[str, dict[str, str]], number: str) -> str:
    info = staff.get(str(number), {})
    name = info.get("name", "")
    if name:
        return f"{number}番{name}"
    return f"{number}番"


def names_for(staff: dict[str, dict[str, str]], numbers: list[str]) -> list[str]:
    return [staff.get(str(no), {}).get("name", "") for no in numbers]


def _row_datetime(row: str) -> datetime | None:
    match = re.match(
        r"\s*(\d{3})/?(\d{2})/?(\d{2})(?:[ \t]*\n[ \t]*|[ \t]+)(\d{1,2}):(\d{2})",
        row,
    )
    if not match:
        return None
    try:
        return datetime(
            int(match.group(1)) + 1911,
            int(match.group(2)),
            int(match.group(3)),
            int(match.group(4)),
            int(match.group(5)),
        )
    except ValueError:
        return None


def _row_roc_date(row: str) -> str:
    row_at = _row_datetime(row)
    if row_at is None:
        return ""
    return f"{row_at.year - 1911:03d}{row_at.month:02d}{row_at.day:02d}"


def flatten_rows(
    rows: list[list[str] | str],
    target_date: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    entry_metadata: list[Mapping[str, Any]] | None = None,
) -> list[str]:
    if entry_metadata is None:
        entry_metadata = getattr(rows, "entry_metadata", None)
    roc_slash = f"{target_date[:3]}/{target_date[3:5]}/{target_date[5:7]}"
    date_pattern = rf"(?:{re.escape(target_date)}|{re.escape(roc_slash)})"
    out = []
    for index, row in enumerate(rows):
        metadata = getattr(row, "entry_metadata", None)
        if entry_metadata is not None:
            metadata = (
                entry_metadata[index]
                if isinstance(entry_metadata, list) and index < len(entry_metadata)
                and isinstance(entry_metadata[index], Mapping)
                else {"_invalid": True}
            )
        if isinstance(row, str):
            text = row
        else:
            text = " | ".join(str(x) for x in row)
        parts = [part.strip() for part in text.replace("\xa0", " ").split("|")]
        if (
            len(parts) >= 2
            and re.fullmatch(r"(?:\d{7}|\d{3}/\d{2}/\d{2})", parts[0])
            and re.fullmatch(r"\d{1,2}:\d{2}", parts[1])
        ):
            text = f"{parts[0]} {parts[1]}"
            if len(parts) > 2:
                text = f"{text} | {' | '.join(parts[2:])}"
        normalized = text.replace("\xa0", " ").strip()
        if start_date or end_date:
            row_date = _row_roc_date(normalized)
            if not row_date:
                continue
            if start_date and row_date < start_date:
                continue
            if end_date and row_date > end_date:
                continue
            out.append(_EntryRowText(normalized, metadata) if metadata is not None else normalized)
            continue
        if re.match(rf"^{date_pattern}\s+\d{{1,2}}:\d{{2}}", normalized):
            out.append(_EntryRowText(normalized, metadata) if metadata is not None else normalized)
        elif re.match(rf"^{date_pattern}\s*\n\d{{1,2}}:\d{{2}}", normalized):
            value = text.replace("\xa0", " ")
            out.append(_EntryRowText(value, metadata) if metadata is not None else value)
    return out


# Date and time matching

def roc_date_after(value: str, days: int) -> str:
    year = int(value[:3]) + 1911
    month = int(value[3:5])
    day = int(value[5:7])
    shifted = datetime(year, month, day) + timedelta(days=days)
    return f"{shifted.year - 1911:03d}{shifted.month:02d}{shifted.day:02d}"


def action_target_date(base_target_date: str, action: dict[str, Any]) -> str:
    return roc_date_after(base_target_date, int(action.get("date_offset", 0) or 0))


def row_has_time(row: str, target_date: str, time_value: str, allow_near: bool = False, near_minutes: int = 5) -> bool:
    try:
        hour, minute = [int(part) for part in time_value.split(":", 1)]
    except (TypeError, ValueError):
        return False
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        return False
    target_min = hour * 60 + minute
    actual_min = row_minutes(row, target_date)
    if actual_min is None:
        return False
    if actual_min == target_min:
        return True
    return allow_near and abs(actual_min - target_min) <= near_minutes


def row_minutes(row: str, target_date: str) -> int | None:
    row_at = _row_datetime(row)
    if row_at is None or _row_roc_date(row) != target_date:
        return None
    return row_at.hour * 60 + row_at.minute


def action_minutes(action: dict[str, Any]) -> int | None:
    fields = action.get("fields", {})
    value = fields.get("系統寫入時間") or fields.get("工作時間") or action.get("time", "")
    try:
        hour, minute = [int(part) for part in value.split(":", 1)]
    except ValueError:
        return None
    return hour * 60 + minute


def is_future_action(target_date: str, action: dict[str, Any]) -> bool:
    now = datetime.now()
    today_roc = f"{now.year - 1911:03d}{now.month:02d}{now.day:02d}"
    target_date = action_target_date(target_date, action)
    if target_date > today_roc:
        return True
    if target_date != today_roc:
        return False
    fields = action.get("fields", {})
    value = fields.get("系統寫入時間") or fields.get("工作時間") or action.get("time", "00:00")
    try:
        hour, minute = [int(part) for part in value.split(":", 1)]
    except ValueError:
        return False
    return hour * 60 + minute > now.hour * 60 + now.minute


# Entry record matching

def row_cells(row: str) -> list[str]:
    return [clean(part) for part in row.split("|") if clean(part)]


def entry_row_fields(row: str, *, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Read entry fields; explicit reader metadata takes precedence over legacy detail parsing."""

    if metadata is None:
        metadata = getattr(row, "entry_metadata", None)
    raw_cells = [part.strip() for part in row.split("|")]
    cells = [clean(part) for part in raw_cells]
    primary_index = 3 if len(cells) > 2 and cells[2] in ("值班(宿)", "值班（宿）") else 2
    directions = {"出", "入", "值班", "值退", "簽出", "外出", "簽入", "返隊", "到勤", "接班", "退班", "請選擇"}
    direction_index = primary_index + 2
    if len(cells) > primary_index + 1 and cells[primary_index + 1] in directions:
        # Older normalized fixtures omit the title column, but retain the primary-person column.
        direction_index = primary_index + 1
    invalid_indices = False
    if isinstance(metadata, Mapping) and metadata.get("schema") == "entry-log-v1":
        supplied_primary, supplied_direction = metadata.get("primary_index"), metadata.get("direction_index")
        if (type(supplied_primary) is int and supplied_primary in (2, 3)
                and type(supplied_direction) is int and supplied_direction == supplied_primary + 2
                and supplied_direction < len(cells)):
            primary_index, direction_index = supplied_primary, supplied_direction
        else:
            invalid_indices = True
    tail = raw_cells[direction_index + 1:]
    system_written_at = None
    dated_main = bool(tail and _row_datetime(tail[0]) is not None)
    has_return_flag = False
    while tail and (_row_datetime(tail[0]) is not None or clean(tail[0]) in ("是", "否")):
        has_return_flag = has_return_flag or clean(tail[0]) in ("是", "否")
        system_written_at = system_written_at or _row_datetime(tail[0])
        tail = tail[1:]
    if dated_main and has_return_flag and tail:
        # This legacy main-row layout ends in its registrant, not a reason detail.
        tail = tail[1:]
    reason = tail[0] if tail else ""
    labelled_reason = re.match(r"^(?:領用事由及地點|事由及地點)\s*[：:]\s*", reason)
    if labelled_reason:
        reason = reason[labelled_reason.end():]
    explicit_reasons = {"到勤", "退勤", "休息", "休息返隊", "休息後退勤", "返隊", "值班", "值退", "防溺車巡", "防溺車巡返隊"}
    reason_state = "missing" if not tail else "empty"
    if reason:
        reason_state = (
            "present" if labelled_reason or clean(reason) in explicit_reasons
            or _CASE_CATEGORY.match(clean(reason))
            or any(keyword in reason for keyword in _ENTRY_REASON_KEYWORDS) else "unverified"
        )
    category = ""
    evidence_conflict = invalid_indices
    claimed_primary_name = ""
    record_at = _row_datetime(row)
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            metadata = {"_invalid": True}
        evidence_conflict = evidence_conflict or metadata.get("_invalid") is True or any(
            metadata.get(key) is False for key in ("structure_valid", "record_time_valid", "system_written_valid")
        )
        detail_present = metadata.get("detail_present")
        if detail_present is True:
            reason = metadata.get("reason", "")
            if not isinstance(reason, str):
                reason, reason_state, evidence_conflict = "", "invalid", True
            else:
                reason_state = "present" if reason.strip() else "empty"
        elif detail_present is False:
            reason = ""
            reason_state = "missing"
        elif "detail_present" in metadata:
            evidence_conflict = True
        if metadata.get("direction") is not None:
            evidence_conflict = evidence_conflict or not isinstance(metadata["direction"], str) or clean(metadata["direction"]) != (cells[direction_index] if len(cells) > direction_index else "")
        if metadata.get("primary_name") is not None:
            claimed_primary_name = clean(metadata["primary_name"]) if isinstance(metadata["primary_name"], str) else ""
            evidence_conflict = evidence_conflict or not isinstance(metadata["primary_name"], str) or claimed_primary_name != (cells[primary_index] if len(cells) > primary_index else "")
        if metadata.get("record_at") is not None:
            try:
                evidence_conflict = evidence_conflict or datetime.fromisoformat(metadata["record_at"]) != record_at
            except (TypeError, ValueError):
                evidence_conflict = True
        if metadata.get("system_written_at") is not None:
            try:
                system_written_at = datetime.fromisoformat(metadata["system_written_at"])
            except (TypeError, ValueError):
                evidence_conflict = True
        if metadata.get("schema") == "entry-log-v1":
            raw_category = cells[2] if primary_index == 3 else ""
            declared_category = metadata.get("category")
            if not isinstance(declared_category, str) or clean(declared_category) != raw_category:
                evidence_conflict = True
        category = str(metadata.get("category", "") or "")
    return {
        "primary_name": cells[primary_index] if len(cells) > primary_index else "",
        "direction": cells[direction_index] if len(cells) > direction_index else "",
        "reason": reason,
        "reason_state": reason_state,
        "category": category,
        "record_at": record_at.isoformat(timespec="minutes") if record_at is not None else None,
        "system_written_at": system_written_at.isoformat(timespec="minutes") if system_written_at is not None else None,
        "evidence_conflict": evidence_conflict,
        "claimed_primary_name": claimed_primary_name,
    }


def row_has_primary_person(row: str, target_name: str) -> bool:
    if not target_name:
        return False
    fields = entry_row_fields(row)
    return not fields["evidence_conflict"] and fields["primary_name"] == clean(target_name)


def row_has_outin(row: str, outin: str, external_entry: bool = False) -> bool:
    if not outin:
        return True
    checks = [outin]
    if outin == "出":
        checks.extend(["簽出", "外出"])
    elif outin == "入":
        checks.extend(["簽入", "返隊", "到勤"])
    elif outin == "值班":
        checks.extend(["接班"])
    elif outin == "值退":
        checks.extend(["退班"])
    if external_entry and outin == "出":
        checks.append("簽出")
    if external_entry and outin == "入":
        checks.append("簽入")
    fields = entry_row_fields(row)
    return not fields["evidence_conflict"] and fields["direction"] in checks


def is_handoff_entry(action: dict[str, Any]) -> bool:
    return action.get("kind") == "entry_log" and action.get("fields", {}).get("出或入") in ("值班", "值退")


def has_value_rows_at_time(rows: list[str], target_date: str, time_value: str) -> bool:
    return any(row_has_time(row, target_date, time_value) and ("值班" in row or "值退" in row) for row in rows)


def has_same_person_value_record(rows: list[str], target_date: str, staff: dict[str, dict[str, str]], action: dict[str, Any]) -> bool:
    target_name = staff.get(str(action.get("target", "")), {}).get("name", "")
    outin = action.get("fields", {}).get("出或入", "")
    system_time = action.get("fields", {}).get("系統寫入時間", action.get("time", ""))
    if not target_name or outin not in ("值班", "值退"):
        return False
    return any(target_name in row and outin in row and row_has_time(row, target_date, system_time) for row in rows)


def is_possible_handoff_adjustment(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
) -> bool:
    fields = action.get("fields", {})
    time_value = fields.get("系統寫入時間", action.get("time", ""))
    target_name = staff.get(str(action.get("target", "")), {}).get("name", "")
    if not is_handoff_entry(action) or not target_name:
        return False
    return any(
        row_has_primary_person(row, target_name)
        and row_has_time(row, target_date, time_value)
        and ("值班" in row or "值退" in row)
        for row in rows
    )


def find_entry_matches(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
    allow_near: bool = False,
    near_minutes: int = 120,
) -> list[str]:
    fields = action["fields"]
    target_number = str(action["target"])
    target_name = staff.get(target_number, {}).get("name", "")
    outin = fields.get("出或入", "")
    reason = fields.get("領用事由及地點", "")
    system_time = fields.get("系統寫入時間", action["time"])
    strict_time = outin in ("值班", "值退")
    external_entry = str(action.get("source", "")).startswith("外勤")
    rest_entry = reason in ("休息", "休息返隊", "休息後退勤") or "休息" in str(action.get("source", ""))
    matches = []
    for row in rows:
        row_fields = entry_row_fields(row)
        if row_fields["evidence_conflict"]:
            continue
        if target_name:
            if not row_has_primary_person(row, target_name):
                continue
        elif target_number and target_number not in row:
            continue
        if not row_has_outin(row, outin, external_entry=external_entry):
            continue
        if outin == "出" and reason in ("退勤", "休息後退勤"):
            if clean(str(row_fields["reason"])) not in ("退勤", "休息後退勤"):
                continue
        if external_entry and reason and clean(reason) not in clean(str(row_fields["reason"])):
            continue
        if strict_time:
            if not row_has_time(row, target_date, system_time, allow_near=allow_near, near_minutes=near_minutes):
                continue
        if external_entry:
            if row_has_time(row, target_date, system_time, allow_near=allow_near, near_minutes=near_minutes):
                matches.append(row)
            continue
        if not row_has_time(row, target_date, system_time, allow_near=allow_near, near_minutes=near_minutes):
            continue
        matches.append(row)
    return matches


def find_arrival_entry_exists(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
) -> list[str]:
    fields = action.get("fields", {})
    if action.get("kind") != "entry_log" or fields.get("領用事由及地點") != "到勤" or fields.get("出或入") != "入":
        return []
    target_number = str(action.get("target", ""))
    target_name = staff.get(target_number, {}).get("name", "")
    roc_slash = f"{target_date[:3]}/{target_date[3:5]}/{target_date[5:7]}"
    matches = []
    for row in rows:
        if entry_row_fields(row)["evidence_conflict"]:
            continue
        if target_date not in row and roc_slash not in row:
            continue
        if target_name:
            if not row_has_primary_person(row, target_name):
                continue
        elif target_number and target_number not in row:
            continue
        if row_has_outin(row, "入") and "到勤" in str(entry_row_fields(row)["reason"]):
            matches.append(row)
    return matches


# Work and case matching

def find_work_matches(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
    allow_near: bool = False,
    near_minutes: int = 2,
) -> list[str]:
    fields = action["fields"]
    time_value = fields.get("工作時間", action["time"])
    item = fields.get("勤務項目", "")
    item_variants = {clean(value) for value in work_log_item_variants(item)}
    source = action.get("source", "")
    is_radio_test = source in ("無線電試話", "無線電測試")
    is_drowning_patrol = source == "防溺車巡"
    reason = fields.get("事由", "")
    expected_people = {clean(name) for name in names_for(staff, fields.get("服勤人員", [])) if name}
    people_unresolved = bool(fields.get("服勤人員")) and len(expected_people) != len(set(fields["服勤人員"]))
    matches = []
    for row in rows:
        c = clean(row)
        if not row_has_time(
            row,
            target_date,
            time_value,
            allow_near=allow_near,
            near_minutes=near_minutes,
        ):
            continue
        cells = [clean(part) for part in row.split("|")]
        full_work_row = len(cells) >= 8
        item_cell = cells[3] if full_work_row else cells[1] if len(cells) > 1 else ""
        reason_cell = cells[4] if full_work_row else cells[2] if len(cells) > 2 else ""
        if item and item_cell not in item_variants:
            continue
        if is_radio_test:
            if "無線電" not in c:
                continue
        else:
            if reason and reason_cell not in {clean(value) for value in work_log_reason_variants(reason)}:
                continue
            if fields.get("服勤人員"):
                if people_unresolved or not full_work_row:
                    continue
                # WORK_LOG query preserves columns: personnel is column 7, author is not proof.
                personnel = {
                    clean(re.sub(r"^\s*(?:\d+番\s*)?(?:(?:副小隊長|小隊長|分隊長|副中隊長|中隊長|大隊長|隊員)\s*)?", "", part))
                    for part in re.split(r"[、,，;；\n]+", row.split("|")[7].strip()) if part.strip()
                }
                if expected_people != personnel:
                    continue
        if is_drowning_patrol:
            expected_overview_time = re.search(
                r"一、時間[：:](\d{4})-(\d{4})",
                clean(str(fields.get("工作概述", "") or "")),
            )
            if (
                expected_overview_time is None
                or expected_overview_time.group(0).replace("：", ":") not in c.replace("：", ":")
            ):
                continue
            if reason and clean(reason) not in c:
                continue
        matches.append(row)
    return matches


def find_incomplete_training_work_matches(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
) -> list[str]:
    """Keep a saved training with a missing reason from being submitted again."""

    fields = action.get("fields", {})
    if (
        action.get("source") != "在隊訓練"
        or not fields.get("事由")
        or not fields.get("訓練項目")
        or not fields.get("工作概述")
        or not fields.get("處理情形")
        or not fields.get("服勤人員")
    ):
        return []
    candidate = {**action, "fields": {**fields, "事由": ""}}
    candidates = find_work_matches(rows, target_date, staff, candidate, allow_near=True, near_minutes=2)
    matches = []
    for row in candidates:
        cells = [clean(part) for part in row.split("|")]
        if (
            len(cells) >= 8
            and not cells[4]
            and cells[5] == clean(fields["工作概述"])
            and cells[6] == clean(fields["處理情形"])
        ):
            matches.append(row)
    return matches


def _case_location_without_incident_note(value: str) -> str:
    """Keep the full address while ignoring explicit alarm levels and appended notes."""

    value = re.sub(r"^[一二三四五1-5]級火警[-－—–:：]", "", value, count=1)
    match = re.fullmatch(r"(.+\d+(?:-\d+)?號(?:之\d+)?)[-－—–（(，,](.+)", value)
    if match is None:
        return value
    location, note = match.groups()
    if re.search(r"\d|[號樓棟室層座]|梯次|第.*梯", note) or re.match(r"(?:之|附)?[一二三四五六七八九十百千甲乙丙丁]", note):
        return value
    return location


def _incident_display_kind(reason: str) -> str:
    value = clean(unescape(reason))
    case = _CASE_CATEGORY.match(value)
    category = case.group(1) if case else value
    if category.startswith(("緊急救護", "救護")):
        return "救護"
    if re.match(r"^(?:[一二三四五1-5]級)?(?:火警|火災)", category):
        return "火警"
    if category.startswith(("救災", "災害搶救", "其他類災害")):
        return "救災"
    return ""


def find_open_external_assignment(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
    current_minute: int | None = None,
    *,
    current_at: datetime | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    time_order_warnings: list[str] | None = None,
    known_open_at: datetime | None = None,
    display_details: dict[str, str] | None = None,
) -> str | None:
    target_name = staff.get(str(action.get("target", "")), {}).get("name", "")
    if not target_name:
        return known_open_at.isoformat(timespec="minutes") if known_open_at is not None else None
    if current_at is None:
        effective_minute = current_minute if current_minute is not None else action_minutes(action)
        if effective_minute is None:
            return None
        try:
            current_at = datetime(
                int(target_date[:3]) + 1911,
                int(target_date[3:5]),
                int(target_date[5:7]),
            ) + timedelta(minutes=effective_minute)
        except ValueError:
            return None
    events: list[tuple[datetime, bool, tuple[str, ...] | None]] = []
    case_events: dict[tuple[str, ...], tuple[set[datetime], set[datetime]]] = {}
    departures_for_display = []
    for row in rows:
        if not row_has_primary_person(row, target_name):
            continue
        fields = entry_row_fields(row)
        reason = str(fields["reason"] or "")
        if fields["evidence_conflict"]:
            continue
        is_incident = is_incident_assignment_reason(reason)
        has_generic_return = (
            row_has_outin(row, "入", external_entry=True) and clean(reason) == "返隊"
        )
        if not is_incident and not has_generic_return:
            continue
        row_at = _row_datetime(row)
        if row_at is None:
            continue
        if start_at is not None and row_at < start_at:
            continue
        if end_at is not None and row_at > end_at:
            continue
        if row_at > current_at:
            continue
        is_out = row_has_outin(row, "出", external_entry=True)
        if not is_out and not row_has_outin(row, "入", external_entry=True):
            continue
        case_key = None
        for cell in (reason,):
            match = re.fullmatch(
                r"案件類別:(.+?)案發地點:(.+?)(?:梯次:(\d+))?",
                clean(unescape(cell)).replace("：", ":"),
            )
            if match:
                case_key = (
                    row_at.date().isoformat(), match[1], match[2],
                    str(int(match[3])) if match[3] else "",
                )
                departures, returns = case_events.setdefault(case_key, (set(), set()))
                (departures if is_out else returns).add(row_at)
                break
        events.append((row_at, is_out, case_key))
        if is_out and display_details is not None:
            departures_for_display.append((row_at, case_key, reason))
    closed_departures: set[tuple[datetime, tuple[str, ...]]] = set()
    for case_key, (departures, returns) in case_events.items():
        # Only one distinct pair can prove a case has returned.
        if len(departures) != 1 or len(returns) != 1:
            continue
        departure, returned = next(iter(departures)), next(iter(returns))
        if returned == departure:
            closed_departures.add((departure, case_key))
        elif case_key[-1] and returned < departure:
            closed_departures.add((departure, case_key))
            if time_order_warnings is not None and known_open_at != departure:
                time_order_warnings.append(
                    f"出入時間異常（梯次 {case_key[-1]}）："
                    f"入 {returned:%m/%d %H:%M}／出 {departure:%m/%d %H:%M}，已視為返隊。"
                )
    case_families: dict[tuple[str, ...], tuple[set, set]] = {}
    for case_key, (departures, returns) in case_events.items():
        day, category, location, wave = case_key
        family = (day, category, _case_location_without_incident_note(location), wave)
        family_departures, family_returns = case_families.setdefault(family, (set(), set()))
        # Retain original keys: two same-minute descriptions are still two candidates.
        family_departures.update((at, case_key) for at in departures)
        family_returns.update((at, case_key) for at in returns)
    for departures, returns in case_families.values():
        if len(departures) != 1 or len(returns) != 1:
            continue
        departure, case_key = next(iter(departures))
        returned, _ = next(iter(returns))
        if returned == departure:
            closed_departures.add((departure, case_key))
    if known_open_at is not None and not any(
        row_at == known_open_at and is_out and (row_at, case_key) not in closed_departures
        for row_at, is_out, case_key in events
    ):
        # A missing query row cannot erase an already-observed departure. An
        # already-closed same-minute case cannot identify the original case from
        # its timestamp alone. Keep this seed until a later valid return or an
        # explicit manual confirmation; equal-minute returns precede this seed.
        events.append((known_open_at, True, None))
    active_at: datetime | None = None
    # At equal minute precision, unmatched departures must remain open.
    for row_at, is_active, case_key in sorted(events, key=lambda item: (item[0], item[1])):
        if is_active and (row_at, case_key) in closed_departures:
            continue
        if is_active:
            active_at = row_at
        else:
            active_at = None
    if active_at is not None and display_details is not None:
        kinds = {_incident_display_kind(reason) for at, key, reason in departures_for_display
                 if at == active_at and (at, key) not in closed_departures}
        if len(kinds) == 1 and "" not in kinds:
            display_details["incident_kind"] = kinds.pop()
    return active_at.isoformat(timespec="minutes") if active_at is not None else None


def has_open_external_assignment(
    rows: list[str],
    target_date: str,
    staff: dict[str, dict[str, str]],
    action: dict[str, Any],
    current_minute: int | None = None,
    *,
    current_at: datetime | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    time_order_warnings: list[str] | None = None,
    known_open_at: datetime | None = None,
) -> bool:
    return (
        find_open_external_assignment(
            rows,
            target_date,
            staff,
            action,
            current_minute=current_minute,
            current_at=current_at,
            start_at=start_at,
            end_at=end_at,
            time_order_warnings=time_order_warnings,
            known_open_at=known_open_at,
        )
        is not None
    )


def case_keywords(category: str) -> list[str]:
    raw_parts = [part.strip() for part in re.split(r"[-/、()（）\s]+", category or "") if part.strip()]
    keywords: list[str] = []
    for part in raw_parts:
        if part in ("緊急", "救護", "緊急救護", "火警", "火災", "救災", "案件"):
            continue
        if len(part) >= 2:
            keywords.append(part)
    if "緊急救護" in category:
        keywords.insert(0, "救護")
    if "火警" in category or "火災" in category or "救災" in category:
        keywords.insert(0, "火警")
    seen: set[str] = set()
    ordered: list[str] = []
    for keyword in keywords:
        if keyword not in seen:
            seen.add(keyword)
            ordered.append(keyword)
    return ordered


def find_case_work_matches(
    rows: list[str],
    target_date: str,
    action: dict[str, Any],
    near_minutes: int = 180,
) -> list[str]:
    fields = action.get("fields", {})
    report_time = fields.get("工作時間", action.get("time", ""))
    report_minute = action_minutes(action)
    if report_minute is None:
        return []
    keywords = case_keywords(fields.get("事由", ""))
    matches = []
    for row in rows:
        row_minute = row_minutes(row, target_date)
        if row_minute is None or abs(row_minute - report_minute) > near_minutes:
            continue
        if any(routine in row for routine in ("值班(宿)", "在隊訓練", "無線電試話", "環境整理")):
            continue
        if not row_has_time(row, target_date, report_time, allow_near=True, near_minutes=near_minutes):
            continue
        if keywords and not any(keyword in row for keyword in keywords):
            continue
        matches.append(row)
    return matches


def build_case_work_audits(data: dict[str, Any]) -> list[dict[str, Any]]:
    target_date = data.get("target_date", "")
    audits: list[dict[str, Any]] = []
    for index, case in enumerate(data.get("cases", [])):
        category = str(case.get("category", "") or "")
        report_time = str(case.get("report_time", "") or "")[:5]
        if not report_time:
            continue
        if not any(keyword in category for keyword in ("緊急救護", "火警", "火災", "救災")):
            continue
        audits.append(
            {
                "kind": "work_log",
                "time": report_time,
                "actor": "",
                "target": "",
                "source": "案件工作審核",
                "duplicate_key": f"case-work:{target_date}:{index}:{report_time}:{category}",
                "fields": {
                    "工作時間": report_time,
                    "勤務項目": "案件工作審核",
                    "事由": category,
                    "工作概述": str(case.get("location", "") or ""),
                    "處理情形": str(case.get("return_time", "") or ""),
                    "服勤人員": [],
                },
            }
        )
    return audits


# Display summaries

def summarize_entry(action: dict[str, Any], staff: dict[str, dict[str, str]]) -> str:
    fields = action["fields"]
    return (
        f"{fields.get('系統寫入時間', action['time'])} "
        f"{person_label(staff, action['target'])} "
        f"{fields.get('出或入')} {fields.get('領用事由及地點')} "
        f"登打人={person_label(staff, action['actor'])}"
    )


def summarize_work(action: dict[str, Any], staff: dict[str, dict[str, str]]) -> str:
    fields = action["fields"]
    people = "、".join(person_label(staff, no) for no in fields.get("服勤人員", [])) or "-"
    extra = fields.get("訓練項目") or action["source"]
    if action.get("source") == "案件工作審核":
        extra = fields.get("事由") or action["source"]
    return (
        f"{fields.get('工作時間', action['time'])} "
        f"{fields.get('勤務項目')} {extra} "
        f"登打人={person_label(staff, action['actor'])} 服勤={people}"
    )


# Report builder

def compare(json_path: Path, out_path: Path | None = None) -> Path:
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    target_date = data["target_date"]
    all_actions = data.get("actions", []) + build_case_work_audits(data)
    staff = {
        **data.get("yesterday", {}).get("staff", {}),
        **data.get("today", {}).get("staff", {}),
    }
    comparison_sources: dict[str, dict[str, Any]] = {}
    for offset in sorted({int(action.get("date_offset", 0) or 0) for action in all_actions} | {0}):
        action_date = roc_date_after(target_date, offset)
        comparison_file = json_path.with_name(f"comparison_output_{action_date}.json")
        payload: dict[str, Any] = {}
        if comparison_file.exists():
            payload = json.loads(comparison_file.read_text(encoding="utf-8-sig"))
        comparison_sources[action_date] = {
            "entry_rows": flatten_rows(payload.get("visible_entry_rows", data.get("visible_entry_rows", [])), action_date,
                                      entry_metadata=payload.get("visible_entry_metadata", data.get("visible_entry_metadata"))),
            "work_rows": flatten_rows(payload.get("visible_work_rows", data.get("visible_work_rows", [])), action_date),
        }

    lines = [
        f"{target_date} 預演 vs 系統既有紀錄比對",
        "比對規則：只比對查詢頁可見的時間、人員、出入/勤務項目與主要內容；登打帳號若頁面未顯示則不判定。",
        "判讀原則：未找到一律標示為未找到；外勤人員不一致或休息前仍有派遣案件未返隊時列為人工確認，不自動補登。",
        "",
        "===== 出入暨領用無線電機登記簿 =====",
    ]
    entry_missing = 0
    entry_near = 0
    critical_missing: list[str] = []
    external_missing: list[str] = []
    for action in [a for a in all_actions if a["kind"] == "entry_log"]:
        action_date = action_target_date(target_date, action)
        entry_rows = comparison_sources.get(action_date, {}).get("entry_rows", [])
        exact = find_entry_matches(entry_rows, action_date, staff, action, allow_near=False)
        if exact:
            lines.append(f"[已存在] {summarize_entry(action, staff)}")
            continue
        if is_future_action(target_date, action):
            lines.append(f"[尚未到點] {summarize_entry(action, staff)}")
            continue
        if is_possible_handoff_adjustment(entry_rows, action_date, staff, action):
            lines.append(f"[可能臨時調整] {summarize_entry(action, staff)}")
            continue
        near = find_entry_matches(entry_rows, action_date, staff, action, allow_near=True)
        if near:
            entry_near += 1
            lines.append(f"[時間不同但近似] {summarize_entry(action, staff)}")
            lines.append(f"  系統例：{near[0]}")
            continue
        entry_missing += 1
        summary = summarize_entry(action, staff)
        reason = action["fields"].get("領用事由及地點", "")
        if reason in ("到勤", "退勤", "休息後退勤"):
            critical_missing.append(summary)
            lines.append(f"[未找到] {summary}")
        elif action["source"].startswith("外勤"):
            external_missing.append(summary)
            lines.append(f"[外勤未匹配] {summary}")
        else:
            lines.append(f"[未找到] {summary}")

    lines.extend(
        [
            "",
            "===== 工作紀錄簿 =====",
        ]
    )
    work_missing = 0
    for action in [a for a in all_actions if a["kind"] == "work_log"]:
        action_date = action_target_date(target_date, action)
        work_rows = comparison_sources.get(action_date, {}).get("work_rows", [])
        matches = find_case_work_matches(work_rows, action_date, action) if action.get("source") == "案件工作審核" else find_work_matches(work_rows, action_date, staff, action)
        if matches:
            lines.append(f"[已存在] {summarize_work(action, staff)}")
        elif is_future_action(target_date, action):
            lines.append(f"[尚未到點] {summarize_work(action, staff)}")
        else:
            work_missing += 1
            lines.append(f"[未找到] {summarize_work(action, staff)}")

    external_targets: dict[str, set[str]] = {}
    for action in [a for a in all_actions if a["kind"] == "entry_log" and a["source"].startswith("外勤")]:
        key = f"{action['fields'].get('系統寫入時間', action['time'])}:{action['fields'].get('出或入')}"
        external_targets.setdefault(key, set()).add(staff.get(str(action["target"]), {}).get("name", ""))
    external_extra = []
    external_extra_seen = set()
    visible_entry_rows = [
        row
        for source in comparison_sources.values()
        for row in source.get("entry_rows", [])
    ]
    for row in visible_entry_rows:
        if "防溺" not in row and "車巡" not in row:
            continue
        parts = [part.strip() for part in row.split("|")]
        time_match = re.search(r"(\d{2}:\d{2})", parts[0] if parts else "")
        if not time_match or len(parts) < 6:
            continue
        key = f"{time_match.group(1)}:{parts[5]}"
        person_name = parts[3]
        if person_name not in external_targets.get(key, set()) and row not in external_extra_seen:
            external_extra_seen.add(row)
            external_extra.append(row)
    if external_extra:
        lines.extend(["", "===== 系統額外外勤紀錄提示 ====="])
        for row in external_extra:
            lines.append(f"[外勤人員不一致/可能換人] {row}")

    if critical_missing or external_missing or external_extra:
        lines.extend(["", "===== 需處理重點 ====="])
        for item in critical_missing:
            lines.append(f"[未找到到退勤] {item}")
        for item in external_missing:
            lines.append(f"[外勤預演未找到] {item}")
        for row in external_extra:
            lines.append(f"[外勤系統已有不同人] {row}")

    lines.extend(
        [
            "",
            "===== 摘要 =====",
            f"出入：未找到 {entry_missing} 筆，時間近似但不完全相同 {entry_near} 筆。",
            f"工作：未找到 {work_missing} 筆。",
            "注意：既有人工登打可能使用不同時間或不同勤務項目名稱，以上是防重複用的初步比對，不會自動覆蓋人工資料。",
        ]
    )
    out_path = out_path or json_path.with_name(f"{target_date}_compare_report.txt")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


# CLI entrypoint

def main() -> int:
    parser = argparse.ArgumentParser(description="Compare rehearsal actions with visible records.")
    parser.add_argument("json_path", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    if not args.json_path.exists():
        parser.error(f"找不到 JSON 檔案：{args.json_path}")
    if not args.json_path.is_file():
        parser.error(f"JSON 路徑不是檔案：{args.json_path}")
    try:
        path = compare(args.json_path, args.out)
    except json.JSONDecodeError as exc:
        parser.error(f"JSON 格式錯誤：{exc}")
    except KeyError as exc:
        parser.error(f"JSON 缺少必要欄位：{exc}")
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
