# -*- coding: utf-8 -*-
"""UI-independent boundary for the legacy duty-sheet automation engine."""

from __future__ import annotations

from app_core import site_observation as _site
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Callable, Iterator
from uuid import uuid4
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from app_core.duty_task_projection import parse_roc_date
from app_core.schedule_repository import business_roc_date


LEGACY_MODULE_NAME = "_sinposmart_qt_duty_sheet_automation"
LEGACY_SCRIPT_NAME = "sinposmart_1.py"
DUTY_SHEET_WORKDIR_LOCK = threading.Lock()
DUTY_PERSONNEL_LOCK = threading.RLock()
BRIGADE_FORM_URL = "https://docs.google.com/forms/d/1CpMjgzWXHkZSJN2Ghy_Cmpxc3GvKAdq3zu-fEqTHftU/viewform"


def brigade_form_date_warning(target_date: str, today: date) -> str:
    target = datetime.strptime(target_date, "%Y/%m/%d").date()
    if target != today + timedelta(days=1):
        return "這份表單沒有日期欄，目標勤務日不是目前日曆的明日，請先確認再提交。"
    return ""


def brigade_prior_submission_warning(history: list[dict], target_date: str, record_id: str) -> str:
    previous = [row for row in history if row.get("target_date") == target_date and row.get("id") != record_id]
    if any(row.get("status") in ("submitted", "reported") for row in previous):
        return "此勤務日期已有已送出或人員回報送出的紀錄，請先確認是否需要再次提交。"
    if any(row.get("status") in ("pending", "unknown") for row in previous):
        return "此勤務日期先前表單的送出狀態未確認，請先查證以免重複提交。"
    return ""


BRIGADE_FIELDS = (
    ("點選分隊", "station", "radio"),
    ("主管勤休情形", "supervisor_status", "radio"),
    ("代理主管(職級姓名)", "deputy", "text"),
    ("非代理主管幹部A(職級-姓名)", "officer_a", "text"),
    ("非代理主管幹部A的共同勤務種類", "officer_a_duties", "text"),
    ("非代理主管幹部B(職級-姓名)", "officer_b", "text"),
    ("非代理主管幹部B的共同勤務種類", "officer_b_duties", "text"),
    ("明日幹部在隊人數", "officers_on_duty", "radio"),
    ("現行分隊幹部總人數", "officers_total", "radio"),
    ("明日在隊人數(不含替代役男)", "people_on_duty", "text"),
    ("特殊連休或備註事項", "notes", "text"),
    ("在隊幹部低於兩人原因", "shortage", "text"),
)


@_site.observed("duty_sheet_service.fill_brigade_google_form")
def fill_brigade_google_form(driver, values: dict) -> None:
    """Fill the inspected Google form; the user alone chooses whether to submit."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait

    expected = BRIGADE_FIELDS
    _site.probe(driver, "duty_sheet_service.fill_brigade_google_form.1")
    items = driver.find_elements(By.CSS_SELECTOR, "[role=listitem]")
    matches = {}
    for item in items:
        headings = item.find_elements(By.CSS_SELECTOR, "[role=heading]")
        if len(headings) != 1:
            raise ValueError("Google 表單題目無法辨識，請手動確認。")
        title = re.sub(r"\s+", "", headings[0].text or "").rstrip("*")
        matched = [entry for entry in expected if title.startswith(entry[0])]
        if len(matched) != 1 or matched[0][1] in matches:
            raise ValueError("Google 表單題目已變更，請手動確認。")
        matches[matched[0][1]] = item
    if len(items) != len(expected) or len(matches) != len(expected):
        raise ValueError("Google 表單題目不完整或已變更，請手動確認。")
    for _prefix, key, control_type in expected:
        value = str(values.get(key, "") or "")
        item = matches[key]
        if control_type == "radio":
            if not value:
                if any(radio.get_attribute("aria-checked") == "true"
                       for radio in item.find_elements(By.CSS_SELECTOR, "[role=radio]")):
                    raise ValueError("Google 表單有未確認的既有選項，請手動確認。")
                continue
            other = value.startswith("其他：")
            choice = "__other_option__" if other else value
            radios = [radio for radio in item.find_elements(By.CSS_SELECTOR, "[role=radio]")
                      if (radio.get_attribute("data-value") or radio.get_attribute("aria-label")) == choice]
            if len(radios) != 1:
                raise ValueError("Google 表單選項已變更，請手動確認。")
            radios[0].click()
            try:
                _site.probe(driver, "duty_sheet_service.fill_brigade_google_form.2")
                WebDriverWait(driver, 5, poll_frequency=0.1).until(
                    lambda _driver: radios[0].get_attribute("aria-checked") == "true")
            except Exception as exc:
                raise ValueError("Google 表單選項未保留，請手動確認。") from exc
            if other:
                fields = item.find_elements(By.CSS_SELECTOR, 'input[aria-label="其他回應"]')
                if len(fields) != 1:
                    raise ValueError("Google 表單其他選項無法填入。")
                fields[0].clear()
                other_text = value.removeprefix("其他：")
                fields[0].send_keys(other_text)
                if fields[0].get_attribute("value") != other_text:
                    raise ValueError("Google 表單其他選項未保留，請手動確認。")
        else:
            fields = item.find_elements(By.CSS_SELECTOR, "input[type=text], textarea")
            if len(fields) != 1:
                raise ValueError("Google 表單欄位已變更，請手動確認。")
            fields[0].clear()
            if value:
                fields[0].send_keys(value)
            if fields[0].get_attribute("value") != value:
                raise ValueError("Google 表單欄位未保留，請手動確認。")


def daily_commander_from_role_summary(sheet, on_duty_numbers: set[str] | None = None) -> int | str | None:
    """Read the daily 指揮官 K. None means no summary, and an empty string means no confirmed number."""
    positions = []
    summary_number_columns = set()
    for row in sheet.iter_rows(values_only=True):
        labels = tuple("".join(str(value or "").split()) for value in row)
        for col, (label, code, following) in enumerate(zip(labels, labels[1:], labels[2:])):
            if (code, following) == ("班別", "番號"):
                summary_number_columns.add(col + 2)
            elif label == "指揮官" and (code.upper() == "K" or (not code and col + 2 in summary_number_columns)):
                positions.append(row[col + 2])
    if not positions:
        return None
    if len(positions) != 1:
        return ""
    value = str(positions[0] or "").strip()
    if not re.fullmatch(r"[0-9]{1,4}(?:\.0+)?", value):
        return ""
    number = int(value.split(".", 1)[0])
    if number <= 0 or (on_duty_numbers is not None and str(number) not in on_duty_numbers):
        return ""
    return number


def duty_sheet_report_date(target_date: str) -> datetime:
    return datetime.strptime(target_date, "%Y/%m/%d") - timedelta(days=1)


def format_brigade_form_duties(assignments: list[tuple[str, int]]) -> str:
    """Summarize one-hour duty assignments in fire-day order without double counting."""
    groups: dict[str, set[int]] = {}
    for label, hour in assignments:
        if not isinstance(label, str) or not label.strip() or type(hour) is not int or not 0 <= hour <= 23:
            raise ValueError("勤務名稱或時段無法辨識。")
        groups.setdefault(label.strip(), set()).add(hour)
    summaries = []
    for label, hours in groups.items():
        ordered = sorted(hours, key=lambda hour: (hour - 8) % 24)
        intervals: list[list[int]] = []
        for hour in ordered:
            if intervals and hour != 0 and intervals[-1][-1] + 1 == hour:
                intervals[-1].append(hour)
            else:
                intervals.append([hour])
        periods = "、".join(f"{interval[0]:02d}-{interval[-1] + 1:02d}" for interval in intervals)
        summaries.append(f"{label}{len(hours)}小時{periods}")
    return "；".join(summaries) or "無"


def collect_brigade_form_duties(sheet, staff_number: str) -> tuple[list[tuple[str, int]], float | None]:
    """Read the daily common-duty columns and the workbook's average-duty value."""
    if not re.fullmatch(r"[0-9]{1,4}", str(staff_number)) or int(staff_number) == 0:
        raise ValueError("幹部番號無法辨識。")
    member = int(staff_number)

    def header_column(label: str) -> int:
        matches = [column for column in range(1, sheet.max_column + 1)
                   if re.sub(r"\s+", "", str(sheet.cell(5, column).value or "")) == label]
        if len(matches) != 1:
            raise ValueError(f"勤務表的{label}欄位無法確認。")
        return matches[0]

    def cell_value(row: int, column: int):
        value = sheet.cell(row, column).value
        if value is not None:
            return value
        for area in sheet.merged_cells.ranges:
            if area.min_row <= row <= area.max_row and area.min_col <= column <= area.max_col:
                return sheet.cell(area.min_row, area.min_col).value
        return None

    def contains_member(value) -> bool:
        text = str(value or "").strip()
        if not text:
            return False
        if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) == value:
            return int(value) == member
        parts = [part for part in re.split(r"[\s,，、.．;；]+", text) if part]
        if any(not part.isdigit() for part in parts):
            raise ValueError("勤務人員欄位包含無法辨識的內容。")
        return any(int(part) == member for part in parts)

    duty_col, rest_col = header_column("值班"), header_column("休息")
    ambulance_col, standby_col = header_column("備勤緊急救護"), header_column("備勤救災")
    if not duty_col < rest_col < ambulance_col < standby_col:
        raise ValueError("勤務表欄位順序無法確認。")
    columns = [("值班", (duty_col,))]
    columns.extend((str(sheet.cell(5, col).value).strip(), (col,))
                   for col in range(duty_col + 1, rest_col) if sheet.cell(5, col).value)
    columns.extend((("救護一車", (ambulance_col, ambulance_col + 1)),
                    ("救護二車", (standby_col + 1, standby_col + 2))))

    hours = []
    for row in range(10, 34):
        value = str(sheet.cell(row, 2).value or "").strip()
        match = re.fullmatch(r"(\d{1,2})\s*[-–]\s*(\d{1,2})", value)
        expected = (row - 10 + 8) % 24
        if not match or int(match.group(1)) != expected or int(match.group(2)) != expected + 1:
            raise ValueError("勤務表的二十四小時時段無法確認。")
        hours.append(expected)

    commander_cols = [col for col in range(1, sheet.max_column + 1)
                      if re.sub(r"\s+", "", str(sheet.cell(6, col).value or "")) == "指揮官"]
    if len(commander_cols) > 1:
        raise ValueError("勤務表指揮官欄位無法確認。")
    assignments_by_label = {label: set() for label, _ in columns}
    for row, hour in zip(range(10, 34), hours):
        explicit, all_staff = [], []
        for label, cols in columns:
            values = [cell_value(row, col) for col in cols]
            if any(re.sub(r"\s+", "", str(value or "")) in ("全體", "全員", "在隊人員", "分隊同仁") for value in values):
                if len(cols) != 1 or cols[0] <= duty_col or cols[0] >= rest_col:
                    raise ValueError("勤務表全體人員的適用範圍無法確認。")
                if re.sub(r"\s+", "", str(values[0])) != "分隊同仁":
                    all_staff.append(label)
            elif any(contains_member(value) for value in values):
                explicit.append(label)
        for label in explicit:
            assignments_by_label[label].add(hour)
        occupied = bool(explicit) or contains_member(cell_value(row, rest_col))
        if commander_cols:
            occupied = occupied or contains_member(cell_value(row, commander_cols[0]))
        if not occupied and len(all_staff) > 1:
            raise ValueError("同一時段有多項全體勤務，請人工確認。")
        if not occupied and all_staff:
            assignments_by_label[all_staff[0]].add(hour)
    assignments = [(label, hour) for label, _ in columns
                   for hour in sorted(assignments_by_label[label], key=lambda item: (item - 8) % 24)]
    common_col = header_column("共同勤務")
    average_col = header_column("平均時數")
    if average_col != common_col + 1:
        raise ValueError("勤務表共同勤務平均時數欄位無法確認。")
    average = sheet.cell(6, average_col).value
    if average is not None and (isinstance(average, bool) or not isinstance(average, (int, float))
                                or not 0 <= average <= 24):
        raise ValueError("勤務表共同勤務平均時數無法辨識。")
    return assignments, average


def _deduction_line(person, start, end, reason):
    reason = reason.rstrip("。")
    if re.fullmatch(r"TP\s*訓(?:練)?", reason, re.I):
        reason = "TP訓練"
    if (end - start).days >= 6:
        reason = re.sub(r"請假(?:達)?(?:七|7)[日天]以上", "請假達七日以上", reason)
        if reason == "請假":
            reason = "請假達七日以上"
        if reason.endswith("請假達七日以上"):
            reason += "，符合內勤請假規定"
    if not reason.endswith("可扣除人力"):
        reason += "，可扣除人力"
    fmt = "%Y/%m/%d" if start.year != end.year else "%m/%d"
    return f"{person} {start:{fmt}}-{end:{fmt}} {reason}。"


def _roster_members(workbook):
    roster_sheets = [item for item in workbook.worksheets if "輪休" in item.title]
    if len(roster_sheets) != 1:
        raise ValueError("輪休基準表無法確認。")
    roster = roster_sheets[0]

    def compact(value) -> str:
        return re.sub(r"\s+", "", str(value or ""))

    headers = []
    for row in range(1, roster.max_row + 1):
        found = {compact(roster.cell(row, col).value): col for col in range(1, roster.max_column + 1)}
        if all(name in found for name in ("番號", "姓名", "班表欄位")):
            headers.append((row, found))
    if len(headers) != 1:
        raise ValueError("輪休基準表人員清單無法確認。")
    header_row, roster_cols = headers[0]
    members = {}
    number_rows = {}
    for row in range(header_row + 1, roster.max_row + 1):
        raw_number = roster.cell(row, roster_cols["番號"]).value
        if raw_number is None or str(raw_number).strip() == "":
            continue
        if not str(raw_number).strip().isdigit() or int(raw_number) < 1:
            raise ValueError(f"輪休基準表第 {row} 列番號無法辨識。")
        number = int(raw_number)
        name = str(roster.cell(row, roster_cols["姓名"]).value or "").strip()
        kind = compact(roster.cell(row, roster_cols["班表欄位"]).value)
        if number in number_rows:
            raise ValueError(f"輪休基準表 {number:02d} 番重複，請核對第 {number_rows[number]}、{row} 列。")
        number_rows[number] = row
        # 預留空列可先編番號，實習生欄也會預填班別。仍須參與重複番號檢查。
        if not name and kind in ("", "實習生"):
            continue
        if not name or not kind:
            missing = "姓名" if not name else "班表欄位"
            raise ValueError(f"輪休基準表 {number:02d} 番第 {row} 列缺少{missing}。")
        members[number] = {"name": name, "kind": kind}
    return members


def _daily_staff(workbook, sheet):
    def compact(value) -> str:
        return re.sub(r"\s+", "", str(value or ""))

    members = _roster_members(workbook)
    officers = {number for number, person in members.items() if person["kind"] == "幹部"}
    if 1 not in officers or not 1 <= len(officers) <= 10:
        raise ValueError("分隊長或幹部人數無法確認。")

    summary_headers = [col for col in range(1, sheet.max_column - 1)
                       if [compact(sheet.cell(8, col + offset).value) for offset in range(3)]
                       == ["番號", "姓名", "班別"]]
    if len(summary_headers) != 1:
        raise ValueError("勤務表人員班別欄位無法確認。")
    summary_col = summary_headers[0]
    statuses = {}
    for row in range(9, sheet.max_row + 1):
        raw_number = sheet.cell(row, summary_col).value
        if raw_number is None or not str(raw_number).strip().isdigit():
            continue
        number = int(raw_number)
        if number not in members:
            working = compact(sheet.cell(row, summary_col + 2).value) == "上班"
            if working or compact(sheet.cell(row, summary_col + 1).value):
                label = "上班人員" if working else "人員姓名"
                raise ValueError(f"勤務表 {number:02d} 番第 {row} 列{label}與輪休基準表不一致。")
            continue
        if number in statuses:
            raise ValueError("勤務表人員班別重複。")
        if compact(sheet.cell(row, summary_col + 1).value) != compact(members[number]["name"]):
            raise ValueError("勤務表人員姓名與輪休基準表不一致。")
        statuses[number] = str(sheet.cell(row, summary_col + 2).value or "").strip()
    regular_members = {number for number, person in members.items()
                       if not any(label in person["kind"] for label in ("實習", "替代", "役男"))}
    if not regular_members.issubset(statuses) or any(not compact(statuses[number]) for number in regular_members):
        raise ValueError("勤務表人員班別資料不完整。")
    on_duty = {number for number in regular_members if compact(statuses[number]) == "上班"}
    if not on_duty:
        raise ValueError("勤務表沒有可確認的上班正職人員。")
    return members, officers, statuses, on_duty


def _workbook_report_officer(workbook, sheet, commander: int) -> str:
    """Use only the report day's validated staff, excluding the acting commander."""
    members, officers, _, on_duty = _daily_staff(workbook, sheet)
    present = on_duty & officers
    if commander not in present:
        return ""
    leaders = present - {1}
    if 1 not in present and len(leaders) > 1:
        leaders.discard(commander)
    number = min(leaders) if leaders else 1
    role = "分隊長" if number == 1 else "小隊長"
    return role + members[number]["name"]


def build_brigade_form_draft(workbook, target_date: str, deductions: list[dict]) -> dict:
    """Prepare the form from the selected workbook without submitting it."""
    target = datetime.strptime(target_date, "%Y/%m/%d")
    title = f"{target.day}號"
    if title not in workbook.sheetnames:
        raise ValueError("勤務表缺少目標日期分頁。")
    sheet = workbook[title]
    members, officers, statuses, on_duty = _daily_staff(workbook, sheet)
    on_duty_officers = on_duty & officers

    def compact(value) -> str:
        return re.sub(r"\s+", "", str(value or ""))

    def position(label: str) -> int | None:
        found = [(row, col) for row in range(10, min(sheet.max_row, 33) + 1)
                 for col in range(1, sheet.max_column + 1) if compact(sheet.cell(row, col).value) == label]
        if len(found) != 1:
            raise ValueError(f"勤務表{label}欄位無法確認。")
        row, col = found[0]
        if compact(sheet.cell(8, col + 2).value) != "番號":
            raise ValueError(f"勤務表{label}番號欄位無法確認。")
        value = sheet.cell(row, col + 2).value
        if value is None or str(value).strip() in ("", "0"):
            return None
        if not str(value).strip().isdigit() or int(value) not in officers:
            raise ValueError(f"勤務表{label}不是可確認的幹部。")
        number = int(value)
        if number not in on_duty_officers:
            raise ValueError(f"勤務表{label}未列入在隊幹部。")
        return number

    commander = position("指揮官")
    leaders = [number for number in (position("帶隊官"), position("帶隊官2")) if number is not None]
    if commander is None or len(leaders) != len(set(leaders)) or commander in leaders:
        raise ValueError("勤務表指揮官或帶隊官資料不完整、重複。")
    if on_duty_officers != {commander, *leaders}:
        raise ValueError("在隊幹部與指揮官、帶隊官資料不一致，請人工確認。")

    def person_label(number: int, separator: str = " ") -> str:
        role = "分隊長" if number == 1 else "小隊長" if number in officers else "隊員"
        return f"{role}{separator}{members[number]['name']}"

    warnings = []
    chief_status = statuses[1]
    if 1 in on_duty:
        supervisor_status = "在隊"
        if chief_status != "上班":
            warnings.append("分隊長在隊名單與班別不一致，請確認主管勤休。")
    else:
        aliases = {"月補": "補休", "輪休": "輪休", "請休": "請休", "補休": "補休",
                   "公假": "公假", "婚假": "婚假", "喪假": "喪假"}
        supervisor_status = aliases.get(chief_status, f"其他：{chief_status}" if chief_status else "")
        if not supervisor_status or chief_status == "上班":
            supervisor_status = ""
            warnings.append("無法確認分隊長勤休情形，請手動選擇。")

    duty_texts, comparisons = [], []
    for number in leaders:
        assignments, average = collect_brigade_form_duties(sheet, str(number))
        total = len(set(assignments))
        if len({hour for _, hour in assignments}) != total:
            warnings.append(f"{person_label(number)}有同時段多項勤務，請確認。")
        rounded = int(average + 0.5) if average is not None else None
        if rounded is None or total != rounded:
            warnings.append(f"{person_label(number)}共同勤務 {total} 小時，"
                            f"Excel 平均{'未確認' if rounded is None else str(rounded) + ' 小時'}，請確認。")
        comparisons.append({"person": person_label(number), "hours": total, "average": rounded})
        duty_texts.append(format_brigade_form_duties(assignments))

    grouped_notes = {}
    for record in deductions:
        start = datetime.strptime(str(record["start_date"]), "%Y/%m/%d")
        end = datetime.strptime(str(record["end_date"]), "%Y/%m/%d")
        if not start <= target <= end:
            continue
        reason = str(record["reason"]).strip()
        # 勤務表的專項假別不屬於線上表單的特殊連休扣除人力。
        if re.match(r"^(公假|輪休公假|搶演停休|停休)(?:[\s：:]|$)", reason):
            continue
        prefix = re.match(r"^(\d{1,2})/(\d{1,2})\s*[-–~]\s*(\d{1,2})/(\d{1,2})\s*", reason)
        inconsistent_dates = False
        if prefix:
            recorded_range = tuple(int(value) for value in prefix.groups())
            if recorded_range == (start.month, start.day, end.month, end.day):
                reason = reason[prefix.end():].strip()
            else:
                inconsistent_dates = True
        reason = reason.rstrip("。")
        for raw_number in record["people"]:
            if not str(raw_number).isdigit() or int(raw_number) not in members:
                raise ValueError("扣除人力資料與勤務表人員不一致。")
            number = int(raw_number)
            if any(label in members[number]["kind"] for label in ("實習", "替代", "役男")):
                continue
            person = person_label(number)
            if inconsistent_dates:
                warnings.append(f"{person}的扣除原因日期與設定日期不一致，請確認。")
            role, name = person.split(" ", 1)
            names = grouped_notes.setdefault((role, start, end, reason), {})
            names[number] = name
    note_lines = [_deduction_line(role + " " + "、".join(names.values()), start, end, reason)
                  for (role, start, end, reason), names in grouped_notes.items()]

    shortage = ""
    if len(on_duty_officers) < 2:
        absent = [number for number in sorted(officers - on_duty_officers)
                  if statuses[number] and statuses[number] != "上班"]
        if 1 not in on_duty_officers:
            selected = 1 if 1 in absent else None
        else:
            preferred = [number for number in absent if statuses[number] in ("請休", "補休", "月補")]
            selected = (preferred or absent or [None])[0]
        if selected is None:
            warnings.append("在隊幹部不足兩人，請補上不在隊原因。")
        else:
            shortage = f"{person_label(selected)} {'補休' if statuses[selected] == '月補' else statuses[selected]}"

    return {
        "values": {
            "station": "7.新坡分隊", "supervisor_status": supervisor_status,
            "deputy": person_label(commander) if commander != 1 else "",
            "officer_a": person_label(leaders[0], "-") if leaders else "無",
            "officer_a_duties": duty_texts[0] if leaders else "無",
            "officer_b": person_label(leaders[1], "-") if len(leaders) > 1 else "無",
            "officer_b_duties": duty_texts[1] if len(leaders) > 1 else "無",
            "officers_on_duty": len(on_duty_officers), "officers_total": len(officers),
            "people_on_duty": len(on_duty), "notes": "\n".join(note_lines), "shortage": shortage,
        },
        "warnings": warnings,
        "comparisons": comparisons,
    }


class DutySheetValidationError(ValueError):
    """A safe request-validation message for the native form."""


class DutySheetExecutionError(RuntimeError):
    """A safe execution failure for the native form."""

    def __init__(self, message: str, *, failure_stage: str = "unknown", annotation_report: dict | None = None,
                 error_code: str = "unknown") -> None:
        super().__init__(message)
        self.failure_stage = failure_stage
        self.annotation_report = dict(annotation_report or {})
        self.error_code = error_code if error_code == "invalid_credentials" else "unknown"


class DutySheetResult(str):
    """Keep the existing message API while carrying this execution's annotation."""

    def __new__(cls, message: str, *, annotation_report: dict | None = None,
                report_commanders: frozenset[int] | None = None, report_officer: str = "",
                brigade_form_draft: dict | None = None, brigade_form_error: str = ""):
        result = super().__new__(cls, message)
        result.annotation_report = dict(annotation_report or {})
        result.report_commanders = report_commanders
        result.report_officer = report_officer
        result.brigade_form_draft = brigade_form_draft
        result.brigade_form_error = brigade_form_error
        return result


@dataclass(frozen=True)
class DutySheetDefaults:
    workbook_path: str
    target_date: str
    attack: str
    stop: str
    amb1: str
    amb2: str
    attack_options: tuple[str, ...]
    stop_options: tuple[str, ...]
    amb_options: tuple[str, ...]
    notification_enabled: bool


@dataclass(frozen=True)
class WorkbookSignature:
    size: int
    modified_ns: int


@dataclass(frozen=True)
class DutySheetRequest:
    user_id: str
    password: str = field(repr=False)
    workbook_path: str
    target_date: str
    attack: str
    stop: str
    amb1: str
    amb2: str
    notification_enabled: bool
    automatic: bool = False
    workbook_signature: WorkbookSignature | None = None
    personnel_deductions: tuple[tuple[tuple[str, ...], str], ...] | None = None
    personnel_deduction_details: tuple[tuple[tuple[str, ...], str, str, str], ...] | None = None
    browser_window_rect: tuple[int, int, int, int] | None = None

    @property
    def cars_config(self) -> dict[str, str]:
        return {
            "attack": self.attack,
            "stop": self.stop,
            "amb1": self.amb1,
            "amb2": self.amb2,
            "workbook_path": self.workbook_path,
        }


def load_legacy_module(project_dir: Path) -> ModuleType:
    script_path = project_dir / LEGACY_SCRIPT_NAME
    source_mtime = script_path.stat().st_mtime
    existing = sys.modules.get(LEGACY_MODULE_NAME)
    if (
        existing is not None
        and getattr(existing, "__sinposmart_source_path__", None) == str(script_path)
        and getattr(existing, "__sinposmart_source_mtime__", None) == source_mtime
    ):
        return existing
    sys.modules.pop(LEGACY_MODULE_NAME, None)
    importlib.invalidate_caches()
    spec = importlib.util.spec_from_file_location(LEGACY_MODULE_NAME, script_path)
    if spec is None or spec.loader is None:
        raise DutySheetExecutionError("勤務表自動化模組無法載入。")
    module = importlib.util.module_from_spec(spec)
    sys.modules[LEGACY_MODULE_NAME] = module
    sys.path.insert(0, str(project_dir))
    try:
        spec.loader.exec_module(module)
    finally:
        try:
            sys.path.remove(str(project_dir))
        except ValueError:
            pass
    module.__sinposmart_source_path__ = str(script_path)
    module.__sinposmart_source_mtime__ = source_mtime
    return module


@contextmanager
def legacy_workdir(project_dir: Path) -> Iterator[None]:
    previous = Path.cwd()
    with DUTY_SHEET_WORKDIR_LOCK:
        try:
            os.chdir(project_dir)
            yield
        finally:
            os.chdir(previous)


class DutySheetService:
    def __init__(
        self,
        package_root: Path,
        *,
        module_loader: Callable[[Path], ModuleType] = load_legacy_module,
    ) -> None:
        self.package_root = Path(package_root)
        self.project_dir = self.package_root / "duty_sheet_legacy"
        self.config_path = self.project_dir / "config.json"
        self.module_loader = module_loader

    @property
    def personnel_deductions_path(self) -> Path:
        return self.package_root / "runtime_outputs" / "duty_personnel_deductions.json"

    @property
    def brigade_form_history_dir(self) -> Path:
        return self.package_root / "runtime_outputs" / "brigade_form_history"

    def record_brigade_form_event(self, record_id: str, target_date: str, status: str) -> None:
        if not re.fullmatch(r"[0-9a-f-]{36}", str(record_id)):
            raise DutySheetValidationError("大隊表單紀錄編號不正確。")
        target_date = self._personnel_date(target_date)
        if status not in ("queued", "superseded", "preparing", "pending", "submitted", "unknown", "failed", "reported"):
            raise DutySheetValidationError("大隊表單紀錄狀態不正確。")
        timestamp = datetime.now().astimezone()
        event = {"schema_version": 1, "id": record_id, "target_date": target_date,
                 "status": status, "recorded_at": timestamp.isoformat(timespec="microseconds")}
        directory = self.brigade_form_history_dir
        try:
            directory.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix="brigade-event-", suffix=".tmp", dir=directory)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(event, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            final = directory / f"{timestamp:%Y%m%d%H%M%S%f}-{uuid4().hex}.json"
            os.replace(temporary, final)
        except OSError as exc:
            raise DutySheetValidationError("大隊表單紀錄無法儲存，請確認共用資料夾權限。") from exc

    def load_brigade_form_history(self) -> list[dict]:
        directory = self.brigade_form_history_dir
        if not directory.exists():
            return []
        latest = {}
        try:
            for path in sorted(directory.glob("*.json")):
                row = json.loads(path.read_text(encoding="utf-8"))
                if (not isinstance(row, dict) or row.get("schema_version") != 1
                        or not re.fullmatch(r"[0-9a-f-]{36}", str(row.get("id", "")))
                        or row.get("status") not in ("queued", "superseded", "preparing", "pending", "submitted", "unknown", "failed", "reported")):
                    raise ValueError("invalid record")
                self._personnel_date(row.get("target_date", ""))
                datetime.fromisoformat(str(row.get("recorded_at", "")))
                latest[row["id"]] = row
        except (OSError, UnicodeError, ValueError, TypeError) as exc:
            raise DutySheetValidationError("大隊表單紀錄無法讀取，原紀錄未變更。") from exc
        return list(reversed(list(latest.values())))

    @staticmethod
    def _personnel_date(value: str) -> str:
        try:
            return datetime.strptime(str(value).strip().replace("-", "/"), "%Y/%m/%d").strftime("%Y/%m/%d")
        except (ValueError, TypeError) as exc:
            raise DutySheetValidationError("人力扣除日期須為 YYYY/MM/DD。") from exc

    @staticmethod
    def _personnel_people(value) -> list[str]:
        parts = re.split(r"[,，、;；\s]+", value.strip()) if isinstance(value, str) else value
        if not isinstance(parts, (list, tuple)) or not parts:
            raise DutySheetValidationError("請輸入人員番號，多人以頓號或逗號分隔。")
        if any(not isinstance(part, str) or not re.fullmatch(r"[0-9]{1,3}", part)
               or int(part) == 0 for part in parts):
            raise DutySheetValidationError("人員番號須為 1～999 的數字。")
        return [f"{number:02d}" for number in sorted({int(part) for part in parts})]

    @staticmethod
    def _personnel_reason(value) -> str:
        if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
            raise DutySheetValidationError("請輸入單行的人力扣除原因。")
        return value.strip()

    @staticmethod
    def _training_sources(path, training=True):
        import csv
        import io
        from openpyxl import load_workbook
        from rest_time_automation import download_monthly_base_csv

        from zipfile import BadZipFile
        try:
            book = load_workbook(path, data_only=True, keep_links=False)
        except BadZipFile as exc:
            raise ValueError("無法開啟勤務表，請確認 Excel 檔案。") from exc
        try:
            members = _roster_members(book)
        finally:
            book.close()
        try:
            rows = list(csv.reader(io.StringIO(download_monthly_base_csv()))) if training else []
        except RuntimeError as exc:
            raise ValueError("Google 輪休基準表讀取失敗，請確認網路後重新預覽。") from exc
        return rows, members

    def preview_training(self, data, path):
        return self.training_plan(data, *self._training_sources(path, bool(data["training"])))

    @staticmethod
    def _rotation_kind(data, day):
        if data["deduct"] and data["ds"] <= day <= data["de"]:
            return "輪休"
        return "輪休公假"

    @staticmethod
    def _rotation_line(no, training, daily):
        dates = [key[5:] for key, kind in daily.items() if kind == "輪休公假"]
        if dates:
            return f"輪休公假：{no}（{training}）  " + "、".join(dates) + f"  共 {len(dates)} 天"
        return ""

    def _resolve_training_day(self, records, target, workbook):
        sources = None
        for record in records:
            plan = record.get("plan")
            if not plan:
                continue
            data = plan["input"]
            if not data["training"] or not data["start"] <= target <= data["end"]:
                continue
            if all(target in plan["days"][no] for no in record["people"]):
                continue
            try:
                if sources is None:
                    sources = self._training_sources(workbook)
                daily = self.training_plan(dict(data, start=target, end=target, deduct=False), *sources)
                for no in record["people"]:
                    kind = daily["days"][no][target]
                    plan["days"][no][target] = self._rotation_kind(data, target) if kind == "輪休公假" else kind
            except (ValueError, RuntimeError, KeyError, OSError) as exc:
                raise DutySheetValidationError(
                    f"{target} 無法核對訓練假別，請確認當月 Google 輪休基準表及勤務表名冊。") from exc

    def training_plan(self, data, rows, members):
        from rest_time_automation import monthly_base_source_month

        data = dict(data)
        people = self._personnel_people(data["people"])
        training = self._personnel_reason(data["training"]) if data["training"] else ""
        deduct = data["deduct"]
        if not training and not deduct:
            raise ValueError("請輸入訓練名稱或勾選扣除人力。")

        def period(first, last):
            start, end = (datetime.strptime(self._personnel_date(data[k]), "%Y/%m/%d") for k in (first, last))
            if start > end:
                raise ValueError("結束日不能早於開始日。")
            data[first], data[last] = start.strftime("%Y/%m/%d"), end.strftime("%Y/%m/%d")
            return start, end

        days, lines, roles = {}, [], {}
        if training:
            start, end = period("start", "end")
            year, month = monthly_base_source_month(rows)
            from calendar import monthrange
            last_day = monthrange(year + 1911, month)[1]
            month_start = datetime(year + 1911, month, 1)
            first = max(start, month_start)
            last = min(end, month_start.replace(day=last_day))
            if first != start or last != end:
                lines.append(f"{'、'.join(people)}（{training}） {start:%Y/%m/%d}–{end:%Y/%m/%d}  "
                             f"共 {(end - start).days + 1} 天")
                lines.append("僅預覽基準表涵蓋的日期，其餘日期於登打前核對。")
            by_day = {}
            for row in rows[3:]:
                if not row or not row[0].strip().isdigit():
                    break
                day = int(row[0])
                if day in by_day:
                    raise ValueError("輪休基準表日期重複。")
                by_day[day] = row
        if deduct:
            ds, de = period("ds", "de")
        for no in people:
            member = members.get(int(no))
            if not member or any(x in member["kind"] for x in ("實習", "替代", "役男")):
                raise ValueError(f"{no} 番無法對應正式勤務人員。")
            role = "分隊長" if no == "01" else "小隊長" if member["kind"] == "幹部" else "隊員"
            roles.setdefault(role, []).append(member["name"])
            if not training:
                continue
            days[no] = {}
            if first > last:
                continue
            cols = [i for i, value in enumerate(rows[1]) if i >= 2 and value.strip().isdigit()
                    and int(value) == int(no)]
            if len(cols) != 1 or cols[0] >= len(rows[2]) or (
                    "".join(rows[2][cols[0]].split()) != "".join(member["name"].split())):
                raise ValueError(f"{no} 番的 Google 姓名或番號與勤務表不符。")
            col = cols[0]
            for d in range(first.day, last.day + 1):
                row = by_day.get(d, [])
                code = row[col].strip() if col < len(row) else None
                if code not in ("休", "公"):
                    lines.append(f"{no} 番 {month}/{d} 假別待核對，登打前需確認公或休。")
                    continue
                day = month_start.replace(day=d).strftime("%Y/%m/%d")
                days[no][day] = self._rotation_kind(data, day) if code == "休" else "公假"
            dates = [key[5:] for key, kind in days[no].items() if kind == "公假"]
            if dates:
                lines.append(f"公假：{no}（{training}）  " + "、".join(dates) + f"  共 {len(dates)} 天")
            rotation = self._rotation_line(no, training, days[no])
            if rotation:
                lines.append(rotation)

        reason = ""
        if deduct:
            reason = data["detail"].strip()
            mode = data["mode"]
            if not reason:
                if mode == "自動":
                    if not training:
                        mode = "連續請假"
                    elif ds <= start and end <= de and (ds, de) != (start, end):
                        mode = "訓練加請假"
                    else:
                        mode = "單純訓練"
                if mode in ("單純訓練", "訓練加請假") and training:
                    reason = training + ("加請假" if mode == "訓練加請假" else "")
                elif mode == "連續請假":
                    reason = "請假"
                elif mode == "內勤專責勤務":
                    reason = "內勤上班制度，專責值班"
                else:
                    raise ValueError("請填寫扣除事由。")
                if reason.endswith("請假") and (de - ds).days >= 6:
                    reason += "達七日以上"
            reason = self._personnel_reason(reason)
            if re.match(r"^(公假|輪休公假|搶演停休|停休)(?:[\s：:]|$)", reason):
                raise ValueError("扣除事由不可使用假別標籤。")
            fmt = "%Y/%m/%d" if ds.year != de.year else "%m/%d"
            lines.insert(0, "扣除人力情形：" + "、".join(f"{no}（{reason}）" for no in people)
                         + f"  {ds:{fmt}}–{de:{fmt}}  共 {(de - ds).days + 1} 天")
        summary = "\n".join(lines)
        if deduct:
            lines.append("線上表單")
            lines.extend(_deduction_line(role + " " + "、".join(names), ds, de, reason)
                         for role, names in roles.items())
        return {"days": days, "reason": reason, "input": data, "summary": summary,
                "preview": "\n".join(lines)}

    def save_training(self, plan, record_id):
        data = plan["input"]
        ranges = []
        if data["training"]:
            ranges.append((data["start"], data["end"]))
        if data["deduct"]:
            ranges.append((data["ds"], data["de"]))
        saved = {k: plan[k] for k in ("days", "reason", "input", "summary")}
        return self.save_personnel_deduction(data["people"], min(a for a, b in ranges),
                                              max(b for a, b in ranges), data["training"] or plan["reason"],
                                              record_id, plan=saved)

    @staticmethod
    def _active_rows(rows, target):
        for row in rows:
            if not row["start_date"] <= target <= row["end_date"]:
                continue
            if "plan" not in row:
                yield row
                continue
            plan = row["plan"]
            data = plan["input"]
            if data["deduct"] and data["ds"] <= target <= data["de"]:
                yield dict(row, start_date=data["ds"], end_date=data["de"], reason=plan["reason"])
            for no in row["people"]:
                kind = plan["days"].get(no, {}).get(target)
                if data["training"] and data["start"] <= target <= data["end"] and not kind:
                    raise DutySheetValidationError(f"{no} 番 {target} 訓練假別尚未核對。")
                if kind and kind != "輪休":
                    yield dict(row, people=[no], start_date=target, end_date=target,
                               reason=kind + "：" + data["training"])

    def _read_personnel_deductions(self) -> list[dict]:
        path = self.personnel_deductions_path
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if (not isinstance(payload, dict) or type(payload.get("schema_version")) is not int
                    or payload["schema_version"] != 1 or not isinstance(payload.get("records"), list)):
                raise ValueError("schema")
            records, ids = [], set()
            for row in payload["records"]:
                if not isinstance(row, dict):
                    raise ValueError("record")
                record_id = row["id"]
                if (not isinstance(record_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", record_id)
                        or record_id in ids):
                    raise ValueError("id")
                start, end = self._personnel_date(row["start_date"]), self._personnel_date(row["end_date"])
                if start > end:
                    raise ValueError("date order")
                records.append({"id": record_id, "people": self._personnel_people(row["people"]),
                                "start_date": start, "end_date": end, "reason": self._personnel_reason(row["reason"])})
                if "plan" in row:
                    plan = row["plan"]
                    if not isinstance(plan, dict) or not isinstance(plan["days"], dict) or not isinstance(plan["input"], dict):
                        raise ValueError("plan")
                    data = plan["input"]
                    if (not isinstance(plan["summary"], str) or type(data["deduct"]) is not bool
                            or self._personnel_people(data["people"]) != records[-1]["people"]):
                        raise ValueError("plan fields")
                    if data["deduct"]:
                        self._personnel_reason(plan["reason"])
                        if self._personnel_date(data["ds"]) > self._personnel_date(data["de"]):
                            raise ValueError("deduction period")
                    if data["training"]:
                        self._personnel_reason(data["training"])
                        first = datetime.strptime(data["start"], "%Y/%m/%d")
                        last = datetime.strptime(data["end"], "%Y/%m/%d")
                        if first > last:
                            raise ValueError("training period")
                        for no in records[-1]["people"]:
                            daily = plan["days"][no]
                            if (not isinstance(daily, dict)
                                    or any(not first <= datetime.strptime(key, "%Y/%m/%d") <= last for key in daily)
                                    or any(kind not in ("公假", "輪休公假", "輪休") for kind in daily.values())):
                                raise ValueError("training days")
                            # 舊版把扣除期間的休也存成輪休公假，讀取時依原設定還原。
                            for day, kind in daily.items():
                                if kind in ("輪休", "輪休公假"):
                                    daily[day] = self._rotation_kind(data, day)
                            rotation = self._rotation_line(no, data["training"], daily)
                            plan["summary"] = "\n".join(
                                rotation if line.startswith(f"輪休公假：{no}（") else line
                                for line in plan["summary"].splitlines()
                                if rotation or not line.startswith(f"輪休公假：{no}（"))
                    records[-1]["plan"] = plan
                ids.add(record_id)
            return records
        except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
            raise DutySheetValidationError("人力扣除設定無法讀取，未覆寫原檔。") from exc

    def _write_personnel_deductions(self, records: list[dict]) -> None:
        path = self.personnel_deductions_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix="duty-personnel-", suffix=".tmp", dir=path.parent)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump({"schema_version": 1, "records": records}, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            raise DutySheetValidationError("人力扣除設定無法儲存，原有內容未變更。") from exc

    def load_personnel_deductions(self, now: datetime | None = None, *, include_expired: bool = False) -> list[dict]:
        today = (now or datetime.now()).strftime("%Y/%m/%d")
        with DUTY_PERSONNEL_LOCK:
            return [row for row in self._read_personnel_deductions() if include_expired or row["end_date"] >= today]

    def save_personnel_deduction(self, people: str, start_date: str, end_date: str,
                                reason: str, record_id: str = "", *, plan=None) -> list[dict]:
        start, end = self._personnel_date(start_date), self._personnel_date(end_date)
        if start > end:
            raise DutySheetValidationError("結束日不能早於起始日。")
        normalized = {"id": record_id or str(uuid4()), "people": self._personnel_people(people),
                      "start_date": start, "end_date": end, "reason": self._personnel_reason(reason)}
        if plan is not None:
            normalized["plan"] = plan
        with DUTY_PERSONNEL_LOCK:
            records = self._read_personnel_deductions()
            if record_id and not any(row["id"] == record_id for row in records):
                raise DutySheetValidationError("這筆人力扣除已不存在，請重新載入。")
            records = [normalized if row["id"] == record_id else row for row in records]
            if not record_id:
                records.append(normalized)
            self._write_personnel_deductions(records)
            return self.load_personnel_deductions()

    def remove_personnel_deduction(self, record_id: str) -> list[dict]:
        with DUTY_PERSONNEL_LOCK:
            records = self._read_personnel_deductions()
            if not record_id or not any(row["id"] == record_id for row in records):
                raise DutySheetValidationError("這筆人力扣除已不存在，請重新載入。")
            self._write_personnel_deductions([row for row in records if row["id"] != record_id])
            return self.load_personnel_deductions()

    def _personnel_snapshot(self, target_date: str, *, source_records: list[dict] | None = None) -> tuple[tuple[tuple[str, ...], str], ...]:
        target = self._personnel_date(target_date)
        records = []
        if source_records is None:
            source_records = self.load_personnel_deductions(include_expired=True)
        for row in self._active_rows(source_records, target):
            reason = row["reason"]
            if "plan" not in row and re.fullmatch(r"請假(?:(?:達)?(?:七|7)[日天]以上)?", reason):
                start = datetime.strptime(row["start_date"], "%Y/%m/%d")
                end = datetime.strptime(row["end_date"], "%Y/%m/%d")
                if (end - start).days >= 6:
                    reason = f"{start:%m/%d}-{end:%m/%d} 請假達七日以上"
            records.append((tuple(row["people"]), reason))
        return tuple(records)

    def _personnel_detail_snapshot(self, target_date: str, *, source_records: list[dict] | None = None) -> tuple[tuple[tuple[str, ...], str, str, str], ...]:
        target = self._personnel_date(target_date)
        if source_records is None:
            source_records = self.load_personnel_deductions(include_expired=True)
        return tuple((tuple(row["people"]), row["start_date"], row["end_date"], row["reason"])
                     for row in self._active_rows(source_records, target))

    def _record_annotation_request(self, request: DutySheetRequest) -> None:
        path = self.package_root / "runtime_outputs" / "duty_annotation_request.json"
        try:
            records = [{"people": list(people), "reason": reason}
                       for people, reason in request.personnel_deductions or ()]
            payload = {
                "schema_version": 1,
                "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "target_date": request.target_date,
                "deduction_count": len(records),
                "person_count": len({number for row in records for number in row["people"]}),
                "personnel_deductions": records,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix="duty-annotation-", suffix=".tmp", dir=path.parent)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except (OSError, TypeError, ValueError) as exc:
            raise DutySheetExecutionError(
                "勤務附記診斷紀錄無法儲存，尚未執行正式登打。", failure_stage="preflight"
            ) from exc

    def load_defaults(self, now: datetime | None = None) -> DutySheetDefaults:
        config = self._load_legacy_display_config()
        last = config.get("last_selection", {}) if isinstance(config.get("last_selection"), dict) else {}
        options = config.get("car_options", {}) if isinstance(config.get("car_options"), dict) else {}
        notification = config.get("notification", {}) if isinstance(config.get("notification"), dict) else {}
        workbook = self._resolve_workbook(str(last.get("workbook_path", "") or ""))
        target = parse_roc_date(business_roc_date(now or datetime.now())) + timedelta(days=1)
        return DutySheetDefaults(
            workbook_path=str(workbook) if workbook else "",
            target_date=target.strftime("%Y/%m/%d"),
            attack=str(last.get("attack", "") or ""),
            stop=str(last.get("stop", "") or ""),
            amb1=str(last.get("amb1", "") or ""),
            amb2=str(last.get("amb2", "") or ""),
            attack_options=self._string_options(options.get("attack", [])),
            stop_options=self._string_options(options.get("stop", [])),
            amb_options=self._string_options(options.get("amb", [])),
            notification_enabled=bool(notification.get("enabled", False)),
        )

    @staticmethod
    def _has_complete_saved_display_config(config: dict) -> bool:
        last = config.get("last_selection")
        options = config.get("car_options")
        notification = config.get("notification")
        return (
            isinstance(last, dict)
            and all(key in last for key in ("attack", "stop", "amb1", "amb2"))
            and isinstance(options, dict)
            and all(isinstance(options.get(key), list) for key in ("attack", "stop", "amb"))
            and isinstance(notification, dict)
        )

    def _load_legacy_display_config(self) -> dict:
        """Read complete saved display settings without loading the legacy GUI on first use."""

        saved_config = self._read_config()
        if self._has_complete_saved_display_config(saved_config):
            return saved_config

        try:
            legacy = self.module_loader(self.project_dir)
            with legacy_workdir(self.project_dir):
                config = legacy.load_config()
        except Exception:
            return self._read_config()
        return config if isinstance(config, dict) else self._read_config()

    def add_vehicle_option(self, group: str, code: str, plate: str) -> str:
        group = str(group or "").strip()
        code = str(code or "").strip()
        plate = str(plate or "").strip()
        if group not in ("attack", "stop", "amb"):
            raise DutySheetValidationError("車輛類型不正確。")
        if not code or not plate:
            raise DutySheetValidationError("請輸入車輛代號與車牌號碼。")

        value = f"{code}/{plate}"
        config = self._read_config(for_update=True)
        options = config.setdefault("car_options", {})
        hidden_options = config.setdefault("hidden_car_options", {})
        values = options.setdefault(group, [])
        hidden_values = hidden_options.setdefault(group, [])
        if value in hidden_values:
            hidden_values.remove(value)
        if value not in values:
            values.append(value)
        self._write_config(config)
        return value

    def remove_vehicle_option(self, group: str, value: str) -> str:
        group = str(group or "").strip()
        value = str(value or "").strip()
        if group not in ("attack", "stop", "amb"):
            raise DutySheetValidationError("車輛類型不正確。")
        if not value:
            raise DutySheetValidationError("請選擇要移除的車輛。")

        config = self._read_config(for_update=True)
        options = config.setdefault("car_options", {})
        hidden_options = config.setdefault("hidden_car_options", {})
        values = options.setdefault(group, [])
        if value not in values:
            raise DutySheetValidationError(f"車輛清單中沒有：{value}")
        values.remove(value)
        hidden_values = hidden_options.setdefault(group, [])
        if value not in hidden_values:
            hidden_values.append(value)

        fallback = str(values[0]) if values else ""
        last = config.setdefault("last_selection", {})
        fields = (
            ("attack",)
            if group == "attack"
            else ("stop",)
            if group == "stop"
            else ("amb1", "amb2")
        )
        for field_name in fields:
            if str(last.get(field_name, "") or "").strip() == value:
                last[field_name] = fallback
        self._write_config(config)
        return value

    def validate(self, request: DutySheetRequest) -> DutySheetRequest:
        if not request.user_id.strip() or not request.password:
            raise DutySheetValidationError("請先完成勤務系統登入。")
        workbook = Path(request.workbook_path) if request.automatic else self._resolve_workbook(request.workbook_path)
        if workbook is None or not workbook.is_file() or workbook.suffix.lower() not in (".xlsx", ".xlsm"):
            raise DutySheetValidationError("請選擇有效的勤務表 Excel 檔案（.xlsx 或 .xlsm）。")
        try:
            datetime.strptime(request.target_date.strip(), "%Y/%m/%d")
        except ValueError as exc:
            raise DutySheetValidationError("日期格式必須是 YYYY/MM/DD。") from exc
        missing = [
            label
            for label, value in (
                ("攻擊車", request.attack),
                ("指揮車", request.stop),
                ("救護車 1", request.amb1),
                ("救護車 2", request.amb2),
            )
            if not str(value or "").strip()
        ]
        if missing:
            raise DutySheetValidationError(f"請選擇：{'、'.join(missing)}。")
        records = (self.load_personnel_deductions(include_expired=True)
                   if request.personnel_deductions is None or request.personnel_deduction_details is None else None)
        if records:
            self._resolve_training_day(records, self._personnel_date(request.target_date), workbook)
        deductions = (self._personnel_snapshot(request.target_date, source_records=records)
                      if request.personnel_deductions is None else request.personnel_deductions)
        deduction_details = (self._personnel_detail_snapshot(request.target_date, source_records=records)
                             if request.personnel_deduction_details is None
                             else request.personnel_deduction_details)
        return DutySheetRequest(
            user_id=request.user_id.strip(),
            password=request.password,
            workbook_path=str(workbook),
            target_date=request.target_date.strip(),
            attack=request.attack.strip(),
            stop=request.stop.strip(),
            amb1=request.amb1.strip(),
            amb2=request.amb2.strip(),
            notification_enabled=bool(request.notification_enabled),
            automatic=request.automatic,
            workbook_signature=request.workbook_signature,
            personnel_deductions=deductions,
            personnel_deduction_details=deduction_details,
            browser_window_rect=request.browser_window_rect,
        )

    def prepare_automatic_request(self, user_id: str, password: str, target_date: str) -> DutySheetRequest:
        """Runs in a worker: use only the existing saved selection, never a bundled sample."""
        config = self._read_config(for_update=True)
        last = config.get("last_selection", {})
        if not isinstance(last, dict):
            raise DutySheetValidationError("請先手動選取一次勤務表。")
        workbook = self.resolve_automatic_workbook(str(last.get("workbook_path", "") or ""), target_date)
        stat = workbook.stat()
        return self.validate(DutySheetRequest(
            user_id, password, str(workbook), parse_roc_date(target_date).strftime("%Y/%m/%d"),
            *(str(last.get(key, "") or "") for key in ("attack", "stop", "amb1", "amb2")),
            notification_enabled=bool(config.get("notification", {}).get("enabled", False)),
            automatic=True, workbook_signature=WorkbookSignature(stat.st_size, stat.st_mtime_ns),
        ))

    def resolve_automatic_workbook(self, saved_path: str, target_date: str, *, record_selection: bool = True) -> Path:
        target = parse_roc_date(target_date)
        if not saved_path.strip():
            raise DutySheetValidationError("尚無前一次選取的勤務表，請手動選取檔案。")
        saved = Path(saved_path)
        if not saved.is_absolute():
            saved = self.project_dir / saved
        candidates = []

        def inspect(path: Path) -> bool:
            try:
                stat = path.stat()
                self._validate_automatic_workbook(path, target)
                if path.stat().st_mtime_ns != stat.st_mtime_ns:
                    raise DutySheetValidationError("檔案正在修改")
            except Exception as exc:
                reason = str(exc) if isinstance(exc, DutySheetValidationError) else "檔案無法讀取"
                candidates.append({"file": str(path), "valid": False, "reason": reason})
                return False
            candidates.append({"file": str(path), "valid": True, "modified_ns": stat.st_mtime_ns})
            return True

        if inspect(saved):
            if record_selection:
                self._record_workbook_selection(target_date, candidates, saved)
            return saved
        month_match = re.fullmatch(r"0?(\d{1,2})月", saved.parent.name)
        year_match = re.fullmatch(r"(\d{3,4})(年)?", saved.parent.parent.name)
        if month_match and year_match:
            suffix = year_match.group(2) or ""
            root = saved.parent.parent.parent
            folder = root / f"{target.year - 1911}{suffix}" / f"{target.month}月"
            if not folder.is_dir():
                padded = root / f"{target.year - 1911}{suffix}" / f"{target.month:02d}月"
                folder = padded if padded.is_dir() else folder
        else:
            folder = saved.parent
        try:
            paths = sorted(folder.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            if record_selection:
                self._record_workbook_selection(target_date, candidates, None)
            raise DutySheetValidationError("勤務表資料夾無法讀取，請確認網路路徑或手動選檔。") from exc
        for path in paths:
            if path == saved or not self._automatic_filename_allowed(path):
                continue
            if "新坡" in path.stem and "勤務表" in path.stem:
                inspect(path)
        valid = sorted((row for row in candidates if row["valid"]), key=lambda row: row["modified_ns"], reverse=True)
        selected = None
        error = "找不到年月、日期分頁及必要欄位皆正確的勤務表，請手動選取。"
        if valid:
            if len(valid) > 1 and valid[0]["modified_ns"] == valid[1]["modified_ns"]:
                error = "多份勤務表修改時間相同，請手動選取，未自行猜測。"
            else:
                selected = Path(valid[0]["file"])
        if record_selection:
            self._record_workbook_selection(target_date, candidates, selected)
        if selected is None:
            raise DutySheetValidationError(error)
        return selected

    @staticmethod
    def _automatic_filename_allowed(path: Path) -> bool:
        return (path.suffix.lower() == ".xlsm" and not path.name.startswith("~$")
                and not re.search(r"備份|舊版|副本|複製|暫存|backup|copy|old|temp", path.stem, re.I))

    def _validate_automatic_workbook(self, path: Path, target: datetime, *, manual: bool = False) -> None:
        from openpyxl import load_workbook
        if not manual and not self._automatic_filename_allowed(path):
            raise DutySheetValidationError("不是可用的 .xlsm 勤務表或屬於備份檔")
        with path.open("rb") as source:
            workbook = load_workbook(source, read_only=True, data_only=True, keep_links=False)
            try:
                title = f"{target.day}號"
                if title not in workbook.sheetnames:
                    raise DutySheetValidationError("缺少目標日期分頁")
                sheet = workbook[title]
                header = list(sheet.iter_rows(min_row=1, max_row=6, max_col=99, values_only=True))
                texts = [re.sub(r"\s+", "", str(value or "")) for row in header[4:6] for value in row]
                required = ("值班", "休息", "備勤緊急救護", "備勤救災", "指揮官")
                if any(not any(label in text for text in texts) for label in required):
                    raise DutySheetValidationError("缺少勤務表必要欄位")
                periods = []
                for text in [path.stem] + [str(value or "") for row in header[:4] for value in row]:
                    for match in re.finditer(r"(?<!\d)(\d{3,4})年\s*(\d{1,2})月", text):
                        year, month = map(int, match.groups())
                        periods.append((year + 1911 if year < 1911 else year, month))
                for row in header[:4]:
                    for value in row:
                        if isinstance(value, datetime):
                            periods.append((value.year, value.month))
                year_folder = re.fullmatch(r"(\d{3,4})年?", path.parent.parent.name)
                month_folder = re.fullmatch(r"(\d{1,2})月", path.parent.name)
                if year_folder and month_folder:
                    year = int(year_folder.group(1))
                    periods.append((year + 1911 if year < 1911 else year, int(month_folder.group(1))))
                if not periods or any(period != (target.year, target.month) for period in periods):
                    raise DutySheetValidationError("無法確認目標年月或年月不符")
            finally:
                workbook.close()

    def _report_context(
        self, request: DutySheetRequest, *, recalculated_workbook: bytes | None = None,
    ) -> tuple[frozenset[int] | None, str]:
        from openpyxl import load_workbook
        from openpyxl.utils.exceptions import InvalidFileException

        previous = duty_sheet_report_date(request.target_date)
        path = Path(request.workbook_path)
        same_workbook = previous.month == int(request.target_date[5:7])
        try:
            if same_workbook:
                self._validate_automatic_workbook(path, previous, manual=True)
            else:
                target = f"{previous.year - 1911:03d}{previous:%m%d}"
                path = self.resolve_automatic_workbook(str(path), target, record_selection=False)
            source_file = (
                BytesIO(recalculated_workbook)
                if same_workbook and recalculated_workbook is not None
                else path.open("rb")
            )
            with source_file as source:
                workbook = load_workbook(source, data_only=True, keep_links=False)
                try:
                    sheet = workbook[f"{previous.day}號"]
                    commander = daily_commander_from_role_summary(sheet)
                    if commander is not None:
                        if not commander:
                            return None, ""
                        try:
                            officer = _workbook_report_officer(workbook, sheet, commander)
                        except ValueError:
                            officer = ""
                        return frozenset({commander}), officer
                    header = next(sheet.iter_rows(min_row=6, max_row=6, max_col=99, values_only=True), ())
                    columns = [index for index, value in enumerate(header, start=1)
                               if re.sub(r"\s+", "", str(value or "")) == "指揮官"]
                    if len(columns) != 1:
                        return None, ""
                    column = columns[0]
                    commanders = set()
                    for (value,) in sheet.iter_rows(min_row=10, max_row=33, min_col=column, max_col=column,
                                                     values_only=True):
                        tokens = re.split(r"[\s,，、.．]+", str(value or "").strip())
                        for token in filter(None, tokens):
                            if not re.fullmatch(r"[0-9]{1,4}", token):
                                return None, ""
                            commanders.add(int(token))
                    return frozenset(commanders - {0}) or None, ""
                finally:
                    workbook.close()
        except (OSError, ValueError, KeyError, BadZipFile, InvalidFileException, ParseError):
            return None, ""

    def _record_workbook_selection(self, target_date: str, candidates: list[dict], selected: Path | None) -> None:
        path = self.package_root / "runtime_outputs" / "daily_workbook_selection.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "target_date": target_date, "checked_at": datetime.now().isoformat(),
            "candidates": candidates, "selected": str(selected) if selected else "",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)

    @staticmethod
    def _brigade_values(workbook, target_date, details):
        records = [{"people": list(people), "start_date": start, "end_date": end, "reason": reason}
                   for people, start, end, reason in details or ()]
        return build_brigade_form_draft(workbook, target_date, records)

    def preview_outputs(self, path, target_date, record_id):
        """Read one workbook snapshot without opening a browser or recording a submission."""
        from openpyxl import load_workbook

        records = [row for row in self.load_personnel_deductions(include_expired=True)
                   if record_id and row["id"] == record_id]
        if len(records) != 1:
            raise DutySheetValidationError("這筆設定已變更，請重新整理後再預覽。")
        row = records[0]
        target_date = target_date.strip()
        if not row["start_date"] <= target_date <= row["end_date"]:
            target_date = row["start_date"]
        target = datetime.strptime(self._personnel_date(target_date), "%Y/%m/%d")
        source = Path(path.strip())
        plan = row.get("plan")
        pending = []
        if plan:
            data = plan["input"]
            if data["training"] and data["start"] <= target_date <= data["end"]:
                # Only use the saved roster. Unknown days must not trigger a login or imply public leave.
                pending = [no for no in row["people"] if not plan["days"][no].get(target_date)]
                if pending:
                    days = {no: dict(values) for no, values in plan["days"].items()}
                    for no in pending:
                        days[no][target_date] = "假別待核對"
                    records = [dict(row, plan=dict(plan, days=days))]
        deductions = self._personnel_snapshot(target_date, source_records=records)
        details = self._personnel_detail_snapshot(target_date, source_records=records)

        def estimate(message):
            lines = ["試算（待核對）　" + message]
            notes = []
            for (people, label), (_, first, last, reason) in zip(deductions, details):
                names = "、".join(people) + "番"
                leave = re.match(r"^(公假|輪休公假|搶演停休|停休|假別待核對)(?:[\s：:]|$)", reason)
                lines.append(f"{names}　{label}" if leave else f"扣除人力：{names}（{label}）")
                if not leave:
                    notes.append(_deduction_line(names, datetime.strptime(first, "%Y/%m/%d"),
                                                 datetime.strptime(last, "%Y/%m/%d"), reason))
            if not deductions:
                lines.append("此日沒有附記。")
            form = ("試算（姓名與職稱待核對）\n" + "\n".join(notes)
                    if notes else "這筆設定不填入表單備註。")
            return "\n".join(lines), form

        if pending:
            return estimate("訓練假別尚未核對")
        if not source.is_file() or source.suffix.lower() not in (".xlsx", ".xlsm"):
            return estimate("尚無對應的勤務表")
        before = source.stat()
        try:
            self._validate_automatic_workbook(source, target, manual=True)
        except DutySheetValidationError as exc:
            return estimate(str(exc))
        workbook = load_workbook(BytesIO(source.read_bytes()), data_only=True, keep_links=False)
        try:
            sheet = workbook[f"{target.day}號"]
            legacy = self.module_loader(self.project_dir)
            if legacy.daily_sheet_formula_issues(sheet):
                return estimate("勤務表有公式錯誤，請先在 Excel 重算並儲存。")
            try:
                duty = legacy.preview_annotation(workbook, sheet, target.day, deductions) or "（留白）"
            except ValueError as exc:
                duty = "無法產生附記\n" + str(exc)
            try:
                draft = self._brigade_values(workbook, target_date, details)
                form = draft["values"]["notes"] or "這筆設定不填入表單備註。"
            except ValueError as exc:
                form = "無法產生大隊表單\n" + str(exc)
            after = source.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise DutySheetValidationError("預覽期間勤務表已變更，請重新預覽。")
            return duty, form
        finally:
            workbook.close()

    def prepare_brigade_form(
        self, request: DutySheetRequest, *, recalculated_workbook: bytes | None = None,
    ) -> tuple[dict, WorkbookSignature]:
        from openpyxl import load_workbook

        path = Path(request.workbook_path)
        target = datetime.strptime(request.target_date, "%Y/%m/%d")
        before = path.stat()
        self._validate_automatic_workbook(path, target, manual=True)
        data = path.read_bytes() if recalculated_workbook is None else recalculated_workbook
        after = path.stat()
        signature = WorkbookSignature(after.st_size, after.st_mtime_ns)
        if WorkbookSignature(before.st_size, before.st_mtime_ns) != signature:
            raise ValueError("勤務表讀取期間已變更，請重新確認表單。")
        workbook = load_workbook(BytesIO(data), data_only=True, keep_links=False)
        try:
            return self._brigade_values(workbook, request.target_date, request.personnel_deduction_details), signature
        finally:
            workbook.close()

    def confirmation_summary(self, request: DutySheetRequest) -> str:
        deductions = "\n".join(f"{'、'.join(people)} {reason}"
                               for people, reason in request.personnel_deductions or ()) or "無"
        return (
            f"日期：{request.target_date}\n"
            f"Excel：{Path(request.workbook_path).name}\n"
            f"車輛：{request.attack}、{request.stop}、{request.amb1}、{request.amb2}\n"
            f"人力及假別設定：\n{deductions}\n\n"
            "確認後將登入正式勤務系統並執行勤務表登打。"
        )

    def execute(
        self,
        request: DutySheetRequest,
        *,
        status_callback: Callable[[str], None] | None = None,
        stage_callback: Callable[[str], None] | None = None,
    ) -> str:
        stage = "preflight"
        annotation_report: dict = {}
        recalculated_workbook: bytes | None = None

        def report_stage(value: str) -> None:
            nonlocal stage
            stage = value
            if stage_callback is not None:
                stage_callback(value)

        def record_annotation(report: dict) -> None:
            if (not isinstance(report, dict) or set(report) != {"text", "verification", "target_date", "deduction_count"}
                    or not isinstance(report["text"], str) or len(report["text"]) > 8000
                    or report["verification"] not in ("prepared", "verified")
                    or report["target_date"] != request.target_date
                    or type(report["deduction_count"]) is not int or report["deduction_count"] < 0):
                raise DutySheetExecutionError("勤務附記回報格式不正確或超過長度限制。", failure_stage=stage,
                                              annotation_report=annotation_report)
            annotation_report.clear()
            annotation_report.update(report)

        def record_recalculated_workbook(data: bytes) -> None:
            nonlocal recalculated_workbook
            recalculated_workbook = data

        report_stage(stage)
        request = self.validate(request)
        self._record_annotation_request(request)
        if request.automatic:
            stat = Path(request.workbook_path).stat()
            if request.workbook_signature != WorkbookSignature(stat.st_size, stat.st_mtime_ns):
                raise DutySheetValidationError("勤務表選取後已變更，請人工確認後重新登打。")
        if not (self.project_dir / LEGACY_SCRIPT_NAME).is_file():
            raise DutySheetExecutionError("找不到勤務表自動化模組。")
        brigade_draft = None
        brigade_error = ""
        brigade_signature = None
        try:
            stat = Path(request.workbook_path).stat()
            initial_brigade_signature = WorkbookSignature(stat.st_size, stat.st_mtime_ns)
        except OSError:
            initial_brigade_signature = None
            brigade_error = "無法確認大隊表單的勤務表來源。"
        report_stage("config_load")
        legacy: ModuleType | None = self.module_loader(self.project_dir)
        errors: list[str] = []
        successes: list[str] = []
        try:
            with legacy_workdir(self.project_dir):
                current_config = legacy.load_config()
                notification = dict(current_config.get("notification", {}))
                notification["enabled"] = request.notification_enabled
                if not request.automatic:
                    legacy.save_config(
                        request.cars_config,
                        login_settings=dict(current_config.get("login", {})),
                        notification_settings=notification,
                        car_options=current_config.get("car_options", {}),
                        hidden_car_options=current_config.get("hidden_car_options", {}),
                    )
                selected_date = datetime.strptime(request.target_date, "%Y/%m/%d")
                target_date = legacy.convert_to_minguo(selected_date)
                result = legacy.start_automation(
                    request.user_id,
                    request.password,
                    target_date,
                    request.workbook_path,
                    request.cars_config,
                    status_callback=status_callback,
                    success_callback=successes.append,
                    error_callback=errors.append,
                    show_dialogs=False,
                    close_driver=True,
                    keep_browser_open_on_success=True,
                    raise_errors=True,
                    stage_callback=report_stage,
                    personnel_deductions=request.personnel_deductions,
                    annotation_callback=record_annotation,
                    recalculated_workbook_callback=record_recalculated_workbook,
                    **({"browser_window_rect": request.browser_window_rect} if request.browser_window_rect else {}),
                )
        except DutySheetValidationError:
            raise
        except Exception as exc:
            raise DutySheetExecutionError(
                "帳號或密碼錯誤，已停止登入。" if getattr(exc, "error_code", "") == "invalid_credentials"
                else str(exc) or "勤務表登打失敗。",
                failure_stage=stage,
                annotation_report=annotation_report,
                error_code=getattr(exc, "error_code", "unknown"),
            ) from exc
        finally:
            if legacy is not None and hasattr(legacy, "_runtime_status_callback"):
                legacy._runtime_status_callback = None
        if result is not True:
            raise DutySheetExecutionError(
                errors[-1] if errors else "勤務表登打未完成。",
                failure_stage=stage,
                annotation_report=annotation_report,
            )
        if initial_brigade_signature is not None:
            try:
                stat = Path(request.workbook_path).stat()
                if initial_brigade_signature != WorkbookSignature(stat.st_size, stat.st_mtime_ns):
                    brigade_error = "勤務表執行期間已變更，請重新確認大隊表單資料。"
                else:
                    brigade_draft, brigade_signature = self.prepare_brigade_form(
                        request, recalculated_workbook=recalculated_workbook
                    )
                    if brigade_signature != initial_brigade_signature:
                        brigade_draft = None
                        brigade_error = "勤務表執行期間已變更，請重新確認大隊表單資料。"
            except (DutySheetValidationError, ValueError) as exc:
                brigade_draft = None
                brigade_error = str(exc) or "無法產生大隊表單資料。"
            except Exception:
                brigade_draft = None
                brigade_error = "無法讀取大隊表單所需的勤務表資料。"
        selection_warning = ""
        if request.automatic:
            try:
                with legacy_workdir(self.project_dir):
                    legacy.save_config(request.cars_config)
            except Exception:
                selection_warning = "（登打成功，但前一次檔案設定未能保存）"
        legacy_result = successes[-1] if successes else ""
        if "勤務表截圖保存失敗" in legacy_result:
            suffix = "（截圖保存失敗）"
        elif request.notification_enabled and "LINE 截圖通知失敗" in legacy_result:
            suffix = "（LINE 截圖通知失敗）"
        else:
            suffix = ""
        commanders, officer = self._report_context(request, recalculated_workbook=recalculated_workbook)
        return DutySheetResult(
            f"勤務表已登打完成：{target_date}{suffix}{selection_warning}",
            annotation_report=annotation_report,
            report_commanders=commanders, report_officer=officer,
            brigade_form_draft=brigade_draft, brigade_form_error=brigade_error,
        )

    def _resolve_workbook(self, value: str) -> Path | None:
        value = str(value or "").strip()
        if value:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = self.project_dir / candidate
            if candidate.is_file():
                return candidate.resolve()
        return next((path.resolve() for path in self.project_dir.glob("*.xlsm")), None)

    def _read_config(self, *, for_update: bool = False) -> dict:
        if not self.config_path.is_file():
            return {}
        try:
            loaded = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if for_update:
                raise DutySheetValidationError("勤務表設定檔無法讀取，未覆寫原檔。") from exc
            return {}
        if isinstance(loaded, dict):
            return loaded
        if for_update:
            raise DutySheetValidationError("勤務表設定檔格式不正確，未覆寫原檔。")
        return {}

    def _write_config(self, config: dict) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.config_path.with_suffix(f"{self.config_path.suffix}.tmp")
        try:
            temporary.write_text(
                json.dumps(config, ensure_ascii=False, indent=4),
                encoding="utf-8",
            )
            temporary.replace(self.config_path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise DutySheetValidationError("勤務表設定檔無法儲存。") from exc

    @staticmethod
    def _string_options(values) -> tuple[str, ...]:
        if not isinstance(values, list):
            return ()
        return tuple(str(value) for value in values if str(value).strip())
