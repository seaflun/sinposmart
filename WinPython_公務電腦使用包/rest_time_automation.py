# -*- coding: utf-8 -*-
"""Duty-base table helpers for rest-time and monthly leave entry workflows."""

from __future__ import annotations

from app_core import site_observation as _site
import json
import hashlib
import csv
import io
import re
import sys
import threading
import time
import traceback
from calendar import monthrange
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError, URLError
from uuid import uuid4

import openpyxl
from selenium.common.exceptions import NoAlertPresentException, TimeoutException, UnexpectedAlertPresentException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait
from urllib3.exceptions import HTTPError as WebDriverTransportError

from duty_rehearsal import (
    DutySessionExpiredError,
    RETAINED_BROWSER_DRIVERS,
    build_initialized_driver,
    is_duty_session_expired,
    js_click,
    login,
    open_ap,
    quit_driver,
    retain_browser_for_seconds,
)

UI_FONT = "Microsoft JhengHei UI"
UI_BG = "#f5f7fb"
UI_PANEL = "#ffffff"
UI_PANEL_TINT = "#eef6ff"
UI_BORDER = "#d7e2f0"
UI_TEXT = "#172033"
UI_MUTED = "#64748b"
UI_BLUE = "#2563eb"
UI_BLUE_HOVER = "#1d4ed8"
FONT_BODY = (UI_FONT, 12)
FONT_TITLE = (UI_FONT, 14, "bold")
FONT_BUTTON = (UI_FONT, 12, "bold")
CTK_COMBO_STYLE = {
    "fg_color": UI_PANEL,
    "border_color": UI_BORDER,
    "button_color": "#dbeafe",
    "button_hover_color": "#bfdbfe",
    "dropdown_fg_color": "#ffffff",
    "dropdown_hover_color": "#eff6ff",
    "dropdown_text_color": UI_TEXT,
    "text_color": UI_TEXT,
}

DUTY_BASE_AP = "wap119.RPS105010"
REST_TIME_CONFIG = Path(__file__).resolve().with_name("rest_time_automation_config.json")
RETAINED_DRIVERS = RETAINED_BROWSER_DRIVERS
MONTHLY_BASE_SHEET_ID = "1m-zy4KNR8_GMO94dYtFotyWPIvuT_tt32J9l7hhGZt0"
MONTHLY_BASE_SHEET_GID = "1587057625"
PREVIOUS_BASE_GID = "1266709343"
HISTORY_BASE_GID = "649436300"
MONTHLY_BASE_EXPORT_URL = "https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?{query}"
MONTHLY_BASE_SYMBOLS = {
    "": "",
    "休": "○",
    "月": "⊙",
    "請": "△",
    "補": "補",
    "超": "補",
    "公": "公",
    "消": "消",
    "喪": "喪",
    "心": "❤",
}
MONTHLY_BASE_HOURLY_SYMBOL = re.compile(r"[休公補消喪心❤停△⊙○][0-9０-９]+")
MONTHLY_BASE_REST_SYMBOL = re.compile(r"休[0-9０-９]+")
BROWSER_CONNECTION_ERRORS = (WebDriverException, WebDriverTransportError)
FRONTEND_ERROR_MESSAGES = {
    "login_failed": "登入失敗：帳號或密碼可能已變更，請登出後重新登入系統。",
    "timeout": "網頁等待逾時：勤務系統可能登入失敗、網頁變慢，或頁面結構已變更。",
    "no_such_element": "找不到網頁元素：可能勤務系統頁面改版，或尚未成功登入。",
    "browser_error": "瀏覽器啟動或連線失敗：請關閉卡住的 Chrome 後重試。",
    "browser_session_open": "瀏覽器在登入或開啟勤務頁面時中斷：已自動使用新的工作階段重試，仍失敗請重新登入後再試。",
    "monthly_base_source_failed": "勤務基準表登打失敗：輪休基準表無法讀取，請確認網路與 Google 試算表後重試。",
    "unknown_error": "執行失敗：系統發生未預期錯誤，請查看後端日誌。",
}
LOGIN_FAILURE_MARKERS = (
    "登入失敗",
    "登入狀態失效",
    "密碼可能已變更",
    "帳號密碼有誤",
    "尚未申請帳號權限",
    "帳號或密碼",
    "重新登入",
    "login119",
    "_txtusername",
    "_txtpassword",
    "登入後元素",
    "仍停留在登入頁",
)
UNSAFE_ERROR_MARKERS = (
    "stacktrace",
    "stack trace",
    "traceback",
    "chromedriver",
    "selenium.common.exceptions",
    "session token",
    "cookie",
    "password",
)


@dataclass(frozen=True)
class RestEntry:
    duty_day: int
    start_day: int
    start_hour: int
    end_day: int
    end_hour: int

    @property
    def hours(self) -> int:
        return self.end_hour - self.start_hour + (24 if self.end_day != self.start_day else 0)

    def summary(self) -> str:
        return f"勤務{self.duty_day:02d}日：{self.start_day:02d}日 {self.start_hour:02d}:00-{self.end_day:02d}日 {self.end_hour:02d}:00，共 {self.hours} 小時"


@dataclass(frozen=True)
class RestPlan:
    roc_year: int
    month: int
    confirmed_days: frozenset[int]
    entries: tuple[RestEntry, ...]


@dataclass(frozen=True)
class RestPopupRow:
    entry: RestEntry
    recorded_hours: int
    delete_button: object | None
    calendar_matches: bool = True

    @property
    def key(self) -> tuple[RestEntry, int, bool]:
        return self.entry, self.recorded_hours, self.calendar_matches


@dataclass(frozen=True)
class PersonLink:
    name: str
    staff_no: str
    element_index: int


@dataclass(frozen=True)
class MonthlyBasePlan:
    roc_year: int
    month: int
    actor_no: str
    name: str
    day_symbols: dict[int, str]

    @property
    def days(self) -> int:
        return max(self.day_symbols, default=0)

    def filled_days(self) -> int:
        return sum(1 for value in self.day_symbols.values() if value)


class DutyBaseReadbackUnavailable(RuntimeError):
    """The website has not provided a usable saved result."""


def format_automation_error(exc: Exception) -> str:
    text = str(exc).strip()
    lowered = text.lower()
    if getattr(exc, "diagnostic_category", "") == "browser_session_open":
        return FRONTEND_ERROR_MESSAGES["browser_session_open"]
    if any(marker in lowered or marker in text for marker in LOGIN_FAILURE_MARKERS):
        return FRONTEND_ERROR_MESSAGES["login_failed"]
    if "timeoutexception" in lowered or "timeout" in lowered or "timed out" in lowered or "逾時" in text:
        return FRONTEND_ERROR_MESSAGES["timeout"]
    if "nosuchelementexception" in lowered or "no such element" in lowered or "unable to locate element" in lowered:
        return FRONTEND_ERROR_MESSAGES["no_such_element"]
    if isinstance(exc, WebDriverException):
        return FRONTEND_ERROR_MESSAGES["browser_error"]
    if "讀取固定 google 試算表失敗" in lowered or "固定 google 試算表目前不允許程式直接讀取" in text:
        return FRONTEND_ERROR_MESSAGES["monthly_base_source_failed"]
    if any(marker in lowered for marker in UNSAFE_ERROR_MARKERS):
        return FRONTEND_ERROR_MESSAGES["unknown_error"]
    if text:
        return text
    details = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    lowered_details = details.lower()
    if any(marker in lowered_details for marker in UNSAFE_ERROR_MARKERS):
        return FRONTEND_ERROR_MESSAGES["unknown_error"]
    if details:
        return details
    return FRONTEND_ERROR_MESSAGES["unknown_error"]


def log_automation_exception(context: str, exc: BaseException) -> None:
    print(f"[automation-error] {context}: {type(exc).__name__}: {exc}", file=sys.stderr)
    traceback.print_exc()


def current_roc_year_month() -> tuple[int, int]:
    today = date.today()
    return today.year - 1911, today.month


def nearby_month_options(center_month: int | None = None) -> list[str]:
    center = center_month or current_roc_year_month()[1]
    return [f"{((center + offset - 1) % 12) + 1:02d}" for offset in (-1, 0, 1)]


def selected_year_month(year_text: str, month_text: str) -> tuple[int, int]:
    try:
        roc_year = int(str(year_text).strip())
        month = int(str(month_text).strip())
    except ValueError as exc:
        raise RuntimeError("請選擇正確的年月。") from exc
    if roc_year < 1 or not 1 <= month <= 12:
        raise RuntimeError("請選擇正確的年月。")
    return roc_year, month


def format_roc_year_month(roc_year: int, month: int) -> str:
    return f"{int(roc_year)}年{int(month):02d}月"


def validate_selected_year_month(source_label: str, selected_year: int, selected_month: int, actual_year: int, actual_month: int) -> None:
    if int(selected_year) == int(actual_year) and int(selected_month) == int(actual_month):
        return
    raise RuntimeError(
        f"選擇年月為 {format_roc_year_month(selected_year, selected_month)}，"
        f"但{source_label}為 {format_roc_year_month(actual_year, actual_month)}，請確認後再執行。"
    )


def workbook_year_month(workbook_path: Path) -> tuple[int, int]:
    wb = openpyxl.load_workbook(workbook_path, data_only=True, read_only=True)
    try:
        roc_year, month, _days = workbook_date_info(wb)
        return roc_year, month
    finally:
        wb.close()


def workbook_default_year_month(workbook_path: Path) -> tuple[int, int]:
    try:
        if workbook_path.exists():
            return workbook_year_month(workbook_path)
    except Exception:
        pass
    return current_roc_year_month()


def validate_workbook_year_month(workbook_path: Path, selected_year: int, selected_month: int) -> None:
    actual_year, actual_month = workbook_year_month(workbook_path)
    validate_selected_year_month("Excel", selected_year, selected_month, actual_year, actual_month)


def extract_base_month_from_text(text: str) -> tuple[int, int] | None:
    match = re.search(r"目前編輯月份為[:：]?\s*(\d{2,3})年\s*(\d{1,2})月", str(text or ""))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))




def default_workbook_path() -> Path:
    saved = load_last_workbook_path()
    if saved and saved.exists():
        return saved
    base_dir = Path(__file__).resolve().parent
    workbooks = sorted(base_dir.glob("*.xlsm"), key=lambda item: item.stat().st_mtime, reverse=True)
    return workbooks[0] if workbooks else Path()


def validate_rest_workbook_path(workbook_path: Path) -> None:
    if workbook_path.is_file() and workbook_path.suffix.lower() in {".xlsx", ".xlsm"}:
        return
    raise RuntimeError("休息時間登打失敗：請選擇有效的勤務表 Excel 檔案（.xlsx 或 .xlsm）。")


def load_last_workbook_path() -> Path | None:
    if not REST_TIME_CONFIG.exists():
        return None
    try:
        payload = json.loads(REST_TIME_CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return None
    path = Path(str(payload.get("workbook_path", "") or ""))
    return path if str(path) else None


def save_last_workbook_path(path: Path) -> None:
    try:
        REST_TIME_CONFIG.write_text(json.dumps({"workbook_path": str(path)}, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def retain_driver(driver: object) -> None:
    retain_browser_for_seconds(driver)


def close_duty_base_browser(driver):
    try:
        quit_driver(driver)
    except BROWSER_CONNECTION_ERRORS:
        pass


def reopen_duty_base_for_readback(driver, *, headless, user_id, password, status):
    status("正在重新登入勤務系統，查詢已送出的結果。")
    close_duty_base_browser(driver)

    def initialize(reopened):
        login(reopened, user_id, password)
        open_duty_base_table(reopened)

    return build_initialized_driver(headless=headless, initialize=initialize)


def readback_with_recovery(driver, verify, reopen, failure_message):
    unavailable = (DutyBaseReadbackUnavailable, DutySessionExpiredError, *BROWSER_CONNECTION_ERRORS)
    try:
        return verify(driver)
    except unavailable:
        if reopen is None:
            raise
    try:
        reopened = reopen()
    except (RuntimeError, *BROWSER_CONNECTION_ERRORS) as exc:
        raise DutyBaseReadbackUnavailable(failure_message) from exc
    try:
        return verify(reopened)
    except unavailable as exc:
        raise DutyBaseReadbackUnavailable(failure_message) from exc


def personal_month_pair(driver, name, year, month):
    """Only the signed-in member is guaranteed to have a second row."""
    if extract_base_month_from_text(current_page_text(driver)) != (year, month):
        raise RuntimeError("網站月份已變動，已停止登打。")
    days = monthrange(year+1911, month)[1]
    from app_core.overtime_browser import BASE_ROWS_SCRIPT, parse_base
    # Run the Worker's personal-row reader in the frame of the uniquely matched name.
    rows = driver.execute_script(
        MONTHLY_BASE_ROW_SCRIPT + """
        if (!row) return [];
        return (function(person, document) {
        """ + BASE_ROWS_SCRIPT + """
        })(arguments[0], row.ownerDocument);
        """, name,
    )
    try:
        person, = parse_base(rows, days)
        if (person.name != "".join(name.split()) or
                person.role not in ("分隊長", "副分隊長", "小隊長", "副小隊長", "隊員")):
            raise ValueError
    except (ValueError, TypeError, IndexError):
        raise RuntimeError("無法唯一確認本人的職稱及當月上下兩列，已停止登打。") from None
    return person.role, person.top, person.lower, person.workdays, person.rest_total


def personal_office_rule(plan, source):
    month = f"{plan.roc_year:03}-{plan.month:02}"
    try:
        response = source(dict(action="personalOfficeRule", month=month, name=plan.name))
        rule = response["rule"]
        if (response.get("ok") is not True or response.get("name") != plan.name or rule.get("month") != month
                or not {"red", "minimum", "previous", "following"} <= rule.keys()):
            raise ValueError
        return rule
    except Exception:
        raise RuntimeError("無法核對超勤連假規則，已停止預排。") from None


def personal_preparation(plan, pair, rule=None, rows=()):
    """Initial entry follows the Worker. Existing days belong to reviewed correction."""
    from app_core import team_monthly as team
    role, upper, lower = pair[:3]
    if role == "隊員":
        kind = "隊員"
    elif role in ("分隊長", "副分隊長", "小隊長", "副小隊長"):
        kind = "幹部"
    else:
        raise RuntimeError("無法確認本人的勤務職稱，已停止預排。")
    pending = set()
    symbols = team.office_initial(plan.day_symbols, plan.roc_year, plan.month, rule, pending=pending)
    leaves, rests, held = {}, [], []
    for day, symbol in sorted(symbols.items()):
        if day in pending:
            held.append(day)
            continue
        top, low = team.compact(upper[day-1]), team.compact(lower[day-1])
        planned = () if symbol else (team.provisional(plan.roc_year, kind, day),)
        actual = tuple(row.key for row in rows if row.entry.duty_day == day)
        action = team.decide(top, low, symbol, planned, actual, None, False)
        if action == "leave":
            leaves[day] = symbol
        elif action == "insert":
            rests.append(RestEntry(**vars(planned[0])))
        elif action == "skip":
            held.append(day)
    if any(symbol.startswith("連") and day not in leaves and team.compact(upper[day-1]) != symbol
           for day, symbol in symbols.items()):
        raise RuntimeError("內勤連假與原有資料衝突，已停止預排。")
    return leaves, tuple(rests), held


def worker_rest_row(team, row):
    # Qt loads the legacy module separately. Worker comparisons need the same dataclass.
    return team.rt.RestPopupRow(team.rt.RestEntry(**vars(row.entry)), row.recorded_hours,
                                row.delete_button, row.calendar_matches)


def reviewed_rest_entries(year, month, plan, pair, rows, review):
    """Only an entire, still valid personal review may reach the existing popup writer."""
    from app_core import team_monthly as team
    no, name, kind, symbols, rests = plan
    changed = "超勤核對的姓名、假別、時段或補回資料有變動，請重新查核。"
    if (not pair or not review or len({item["day"] for item in review}) != len(review)
            or any(item["no"] != no or item["name"] != name or item["role"] != pair[0]
                   or item["day"] not in symbols or symbols[item["day"]] or not rests.get(item["day"])
                   for item in review)):
        raise RuntimeError(changed)
    rows = [worker_rest_row(team, row) for row in rows]
    rests = {day:[team.rt.RestEntry(**vars(e)) for e in entries] for day, entries in rests.items()}
    plan = no, name, kind, symbols, rests
    candidates, _ = team.compare(plan, pair, rows, {}, "rest", review=review)
    by_day = {c.day:c for c in candidates}
    chosen = {item["day"]:item for item in review}
    entries = []
    for item in sorted(review, key=lambda i:not i.get("repayment")):
        day = item["day"]
        if not team.linked_hours_match(pair, rows, item):
            raise RuntimeError(changed)
        if item.get("settled"):
            prior = {d for d, value in enumerate(pair[1][:day-1], 1) if "休0" in team.compact(value)}
            if prior != team.verified_zero_days(plan, pair, rows, item):
                raise RuntimeError(changed)
        for other in item.get("partners", [item.get("partner")]):
            if other and (other not in chosen or day not in chosen[other].get("partners", [chosen[other].get("partner")])):
                raise RuntimeError(changed)
        if item.get("changes") or item.get("exact"):
            candidate = team.calendar_change(plan, pair, rows, item)
        else:
            candidate = by_day.get(day)
            if candidate and not team.matches_review(candidate, item):
                raise RuntimeError(changed)
        if not candidate or not candidate.entries:
            raise RuntimeError(changed)
        # The GUI loads this module under its own name. Keep popup row keys in that class.
        entries.extend(RestEntry(e.duty_day, e.start_day, e.start_hour, e.end_day, e.end_hour)
                       for e in candidate.entries)
    if not team.month_safe(review, pair, year, month):
        raise RuntimeError("當月休息時數或最低時數未通過超勤檢查，已停止變更。")
    return tuple(entries)


def personal_rest_source(content, plan, name, role, request_review):
    """Recheck the same workbook and live adjustment rows as the overtime Worker."""
    from app_core.overtime import Person
    from app_core.overtime_browser import read_changes, read_schedule

    year, month = plan.roc_year, plan.month
    days = monthrange(year+1911, month)[1]
    member = Person(name, role, [""]*days, [""]*days)
    read_schedule([member], content, year, month)
    symbols = getattr(member, "_excel_leave", None)
    if member.warnings or not member.number or not symbols or len(symbols) != days:
        raise RuntimeError("Excel 輪休基準表的姓名、番號或假別無法核對，保留原紀錄。")
    query = dict(action="personalRestReview", month=f"{year:03}-{month:02}", no=int(member.number),
                 name=name, digest=hashlib.sha256(content).hexdigest())
    try:
        source = request_review(query)
    except Exception:
        raise RuntimeError("無法取得超勤查核。請確認選用同一份 Excel，並在超勤管理更新全隊查核。") from None
    if (not isinstance(source, dict) or source.get("ok") is not True or source.get("role") != role
            or any(source.get(k) != query[k] for k in ("name", "no", "month", "digest"))
            or not isinstance(source.get("review"), list)
            or not re.fullmatch(r"[\w-]{20,128}", source.get("restSheet") or "")):
        raise RuntimeError("超勤核對月份、來源或人員不一致，保留原紀錄。")
    review = source["review"]
    if not review:
        return None, []
    try:
        read_changes(source["restSheet"], [member], year, month, source.get("restEdges"), source.get("rule"))
        if any(i.get("byName") for i in review):
            history = list(csv.reader(io.StringIO(download_monthly_base_csv(HISTORY_BASE_GID))))
            historical = monthly_plan_from_rows(history_month_rows((year, month), history), "", name)
            if set(historical.day_symbols) != set(symbols):
                raise ValueError
    except Exception:
        raise RuntimeError("休息異動表或歷史姓名未能核對，保留網站紀錄。") from None
    for item in review:
        day = item["day"]
        linked = item.get("linkedChanges", [])
        linked_days = {r[0] for r in linked}
        if (member.warnings or [r for r in member.rest_changes if r[0] == day] != item.get("changes", [])
                or [r for r in member.rest_changes if r[0] in linked_days] != linked):
            raise RuntimeError("休息異動表已變動，請先更新超勤查核。")
        for proof in item.get("settled", []):
            missed, paid = proof["missed"], proof["paid"]
            if ([r for r in member.rest_changes if r[0] == missed[0]] != [missed]
                    or [r for r in member.rest_changes if r[0] == paid[0]] != [paid]
                    or not any(tuple(r) == (missed[0], len(missed[1]), missed[3], paid[0]) for r in member.rest_sheet)):
                raise RuntimeError("未休與補回紀錄無法配對，請先更新超勤查核。")
    rests = {}
    for entry in plan.entries:
        rests.setdefault(entry.duty_day, []).append(entry)
    return (int(member.number), name, "隊員" if role == "隊員" else "幹部", symbols, rests), review


@_site.observed("rest_time_automation.submit_rest_entries")
def submit_rest_entries(
    user_id: str,
    password: str,
    workbook_path: Path,
    headless: bool,
    status: Callable[[str], None] | None = None,
    keep_browser_open: bool = False,
    actor_no: str = "",
    actor_name: str = "",
    expected_roc_year: int | None = None,
    expected_month: int | None = None,
    stage_callback: Callable[[str], None] | None = None,
    review_source: Callable[[dict], dict] | None = None,
) -> str:
    status = status or (lambda _message: None)
    report_stage = stage_callback or (lambda _stage: None)
    report_stage("source_load")
    if expected_roc_year is not None and expected_month is not None:
        validate_workbook_year_month(workbook_path, expected_roc_year, expected_month)
    actor_name = str(actor_name or "").strip()
    target_name = actor_name or workbook_person_name(workbook_path, actor_no)

    content = workbook_path.read_bytes() if review_source else None
    workbook = io.BytesIO(content) if content is not None else workbook_path
    source_executor: ThreadPoolExecutor | None = None
    entries_future = None
    if target_name or actor_no:
        source_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="sinposmart-rest-source",
        )
        entries_future = source_executor.submit(
            parse_rest_entries,
            workbook,
            target_name=target_name,
            target_no=actor_no,
        )
        status("Excel 解析與瀏覽器查詢同步進行...")

    def initialize_browser(driver) -> None:
        report_stage("login")
        login(driver, user_id, password)
        status("登入完成，開啟勤務基準表...")
        report_stage("form_open")
        open_duty_base_table(driver)

    report_stage("browser_start")
    driver = None
    success = False

    def reopen_for_readback():
        nonlocal driver
        old_driver, driver = driver, None
        driver = reopen_duty_base_for_readback(
            old_driver, headless=headless, user_id=user_id, password=password, status=status,
        )
        return driver

    try:
        driver = build_initialized_driver(headless=headless, initialize=initialize_browser)
        if expected_roc_year is not None and expected_month is not None:
            status(f"切換到 {format_roc_year_month(expected_roc_year, expected_month)} 並查詢...")
            select_base_month(driver, expected_roc_year, expected_month, acknowledge_alerts=True)
        person = find_person_link(
            driver,
            user_id,
            target_no="" if actor_name else actor_no,
            target_name=target_name,
            strict_target_name=bool(target_name),
        )
        status(f"找到個人連結：{person.name}（系統儲存列 {person.staff_no}）")
        report_stage("source_load")
        if entries_future is None:
            plan = parse_rest_entries(workbook, target_name=person.name)
        else:
            plan = entries_future.result()
            if person.name.strip() != target_name.strip():
                raise RuntimeError("勤務系統與 Excel 所選的人員不一致，已停止變更。")
        if expected_roc_year is not None and expected_month is not None:
            validate_selected_year_month("Excel", expected_roc_year, expected_month, plan.roc_year, plan.month)
        else:
            select_base_month(driver, plan.roc_year, plan.month, acknowledge_alerts=True)
            person = find_person_link(driver, "", target_name=person.name, strict_target_name=True)
        if not plan.confirmed_days:
            raise RuntimeError("Excel 找不到可確認的休息時間日期，已停止變更。")
        scheduled_days = frozenset(entry.duty_day for entry in plan.entries)
        if not scheduled_days:
            return "Excel 未排定本人的休息時段，保留網站原有紀錄。"
        status(f"Excel 有排定本人休息的勤務日共 {len(scheduled_days)} 天，開始比對網頁紀錄。")
        options = {}
        if review_source:
            pair = personal_month_pair(driver, person.name, plan.roc_year, plan.month)
            status("依超勤規則核對本人休息、異動表及補回時段。")
            worker_plan, review = personal_rest_source(content, plan, person.name, pair[0], review_source)
            if not review:
                return "超勤查核沒有可直接校正的休息時段，已保留網站紀錄。"
            if (workbook_path.read_bytes() != content or
                    personal_month_pair(driver, person.name, plan.roc_year, plan.month) != pair):
                raise RuntimeError("Excel 或網站已變動，已停止登打。")
            options["reviewed"] = (worker_plan, pair, review)
            scheduled_days = frozenset(i["day"] for i in review)
        inserted, kept, deleted = synchronize_person_rest(
            driver, person, plan.roc_year, plan.month, plan.entries,
            confirmed_days=scheduled_days, status=status, report_stage=report_stage,
            reopen=reopen_for_readback, **options,
        )
        if keep_browser_open:
            retain_driver(driver)
        success = True
        if review_source:
            return f"依超勤查核校正 {len(scheduled_days)} 日，已重新查詢確認。其他日期保留原紀錄。"
        return f"完成：保留正確休息 {kept} 筆，刪除不符或重複 {deleted} 筆，新增 {inserted} 筆，已查詢核對。"
    finally:
        if source_executor is not None:
            source_executor.shutdown(wait=True)
        if driver is not None and (not keep_browser_open or not success):
            close_duty_base_browser(driver)


@_site.observed("rest_time_automation.submit_monthly_base_entries")
def submit_monthly_base_entries(
    user_id: str,
    password: str,
    actor_no: str,
    headless: bool,
    status: Callable[[str], None] | None = None,
    keep_browser_open: bool = False,
    expected_roc_year: int | None = None,
    expected_month: int | None = None,
    actor_name: str = "",
    history_actor_no: str = "",
    stage_callback: Callable[[str], None] | None = None,
    office_source: Callable[[dict], dict] | None = None,
) -> str:
    status = status or (lambda _message: None)
    report_stage = stage_callback or (lambda _stage: None)
    report_stage("source_load")
    actor_no = str(actor_no or "").strip()
    worker_preparation = office_source is not None

    source_executor = ThreadPoolExecutor(
        max_workers=1,
        thread_name_prefix="sinposmart-monthly-source",
    )
    plan_future = source_executor.submit(
        fetch_monthly_base_plan,
        history_actor_no or actor_no,
        period=(expected_roc_year, expected_month) if expected_roc_year and expected_month else None,
        actor_name=actor_name,
    )
    status("輪休基準表解析與瀏覽器查詢同步進行...")

    def initialize_browser(driver) -> None:
        report_stage("login")
        login(driver, user_id, password)
        status("登入完成，開啟勤務基準表...")
        report_stage("form_open")
        open_duty_base_table(driver)

    report_stage("browser_start")
    driver = None
    success = False

    def reopen_for_readback():
        nonlocal driver
        old_driver, driver = driver, None
        driver = reopen_duty_base_for_readback(
            old_driver, headless=headless, user_id=user_id, password=password, status=status,
        )
        return driver

    try:
        driver = build_initialized_driver(headless=headless, initialize=initialize_browser)
        if expected_roc_year is not None and expected_month is not None:
            status(f"切換到 {format_roc_year_month(expected_roc_year, expected_month)} 並查詢...")
            select_base_month(driver, expected_roc_year, expected_month, acknowledge_alerts=True)
        else:
            plan = plan_future.result()
            status(f"切換到 {plan.roc_year}年{plan.month:02d}月並查詢...")
            select_base_month(driver, plan.roc_year, plan.month, acknowledge_alerts=True)
        status("月份查詢完成，確認輪休基準表來源...")
        report_stage("source_load")
        plan = plan_future.result()
        if expected_roc_year is not None and expected_month is not None:
            validate_selected_year_month("勤務基準表", expected_roc_year, expected_month, plan.roc_year, plan.month)
        days = monthrange(plan.roc_year + 1911, plan.month)[1]
        if set(plan.day_symbols) != set(range(1, days + 1)):
            raise RuntimeError("輪休基準表缺少當月日期，無法確認全部上班日。")
        wait_for_person_name_row(driver, plan.name)
        status(f"核對本人 {plan.roc_year}年{plan.month:02d}月的輪休及其他假別。")
        report_stage("monthly_compare")
        current = read_monthly_base_row(driver, plan.name, days)
        current_leave = monthly_day_symbols(current)
        if worker_preparation:
            pair = personal_month_pair(driver, plan.name, plan.roc_year, plan.month)
            if [current[d] for d in range(1, days+1)] != pair[1]:
                raise RuntimeError("勤務基準表於核對期間已變動。")
            rule = personal_office_rule(plan, office_source)
            from app_core import team_monthly as team
            main = driver.current_window_handle
            existing = team.popup(driver, plan.name, plan.roc_year, plan.month)
            close_current_popup(driver, main)
            changed, workday_rest, held = personal_preparation(plan, pair, rule, existing)
            if held:
                status("保留已登打、有衝突或待核的日期：" + "、".join(map(str, held)) + " 日。")
            conflicting_days = frozenset()
        else:
            conflicting_days = frozenset(
                day for day, holiday in plan.day_symbols.items()
                if holiday and (current_leave[day] != holiday or MONTHLY_BASE_REST_SYMBOL.search(current[day]))
            )
        if conflicting_days:
            status("核對休假日，清除與整日假別衝突的休息紀錄。")
            person = find_person_link(driver, user_id, target_name=plan.name, strict_target_name=True)
            _, _, deleted = synchronize_person_rest(
                driver, person, plan.roc_year, plan.month, (), confirmed_days=conflicting_days,
                status=status, report_stage=report_stage, reopen=reopen_for_readback,
            )
            if deleted or any(MONTHLY_BASE_REST_SYMBOL.search(current[day]) for day in conflicting_days):
                report_stage("monthly_verify")
                current = readback_with_recovery(
                    driver, lambda candidate: read_requeried_monthly_row(candidate, plan), reopen_for_readback,
                    "已清除休息，但尚未確認勤務基準表回查結果。",
                )
                if monthly_day_symbols(current) != current_leave:
                    raise RuntimeError("清除休息後發現日假已變動，請重新查詢再登打。")
                if any(MONTHLY_BASE_REST_SYMBOL.search(current[day]) for day in conflicting_days):
                    raise RuntimeError("勤務基準表仍顯示衝突的休息紀錄，已停止更正日假。")
                if deleted:
                    status(f"已回查確認清除 {deleted} 筆衝突休息。")
        if not worker_preparation:
            changed = {day: symbol for day, symbol in plan.day_symbols.items() if current_leave[day] != symbol}
        if changed:
            if worker_preparation:
                if (personal_office_rule(plan, office_source) != rule or
                        pair != personal_month_pair(driver, plan.name, plan.roc_year, plan.month)):
                    raise RuntimeError("勤務基準表於儲存前已變動。")
                if plan != fetch_monthly_base_plan(history_actor_no or actor_no, actor_name=actor_name,
                                                   period=(plan.roc_year, plan.month)):
                    raise RuntimeError("輪休基準表於儲存前已變動。")
            report_stage("fill")
            fill_monthly_base_row(driver, plan.name, changed, days)
            if worker_preparation and read_monthly_base_row(driver, plan.name, days) != {**current, **changed}:
                raise RuntimeError("勤務基準表出現預期外的欄位變化，已停止儲存。")
            report_stage("save")
            try:
                click_person_row_save(driver, plan.name)
            except (DutySessionExpiredError, *BROWSER_CONNECTION_ERRORS):
                status("個人儲存的回應中斷，開始查詢網站結果。")
            report_stage("monthly_verify")
            readback_with_recovery(
                driver, lambda candidate: verify_saved_monthly_base(candidate, plan, {**current, **changed})
                if worker_preparation else verify_saved_monthly_base(candidate, plan),
                reopen_for_readback,
                "尚未確認勤務基準表是否儲存，請查詢網站的當月紀錄。",
            )
        status("輪休及其他假別已核對。")

        if not worker_preparation:
            workday_rest = tuple(RestEntry(day, day, 8, day, 10)
                                 for day, symbol in sorted(plan.day_symbols.items()) if symbol == "")
        if workday_rest:
            if worker_preparation:
                fresh = personal_month_pair(driver, plan.name, plan.roc_year, plan.month)
                if (personal_office_rule(plan, office_source) != rule or fresh[0] != pair[0] or fresh[2] != pair[2]
                        or fresh[1] != [changed.get(d, current[d]) for d in range(1, days+1)]):
                    raise RuntimeError("假別或時段已變動，未預排休息。")
                if plan != fetch_monthly_base_plan(history_actor_no or actor_no, actor_name=actor_name,
                                                   period=(plan.roc_year, plan.month)):
                    raise RuntimeError("輪休基準表已變更，未預排休息。")
            end = workday_rest[0].end_hour
            status(f"核對 {len(workday_rest)} 個上班日的休息時間，缺少時補登當日 08:00–{end:02}:00。")
            try:
                report_stage("rest_compare")
                person = find_person_link(driver, user_id, target_name=plan.name, strict_target_name=True)
                synchronize_person_rest(
                    driver, person, plan.roc_year, plan.month, workday_rest,
                    status=status, report_stage=report_stage, reopen=reopen_for_readback,
                )
            except Exception as exc:
                raise RuntimeError(f"假別已核對，休息時間尚未完成。{format_automation_error(exc)}") from exc
        if keep_browser_open:
            retain_driver(driver)
        success = True
        if worker_preparation:
            return f"完成超勤預排：假別 {len(changed)} 日，休息 {len(workday_rest)} 日，保留既有、衝突或待核 {len(held)} 日。"
        return f"完成：{plan.roc_year}年{plan.month:02d}月 {plan.name} 的假別與上班日休息時間已核對。"
    finally:
        source_executor.shutdown(wait=True)
        if driver is not None and (not keep_browser_open or not success):
            close_duty_base_browser(driver)


def parse_rest_entries(workbook_path: Path | io.BytesIO, target_name: str | None = None, target_no: str | None = None) -> RestPlan:
    wb = openpyxl.load_workbook(workbook_path, data_only=True)
    try:
        roc_year, month, _days = workbook_date_info(wb)
        days = monthrange(roc_year + 1911, month)[1]
        person_no = workbook_person_no(wb, target_name)
        if target_name and not person_no:
            raise RuntimeError(f"勤務表輪休表找不到唯一的 {target_name} 番號，已停止確認休息時間。")
        person_no = person_no or str(target_no or "").strip()
        if not person_no.isascii() or not person_no.isdigit() or int(person_no) <= 0:
            raise RuntimeError("無法從勤務表判斷登入者的編號。")
        person_no = str(int(person_no))
        confirmed = {}
        for day in range(1, days + 1):
            sheet_name = f"{day}號"
            if sheet_name not in wb.sheetnames:
                continue
            day_hours = read_duty_day_rest(wb[sheet_name], person_no)
            if day_hours is not None:
                confirmed[day] = day_hours
        return RestPlan(roc_year, month, frozenset(confirmed), tuple(group_rest_entries(confirmed, days)))
    finally:
        wb.close()


def read_duty_day_rest(sheet, person_no: str) -> list[tuple[int, int]] | None:
    rest_col = find_rest_column(sheet)
    if rest_col is None:
        return None
    merged = {
        row: sheet.cell(span.min_row, span.min_col).value
        for span in sheet.merged_cells.ranges
        if span.min_col == span.max_col == rest_col
        for row in range(max(10, span.min_row), min(33, span.max_row) + 1)
    }
    claimed_hours = {}
    for row in range(10, 34):
        slot = parse_slot(str(sheet.cell(row, 2).value or ""))
        if slot is None or slot[0] in claimed_hours:
            return None
        cell = str(merged.get(row, sheet.cell(row, rest_col).value) or "").strip()
        if cell and not re.fullmatch(r"[0-9]+(?:[、，,。．·‧.\s]+[0-9]+)*", cell):
            return None
        claimed_hours[slot[0]] = slot[1], split_numbers(cell) - {"0"}

    if len(claimed_hours) != 24 or not any(people for _, people in claimed_hours.values()):
        return None
    return [(start, end) for start, (end, people) in claimed_hours.items() if person_no in people]


def workbook_date_info(wb: openpyxl.Workbook) -> tuple[int, int, int]:
    sheet = wb.worksheets[0]
    year = int(sheet.cell(row=2, column=4).value)
    month = int(sheet.cell(row=2, column=5).value)
    days = int(sheet.cell(row=2, column=7).value or 31)
    return year, month, days


def workbook_person_no(wb: openpyxl.Workbook, target_name: str | None) -> str | None:
    if not target_name:
        return None
    roster = next((sheet for sheet in wb.worksheets if "輪休" in sheet.title), None)
    if roster is None:
        return None
    columns = [col for col in range(1, roster.max_column + 1)
               if str(roster.cell(row=5, column=col).value or "").strip() == target_name.strip()]
    if len(columns) != 1:
        return None
    number = roster.cell(row=4, column=columns[0]).value
    return str(int(number)) if isinstance(number, (int, float)) else str(number or "").strip()


def workbook_person_name(workbook_path: Path, target_no: str | None) -> str:
    target_no = str(target_no or "").strip()
    if not target_no:
        return ""
    wb = openpyxl.load_workbook(workbook_path, data_only=True, read_only=True)
    try:
        roster = next((sheet for sheet in wb.worksheets if "輪休" in sheet.title), None)
        if roster is None:
            return ""
        for col in range(1, roster.max_column + 1):
            number = roster.cell(row=4, column=col).value
            number_text = str(int(number)) if isinstance(number, (int, float)) else str(number or "").strip()
            if number_text == target_no:
                return str(roster.cell(row=5, column=col).value or "").strip()
        return ""
    finally:
        wb.close()


def find_rest_column(sheet: openpyxl.worksheet.worksheet.Worksheet) -> int | None:
    columns = {col for row in (5, 6, 7) for col in range(1, sheet.max_column + 1)
               if "".join(str(sheet.cell(row=row, column=col).value or "").split()) in {"休息", "休息時間"}}
    return next(iter(columns)) if len(columns) == 1 else None


def split_numbers(value: object) -> set[str]:
    return {str(int(part)) for part in re.findall(r"\d+", str(value or ""))}


def parse_slot(slot: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"\s*([0-9]{1,2})\s*[-~～－–]\s*([0-9]{1,2})\s*", slot)
    if not match:
        return None
    start, end = map(int, match.groups())
    return (start, end) if 0 <= start <= 23 and end in {(start + 1) % 24, start + 1} else None


def group_rest_entries(hours_by_day: dict[int, list[tuple[int, int]]], days: int) -> list[RestEntry]:
    entries: list[RestEntry] = []
    for duty_day in range(1, days + 1):
        slots = sorted(hours_by_day.get(duty_day, []), key=lambda item: duty_relative_hour(item[0]))
        if not slots:
            continue
        start, end = slots[0]
        for next_start, next_end in slots[1:]:
            if duty_relative_hour(next_start) == duty_relative_hour(end):
                end = next_end
            else:
                entries.append(build_entry(duty_day, start, end, days))
                start, end = next_start, next_end
        entries.append(build_entry(duty_day, start, end, days))
    return entries


def duty_relative_hour(hour: int) -> int:
    return hour if hour >= 8 else hour + 24


def build_entry(duty_day: int, start_hour: int, end_hour: int, days: int) -> RestEntry:
    next_day = 1 if duty_day == days else duty_day + 1
    start_day = next_day if start_hour < 8 else duty_day
    end_day = next_day if end_hour <= 8 or end_hour == 24 else duty_day
    return RestEntry(duty_day, start_day, start_hour, end_day, end_hour % 24)


def fetch_monthly_base_source_month() -> tuple[int, int]:
    csv_text = download_monthly_base_csv()
    rows = list(csv.reader(io.StringIO(csv_text)))
    return monthly_base_source_month(rows)


def monthly_base_source_month(rows: list[list[str]]) -> tuple[int, int]:
    if len(rows) < 4:
        raise RuntimeError("輪休基準表內容不足，無法判斷月份與人員資料。")
    title = str(rows[0][0] if rows[0] else "").strip()
    month_match = re.search(r"(\d{2,3})年\s*(\d{1,2})月份", title)
    if not month_match:
        raise RuntimeError(f"輪休基準表標題無法判斷年月：{title}")
    return int(month_match.group(1)), int(month_match.group(2))


def fetch_monthly_base_plan(actor_no: str, *, actor_name: str = "", period=None) -> MonthlyBasePlan:
    rows = list(csv.reader(io.StringIO(download_monthly_base_csv())))
    if period is None or monthly_base_source_month(rows) == period:
        return monthly_plan_from_rows(rows, actor_no, actor_name)
    if not actor_name.strip():
        raise RuntimeError("補登必須核對本人姓名，不能單靠番號。")
    if period > monthly_base_source_month(rows):
        raise RuntimeError("選取年月晚於輪休基準表，請重新確認。")
    rows = list(csv.reader(io.StringIO(download_monthly_base_csv(PREVIOUS_BASE_GID))))
    if monthly_base_source_month(rows) != period:
        rows = history_month_rows(period, list(csv.reader(io.StringIO(download_monthly_base_csv(HISTORY_BASE_GID)))))
        return monthly_plan_from_rows(rows, "", actor_name)
    plan = monthly_plan_from_rows(rows, actor_no, actor_name)
    if not plan.actor_no.isdigit() or (actor_no and actor_no.lstrip("0") != plan.actor_no.lstrip("0")):
        raise RuntimeError("補登姓名與番號無法對應，已停止登打。")
    return plan


def history_month_rows(period, history):
    year, month = period
    if len(history) < 2 or len(history[0]) < 4:
        raise RuntimeError("歷史紀錄區缺少人員欄位。")
    # A legacy number row may precede the names. Discard it even if numbers repeat.
    first = [v.strip() for v in history[0][4:] if v.strip()]
    header = 1 if not first or all(v.isdigit() for v in first) else 0
    if header and any(v.strip() for v in history[1][:3]):
        raise RuntimeError("歷史紀錄區缺少姓名列。")
    names = ["".join(v.replace("\u200b", "").replace("\ufeff", "").split()) for v in history[header][4:]]
    present = [name for name in names if name]
    if not present or len(set(present)) != len(present) or any(name.isdigit() for name in present):
        raise RuntimeError("歷史紀錄區姓名缺漏或重複。")
    rows = [[f"{year}年{month}月份"], [], ["日", "星期", *names]]
    days = set()
    for row in history[header + 1:]:
        if len(row) < 2 or tuple(value.strip().lstrip("0") for value in row[:2]) != (str(year), str(month)):
            continue
        if len(row) < 5 or not row[2].strip().isdigit() or int(row[2]) in days:
            raise RuntimeError("歷史紀錄區日期無效或重複。")
        days.add(int(row[2]))
        rows.append(row[2:])
    if days != set(range(1, monthrange(year + 1911, month)[1] + 1)):
        raise RuntimeError(f"歷史紀錄區沒有完整的 {year} 年 {month} 月，已停止登打。")
    return rows


def monthly_plan_from_rows(rows, actor_no: str, actor_name: str = "") -> MonthlyBasePlan:
    roc_year, month = monthly_base_source_month(rows)
    actor_row = rows[1]
    name_row = rows[2]
    actor_no = str(actor_no or "").strip()
    actor_name = str(actor_name or "").strip()
    column_index = None
    if actor_name:
        normalized_name = "".join(actor_name.split())
        name_matches = [
            index
            for index in range(2, max(len(actor_row), len(name_row)))
            if "".join(str(name_row[index] if index < len(name_row) else "").split())
            == normalized_name
        ]
        if len(name_matches) != 1:
            raise RuntimeError(
                f"輪休基準表找不到唯一的姓名欄位：{actor_name}。"
            )
        column_index = name_matches[0]
    else:
        for index in range(2, max(len(actor_row), len(name_row))):
            current_actor = str(actor_row[index] if index < len(actor_row) else "").strip()
            if current_actor == actor_no:
                column_index = index
                break
    if column_index is None:
        raise RuntimeError(f"輪休基準表找不到 {actor_no} 番。")
    source_actor_no = str(actor_row[column_index] if column_index < len(actor_row) else "").strip()
    person_name = str(name_row[column_index] if column_index < len(name_row) else "").strip()
    if not person_name:
        raise RuntimeError(f"輪休基準表的 {actor_no} 番沒有姓名。")
    day_symbols: dict[int, str] = {}
    for row in rows[3:]:
        day_text = str(row[0] if row else "").strip()
        if not day_text.isdigit():
            break
        day = int(day_text)
        if not 1 <= day <= monthrange(roc_year + 1911, month)[1]:
            continue
        if day in day_symbols or column_index >= len(row):
            raise RuntimeError(f"輪休基準表 {person_name} 第 {day} 日資料缺少或重複。")
        raw_code = row[column_index].strip()
        day_symbols[day] = translate_monthly_base_code(raw_code, day, person_name)
    return MonthlyBasePlan(
        roc_year=roc_year,
        month=month,
        actor_no=source_actor_no,
        name=person_name,
        day_symbols=day_symbols,
    )


def download_monthly_base_csv(gid=MONTHLY_BASE_SHEET_GID) -> str:
    query = urlencode({"tqx": "out:csv", "gid": gid})
    url = MONTHLY_BASE_EXPORT_URL.format(sheet_id=MONTHLY_BASE_SHEET_ID, query=query)
    try:
        with urlopen(url, timeout=20) as response:
            return _site.download("rest.sheet", response.read()).decode("utf-8-sig")
    except HTTPError as exc:
        if exc.code == 401:
            raise RuntimeError("固定 Google 試算表目前不允許程式直接讀取（401 Unauthorized）。請先改成可直接檢視/匯出，或改提供本機同步來源。") from exc
        raise RuntimeError(f"讀取固定 Google 試算表失敗：HTTP {exc.code}") from exc
    except URLError as exc:
        raise RuntimeError(f"讀取固定 Google 試算表失敗：{exc.reason}") from exc


def translate_monthly_base_code(code: str, day: int, person_name: str) -> str:
    normalized = str(code or "").strip()
    if normalized not in MONTHLY_BASE_SYMBOLS:
        raise RuntimeError(f"輪休基準表 {person_name} 第 {day} 日出現未支援代碼：{normalized}")
    return MONTHLY_BASE_SYMBOLS[normalized]


def select_base_month(driver, roc_year: int, month: int, *, acknowledge_alerts: bool = False) -> None:
    def select_and_query(script, *args):
        try:
            _site.probe(driver, "rest_time_automation.select_and_query.1")
            return driver.execute_script(script, *args)
        except UnexpectedAlertPresentException as exc:
            if not acknowledge_alerts:
                raise
            acknowledge_base_page_alert(driver, exc)
            # The query may have opened a notice before returning its result.
            # Only the loaded target month below can establish success.
            return {"notice_acknowledged": True}

    result = select_and_query(
        """
        function deepFindControls(win) {
          try {
            const year = win.document.querySelector('select[name="_selYEAR"]');
            const month = win.document.querySelector('select[name="_selMONTH"]');
            const query = win.document.querySelector('input[name="_btnQuery"]');
            if (year && month && query) return {win, year, month, query};
          } catch (_error) {}
          try {
            for (let i = 0; i < win.frames.length; i += 1) {
              const found = deepFindControls(win.frames[i]);
              if (found) return found;
            }
          } catch (_error) {}
          return null;
        }
        function setSelectByText(select, wantedText) {
          const wanted = String(wantedText).trim();
          for (const option of select.options) {
            const text = (option.text || '').trim();
            const value = String(option.value || '').trim();
            if (text === wanted || value === wanted) {
              select.value = option.value;
              select.dispatchEvent(new Event('change', {bubbles: true}));
              return true;
            }
          }
          return false;
        }
        const controls = deepFindControls(window.top || window);
        if (!controls) return {ok: false};
        const okYear = setSelectByText(controls.year, arguments[0]);
        const okMonth = setSelectByText(controls.month, arguments[1]);
        controls.query.click();
        return {ok: true, okYear, okMonth};
        """,
        str(roc_year),
        f"{month:02d}",
    )
    notice_acknowledged = bool(result and result.get("notice_acknowledged"))
    if result is None and acknowledge_alerts:
        # Chrome can return None early while the query's dialog is still open.
        notice_acknowledged = acknowledge_base_page_alert(driver)
    if not notice_acknowledged and (not result or not result.get("ok")):
        raise RuntimeError("勤務基準表找不到年月與查詢欄位。")
    if not notice_acknowledged and (not result.get("okYear") or not result.get("okMonth")):
        raise RuntimeError(f"勤務基準表無法切換到 {roc_year}年{month:02d}月。")

    def month_ready(candidate):
        if acknowledge_alerts and acknowledge_base_page_alert(candidate):
            return False
        page_text = current_page_text(candidate)
        if is_duty_session_expired(page_text):
            raise DutySessionExpiredError()
        actual = extract_base_month_from_text(page_text)
        if acknowledge_alerts:
            return actual == (int(roc_year), int(month))
        return actual is not None

    try:
        _site.probe(driver, "rest_time_automation.select_base_month.1")
        WebDriverWait(driver, 20).until(month_ready)
    except TimeoutException as exc:
        if acknowledge_alerts:
            raise RuntimeError(f"網站尚未載入 {roc_year}年{month:02d}月，無法確認年月。") from exc
        raise RuntimeError("網站沒有顯示目前編輯月份，無法確認年月。") from exc
    actual = extract_base_month_from_text(current_page_text(driver))
    if not actual:
        raise RuntimeError("網站沒有顯示目前編輯月份，無法確認年月。")
    validate_selected_year_month("網站", roc_year, month, actual[0], actual[1])
    time.sleep(0.8)


MONTHLY_BASE_ROW_SCRIPT = r"""
function monthlyRows(win, personName, matches = new Set()) {
  try {
    for (const link of win.document.querySelectorAll('a._name')) {
      if ((link.innerText || '').trim() !== personName) continue;
      const row = link.closest('tr');
      if (row && findDayControl(row, 1, 1)) matches.add(row);
    }
    for (let i = 0; i < win.frames.length; i++) monthlyRows(win.frames[i], personName, matches);
  } catch (_error) {}
  return matches;
}
function dayPlanControls(row, days) {
  return Array.from(row.querySelectorAll('input:not([type=button]):not([type=hidden]), textarea, select'))
    .filter(el => {
      const match = (el.id || el.name || '').match(/^_pln_(\d+)_(\d+)$/);
      return match && Number(match[2]) >= 1 && Number(match[2]) <= days;
    });
}
function findDayControl(row, day, days) {
  const controls = dayPlanControls(row, days).filter(el =>
    Number((el.id || el.name).split('_').pop()) === Number(day));
  if (controls.length === 1) return controls[0];
  if (controls.length > 1) return null;
  const direct = Array.from(row.querySelectorAll('input:not([type=button]):not([type=hidden]), textarea, select'))
    .filter(el => ['_pln_' + day, '_pln_' + String(day).padStart(2, '0')].includes(el.id || el.name));
  return direct.length === 1 ? direct[0] : null;
}
function dispatchPlanInput(el) {
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  el.dispatchEvent(new Event('blur', {bubbles: true}));
}
function clearRowValues(row, days, changes) {
  for (const day of Object.keys(changes)) {
    const el = findDayControl(row, day, days);
    if (el.value.trim() === '') continue;
    el.focus();
    el.value = '';
    dispatchPlanInput(el);
  }
}
function setRowValues(row, data, days) {
  for (const [day, symbol] of Object.entries(data)) {
    const el = findDayControl(row, day, days);
    if (el.value.trim() === symbol) continue;
    el.focus();
    el.value = symbol;
    dispatchPlanInput(el);
  }
  return {missing: Object.keys(data).filter(day => findDayControl(row, day, days)?.value.trim() !== data[day])};
}
const rows = Array.from(monthlyRows(window.top || window, arguments[0]));
const row = rows.length === 1 ? rows[0] : null;
"""


def fill_monthly_base_row(driver, person_name: str, day_symbols: dict[int, str], days: int) -> int:
    payload = {str(day): symbol for day, symbol in day_symbols.items()}
    _site.probe(driver, "rest_time_automation.fill_monthly_base_row.1")
    result = driver.execute_script(
        MONTHLY_BASE_ROW_SCRIPT + """
        if (!row) return null;
        const data = arguments[1];
        const days = arguments[2];
        const missing = Object.keys(data).filter(day => !findDayControl(row, day, days));
        if (missing.length) return {missing};
        const changes = Object.fromEntries(Object.entries(data)
          .filter(([day, value]) => findDayControl(row, day, days).value.trim() !== value));
        const blocked = Object.keys(changes).filter(day => {
          const el = findDayControl(row, day, days);
          return el.disabled || el.readOnly;
        });
        if (blocked.length) return {missing: blocked};
        clearRowValues(row, days, changes);
        return setRowValues(row, data, days);
        """,
        person_name, payload, days,
    )
    if result is None:
        raise RuntimeError(f"勤務基準表找不到唯一的 {person_name} 姓名列。")
    if missing := result.get("missing", []):
        raise RuntimeError(f"勤務基準表日期欄位無法填寫或讀回不符：{'、'.join(missing[:5])}。")
    return sum(1 for value in day_symbols.values() if value)


def read_monthly_base_row(driver, person_name: str, days: int) -> dict[int, str]:
    _site.probe(driver, "rest_time_automation.read_monthly_base_row.1")
    result = driver.execute_script(
        MONTHLY_BASE_ROW_SCRIPT + """
        if (!row) return null;
        const days = arguments[1];
        const values = {};
        for (let day = 1; day <= days; day++) {
          const el = findDayControl(row, day, days);
          if (!el) return null;
          values[day] = String(el.value).trim();
        }
        return values;
        """,
        person_name, days,
    )
    if not isinstance(result, dict) or result.keys() != {str(day) for day in range(1, days + 1)}:
        raise RuntimeError(f"勤務基準表無法確認 {person_name} 的完整當月日期欄位。")
    return {int(day): symbol for day, symbol in result.items()}


def monthly_day_symbols(values: dict[int, str]) -> dict[int, str]:
    return {day: MONTHLY_BASE_HOURLY_SYMBOL.sub("", value).strip() for day, value in values.items()}


def wait_for_person_name_row(driver, person_name: str, *, previous_marker: str = "") -> None:
    _site.probe(driver, "rest_time_automation.wait_for_person_name_row.1")
    WebDriverWait(driver, 20).until(
        lambda d: d.execute_script(
            MONTHLY_BASE_ROW_SCRIPT + """
            return Boolean(row && (!arguments[1] || row.dataset.sinposmartMonthCheck !== arguments[1]));
            """,
            person_name, previous_marker,
        )
    )


def mark_monthly_base_row(driver, person_name: str) -> str:
    marker = uuid4().hex
    _site.probe(driver, "rest_time_automation.mark_monthly_base_row.1")
    marked = driver.execute_script(
        MONTHLY_BASE_ROW_SCRIPT + """
        if (!row) return false;
        row.dataset.sinposmartMonthCheck = arguments[1];
        return true;
        """,
        person_name, marker,
    )
    return marker if marked else ""


def click_person_row_save(driver, person_name: str) -> None:
    row_marker = mark_monthly_base_row(driver, person_name)
    if not row_marker:
        raise RuntimeError(f"無法確認 {person_name} 的個人儲存列。")
    try:
        _site.probe(driver, "rest_time_automation.click_person_row_save.1")
        clicked = driver.execute_script(
            MONTHLY_BASE_ROW_SCRIPT + """
            if (!row) return false;
            const buttons = Array.from(row.querySelectorAll('input[type=button], input[type=submit], button'));
            const personal = buttons.filter(button => /^_btnPersonalSave_[0-9]+$/.test(button.id || ''));
            const candidates = personal.length ? personal : buttons.filter(button =>
              (button.value || button.innerText || '').trim() === 'O');
            if (candidates.length !== 1 || candidates[0].disabled) return false;
            candidates[0].click();
            return true;
            """,
            person_name,
        )
        if clicked is False:
            raise RuntimeError(f"找不到 {person_name} 那一列的唯一個人儲存按鈕。")
    except UnexpectedAlertPresentException:
        pass
    wait_for_alert_if_any(driver)
    wait_for_person_name_row(driver, person_name, previous_marker=row_marker)


def read_requeried_monthly_row(driver, plan: MonthlyBasePlan) -> dict[int, str]:
    try:
        row_marker = mark_monthly_base_row(driver, plan.name)
        select_base_month(driver, plan.roc_year, plan.month, acknowledge_alerts=True)
        wait_for_person_name_row(driver, plan.name, previous_marker=row_marker)
        return read_monthly_base_row(driver, plan.name, plan.days)
    except (RuntimeError, *BROWSER_CONNECTION_ERRORS) as exc:
        raise DutyBaseReadbackUnavailable("無法確認勤務基準表重新查詢的結果。") from exc


def verify_saved_monthly_base(driver, plan: MonthlyBasePlan, expected_row=None) -> None:
    observed = read_requeried_monthly_row(driver, plan)
    if expected_row is not None:
        if observed != expected_row:
            raise RuntimeError("勤務基準表儲存後整列回查不符，未預排休息。")
        return
    day_symbols = monthly_day_symbols(observed)
    mismatches = [
        str(day) for day, symbol in plan.day_symbols.items()
        if day_symbols[day] != symbol or (symbol and MONTHLY_BASE_REST_SYMBOL.search(observed[day]))
    ]
    if mismatches:
        dates = "、".join(mismatches[:5])
        raise RuntimeError(f"勤務基準表儲存後假別不符（{dates}日），休息時間尚未開始。")


def open_duty_base_table(driver) -> None:
    """Open and verify the duty base table before editing any rows."""
    try:
        open_ap(driver, DUTY_BASE_AP)
    except UnexpectedAlertPresentException as exc:
        acknowledge_base_page_alert(driver, exc)
    wait_for_main_table(driver, acknowledge_alerts=True)


def acknowledge_base_page_alert(driver, error: UnexpectedAlertPresentException | None = None) -> bool:
    """Acknowledge a notice during base-table navigation, never during saving."""
    try:
        driver.switch_to.alert.accept()
        return True
    except NoAlertPresentException:
        # Chrome may already have dismissed the notice before notifying Selenium.
        return error is not None


def wait_for_main_table(driver, *, acknowledge_alerts: bool = False) -> None:
    def page_ready(candidate):
        if acknowledge_alerts and acknowledge_base_page_alert(candidate):
            return False
        try:
            _site.probe(candidate, "rest_time_automation.page_ready.1")
            return candidate.execute_script("return document.body && document.body.innerText.includes('勤務基準表');")
        except UnexpectedAlertPresentException as exc:
            if not acknowledge_alerts:
                raise
            acknowledge_base_page_alert(candidate, exc)
            return False

    _site.probe(driver, "rest_time_automation.wait_for_main_table.1")
    WebDriverWait(driver, 20).until(page_ready)


def current_page_text(driver) -> str:
    try:
        _site.probe(driver, "rest_time_automation.current_page_text.1")
        return driver.execute_script(
            """
            const body = document.body ? document.body.innerText : '';
            const frames = Array.from(document.querySelectorAll('frame,iframe'))
              .map(frame => {
                try {
                  return frame.contentWindow && frame.contentWindow.document && frame.contentWindow.document.body
                    ? frame.contentWindow.document.body.innerText
                    : '';
                } catch (_error) {
                  return '';
                }
              })
              .filter(Boolean);
            return [body, ...frames].join('\\n');
            """
        ) or ""
    except Exception:
        return ""


def current_login_name(driver) -> str:
    page_text = current_page_text(driver)
    greeting_match = re.search(r"([^\s,，]+)\s*[,，]\s*您好", page_text)
    if greeting_match:
        return greeting_match.group(1).strip()
    return ""


def find_person_link(
    driver,
    user_id: str,
    target_no: str = "",
    target_name: str = "",
    *,
    strict_target_name: bool = False,
) -> PersonLink:
    _site.probe(driver, "rest_time_automation.find_person_link.1")
    links = driver.execute_script(
        """
        return Array.from(document.querySelectorAll('a._name')).map((a, index) => ({
          index,
          text: (a.innerText || '').trim(),
          onclick: a.getAttribute('onclick') || '',
          rowText: (a.closest('tr') || document).innerText || '',
          saveId: Array.from((a.closest('tr') || document).querySelectorAll('input[type=button],button'))
            .map(btn => btn.id || '')
            .find(id => id.startsWith('_btnPersonalSave_')) || ''
        }));
        """
    )
    login_name = current_login_name(driver)
    target_no = str(target_no or "").strip()
    target_name = str(target_name or "").strip()

    def link_person(link: dict[str, object]) -> PersonLink | None:
        match = re.search(r"_btnPersonalSave_(\d+)", str(link.get("saveId", "")))
        staff_no = match.group(1) if match else ""
        if not staff_no:
            return None
        return PersonLink(name=str(link.get("text", "") or ""), staff_no=staff_no, element_index=int(link["index"]))

    if target_name:
        matched_links = [link for link in links if str(link.get("text", "")).strip() == target_name]
        if len(matched_links) == 1:
            person = link_person(matched_links[0])
            if person:
                return person
        if strict_target_name:
            raise RuntimeError(f"勤務基準表找不到唯一的姓名列：{target_name}。")
        row_matches = [
            link
            for link in links
            if target_name in str(link.get("rowText", "")) and (not target_no or re.search(rf"(^|\D){re.escape(target_no)}(\D|$)", str(link.get("rowText", ""))))
        ]
        if len(row_matches) == 1:
            person = link_person(row_matches[0])
            if person:
                return person
    for link in links:
        onclick = link.get("onclick", "")
        if user_id and user_id in onclick:
            person = link_person(link)
            if not person:
                raise RuntimeError("找到本人姓名連結，但無法判斷該列的個人儲存按鈕。")
            return person
    if login_name:
        matched_links = [link for link in links if str(link.get("text", "")).strip() == login_name]
        if len(matched_links) == 1:
            person = link_person(matched_links[0])
            if not person:
                raise RuntimeError(f"已找到姓名 {login_name}，但無法判斷該列的個人儲存按鈕。")
            return person
    if len(links) == 1:
        person = link_person(links[0])
        if person:
            return person
    available = "、".join(str(link.get("text", "")).strip() for link in links[:8] if str(link.get("text", "")).strip())
    if target_name or target_no:
        raise RuntimeError(f"勤務基準表找不到番號 {target_no or '-'} / {target_name or '-'} 的個人姓名連結；頁面姓名：{available}")
    if login_name:
        raise RuntimeError(f"勤務基準表找不到帳號 {user_id} 對應的個人姓名連結；登入姓名為 {login_name}；頁面姓名：{available}")
    raise RuntimeError(f"勤務基準表找不到帳號 {user_id} 對應的個人姓名連結；頁面姓名：{available}")


def open_person_popup(driver, person: PersonLink) -> None:
    before = set(driver.window_handles)
    _site.probe(driver, "rest_time_automation.open_person_popup.1")
    clicked = driver.execute_script(
        """
        const links = Array.from(document.querySelectorAll('a._name'));
        const link = links[arguments[0]];
        if (!link || (link.innerText || '').trim() !== arguments[1]) return false;
        const matches = Array.from(link.closest('tr')?.querySelectorAll('[id]') || [])
            .filter(element => element.id === arguments[2]);
        if (matches.length !== 1) return false;
        link.click();
        return true;
        """,
        person.element_index,
        person.name,
        f"_btnPersonalSave_{person.staff_no}",
    )
    if not clicked:
        raise RuntimeError(f"無法確認 {person.name} 的個人連結。")
    _site.probe(driver, "rest_time_automation.open_person_popup.2")
    windows = WebDriverWait(driver, 20).until(lambda d: set(d.window_handles) - before)
    if len(windows) != 1:
        raise RuntimeError("無法唯一辨識本人的休息時間視窗。")
    driver.switch_to.window(windows.pop())
    _site.probe(driver, "rest_time_automation.open_person_popup.3")
    WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.ID, "_selOFFTYPE")))


def read_rest_popup(driver, roc_year: int, month: int) -> list[RestPopupRow] | None:
    from app_core.overtime import rest_time_fields
    _site.probe(driver, "rest_time_automation.read_rest_popup.1", ('_btnInsert', '_selLEAVETYPE', '_selOFFTYPE', '_selTASKDATE'))
    result = driver.execute_script(
        r"""
        if (!document.getElementById('_selOFFTYPE') || !document.getElementById('_btnInsert')) return null;
        const normalize = (value) => String(value || '').replace(/\s+/g, ' ').trim();
        function cellValue(cell) {
            const clone = cell.cloneNode(true);
            clone.querySelectorAll('select, option, input, textarea, button, a, script, style')
                .forEach(el => el.remove());
            const text = normalize(clone.textContent);
            if (text) return text;
            const select = cell.querySelector('select');
            if (select) return normalize(select.options[select.selectedIndex]?.text || '');
            const input = cell.querySelector('input:not([type=hidden]):not([type=button]):not([type=submit]), textarea');
            return normalize(input?.value);
        }
        const result = [];
        for (const row of document.querySelectorAll('tr')) {
            if (row.querySelector('tr, #_btnInsert, #_selOFFTYPE, #_selLEAVETYPE, #_selTASKDATE')) continue;
            const cells = Array.from(row.children).filter(cell => cell.tagName === 'TD').map(cellValue);
            const rest = cells.findIndex((cell, index) => cell === '休息' && cells[index - 1] === '小時假');
            if (rest < 0) {
                if (cells.includes('休息') && cells.some(cell => cell.includes('小時假'))) {
                    result.push({fields: []});
                }
                continue;
            }
            const candidates = Array.from(row.querySelectorAll('input[type=button], input[type=submit], button, a'))
                .filter(button => !button.disabled && /^刪除(?:本筆|此筆|該筆|紀錄)?$/.test(normalize(button.value || button.innerText || button.title)));
            const fields = cells.slice(rest + 1);
            while (fields.length && !fields[fields.length - 1]) fields.pop();
            result.push({fields,
                         deleteButton: candidates.length === 1 ? candidates[0] : null});
        }
        return result;
        """
    )
    if result is None:
        return None
    if not isinstance(result, list):
        raise RuntimeError("網站休息時間清單格式無法確認，已停止變更。")
    rows = []
    for row in result:
        try:
            entry, hours, calendar_matches = parse_rest_popup_row(rest_time_fields(row["fields"]), roc_year, month)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("網站休息時間清單格式無法確認，已停止變更。") from exc
        rows.append(RestPopupRow(entry, hours, row.get("deleteButton"), calendar_matches))
    return rows


REST_DATE_PATTERN = r"(?:(?:(?P<year>[0-9]{2,4})[/.-年])?(?P<month>[0-9]{1,2})[/.-月])?(?P<day>[0-9]{1,2})(?:日|號)?"


def parse_rest_popup_row(fields: list[str], roc_year: int, month: int) -> tuple[RestEntry, int, bool]:
    if len(fields) == 6:
        duty, start_day, start, end_day, end, hours = fields
        start, end = f"{start_day} {start}", f"{end_day} {end}"
    else:
        duty, start, end, hours = fields

    def matches_month(match, day):
        year_text, month_text = match["year"], match["month"]
        if year_text and int(year_text) not in (day.year, day.year - 1911):
            return False
        return not month_text or int(month_text) == day.month

    duty_match = re.fullmatch(REST_DATE_PATTERN, duty)
    if not duty_match:
        raise ValueError("勤務日")
    duty_date = date(roc_year + 1911, month, int(duty_match["day"]))
    if not matches_month(duty_match, duty_date):
        raise ValueError("勤務月份")

    def endpoint(value):
        if re.fullmatch(r"[0-9]{1,2}(?::00|時|點)?", value):
            return None, int(re.match(r"[0-9]{1,2}", value)[0])
        separated = re.fullmatch(rf"(?:{REST_DATE_PATTERN})(?:(?<=日|號)\s*|\s+)"
                                 r"(?P<hour>[0-9]{1,2})(?::00|時|點)?", value)
        if not separated or not 1 <= int(separated["day"]) <= 31:
            raise ValueError("休息時段")
        return separated, int(separated["hour"])

    start_match, start_hour = endpoint(start)
    end_match, end_hour = endpoint(end)
    hour_match = re.fullmatch(r"([0-9]{1,2})(?:\.0+)?\s*(?:小時|時)?", hours)
    if not hour_match or not 0 <= start_hour <= 23 or not 0 <= end_hour <= 24:
        raise ValueError("休息時數")

    next_day = duty_date + timedelta(days=1)
    start_date = next_day if start_hour < 8 else duty_date
    end_date = next_day if end_hour <= 8 or end_hour == 24 else duty_date
    if start_hour == end_hour and int(hour_match[1]) == 0:
        end_date = start_date
    start_day = int(start_match["day"]) if start_match else start_date.day
    end_day = int(end_match["day"]) if end_match else end_date.day
    end_label_date = end_date
    if end_match and end_hour == 24 and end_day == duty_date.day:
        end_day, end_label_date = end_date.day, duty_date
    calendar_matches = ((start_match is None or matches_month(start_match, start_date))
                        and (end_match is None or matches_month(end_match, end_label_date)))
    entry = RestEntry(duty_date.day, start_day, start_hour, end_day, end_hour % 24)
    return entry, int(hour_match[1]), calendar_matches


def rest_row_counts(rows: list[RestPopupRow]) -> Counter:
    return Counter(row.key for row in rows)


def wait_for_rest_popup(driver, roc_year: int, month: int, expected: Counter | None = None) -> list[RestPopupRow]:
    def read_confirmed(candidate):
        rows = read_rest_popup(candidate, roc_year, month)
        if rows is None and is_duty_session_expired(current_page_text(candidate)):
            raise DutySessionExpiredError()
        if rows is not None and (expected is None or rest_row_counts(rows) == expected):
            return (rows,)
        return False

    try:
        _site.probe(driver, "rest_time_automation.wait_for_rest_popup.1")
        return WebDriverWait(driver, 20).until(read_confirmed)[0]
    except TimeoutException as exc:
        raise DutyBaseReadbackUnavailable("無法確認網站休息時間清單的內容，已停止登打。") from exc


def reconcile_rest_popup(driver, roc_year, month, entries, *, confirmed_days, status, read_after_change=None,
                         reviewed=None):
    rows = wait_for_rest_popup(driver, roc_year, month)
    expected = rest_row_counts(rows)
    if reviewed:
        from app_core import team_monthly as team
        from app_core.overtime_browser import table_rows, rest_edit_button
        worker_plan, pair, review = reviewed
        entries = reviewed_rest_entries(roc_year, month, worker_plan, pair, rows, review)
        if confirmed_days != {e.duty_day for e in entries}:
            raise RuntimeError("超勤核對日期與校正日期不符。")
        detail = table_rows(driver)
        for day in confirmed_days:
            live = [r for r in detail if len(r) >= 7 and r[2].isdigit() and int(r[2]) == day]
            current = [r for r in rows if r.entry.duty_day == day]
            if (not current or len(current) != len(live) or any(r[1] != "休息" or r[6].strip() for r in live)
                    or any(r.delete_button is None for r in current)):
                raise RuntimeError(f"{day} 日小時假或休息事由有變動，請重新查核。")
    deleted, pending = [], []
    if confirmed_days is None:
        # A monthly run prepares missing rest and preserves earlier Excel corrections.
        days = monthrange(roc_year + 1911, month)[1]
        for entry in entries:
            current = [row for row in rows if row.entry.duty_day == entry.duty_day]
            if not current:
                pending.append(entry)
                continue
            covered = set()
            for row in current:
                canonical = build_entry(row.entry.duty_day, row.entry.start_hour, row.entry.end_hour, days)
                if row.calendar_matches and canonical == row.entry and row.entry.hours == row.recorded_hours:
                    start = duty_relative_hour(row.entry.start_hour)
                    covered.update(range(start, start + row.recorded_hours))
            if len(covered) < 2:
                raise RuntimeError(
                    f"{entry.duty_day:02d} 日既有休息時間不足兩小時，請用「休息時間登打」依 Excel 修正後再登打勤務基準表。"
                )
    else:
        unmatched = {(entry, entry.hours, True) for entry in entries}
        for row in rows:
            if row.entry.duty_day not in confirmed_days:
                continue
            key = row.key
            if key in unmatched:
                unmatched.remove(key)
            else:
                deleted.append(key)
                if row.delete_button is None:
                    raise RuntimeError(f"{row.entry.duty_day:02d} 日休息紀錄找不到唯一的刪除按鈕，已停止變更。")
        pending = [entry for entry in entries if (entry, entry.hours, True) in unmatched]

    if reviewed:
        # Settle repayments before reducing a linked day. Replace in-place when both sides exist.
        order = list(dict.fromkeys(e.duty_day for e in entries))
        deleted.sort(key=lambda key: order.index(key[0].duty_day))
        edits = {}
        for key in deleted:
            target = next((e for e in pending if e.duty_day == key[0].duty_day), None)
            if target is None:
                continue
            matches = [r for r in rows if r.key == key]
            if len(matches) != 1 or rest_edit_button(matches[0]) is None:
                raise RuntimeError(f"{target.duty_day} 日無法確認唯一修改按鈕，已保留原紀錄。")
            edits[key] = target
            pending.remove(target)
        for key, entry in edits.items():
            old, = [r for r in rows if r.key == key]
            interrupted = False
            try:
                team.edit_single_rest(driver, worker_rest_row(team, old), entry, lambda: None,
                                      month_days=monthrange(roc_year + 1911, month)[1])
                wait_for_alert_if_any(driver)
            except BROWSER_CONNECTION_ERRORS:
                if read_after_change is None:
                    raise
                interrupted = True
            expected.subtract({key: 1})
            expected.update({(entry, entry.hours, True): 1})
            expected = +expected
            if read_after_change is None:
                rows = wait_for_rest_popup(driver, roc_year, month, expected)
            else:
                driver, rows = read_after_change(driver, expected, interrupted)
            status(f"已按超勤查核修改：{entry.summary()}")
        deleted = [key for key in deleted if key not in edits]

    for key in deleted:
        button = next((row.delete_button for row in rows
                       if row.key == key and row.delete_button is not None), None)
        if button is None:
            raise RuntimeError("網站休息紀錄的刪除按鈕已變更，已停止登打。")
        interrupted = False
        try:
            try:
                _site.probe(driver, "rest_time_automation.reconcile_rest_popup.1", target=button)
                button.click()
            except UnexpectedAlertPresentException:
                pass
            wait_for_alert_if_any(driver)
        except BROWSER_CONNECTION_ERRORS:
            if read_after_change is None:
                raise
            interrupted = True
        expected.subtract({key: 1})
        expected = +expected
        if read_after_change is None:
            rows = wait_for_rest_popup(driver, roc_year, month, expected)
        else:
            driver, rows = read_after_change(driver, expected, interrupted)
        status(f"已刪除不符或重複的休息時間：{key[0].summary()}")

    for entry in pending:
        interrupted = False
        try:
            fill_and_insert_entry(driver, entry)
        except BROWSER_CONNECTION_ERRORS:
            if read_after_change is None:
                raise
            interrupted = True
        expected.update({(entry, entry.hours, True): 1})
        if read_after_change is None:
            wait_for_rest_popup(driver, roc_year, month, expected)
        else:
            driver, _ = read_after_change(driver, expected, interrupted)
        status(f"已新增休息時間：{entry.summary()}")
    return len(pending), len(entries) - len(pending), len(deleted), expected


@_site.observed("rest_time_automation.synchronize_person_rest")
def synchronize_person_rest(driver, person, roc_year, month, entries, *, confirmed_days=None, status, report_stage,
                            reopen=None, reviewed=None):
    parent_window = driver.current_window_handle

    def read_fresh_popup(candidate, expected):
        nonlocal driver, parent_window
        try:
            if candidate is driver:
                close_current_popup(candidate, parent_window)
            else:
                driver = candidate
                parent_window = candidate.current_window_handle
            select_base_month(candidate, roc_year, month, acknowledge_alerts=True)
            refreshed = find_person_link(candidate, "", target_name=person.name, strict_target_name=True)
            open_person_popup(candidate, refreshed)
            return wait_for_rest_popup(candidate, roc_year, month, expected)
        except (RuntimeError, *BROWSER_CONNECTION_ERRORS) as exc:
            raise DutyBaseReadbackUnavailable("無法重新查詢個人小時假紀錄。") from exc

    def read_after_change(candidate, expected, interrupted):
        report_stage("rest_verify")

        def verify(observed):
            if interrupted or observed is not candidate:
                return observed, read_fresh_popup(observed, expected)
            return observed, wait_for_rest_popup(observed, roc_year, month, expected)

        return readback_with_recovery(
            candidate, verify, reopen, "尚未確認休息時間的變更，請查詢網站的個人小時假紀錄。",
        )

    report_stage("rest_compare")
    open_person_popup(driver, person)
    inserted, kept, deleted, expected = reconcile_rest_popup(
        driver, roc_year, month, entries, confirmed_days=confirmed_days, status=status,
        read_after_change=read_after_change, reviewed=reviewed,
    )
    if inserted or deleted or reviewed:
        report_stage("rest_verify")
        readback_with_recovery(
            driver, lambda candidate: read_fresh_popup(candidate, expected), reopen,
            "尚未確認休息時間的變更，請查詢網站的個人小時假紀錄。",
        )
    close_current_popup(driver, parent_window)
    return inserted, kept, deleted


def fill_and_insert_entry(driver, entry: RestEntry) -> None:
    set_form_values(driver, entry)
    try:
        clicked = js_click(driver, "_btnInsert")
    except UnexpectedAlertPresentException:
        clicked = True
    confirmed = wait_for_alert_if_any(driver)
    if not clicked and not confirmed:
        raise RuntimeError("找不到新增按鈕。")
    _site.probe(driver, "rest_time_automation.fill_and_insert_entry.1")
    WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.ID, "_selOFFTYPE")))


REST_FORM_OPTION_SCRIPT = r"""
function selectOption(id, value) {
  const select = document.getElementById(id);
  if (!select || select.disabled || !select.options) return null;
  const isHour = id === '_selTASKHOURS' || id === '_selTASKHOURE';
  const pattern = isHour
    ? /^([0-9]{1,2})(?::00|時|點)?$/
    : /^(?:(?:[0-9]{2,4}[/.-年])?[0-9]{1,2}[/.-月])?([0-9]{1,2})(?:日|號)?$/;
  const matches = Array.from(select.options).filter(option => {
    if (option.disabled) return false;
    const label = String(option.text || '').replace(/\s+/g, '');
    const parsed = (label || String(option.value || '').trim()).match(pattern);
    return Boolean(parsed && Number(parsed[1]) === Number(value));
  });
  return matches.length === 1 ? matches[0] : null;
}
"""


def set_form_values(driver, entry: RestEntry) -> None:
    _site.probe(driver, "rest_time_automation.set_form_values.1", ('_selTASKDATE',))
    result = driver.execute_script(
        REST_FORM_OPTION_SCRIPT + """
        function setByOptionText(id, text) {
          const el = document.getElementById(id);
          if (!el || el.disabled || !el.options) return false;
          const options = Array.from(el.options).filter(option => !option.disabled && (option.text || '').trim() === text);
          if (options.length !== 1) return false;
          el.selectedIndex = options[0].index;
          el.dispatchEvent(new Event('change', {bubbles: true}));
          return true;
        }
        const missing = [];
        if (!setByOptionText('_selOFFTYPE', '小時假')) missing.push('假別單位');
        if (!setByOptionText('_selLEAVETYPE', '休息')) missing.push('項目');
        const dutyDay = selectOption('_selTASKDATE', arguments[0]);
        const dutyDate = document.getElementById('_selTASKDATE');
        if (!dutyDay) {
          missing.push('勤務日期');
        } else {
          dutyDate.selectedIndex = dutyDay.index;
          dutyDate.dispatchEvent(new Event('change', {bubbles: true}));
        }
        return missing;
        """,
        f"{entry.duty_day:02d}",
    )
    if result:
        raise RuntimeError(f"小視窗欄位設定失敗：{', '.join(result)}")

    times = (
        f"{entry.start_day:02d}", f"{entry.start_hour:02d}",
        f"{entry.end_day:02d}", f"{entry.end_hour:02d}",
    )
    _site.probe(driver, "rest_time_automation.set_form_values.2")
    WebDriverWait(driver, 10).until(
        lambda d: d.execute_script(
            REST_FORM_OPTION_SCRIPT + """
            function hasOption(id, value) {
              return Boolean(selectOption(id, value));
            }
            return hasOption('_selDATES', arguments[0])
              && hasOption('_selTASKHOURS', arguments[1])
              && hasOption('_selDATEE', arguments[2])
              && hasOption('_selTASKHOURE', arguments[3]);
            """,
            *times,
        )
    )

    _site.probe(driver, "rest_time_automation.set_form_values.3", ('_txtSumHour',))
    result = driver.execute_script(
        REST_FORM_OPTION_SCRIPT + """
        const fields = [
          ['_selDATES', '起始日期'],
          ['_selTASKHOURS', '起始小時'],
          ['_selDATEE', '結束日期'],
          ['_selTASKHOURE', '結束小時'],
        ];
        const missing = [];
        for (const [index, [id, label]] of fields.entries()) {
          const selected = selectOption(id, arguments[index]);
          if (!selected) {
            missing.push(label);
            continue;
          }
          const el = document.getElementById(id);
          el.selectedIndex = selected.index;
          el.dispatchEvent(new Event('change', {bubbles: true}));
        }
        const sum = document.getElementById('_txtSumHour');
        if (sum) {
          sum.value = arguments[4];
          sum.dispatchEvent(new Event('change', {bubbles: true}));
        }
        function selectedMatches(id, value) {
          const el = document.getElementById(id);
          const option = selectOption(id, value);
          return Boolean(el && option && el.selectedIndex === option.index);
        }
        function selectedLabel(id) {
          const el = document.getElementById(id);
          return (el?.options[el.selectedIndex]?.text || '').trim();
        }
        if (selectedLabel('_selOFFTYPE') !== '小時假') missing.push('假別單位讀回不符');
        if (selectedLabel('_selLEAVETYPE') !== '休息') missing.push('項目讀回不符');
        if (!selectedMatches('_selTASKDATE', arguments[5])) missing.push('勤務日期讀回不符');
        for (const [index, [id, label]] of fields.entries()) {
          if (!selectedMatches(id, arguments[index])) missing.push(label + '讀回不符');
        }
        if (!sum || String(sum.value).trim() !== String(arguments[4])) missing.push('時數讀回不符');
        return missing;
        """,
        *times,
        str(entry.hours),
        f"{entry.duty_day:02d}",
    )
    if result:
        raise RuntimeError(f"小視窗欄位設定失敗：{', '.join(result)}")


def wait_for_alert_if_any(driver) -> bool:
    try:
        alert = WebDriverWait(driver, 2).until(EC.alert_is_present())
        alert.accept()
        return True
    except TimeoutException:
        return False


def close_current_popup(driver, parent_window: str) -> None:
    if parent_window == driver.current_window_handle or parent_window not in driver.window_handles:
        raise RuntimeError("找不到休息小視窗原本的勤務基準表。")
    driver.close()
    driver.switch_to.window(parent_window)
