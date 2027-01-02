from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import time
import openpyxl
import re
import sys
import warnings
import json
import os
import tempfile
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
from io import BytesIO
from urllib.parse import quote
from selenium.common.exceptions import NoAlertPresentException, NoSuchFrameException, NoSuchWindowException, TimeoutException, UnexpectedAlertPresentException
import threading
from pathlib import Path
from openpyxl.utils import get_column_letter
from copy import copy
import unicodedata
from zipfile import ZipFile

PACKAGE_DIR = Path(__file__).resolve().parents[1]
if str(PACKAGE_DIR) not in sys.path:
    sys.path.insert(0, str(PACKAGE_DIR))

from app_core import site_observation as _site
from app_core.diagnostics_service import sanitize_diagnostic_value
from app_core.duty_sheet_service import daily_commander_from_role_summary
from app_core.scheduled_folder_service import DAILY_SCREENSHOT_DIR, NIGHT_SCREENSHOT_DIR
from duty_rehearsal import (
    build_driver,
    login as shared_duty_login,
    position_browser_in_rect,
    quit_driver,
    retain_browser_for_seconds,
    retry_duty_browser_session_open,
)

# ==========================================
# [區塊一] 模組導入與全域設定 (Imports & Config)
# ==========================================

# 隱藏 Excel 格式警告，保持黑視窗乾淨
warnings.filterwarnings("ignore", category=UserWarning)

# 全域狀態更新函數 (確保執行緒安全)
_runtime_status_callback = None


def log_status(msg):
    try:
        print(msg)
    except Exception:
        pass
    callback = globals().get("_runtime_status_callback")
    if callable(callback):
        try:
            callback(clean_status_message(msg))
        except Exception:
            pass

def clean_status_message(msg):
    text = str(msg).strip()
    return re.sub(r'^(?:[➡⏳📂✅⚠❌🧠🖼☁🎉️]\s*)+', '', text).strip()

def truncate_external_duty_name(value, max_units=24):
    """Keep external-duty labels within the website's 12 CJK-character limit."""

    kept = []
    used_units = 0
    for character in str(value or ""):
        character_units = 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
        if used_units + character_units > max_units:
            break
        kept.append(character)
        used_units += character_units
    return "".join(kept)


# ==========================================
# [區塊二] 設定、日期、Excel 截圖與通知工具 (Config, Excel, Notification)
# 放置不直接操作勤務網站的共用工具；網站 Selenium 動作集中在區塊四、五。
# ==========================================
SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
DEFAULT_CAPTURE_TOP_ROW = 3
DEFAULT_CAPTURE_BOTTOM_ROW = 36

# 2-1. 設定檔讀寫
def get_default_config():
    return {
        "login": {
            "user_id": "",
            "user_pwd": ""
        },
        "last_selection": {
            "attack": "新坡15/KES-5922",
            "stop": "新坡11/KEC-2608",
            "amb1": "新坡91/BGV-2310",
            "amb2": "新坡93/BSL-9230"
        },
        "car_options": {
            "attack": ["新坡15/KES-5922", "新坡16/981-S5"],
            "stop": ["新坡11/KEC-2608"],
            "amb": ["新坡91/BGV-2310", "新坡92/BXB-7593", "新坡93/BSL-9230", "新坡95/BPE-5951"]
        },
        "hidden_car_options": {
            "attack": [],
            "amb": []
        },
        "notification": {
            "enabled": False,
            "provider": "line",
            "line_channel_access_token": "",
            "line_to_id": "",
            "line_group_id": "",
            "gcs_bucket_name": "sinpo-duty-schedule-images",
            "gcs_service_account_json": "effortless-leaf-353501-63492cc3ece4.json"
        }
    }

def merge_config(defaults, loaded):
    for key, value in defaults.items():
        if key not in loaded:
            loaded[key] = value
        elif isinstance(value, dict) and isinstance(loaded[key], dict):
            loaded[key] = merge_config(value, loaded[key])
    return loaded

def normalize_car_options(config):
    default_config = get_default_config()
    car_options = config.setdefault("car_options", {})
    hidden_options = config.setdefault("hidden_car_options", {})
    if not isinstance(hidden_options, dict):
        hidden_options = {}
        config["hidden_car_options"] = hidden_options

    for group, default_values in default_config.get("car_options", {}).items():
        values = car_options.get(group, [])
        if not isinstance(values, list):
            values = []
        hidden_values = hidden_options.get(group, [])
        if not isinstance(hidden_values, list):
            hidden_values = []

        hidden_set = set(hidden_values)
        merged_values = []
        for item in values + default_values:
            if item and item not in hidden_set and item not in merged_values:
                merged_values.append(item)
        car_options[group] = merged_values
        hidden_options[group] = [item for item in hidden_values if item]

    return config

def resolve_config_path(path_value):
    if not path_value:
        return ""
    path_text = str(path_value).strip()
    path_obj = Path(path_text)
    if path_obj.is_absolute():
        return str(path_obj)
    return str((CONFIG_FILE.parent / path_obj).resolve())

def screenshot_archive_root():
    script_dir = Path(__file__).resolve().parent
    if script_dir.name == "duty_sheet_legacy":
        return script_dir.parent
    return script_dir

def screenshot_date_name(target_date):
    digits = re.sub(r"\D", "", str(target_date or ""))
    if len(digits) >= 4:
        return digits[-4:]
    return datetime.now().strftime("%m%d")

def screenshot_archive_path(folder_name, target_date):
    output_dir = screenshot_archive_root() / folder_name
    output_dir.mkdir(parents=True, exist_ok=True)
    return output_dir / f"{screenshot_date_name(target_date)}.png"

def load_config():
    """載入設定檔，若不存在則給予預設值"""
    default_config = get_default_config()
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return normalize_car_options(merge_config(default_config, json.load(f)))
    return normalize_car_options(default_config)

def save_config(selection, login_settings=None, notification_settings=None, car_options=None, hidden_car_options=None):
    """儲存本次選擇、登入資訊與通知設定到設定檔"""
    config = load_config()
    if login_settings is None:
        login_settings = config.get("login", get_default_config()["login"])
    config["login"] = login_settings
    config["last_selection"] = selection
    if car_options is not None:
        config["car_options"] = car_options
    if hidden_car_options is not None:
        config["hidden_car_options"] = hidden_car_options
    if notification_settings is None:
        notification_settings = config.get("notification", get_default_config()["notification"])
    config["notification"] = notification_settings
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4, ensure_ascii=False)


# 2-2. 日期、文字與 Excel 儲存格工具
def convert_to_minguo(date_obj):
    """西元轉民國格式 (例: 1150426)"""
    return f"{date_obj.year - 1911}{date_obj.strftime('%m%d')}"

def clean_v(v):
    """徹底清理番號：移除中文(全員)、0、標點符號，只留數字與逗號"""
    if v is None: return ""
    v_str = str(v).strip().replace(".0", "")
    v_str = re.sub(r'[，、。．·‧\.\n\r\s]+', ',', v_str)
    v_str = re.sub(r'[^0-9,]', '', v_str) 
    v_str = re.sub(r',+', ',', v_str).strip(',')
    return v_str if v_str not in ["0", "0.0", "nan", ""] else ""

def clean_to_list(v):
    """將清理後的番號字串轉為 List"""
    res = clean_v(v)
    return [x for x in res.split(',') if x] if res else []

def clean_to_list_excluding(v, excluded_numbers):
    """將番號字串轉為 List，並排除輪休基準表標示不需登打的人員。"""
    excluded = {normalize_staff_number(no) for no in excluded_numbers}
    return [number for number in clean_to_list(v) if normalize_staff_number(number) not in excluded]

def clean_v_excluding(v, excluded_numbers):
    """回傳已排除指定番號的逗號字串。"""
    return ",".join(clean_to_list_excluding(v, excluded_numbers))

def normalize_header_text(value):
    return re.sub(r"\s+", "", str(value or "").strip())

def roster_header_columns(sheet):
    """以標題文字定位輪休基準表的人員清單欄位，避免欄位位移。"""
    labels = {"no": "番號", "name": "姓名", "class": "班表欄位"}
    for row in range(1, sheet.max_row + 1):
        columns = {}
        for col in range(1, sheet.max_column + 1):
            text = normalize_header_text(sheet.cell(row=row, column=col).value)
            for key, label in labels.items():
                if text == label:
                    columns[key] = col
        if all(key in columns for key in labels):
            columns["row"] = row
            return columns
    return {}

def trainee_numbers_from_workbook(workbook):
    """從輪休基準表的班表欄位讀取實習生番號。"""
    roster_sheet = next((sheet for sheet in workbook.worksheets if "輪休" in str(sheet.title)), None)
    if roster_sheet is None:
        return set()
    headers = roster_header_columns(roster_sheet)
    if not headers:
        return set()
    trainee_numbers = set()
    for row in range(headers["row"] + 1, roster_sheet.max_row + 1):
        class_text = normalize_header_text(roster_sheet.cell(row=row, column=headers["class"]).value)
        if "實習" not in class_text:
            continue
        trainee_numbers.update(clean_to_list(roster_sheet.cell(row=row, column=headers["no"]).value))
    return trainee_numbers

def find_header_column(sheet, row, label):
    """在指定列用標題文字找欄位。"""
    target = normalize_header_text(label)
    for col in range(1, sheet.max_column + 1):
        if normalize_header_text(sheet.cell(row=row, column=col).value) == target:
            return col
    return 0

def duty_status_labels_from_workbook(workbook):
    """讀取班別參數的假別對照，空白假別通常代表上班。"""
    params_sheet = next((sheet for sheet in workbook.worksheets if "班別參數" in str(sheet.title)), None)
    labels = {"": "上班"}
    if params_sheet is None:
        return labels
    for row in range(1, params_sheet.max_row + 1):
        code = normalize_header_text(params_sheet.cell(row=row, column=1).value)
        label = normalize_header_text(params_sheet.cell(row=row, column=2).value)
        if label:
            labels[code] = label
    return labels

ANNOTATION_LEAVE_TYPES = ("公假", "輪休公假", "搶演停休")


def roster_attendance_for_date(workbook, day_int):
    """從輪休基準表讀出目標日的番號和班別。"""
    roster_sheet = next((sheet for sheet in workbook.worksheets if "輪休" in str(sheet.title)), None)
    if roster_sheet is None:
        return []

    date_row, date_col = 0, 0
    for row in range(1, roster_sheet.max_row + 1):
        for col in range(1, roster_sheet.max_column + 1):
            if normalize_header_text(roster_sheet.cell(row=row, column=col).value) == "日期":
                date_row, date_col = row, col
                break
        if date_col:
            break
    if not date_col or date_row <= 1:
        return []

    target_row = 0
    for row in range(date_row + 1, roster_sheet.max_row + 1):
        day_values = clean_to_list(roster_sheet.cell(row=row, column=date_col).value)
        if str(day_int) in day_values:
            target_row = row
            break
    if not target_row:
        return []

    status_labels = duty_status_labels_from_workbook(workbook)
    attendance = []
    for col in range(date_col + 2, roster_sheet.max_column + 1):
        header = normalize_header_text(roster_sheet.cell(row=date_row, column=col).value)
        if header == "最低人數":
            break
        numbers = clean_to_list(roster_sheet.cell(row=date_row - 1, column=col).value)
        if not header or not numbers:
            continue
        duty_code = normalize_header_text(roster_sheet.cell(row=target_row, column=col).value)
        status = status_labels.get(duty_code, duty_code if duty_code in ANNOTATION_LEAVE_TYPES else "")
        attendance.append((numbers[0], status))
    return attendance


def expected_on_duty_numbers_from_roster(workbook, day_int, excluded_numbers):
    """依輪休基準表計算當日應排人員，取代 Excel FILTER/XLOOKUP 結果。"""
    excluded = {normalize_staff_number(no) for no in excluded_numbers}
    return [number for number, status in roster_attendance_for_date(workbook, day_int)
            if status == "上班" and normalize_staff_number(number) not in excluded]


def expected_on_duty_numbers_from_daily_sheet(sheet, excluded_numbers):
    """保留巨集原本讀第 22 列「備勤」右側應排名單的備援路徑。"""
    standby_col = find_header_column(sheet, 22, "備勤")
    if not standby_col:
        return []
    return clean_to_list_excluding(get_merged_val(sheet, 22, standby_col + 1), excluded_numbers)

def expected_on_duty_numbers(workbook, sheet, day_int, excluded_numbers):
    expected = expected_on_duty_numbers_from_roster(workbook, day_int, excluded_numbers)
    if expected:
        return expected
    return expected_on_duty_numbers_from_daily_sheet(sheet, excluded_numbers)

def daily_sheet_formula_issues(sheet):
    """Check the saved calculation results before interpreting cells as assignments."""
    start_col = find_header_column(sheet, 5, "值班")
    end_col = find_header_column(sheet, 6, "指揮官")
    if not start_col or not end_col:
        return []

    issues = []
    for row in range(10, 34):
        errors = []
        for col in range(start_col, end_col + 1):
            cell = sheet.cell(row, col)
            value = get_merged_val(sheet, row, col) if isinstance(cell, openpyxl.cell.cell.MergedCell) else cell.value
            code = str(value or "").strip().upper()
            if cell.data_type == "e" or code in openpyxl.cell.cell.ERROR_CODES:
                errors.append(f"{cell.coordinate} ({code})")
        if errors:
            time_slot = str(sheet.cell(row, 2).value or "").strip() or f"第 {row} 列"
            issues.append(f"{time_slot}：【公式錯誤】" + "、".join(errors))
    return issues


def validate_daily_sheet_assignments(
    workbook, sheet, day_int, excluded_numbers, *, ambulance1_columns=(), ambulance1_excluded_numbers=frozenset()
):
    """檢查每日勤務表是否有公式錯誤、同時段重複排班或漏排。"""
    issues = []
    start_col = find_header_column(sheet, 5, "值班")
    end_col = find_header_column(sheet, 6, "指揮官")
    if not start_col or not end_col:
        return [f"{sheet.title}：找不到「值班」或「指揮官」欄位，無法執行勤務表檢查。"]

    formula_issues = daily_sheet_formula_issues(sheet)
    if formula_issues:
        return formula_issues

    expected = expected_on_duty_numbers(workbook, sheet, day_int, excluded_numbers)
    if not expected:
        return [f"{sheet.title}：找不到當日應排名單，無法執行漏排檢查。"]

    for row in range(10, 34):
        row_title = str(sheet.cell(row=row, column=2).value or "").strip() or f"第 {row} 列"
        seen = {}
        duplicates = []
        for col in range(start_col, end_col + 1):
            value = get_merged_val(sheet, row, col)
            column_exclusions = ambulance1_excluded_numbers if col in ambulance1_columns else excluded_numbers
            for person in clean_to_list_excluding(value, column_exclusions):
                seen[person] = seen.get(person, 0) + 1
                if seen[person] == 2:
                    duplicates.append(person)

        missing = [person for person in expected if person not in seen]
        row_errors = []
        if duplicates:
            row_errors.append(f"【重複】{','.join(duplicates)}")
        if missing:
            row_errors.append(f"【漏排】{','.join(missing)}")
        if row_errors:
            issues.append(f"{row_title}：" + " ".join(row_errors))
    return issues

def format_daily_sheet_preflight_message(issues, guidance=""):
    shown = issues[:20]
    message = "勤務表檢查未通過，已停止登打。\n\n"
    if guidance:
        message += guidance + "\n\n"
    message += "\n".join(shown)
    if len(issues) > len(shown):
        message += f"\n...另有 {len(issues) - len(shown)} 項未列出"
    return message

def normalize_staff_number(value):
    numbers = clean_to_list(value)
    if not numbers:
        return ""
    try:
        return str(int(numbers[0]))
    except ValueError:
        return numbers[0]

def validate_daily_standby_against_duty_number_leave_types(daily_standby_numbers, website_rows, excluded_numbers):
    """確認每日備勤人員在勤務番號維護的休假別欄位為空白。"""
    excluded = {normalize_staff_number(number) for number in excluded_numbers}
    expected = []
    for number in daily_standby_numbers:
        normalized = normalize_staff_number(number)
        if normalized and normalized not in excluded and normalized not in expected:
            expected.append(normalized)

    website_by_number = {}
    for row in website_rows:
        number = normalize_staff_number(row.get("staff_no", ""))
        if number and number not in website_by_number:
            website_by_number[number] = row

    issues = []
    for number in expected:
        row = website_by_number.get(number)
        if row is None:
            issues.append(f"勤務番號維護找不到每日備勤番號 {number}。")
            continue
        leave_type = str(row.get("leave_type", "") or "").strip()
        if leave_type:
            name = str(row.get("name", "") or "").strip()
            person = f"{number}番 {name}".strip()
            issues.append(f"{person}在勤務番號維護的休假別不是空白（目前：{leave_type}）。")
    return issues

def normalize_mission_cell_value(value):
    return ",".join(clean_to_list(value))

def _mission_cell_mismatch_ids(expected_values, actual_values):
    return [
        element_id for element_id, expected in expected_values.items()
        if element_id not in actual_values
        or normalize_mission_cell_value(expected) != normalize_mission_cell_value(actual_values[element_id])
    ]

def validate_mission_cell_values(expected_values, actual_values, alert_messages=None):
    """以儲存後欄位值判定編組是否成功；提示文字本身不直接判定失敗。"""
    del alert_messages
    issues = []
    for element_id in _mission_cell_mismatch_ids(expected_values, actual_values):
        if element_id not in actual_values:
            issues.append(f"找不到救災任務編組欄位：{element_id}")
        else:
            issues.append(
                f"救災任務編組欄位 {element_id} 資料不一致："
                f"預期 {expected_values[element_id]!r}，實際 {actual_values[element_id]!r}"
            )
    return issues

def get_merged_val(sheet, row, col):
    """處理 Excel 合併儲存格讀取"""
    cell = sheet.cell(row=row, column=col)
    for merged_range in sheet.merged_cells.ranges:
        if cell.coordinate in merged_range:
            return sheet.cell(row=merged_range.min_row, column=merged_range.min_col).value
    return cell.value

def get_sheet_name_from_target_date(target_date):
    return f"{int(target_date[-2:])}號"

def sanitize_filename(name):
    return re.sub(r'[\\\\/:*?"<>|]+', "_", name)

def normalize_sheet_name(sheet_name, available_sheet_names):
    target_name = str(sheet_name).strip()
    if target_name in available_sheet_names:
        return target_name

    target_day_match = re.search(r"(\d+)", target_name)
    if target_day_match:
        target_day = int(target_day_match.group(1))
        for candidate in available_sheet_names:
            candidate_match = re.match(r"^\s*(\d+)", str(candidate).strip())
            if candidate_match and int(candidate_match.group(1)) == target_day:
                return candidate

    raise KeyError(f"Worksheet {sheet_name} does not exist.")

def resolve_capture_range(sheet):
    """以主表上方那列的大型合併儲存格決定左右邊界。"""
    merged_candidates = []
    for merged_range in sheet.merged_cells.ranges:
        min_col, min_row, max_col, max_row = merged_range.bounds
        if min_row != 3 or max_row != 3:
            continue
        merged_candidates.append((max_col - min_col, min_col, max_col))

    if not merged_candidates:
        return f"B{DEFAULT_CAPTURE_TOP_ROW}:AM{DEFAULT_CAPTURE_BOTTOM_ROW}"

    _, min_col, max_col = max(merged_candidates, key=lambda item: item[0])
    return (
        f"{get_column_letter(min_col)}{DEFAULT_CAPTURE_TOP_ROW}:"
        f"{get_column_letter(max_col)}{DEFAULT_CAPTURE_BOTTOM_ROW}"
    )

def resolve_night_capture_range(sheet):
    """夜間勤務截圖固定列 24-33，右界取第 6 列第一個含指揮官的欄位。"""
    end_col = 31  # AE
    for col in range(2, sheet.max_column + 1):
        cell_value = sheet.cell(row=6, column=col).value
        if cell_value is None:
            continue
        if "指揮官" in str(cell_value).strip():
            end_col = col
            break
    return f"B24:{get_column_letter(end_col)}33"

def fit_summary_cells_for_screenshot(worksheet, sheet_values, min_col, min_row, max_col, max_row):
    """截圖前微調右下角假別統計，避免窄欄把 10 顯示成 1。"""
    summary_labels = {"輪休", "月補", "補休", "請休", "公假", "婚假", "喪假", "身心假", "陪產假"}
    summary_start_row = max(min_row, max_row - 7)
    summary_start_col = max(min_col, max_col - 12)
    for row in range(summary_start_row, max_row + 1):
        for col in range(summary_start_col, max_col + 1):
            value = worksheet.Cells(row, col).Value
            if value is None or str(value).strip() not in summary_labels:
                continue
            end_col = min(max_col, col + 6)
            if end_col <= col:
                continue
            summary_range = worksheet.Range(worksheet.Cells(row, col + 1), worksheet.Cells(row, end_col))
            summary_range.ShrinkToFit = False
            summary_range.WrapText = False
            for value_col in range(col + 1, end_col + 1):
                original_value = sheet_values.cell(row=row, column=value_col).value
                if original_value is None or str(original_value).strip() == "":
                    continue
                value_cell = worksheet.Cells(row, value_col)
                value_cell.NumberFormat = "@"
                value_cell.Value = str(original_value)

def copy_range_picture_with_retry(export_range):
    last_error = None
    for appearance, picture_format in ((1, 2), (2, 2), (1, -4147), (2, -4147)):
        try:
            export_range.CopyPicture(Appearance=appearance, Format=picture_format)
            return
        except Exception as exc:
            last_error = exc
            time.sleep(0.5)
    raise RuntimeError("Excel 範圍複製圖片失敗") from last_error

def export_chart_to_png(chart, output_path):
    output_path = Path(output_path)
    try:
        if chart.Export(str(output_path)):
            return
    except Exception:
        pass

    fallback_path = Path(tempfile.gettempdir()) / f"sinposmart_capture_{datetime.now():%Y%m%d%H%M%S%f}.png"
    try:
        if not chart.Export(str(fallback_path)):
            raise RuntimeError("Excel 工作表匯出圖片失敗")
        shutil.move(str(fallback_path), str(output_path))
    finally:
        if fallback_path.exists():
            try:
                fallback_path.unlink()
            except Exception:
                pass

class DutyWorkbookRecalculationError(RuntimeError):
    """A source issue that can be explained without exposing raw Excel errors."""


def restore_duty_role_counts_in_copy(roster):
    """Use the known CountDutyByRole rule with values from the recalculated roster."""
    find_boundary = 'MATCH("最低人數",$5:$5,0)'
    matching_rows = []
    for row, (formula,) in enumerate(roster.Range("AH6:AH36").Formula, start=6):
        if not isinstance(formula, str):
            continue
        ranges = f'E{row}:INDEX({row}:{row},{find_boundary}-1),$AM$6:INDEX($AM:$AM,{find_boundary})'
        original = (
            f'=IF(C{row}="","",CountDutyByRole({ranges},"幹部")&"+"'
            f'&CountDutyByRole({ranges},"隊員"))'
        )
        if formula.strip().casefold().replace("@countdutybyrole(", "countdutybyrole(") == original.casefold():
            matching_rows.append(row)
    if not matching_rows:
        return False

    boundary = roster.Evaluate(find_boundary)
    if not isinstance(boundary, (int, float)) or not 5 < boundary <= 16384:
        return False
    duty_end = get_column_letter(int(boundary) - 1)
    role_range = f"AM6:AM{int(boundary)}"
    if roster.Evaluate(f"SUMPRODUCT(--ISERROR({role_range}))") != 0:
        return False
    role_values = roster.Range(role_range).Value2
    if not isinstance(role_values, tuple):
        role_values = ((role_values,),)
    roles = [str(value).strip(" ") if value is not None else "" for value, in role_values]

    changed = False
    for row in matching_rows:
        duty_range = f"E{row}:{duty_end}{row}"
        if roster.Evaluate(f"SUMPRODUCT(--ISERROR({duty_range}))") != 0:
            continue
        duty_values = roster.Range(duty_range).Value2
        duty_values = duty_values[0] if isinstance(duty_values, tuple) else (duty_values,)
        on_duty_roles = [
            role for duty, role in zip(duty_values, roles, strict=True)
            if duty is None or (isinstance(duty, str) and not duty.strip(" "))
        ]
        cadres = on_duty_roles.count("幹部")
        crew = sum(role not in {"", "幹部", "實習生"} for role in on_duty_roles)
        roster.Range(f"AH{row}").Formula = f'=IF(C{row}="","","{cadres}+{crew}")'
        changed = True
    return changed


def calculate_and_wait_for_excel(excel, pump_messages):
    excel.CalculateFullRebuild()
    deadline = time.monotonic() + 60
    while excel.CalculationState != 0:  # xlDone
        if time.monotonic() >= deadline:
            raise DutyWorkbookRecalculationError("Excel 計算尚未完成，請稍後再登打勤務表。")
        pump_messages()
        time.sleep(0.1)


def recalculate_duty_workbook(excel_path):
    """Calculate a local copy with desktop Excel and return its saved values."""
    import pythoncom
    import win32com.client

    path = Path(excel_path)
    source_stat = path.stat()
    source = path.read_bytes()
    with ZipFile(BytesIO(source)) as archive:
        if any(
            name.lower() == "xl/connections.xml"
            or name.lower().startswith(("xl/externallinks/", "xl/querytables/", "xl/macrosheets/"))
            for name in archive.namelist()
        ):
            raise DutyWorkbookRecalculationError("勤務表含外部連結或巨集工作表，請在 Excel 重算並儲存後再登打。")

    with tempfile.TemporaryDirectory(prefix="sinposmart-duty-calc-") as directory:
        source_copy = Path(directory) / f"source{path.suffix}"
        calculated_copy = source_copy.with_name(f"calculated{path.suffix}")
        source_copy.write_bytes(source)
        excel = workbook = None
        pythoncom.CoInitialize()
        try:
            excel = win32com.client.DispatchEx("Excel.Application")
            excel.Visible = False
            excel.DisplayAlerts = False
            excel.AutomationSecurity = 3  # Disable workbook macros before opening the copy.
            excel.EnableEvents = False
            excel.AskToUpdateLinks = False
            workbook = excel.Workbooks.Open(
                str(source_copy), UpdateLinks=0, ReadOnly=True, IgnoreReadOnlyRecommended=True, AddToMru=False
            )
            calculate_and_wait_for_excel(excel, pythoncom.PumpWaitingMessages)
            try:
                roster = workbook.Worksheets("輪休基準表")
            except pythoncom.com_error:
                roster = None
            if roster is not None and restore_duty_role_counts_in_copy(roster):
                calculate_and_wait_for_excel(excel, pythoncom.PumpWaitingMessages)
            workbook.SaveCopyAs(str(calculated_copy))
            calculated = calculated_copy.read_bytes()
        finally:
            try:
                if workbook is not None:
                    workbook.Close(SaveChanges=False)
            finally:
                try:
                    if excel is not None:
                        excel.Quit()
                finally:
                    pythoncom.CoUninitialize()

    current_stat = path.stat()
    if (source_stat.st_size, source_stat.st_mtime_ns) != (current_stat.st_size, current_stat.st_mtime_ns):
        raise DutyWorkbookRecalculationError("重算期間勤務表檔案已變更，請重新確認班表後再登打。")
    return calculated


# 2-3. Excel 截圖輸出
def export_excel_sheet_to_image(excel_path, sheet_name, capture_range=None, output_path=None):
    """使用本機 Excel 將指定工作表輸出為 PNG，並回傳實際擷取範圍。"""
    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise RuntimeError("Excel 截圖功能需要安裝 pywin32") from exc

    if output_path is None:
        output_dir = Path.cwd() / "screenshots"
        output_dir.mkdir(exist_ok=True)
        output_path = output_dir / f"{sanitize_filename(sheet_name)}_{datetime.now():%Y%m%d_%H%M%S}.png"
    else:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

    pythoncom.CoInitialize()
    excel = None
    workbook = None
    chart_object = None

    try:
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        excel.AutomationSecurity = 3
        excel.EnableEvents = False

        wb_meta = openpyxl.load_workbook(excel_path, read_only=False, keep_vba=False, data_only=False)
        wb_values = openpyxl.load_workbook(excel_path, read_only=False, keep_vba=False, data_only=True)
        try:
            resolved_sheet_name = normalize_sheet_name(sheet_name, wb_meta.sheetnames)
            sheet_meta = wb_meta[resolved_sheet_name]
            sheet_values = wb_values[normalize_sheet_name(sheet_name, wb_values.sheetnames)]
            worksheet_index = wb_meta.sheetnames.index(resolved_sheet_name) + 1
            if not capture_range:
                capture_range = resolve_capture_range(sheet_meta)

            workbook = excel.Workbooks.Open(os.path.abspath(excel_path), UpdateLinks=0, ReadOnly=False)
            worksheet = workbook.Worksheets(worksheet_index)

            min_col, min_row, max_col, max_row = openpyxl.utils.range_boundaries(capture_range)
            value_matrix = []
            for row in range(min_row, max_row + 1):
                row_values = []
                for col in range(min_col, max_col + 1):
                    row_values.append(sheet_values.cell(row=row, column=col).value)
                value_matrix.append(tuple(row_values))
            worksheet.Range(capture_range).Value = tuple(value_matrix)

            on_duty_ids = set()
            for row in range(9, 37):
                duty_id = sheet_values.cell(row=row, column=41).value  # AO
                duty_status = sheet_values.cell(row=row, column=43).value  # AQ
                if duty_id and duty_status in ("上班", "外宿"):
                    try:
                        on_duty_ids.add(int(duty_id))
                    except (TypeError, ValueError):
                        pass

            gray_color = 0xA5A5A5
            for row in range(8, 22):
                for id_col, name_col in ((36, 37), (38, 39)):  # AJ/AK, AL/AM
                    cell_value = sheet_values.cell(row=row, column=id_col).value
                    id_cell = worksheet.Cells(row, id_col)
                    name_cell = worksheet.Cells(row, name_col)
                    id_cell.Interior.Pattern = 0
                    name_cell.Interior.Pattern = 0
                    if cell_value is None:
                        continue
                    try:
                        duty_id = int(cell_value)
                    except (TypeError, ValueError):
                        continue
                    if duty_id in on_duty_ids:
                        id_cell.Interior.Pattern = 1
                        id_cell.Interior.Color = gray_color
            fit_summary_cells_for_screenshot(worksheet, sheet_values, min_col, min_row, max_col, max_row)
        finally:
            wb_meta.close()
            wb_values.close()
        export_range = worksheet.Range(capture_range)
        worksheet.Activate()
        excel.ActiveWindow.DisplayGridlines = False
        excel.ActiveWindow.Zoom = 90
        export_range.Select()
        time.sleep(1)

        copy_range_picture_with_retry(export_range)
        chart_object = worksheet.ChartObjects().Add(
            export_range.Left,
            export_range.Top,
            export_range.Width + 8,
            export_range.Height + 2
        )
        chart = chart_object.Chart
        chart.Paste()
        time.sleep(1)

        export_chart_to_png(chart, output_path)

        return str(output_path), export_range.Address
    finally:
        if chart_object is not None:
            try:
                chart_object.Delete()
            except Exception:
                pass
        if workbook is not None:
            workbook.Close(False)
        if excel is not None:
            excel.Quit()
        pythoncom.CoUninitialize()

# 2-4. GCS 上傳與 LINE 群組通知
def upload_image_to_gcs(image_path, target_date, notification_config):
    try:
        from google.cloud import storage
    except ImportError as exc:
        raise RuntimeError("Google Cloud Storage 上傳功能需要安裝 google-cloud-storage") from exc

    service_account_json = resolve_config_path(notification_config.get("gcs_service_account_json", ""))
    bucket_name = notification_config.get("gcs_bucket_name", "").strip()
    if not service_account_json or not os.path.exists(service_account_json):
        raise ValueError("GCS Service Account JSON 檔案不存在")
    if not bucket_name:
        raise ValueError("GCS Bucket 名稱未設定")

    client = storage.Client.from_service_account_json(service_account_json)
    bucket = client.bucket(bucket_name)
    upload_stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    object_name = f"duty-schedules/{target_date}/{upload_stamp}_{Path(image_path).name}"
    blob = bucket.blob(object_name)
    blob.upload_from_filename(image_path, content_type="image/png")

    try:
        blob.make_public()
    except Exception:
        pass

    return f"https://storage.googleapis.com/{bucket_name}/{quote(object_name)}"

def send_line_messages(messages, channel_access_token, to_id):
    try:
        import requests
    except ImportError as exc:
        raise RuntimeError("LINE 發送功能需要安裝 requests") from exc

    if not channel_access_token or not to_id:
        raise ValueError("LINE Channel Access Token 或接收者 ID 未設定")

    response = requests.post(
        "https://api.line.me/v2/bot/message/push",
        headers={
            "Authorization": f"Bearer {channel_access_token}",
            "Content-Type": "application/json"
        },
        json={"to": to_id, "messages": messages},
        timeout=60
    )
    response.raise_for_status()

def send_line_image(image_url, channel_access_token, to_id):
    send_line_messages(
        [{
            "type": "image",
            "originalContentUrl": image_url,
            "previewImageUrl": image_url
        }],
        channel_access_token,
        to_id
    )

def send_line_text(text, channel_access_token, to_id):
    send_line_messages(
        [{
            "type": "text",
            "text": text
        }],
        channel_access_token,
        to_id
    )

def send_group_notification(image_paths, target_date, notification_config):
    provider = (notification_config.get("provider") or "").lower().strip()
    if provider != "line":
        raise ValueError(f"不支援的通知平台: {provider}")

    channel_access_token = notification_config.get("line_channel_access_token", "").strip()
    to_id = (
        notification_config.get("line_to_id")
        or notification_config.get("line_group_id")
        or ""
    ).strip()
    completion_text = f"{target_date}勤務表登打完成"
    if isinstance(image_paths, (str, os.PathLike)):
        image_paths = [str(image_paths)]
    else:
        image_paths = [str(path) for path in image_paths]
    if not image_paths:
        raise ValueError("沒有可發送的截圖")

    image_urls = [
        upload_image_to_gcs(image_path, target_date, notification_config)
        for image_path in image_paths
    ]
    messages = [
        {
            "type": "image",
            "originalContentUrl": image_url,
            "previewImageUrl": image_url
        }
        for image_url in image_urls
    ]
    messages.append({
        "type": "text",
        "text": completion_text
    })
    send_line_messages(messages, channel_access_token, to_id)
    return {
        "provider": "LINE",
        "image_url": image_urls[0],
        "image_urls": image_urls,
        "text": completion_text
    }


def preview_night_excel_capture(excel_path, target_date):
    sheet_name = get_sheet_name_from_target_date(target_date)
    workbook = openpyxl.load_workbook(excel_path, read_only=False, keep_vba=False, data_only=False)
    try:
        resolved_sheet_name = normalize_sheet_name(sheet_name, workbook.sheetnames)
        capture_range = resolve_night_capture_range(workbook[resolved_sheet_name])
    finally:
        workbook.close()
    image_path, exported_range = export_excel_sheet_to_image(
        excel_path,
        sheet_name,
        capture_range=capture_range,
        output_path=screenshot_archive_path(NIGHT_SCREENSHOT_DIR, target_date)
    )
    return {
        "sheet_name": sheet_name,
        "image_path": image_path,
        "capture_range": exported_range
    }
def preview_excel_capture(excel_path, target_date):
    sheet_name = get_sheet_name_from_target_date(target_date)
    image_path, capture_range = export_excel_sheet_to_image(
        excel_path,
        sheet_name,
        output_path=screenshot_archive_path(DAILY_SCREENSHOT_DIR, target_date)
    )
    return {
        "sheet_name": sheet_name,
        "image_path": image_path,
        "capture_range": capture_range
    }


def capture_duty_sheet_images(excel_path, target_date, *, recalculated_workbook=None):
    """Capture both duty-sheet images without blocking website submission."""

    staging = tempfile.TemporaryDirectory(prefix="sinposmart-duty-capture-") if recalculated_workbook is not None else nullcontext()
    with staging as directory:
        if directory is not None:
            snapshot = Path(directory) / Path(excel_path).name
            snapshot.write_bytes(recalculated_workbook)
            excel_path = str(snapshot)
        return (
            preview_excel_capture(excel_path, target_date),
            preview_night_excel_capture(excel_path, target_date),
        )


# ==========================================
# [區塊三] 演算法大腦 (Core Logic Algorithm)
# 專注於救災任務編組的分配邏輯
# ==========================================

def unique_member_ids(member_ids):
    """依勤務表原順序保留有效且不重複的番號。"""
    return list(dict.fromkeys(str(member).strip() for member in member_ids if str(member).strip()))


def read_duty_row_crews(sheet, row, ex_map, excluded_numbers, *, ambulance1_excluded_numbers=None):
    """保留 Excel 原順序，分別讀取救護、備勤救災與同時段指揮官。"""
    ambulance1 = []
    ambulance1_exclusions = excluded_numbers if ambulance1_excluded_numbers is None else ambulance1_excluded_numbers
    for col in range(ex_map["救護_Excel"], ex_map["備勤_Excel"]):
        ambulance1.extend(clean_to_list_excluding(get_merged_val(sheet, row, col), ambulance1_exclusions))
    standby = []
    for col in range(ex_map["備勤_Excel"] + 1, ex_map["指揮官"]):
        standby.extend(clean_to_list_excluding(get_merged_val(sheet, row, col), excluded_numbers))
    commander = clean_to_list_excluding(
        get_merged_val(sheet, row, ex_map["指揮官"]), excluded_numbers
    )
    return unique_member_ids(ambulance1), unique_member_ids(standby), unique_member_ids(commander)


def daily_emergency_crew(ambulance1, standby, commanders, external):
    """保留一車全員與原有二車名額，僅在不足四人時借用外勤。"""
    crew = {}

    def take(members, limit=None):
        for member in members:
            if limit is not None and len(crew) >= limit:
                break
            number = normalize_staff_number(member)
            if number and number != "0":
                crew.setdefault(number, member)

    take(ambulance1)
    take(standby + commanders, max(4, len(crew) + 2))
    officers = {"1", "2", "3", "4", "5"}
    take(sorted(external, key=lambda member: normalize_staff_number(member) in officers), 4)
    return list(crew.values())


def daily_public_leave(sheet):
    """每日表右側的公假統計，空欄代表無人，沒有此欄才回退輪休表。"""
    summary = find_header_column(sheet, 22, "備勤") or find_header_column(sheet, 6, "指揮官") + 1
    for row in range(22, 34):
        for col in range(summary, sheet.max_column + 1):
            if normalize_header_text(sheet.cell(row, col).value) != "公假":
                continue
            if row > 8 and normalize_header_text(sheet.cell(8, col).value) == "班別":
                continue
            # 合併欄只在左上格存值，不能跨過公假欄讀到右側名冊番號。
            label = sheet.cell(row, col)
            end_col = next((area.max_col for area in sheet.merged_cells.ranges
                            if label.coordinate in area), col)
            cell = sheet.cell(row, end_col + 1)
            value = str(cell.value or "").strip()
            if cell.data_type == "e":
                raise ValueError("每日勤務表公假欄公式錯誤，請重算 Excel。")
            if value and not re.fullmatch(r"[0-9、，,．.。\s]+", value):
                return []
            return clean_to_list(value)
    return None


def read_rotation_cells(driver, target_date):
    """在原登入的獨立分頁唯讀查詢基準表，僅採目標日上列。"""
    from calendar import monthrange
    import rest_time_automation as rt

    year, month, day = int(target_date[:3]), int(target_date[3:5]), int(target_date[5:])
    days = monthrange(year + 1911, month)[1]
    original = driver.current_window_handle
    driver.switch_to.new_window("tab")
    try:
        rt.open_duty_base_table(driver)
        if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
            rt.select_base_month(driver, year, month, acknowledge_alerts=True)
        if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
            raise RuntimeError("勤務基準表月份無法確認，已停止登打。")
        _site.probe(driver, "sinposmart_1.read_rotation_cells.1")
        rows = driver.execute_script("""
            return Array.from(document.querySelectorAll('tr'))
              .filter(r => r.offsetWidth && !r.querySelector('table') && r.querySelector('textarea'))
              .map(r => [Array.from(r.cells).slice(0,5).map(c => c.innerText.trim()),
                         Array.from(r.querySelectorAll('textarea'), e => e.value.trim())]);
        """)
        # 隊員僅本人有下列，幹部可能人人有下列。依單位及姓名定位上列。
        cells = {}
        allow_lower = False
        for meta, values in rows:
            if len(values) != days:
                raise ValueError("勤務基準表日期欄不完整，已停止登打。")
            if not meta or normalize_header_text(meta[0]) != "新坡分隊":
                if not allow_lower or (meta and normalize_header_text(meta[0]).endswith("分隊")):
                    raise ValueError("勤務基準表單位或人員列異常，已停止登打。")
                allow_lower = False
                continue
            name = normalize_header_text(meta[2]) if len(meta) >= 3 else ""
            if not name or name in cells:
                raise ValueError("勤務基準表姓名空白或重複，已停止登打。")
            cells[name] = values[day - 1]
            allow_lower = True
        if not cells:
            raise ValueError("勤務基準表沒有可辨識的人員，已停止登打。")
        return cells
    finally:
        try:
            driver.close()
        finally:
            driver.switch_to.window(original)


def monthly_leave_members(workbook, cells):
    rotation = {name for name, value in cells.items() if "○" in value and "□" in value}
    stopped = {name for name, value in cells.items() if re.search(r"停(?=\s*[0-9０-９]|(?:\s|$))", value)}
    matched = rotation | stopped
    if not matched:
        return [], {}
    roster = next((sheet for sheet in workbook.worksheets if "輪休" in sheet.title), None)
    headers = roster_header_columns(roster) if roster is not None else {}
    by_name = {name: [] for name in matched}
    if headers:
        for row in range(headers["row"] + 1, roster.max_row + 1):
            name = normalize_header_text(roster.cell(row, headers["name"]).value)
            if name in matched:
                by_name[name].append(normalize_staff_number(roster.cell(row, headers["no"]).value))
    numbers = [number for matches in by_name.values() for number in matches]
    if (any(len(matches) != 1 for matches in by_name.values())
            or any(number in ("", "0") for number in numbers) or len(set(numbers)) != len(numbers)):
        raise ValueError("勤務基準表輪休公假或停休人員無法唯一對應 Excel 番號，已停止登打。")
    return (sorted((by_name[name][0] for name in rotation), key=int),
            {by_name[name][0]: name for name in stopped})


def duty_annotation_notes(remarks):
    for line in remarks.splitlines():
        entry = re.fullmatch(r"\s*([^：:]+)[：:]\s*(.*?)\s*", line)
        if entry:
            yield entry[1].strip(), entry[2]


def format_annotation_numbers(people):
    numbers = {
        int(number) for person in people
        if (number := normalize_staff_number(person)).isascii() and number.isdigit() and int(number) > 0
    }
    return [f"{number:02d}" for number in sorted(numbers)]


def build_duty_annotation(commander, personnel_deductions=(), *, roster_attendance=(), remarks="", trainee_numbers=(),
                          verified_rotation=None, verified_stops=None):
    """依大隊格式列出帶隊官、人力扣除和有資料的專項假別。"""
    deductions = {}
    leave = {kind: {} for kind in (*ANNOTATION_LEAVE_TYPES, "停休")}
    trainees = set(format_annotation_numbers(trainee_numbers))

    def included_numbers(people):
        return [number for number in format_annotation_numbers(people) if number not in trainees]

    def add_leave(kind, people, detail):
        if kind in ("公假", "輪休公假"):
            detail = re.sub(r"^[（(](.*)[）)]$", r"\1", detail).strip()
        for number in included_numbers(people):
            details = leave[kind].setdefault(number, [])
            if detail and detail not in details:
                details.append(detail)

    for number, kind in roster_attendance:
        if kind in ANNOTATION_LEAVE_TYPES:
            add_leave(kind, (number,), "")

    for kind, text in duty_annotation_notes(remarks):
        if kind not in leave:
            continue
        for item in re.split(r"[、；;]\s*(?=[0-9]{1,3}(?:[\s：:（(]|$))", text):
            entry = re.fullmatch(r"\s*([0-9]{1,3})(?![0-9])\s*[：:]?\s*(.*)", item)
            if entry:
                add_leave(kind, (entry[1],), entry[2].strip())

    for people, reason in personnel_deductions:
        reason = str(reason).strip()
        if not reason:
            continue
        typed_leave = re.fullmatch(r"(公假|輪休公假|搶演停休|停休)(?:[\s：:]+(.*))?", reason)
        if typed_leave:
            add_leave(typed_leave[1], people, (typed_leave[2] or "").strip())
        else:
            deductions.setdefault(reason, []).extend(people)

    # 依內勤請法扣除人力的輪休日不列輪休公假，含備註及基準表帶入的人員。
    deducted = {number for people in deductions.values() for number in included_numbers(people)}
    for number in deducted:
        leave["輪休公假"].pop(number, None)
    if verified_rotation is not None:
        verified = set(included_numbers(verified_rotation)) - deducted
        conflicts = set(leave["輪休公假"]) - verified
        if conflicts:
            raise ValueError(f"輪休公假設定與勤務基準表不符：{'、'.join(sorted(conflicts))}，請核對。")
        add_leave("輪休公假", verified, "")

    # 基準表決定名單，設定與目標日備註只補事由。管休或演練排班不作為停休依據。
    stop_entries = {}
    if verified_stops is not None:
        drills, general = leave["搶演停休"], leave["停休"]
        leave["搶演停休"], leave["停休"] = {}, {}
        for raw_number, name in verified_stops.items():
            for number in included_numbers((raw_number,)):
                reasons = set(drills.get(number, []) + general.get(number, []))
                reasons = {item.removeprefix(name).strip() for item in reasons}
                reasons = {re.sub(r"^[（(](.*)[）)]$", r"\1", item).strip() for item in reasons}
                reasons.discard("")
                detail = next(iter(reasons)) if len(reasons) == 1 else ""
                kind = "搶演停休" if number in drills and len(reasons) <= 1 else "停休"
                add_leave(kind, [number], detail)
                stop_entries[number] = f"{number} {name}（{detail}）"

    # 同番同日已明列輪休公假時，沿用公假事由，避免重複列名。
    for number, details in leave["輪休公假"].items():
        for detail in leave["公假"].pop(number, []):
            if detail not in details:
                details.append(detail)

    reductions = [
        f"{number}（{reason}）"
        for reason, people in deductions.items()
        for number in included_numbers(people)
    ]
    commander_no = next(iter(included_numbers((commander,))), "待確認")
    lines = [f"當日帶隊官：{commander_no}", f"扣除人力情形：{'、'.join(reductions) or '無'}"]
    for kind, people in leave.items():
        if people:
            entries = []
            for number in sorted(people, key=int):
                if kind in ("停休", "搶演停休") and number in stop_entries:
                    entries.append(stop_entries[number])
                    continue
                details = "、".join(people[number])
                if details and kind in ("公假", "輪休公假"):
                    entries.append(f"{number}（{details}）")
                else:
                    entries.append(f"{number} {details}" if details else f"{number}( )" if kind == "公假" else number)
            lines.append(f"{kind}：{'、'.join(entries)}")
    return "\n".join(lines)


def clean_duty_text(text, ordinal):
    """只移除段首 Unicode 空白及指定序號，保留內文與時段。"""
    text = str(text or "")
    def trim_start(value):
        index = 0
        while index < len(value) and (value[index].isspace() or unicodedata.category(value[index]) == "Cf"):
            index += 1
        return value[index:]
    text = trim_start(text)
    prefix = str(ordinal) + "、"
    return trim_start(text[len(prefix):]) if text.startswith(prefix) else text


def select_ambulance2_members(standby_ids, out_ids, ambulance1_ids):
    """救護2車優先用合格備勤，全靠外勤時優先取隊員，最多一名幹部。"""
    ambulance1 = set(unique_member_ids(ambulance1_ids))
    standby = [member for member in unique_member_ids(standby_ids) if member not in ambulance1]
    out_duty = [member for member in unique_member_ids(out_ids) if member not in ambulance1]
    if standby:
        return unique_member_ids(standby + out_duty)[:2]
    officer_numbers = {"1", "2", "3", "4", "5"}
    crew = [member for member in out_duty if normalize_staff_number(member) not in officer_numbers]
    officers = [member for member in out_duty if normalize_staff_number(member) in officer_numbers]
    return (crew + officers[:1])[:2]


def fire_candidate_pool(med_ids, disaster_ids, out_ids):
    """依備勤人數建立攻擊車與中繼車的五人起始候選池。"""
    standby = unique_member_ids(disaster_ids)
    ambulance1 = unique_member_ids(med_ids)[:2]
    out_duty = unique_member_ids(out_ids)
    standby_count = len(standby)

    if standby_count >= 5:
        return standby[:10]
    if standby_count == 4:
        return unique_member_ids(standby + ambulance1[:1])
    if standby_count == 3:
        return unique_member_ids(standby + ambulance1)
    if standby_count == 2:
        return unique_member_ids(standby + ambulance1 + out_duty[:1])
    if standby_count == 1:
        return unique_member_ids(standby + out_duty[:4])
    return out_duty[:5]


def first_available_member(preferred_ids, candidate_ids, excluded_ids):
    """優先取指定人員；衝突時依候選順序遞補。"""
    excluded = set(excluded_ids)
    for member in unique_member_ids(preferred_ids) + unique_member_ids(candidate_ids):
        if member not in excluded:
            return member
    return ""


def calculate_fire_mission(med_ids, disaster_ids, out_ids, daily_commander):
    """依勤務表規則編組互斥的攻擊車與中繼車，每車最多五人。"""
    standby = unique_member_ids(disaster_ids)
    out_duty = unique_member_ids(out_ids)
    pool = fire_candidate_pool(med_ids, standby, out_duty)
    commander = str(daily_commander).strip()

    if commander and commander not in pool:
        if len(pool) >= 10:
            pool[-1] = commander
        else:
            pool.append(commander)
        pool = unique_member_ids(pool)
    if len(pool) < 2:
        return None

    attack_preferred = standby[1:2] if len(standby) >= 2 else out_duty
    attack_driver = first_available_member(attack_preferred, pool, {commander})
    attack_team = [attack_driver] if attack_driver else []
    if commander and commander not in attack_team:
        attack_team.append(commander)
    if len(attack_team) < 2:
        officer_ids = [member for member in pool if member in {"1", "2", "3", "4", "5"}]
        attack_team.append(first_available_member(officer_ids, pool, set(attack_team)))

    relay_preferred = standby[:1] if standby else out_duty
    relay_driver = first_available_member(relay_preferred, pool, set(attack_team))
    relay_team = [relay_driver] if relay_driver else []

    occupied = set(attack_team + relay_team)
    for member in pool:
        if member in occupied:
            continue
        if len(relay_team) < 5:
            relay_team.append(member)
        elif len(attack_team) < 5:
            attack_team.append(member)
        occupied.add(member)

    return {"relay": ",".join(relay_team), "attack": ",".join(attack_team)}


# ==========================================
# [區塊四] 瀏覽器底層操作 (Browser Core & JS Hooks)
# 放最強的 JS 注入與跨 Frame 搜尋工具
# ==========================================

def super_js_execute(driver, element_id, action="click", value=""):
    """地毯式搜尋全網頁 ID 並執行動作 (支援存在檢查)"""
    js_code = """
    const targetId = arguments[0];
    const action = arguments[1];
    const value = arguments[2];
    function deepScan(win) {
        var el = win.document.getElementById(targetId);
        if (el) {
            if (action == 'click') { el.click(); if (el.onclick) el.onclick(); return true; }
            else if (action == 'set') {
                el.value = value;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
                el.dispatchEvent(new Event('blur', {bubbles: true}));
                return true;
            }
            else if (action == 'exists') { return (el.offsetWidth > 0 || el.offsetHeight > 0); }
            else if (action == 'editable') {
                return (el.offsetWidth > 0 || el.offsetHeight > 0) && 'value' in el && !el.disabled && !el.readOnly;
            }
            return true;
        }
        for (var i = 0; i < win.frames.length; i++) {
            try { if (deepScan(win.frames[i])) return true; } catch(e) {}
        }
        return false;
    }
    return deepScan(window.top);
    """
    _site.probe(driver, "sinposmart_1.super_js_execute.1")
    return driver.execute_script(js_code, element_id, action, value)

def accept_pending_alerts(driver, timeout=2):
    messages = []
    wait_seconds = max(0.1, float(timeout))
    while True:
        try:
            alert = WebDriverWait(driver, wait_seconds).until(EC.alert_is_present())
        except (NoAlertPresentException, NoSuchWindowException, TimeoutException):
            break
        try:
            message = str(alert.text or "").strip()
            if message:
                messages.append(message)
        except Exception:
            pass
        try:
            alert.accept()
        except (NoAlertPresentException, NoSuchWindowException):
            pass
        wait_seconds = 0.5
        time.sleep(0.2)
    return messages


def wait_for_popup_close_and_return_to_main(driver, wait, main_window, popup_window):
    """Recover from a popup closing while ChromeDriver still targets that popup."""
    def main_window_restored(candidate):
        try:
            candidate.switch_to.window(main_window)
            return popup_window not in candidate.window_handles
        except UnexpectedAlertPresentException:
            accept_pending_alerts(candidate, timeout=0.5)
            return False
        except NoSuchWindowException:
            return False

    try:
        _site.probe(wait, "sinposmart_1.wait_for_popup_close_and_return_to_main.1")
        wait.until(main_window_restored)
    except TimeoutException as error:
        raise RuntimeError(
            "勤務設定視窗儲存後未恢復主視窗，未執行後續登打。"
        ) from error
    return True

# ==========================================
# [區塊五] 網頁自動化動作方塊 (Web Automation Steps)
# 拆解成獨立任務，方便主流程呼叫
# ==========================================

def step_login(driver, uid, pwd):
    log_status("➡️ 執行登入勤務管理系統...")
    shared_duty_login(driver, uid, pwd)
    log_status("⏳ 登入資料已送出，正在確認勤務頁面...")

def step_navigate_menu(driver, wait):
    log_status("➡️ 正在開啟勤務分配表維護(外勤)...")
    _site.probe(wait, "sinposmart_1.step_navigate_menu.1")
    wait.until(EC.frame_to_be_available_and_switch_to_it("ehrFrame"))
    _site.probe(driver, "sinposmart_1.step_navigate_menu.2")
    driver.execute_script("""
        function bClick(w){
            var i=w.document.getElementsByName('nodeIcon1');
            for(var j=0;j<i.length;j++){if(i[j].src.indexOf('pnode')>-1)i[j].click();}
            var a=w.document.getElementsByTagName('a');
            for(var k=0;k<a.length;k++){if(a[k].innerText.indexOf('勤務分配表維護(外勤)')>-1){a[k].click();return true;}}
            var f=w.document.getElementsByTagName('frame');
            for(var l=0;l<f.length;l++){if(bClick(f[l].contentWindow))return true;}
            return false;
        }
        bClick(window.top);
    """)
    time.sleep(5)

def step_navigate_to_task_table(driver, wait, target_date=""):
    log_status("➡️ 正在開啟救災任務編組表...")
    state = {"navigation_phase": "menu_frame", "rejection_code": "frame_unavailable"}
    try:
        driver.switch_to.default_content()
        _site.probe(wait, "sinposmart_1.step_navigate_to_task_table.1")
        wait.until(EC.frame_to_be_available_and_switch_to_it("ehrFrame"))
    except Exception:
        raise _mission_failure("navigation", target_date, state, stage="vehicle_form_open") from None

    state = {"navigation_phase": "menu_click", "rejection_code": "menu_item_unconfirmed"}
    try:
        _site.probe(driver, "sinposmart_1.step_navigate_to_task_table.2")
        clicked = driver.execute_script("""
        const url = new URL(window.top.location.href);
        if (url.origin !== 'https://dutymgt.tyfd.gov.tw' || !url.pathname.startsWith('/tyfd119/')) return false;
        function bClick(w){
            var i=w.document.getElementsByName('nodeIcon1');
            for(var j=0;j<i.length;j++){if(i[j].src.indexOf('pnode')>-1)i[j].click();}
            var a=w.document.getElementsByTagName('a');
            for(var k=0;k<a.length;k++){
                if(a[k].innerText.indexOf('救災任務編組表')>-1){
                    a[k].click();
                    return true;
                }
            }
            var f=w.document.getElementsByTagName('frame');
            for(var l=0;l<f.length;l++){if(bClick(f[l].contentWindow))return true;}
            return false;
        }
        return bClick(window.top);
        """)
    except Exception:
        raise _mission_failure("navigation", target_date, state, stage="vehicle_form_open") from None
    if clicked is not True:
        raise _mission_failure("navigation", target_date, state, stage="vehicle_form_open")
    state = {}
    phase = "query_ready"
    try:
        if not re.fullmatch(r"\d{7}", str(target_date)):
            raise ValueError("invalid mission date")
        def query_ready(candidate):
            nonlocal state
            driver.switch_to.default_content()
            _site.probe(driver, "sinposmart_1.query_ready.1")
            observed = driver.execute_script(_MISSION_FORM_JS, target_date, [], "query_ready", "", {})
            state = observed if isinstance(observed, dict) else {}
            return state.get("ready") is True
        _site.probe(wait, "sinposmart_1.step_navigate_to_task_table.3")
        wait.until(query_ready)
        phase = "initial_query_start"
        token = str(time.monotonic_ns())
        try:
            _site.probe(driver, "sinposmart_1.step_navigate_to_task_table.4")
            started = driver.execute_script(_MISSION_FORM_JS, target_date, [], "prepare_query", token, {})
        except UnexpectedAlertPresentException:
            started = None
        if started is not True and started is not None:
            raise ValueError("mission query not started")
        accept_pending_alerts(driver, timeout=0.5)
        phase = "initial_query_readback"
        def query_finished(candidate):
            nonlocal state
            driver.switch_to.default_content()
            _site.probe(driver, "sinposmart_1.query_finished.1")
            observed = driver.execute_script(_MISSION_FORM_JS, target_date, [], "read", token, {})
            if isinstance(observed, dict):
                state = observed
            return isinstance(observed, dict) and isinstance(observed.get("values"), dict)
        _site.probe(wait, "sinposmart_1.step_navigate_to_task_table.5")
        wait.until(query_finished)
    except Exception:
        raise _mission_failure("navigation", target_date, {**state, "navigation_phase": phase}, stage="vehicle_form_open") from None
    return True


def step_open_mission_vehicle_settings(driver, target_date):
    state = {"navigation_phase": "vehicle_popup", "rejection_code": "vehicle_popup_unconfirmed"}
    try:
        if not re.fullmatch(r"\d{7}", str(target_date)):
            raise ValueError("invalid mission date")
        driver.switch_to.default_content()
        _site.probe(driver, "sinposmart_1.step_open_mission_vehicle_settings.1")
        observed = driver.execute_script(_MISSION_FORM_JS, target_date, [], "open_vehicles", "", {})
        if isinstance(observed, dict):
            state.update(observed)
        if state.get("opened") is not True:
            raise ValueError("mission vehicle popup not confirmed")
    except Exception:
        raise _mission_failure("navigation", target_date, state, stage="vehicle_form_open") from None
    return True

def step_prepare_content(driver, wait):
    log_status("➡️ 等待勤務基準表載入...")
    driver.switch_to.default_content()
    _site.probe(wait, "sinposmart_1.step_prepare_content.1")
    wait.until(EC.frame_to_be_available_and_switch_to_it("ehrFrame"))
    for i in range(5):
        try:
            _site.probe(wait, "sinposmart_1.step_prepare_content.2")
            wait.until(EC.frame_to_be_available_and_switch_to_it("contentFrame"))
            return True
        except TimeoutException:
            time.sleep(2)
    return False


def click_duty_query_button_when_ready(driver, wait, target_date, *, prewrite=False):
    log_status("⏳ 等待勤務基準表日期與查詢按鈕就緒...")

    def click_query(candidate):
        _site.probe(candidate, "sinposmart_1.click_query.1", ('_btnQuery', '_txtTaskDate'))
        return candidate.execute_script(r"""
            const expectedDate = String(arguments[0]).trim();
            function isVisibleAndEnabled(element) {
                const style = element.ownerDocument.defaultView.getComputedStyle(element);
                return element.getClientRects().length > 0 &&
                    style.display !== "none" && style.visibility !== "hidden" &&
                    !element.disabled && element.getAttribute("aria-disabled") !== "true";
            }
            function findAndClickCurrentForm(win) {
                let document = null;
                try { document = win.document; } catch (error) {}
                if (document) {
                    const dateInput = document.getElementById("_txtTaskDate");
                    const queryButton = document.getElementById("_btnQuery");
                    const actualDate = String(dateInput && dateInput.value || "").trim();
                    if (
                        dateInput && queryButton && actualDate === expectedDate &&
                        isVisibleAndEnabled(queryButton)
                    ) {
                        try {
                            document.__sinposmartQueryPending = true;
                            queryButton.click();
                            return true;
                        } catch (error) {}
                    }
                }
                for (let index = 0; index < win.frames.length; index += 1) {
                    try {
                        if (findAndClickCurrentForm(win.frames[index])) return true;
                    } catch (error) {}
                }
                return false;
            }
            return findAndClickCurrentForm(window.top);
        """, target_date) is True

    try:
        _site.probe(wait, "sinposmart_1.click_duty_query_button_when_ready.1")
        wait.until(click_query)
    except TimeoutException as error:
        message = "勤務基準表日期或查詢按鈕逾時，未執行登打。"
        if prewrite:
            raise DutyQueryPrewriteTimeout(message) from error
        raise RuntimeError(message) from error
    return True


class DutyQueryPrewriteTimeout(RuntimeError):
    """The first read-only duty query may be retried with a new browser."""


class DutyExistingDeletePrewriteUnavailable(RuntimeError):
    """No existing-duty delete click was sent, so a fresh-browser retry is safe."""


def wait_for_duty_query_completion(driver, wait, *, prewrite=False, expected_mode="", target_date=""):
    log_status("⏳ 等待勤務表查詢完成...")

    def query_completed(candidate):
        _site.probe(candidate, "sinposmart_1.query_completed.1", ('_pln_8_1',))
        mode = candidate.execute_script(_DUTY_POSTBACK_FORM_JS + r"""
            const expected = String(arguments[0] || '').trim();
            if (!current || current.doc.readyState !== 'complete' || current.doc.__sinposmartQueryPending ||
                !expected || String(current.date.value).trim() !== expected || !buttonReady(current.query)) return false;
            const {doc, form} = current;
            function ready(id, label) {
                const button = doc.getElementById(id);
                return button && button.form === form && buttonReady(button) &&
                    String(button.value || button.textContent).trim() === label;
            }
            const setup = ready('_btnOpenWinTaskCode', '設定勤務項目') && ready('_btnOpenWinUserNo', '設定勤務番號');
            const grid = doc.getElementById('_pln_8_1');
            const existing = grid && grid.form === form && buttonReady(grid) && ready('_btnDelete', '刪除今日勤務表');
            if (setup === Boolean(existing)) return false;
            doc.__sinposmartDeleteDate = existing ? expected : null;
            return setup ? 'setup' : 'existing';
        """, target_date)
        return mode if not expected_mode or mode == expected_mode else False

    try:
        _site.probe(wait, "sinposmart_1.wait_for_duty_query_completion.1")
        return wait.until(query_completed)
    except TimeoutException as error:
        message = (
            "既有勤務表刪除後尚未進入設定頁，已停止後續登打。"
            if expected_mode == "setup"
            else "勤務表查詢逾時，尚未進入設定頁或既有勤務表。"
        )
        if prewrite:
            raise DutyQueryPrewriteTimeout(message) from error
        raise RuntimeError(message) from error


def click_duty_existing_delete_and_accept_alert(driver):
    """刪除既有勤務表，處理網站同步跳出的原生提醒。"""
    log_status("⏳ 刪除既有勤務表，等待網站提醒...")

    try:
        _site.probe(driver, "sinposmart_1.click_duty_existing_delete_and_accept_alert.1", ('_areMEMO', '_btnDelete', '_pln_8_1'))
        clicked = driver.execute_script(_DUTY_POSTBACK_FORM_JS + r"""
            if (!current || current.doc.readyState !== 'complete') return false;
            const {doc, form, date} = current;
            const deleteButton = doc.getElementById("_btnDelete");
            const grid = doc.getElementById("_pln_8_1");
            const memo = doc.getElementById('_areMEMO');
            if (!buttonReady(memo) || memo.readOnly || !doc.__sinposmartDeleteDate || doc.__sinposmartDeleteDate !== String(date.value).trim() ||
                doc.__sinposmartQueryPending || !buttonReady(current.query) ||
                !grid || grid.form !== form || !buttonReady(grid) ||
                doc.querySelectorAll('[id="_btnDelete"]').length !== 1 || !buttonReady(deleteButton) ||
                deleteButton.form !== form || String(deleteButton.value).trim() !== '刪除今日勤務表') return false;
            doc.__sinposmartDeleteDate = null;
            deleteButton.click();
            return true;
        """)
    except UnexpectedAlertPresentException:
        # 原生提醒在按鈕點擊後立即出現時，Selenium 會先回報例外。
        clicked = True

    if clicked is None:
        # Chrome may return null while a synchronous confirm is still open.
        # A null result does not prove that no click was sent; never retry it.
        try:
            _site.probe(driver, "sinposmart_1.click_duty_existing_delete_and_accept_alert.2")
            WebDriverWait(driver, 3).until(EC.alert_is_present())
        except TimeoutException as error:
            raise RuntimeError(
                "既有勤務表刪除結果尚未確認，已停止登打以避免重複刪除。"
            ) from error
        clicked = True
    if clicked:
        accept_pending_alerts(driver, timeout=3)
    return clicked


def ensure_existing_duty_delete(driver):
    if click_duty_existing_delete_and_accept_alert(driver):
        return
    raise DutyExistingDeletePrewriteUnavailable(
        "既有勤務表刪除按鈕未就緒，未執行登打。"
    )


def wait_for_duty_result_grid(driver, wait, *, expected_columns=1):
    log_status("⏳ 等待勤務設定後的表格載入...")
    try:
        _site.probe(wait, "sinposmart_1.wait_for_duty_result_grid.1")
        wait.until(lambda candidate: (
            all(super_js_execute(candidate, f"_pln_8_{index}", "editable")
                for index in range(1, expected_columns + 1))
            and not super_js_execute(candidate, f"_pln_8_{expected_columns + 1}", "editable")
        ))
    except TimeoutException as error:
        raise RuntimeError(
            f"勤務基準表格逾時或欄位不符（預期 {expected_columns} 欄），尚未開始填寫或儲存。"
        ) from error
    return True


def click_duty_external_setup_button_when_ready(driver, wait):
    log_status("⏳ 等待設定勤務項目按鈕就緒...")

    def click_button(candidate):
        _site.probe(candidate, "sinposmart_1.click_button.1")
        return candidate.execute_script(r"""
            function findById(win, targetId) {
                let element = null;
                try { element = win.document.getElementById(targetId); } catch (error) {}
                if (element) return element;
                for (let index = 0; index < win.frames.length; index += 1) {
                    try {
                        element = findById(win.frames[index], targetId);
                        if (element) return element;
                    } catch (error) {}
                }
                return null;
            }
            const element = findById(window.top, "_btnOpenWinTaskCode");
            if (!element) return false;
            const style = element.ownerDocument.defaultView.getComputedStyle(element);
            const visible = element.getClientRects().length > 0 &&
                style.display !== "none" && style.visibility !== "hidden";
            const enabled = !element.disabled && element.getAttribute("aria-disabled") !== "true";
            const value = String(
                element.value || element.innerText || element.textContent || ""
            ).trim();
            if (!visible || !enabled || value !== "設定勤務項目") return false;
            try {
                element.click();
                return true;
            } catch (error) {
                return false;
            }
        """) is True

    try:
        _site.probe(wait, "sinposmart_1.click_duty_external_setup_button_when_ready.1")
        wait.until(click_button)
    except TimeoutException as error:
        raise RuntimeError(
            "設定勤務項目按鈕逾時，未執行外勤設定。"
        ) from error
    return True


def plan_duty_numbers(workbook, website_rows, required_numbers):
    """按姓名建立整份換號結果，先檢查最終番號，允許互換及連續換號。"""
    roster = next((sheet for sheet in workbook.worksheets if "輪休" in sheet.title), None)
    headers = roster_header_columns(roster) if roster is not None else {}
    if not headers:
        raise RuntimeError("找不到輪休基準表的姓名及番號，已停止登打。")
    by_name = {}
    for row in range(headers["row"] + 1, roster.max_row + 1):
        text = str(roster.cell(row, headers["no"]).value or "").strip()
        if not re.fullmatch(r"[0-9]+", text) or int(text) == 0:
            continue
        name = normalize_header_text(roster.cell(row, headers["name"]).value)
        if not name:  # 預留空位若有排勤，仍會由下方缺少人員檢查擋下。
            continue
        number = str(int(text))
        if name in by_name or number in by_name.values():
            raise RuntimeError(f"輪休基準表 {number} 番姓名或番號重複，已停止登打。")
        by_name[name] = number

    planned = []
    seen_names, seen_numbers, matched = set(), set(), set()
    for row in website_rows:
        name = normalize_header_text(row["name"])
        old = row["staff_no"].strip()
        if not name or name in seen_names:
            raise RuntimeError("勤務番號維護有空白或重複姓名，已停止登打。")
        seen_names.add(name)
        if old and not re.fullmatch(r"[0-9]+", old):
            raise RuntimeError("勤務番號維護含非數字番號，已停止登打。")
        current = str(int(old)) if old else ""
        number = by_name.get(name, current)
        if number and number in seen_numbers:
            raise RuntimeError(f"勤務番號維護換號後 {number} 番重複，已停止登打。")
        seen_numbers.add(number)
        if name in by_name:
            matched.add(number)
        planned.append(dict(row, staff_no=old if current == number else number))
    missing = (set(required_numbers) | {"1"}) - matched
    if missing:
        raise RuntimeError("勤務番號維護依姓名找不到 Excel 番號 " + "、".join(sorted(missing, key=int)) + "，已停止登打。")
    return planned


def read_duty_number_leave_rows(driver, *number_plan):
    _site.probe(driver, "sinposmart_1.read_duty_number_leave_rows.1")
    return driver.execute_script(r"""
        function cellText(cell) {
            return cell ? (cell.innerText || cell.textContent || '').trim() : '';
        }
        const inputs = Array.from(document.querySelectorAll('input[name^="_DESIGNATION"]'));
        function readRow(numberInput) {
            var row = numberInput.closest('tr');
            if (!row) return null;
            var nameInput = row.querySelector('input[name^="_hidName"]');
            return {
                staff_no: (numberInput.value || '').trim(),
                leave_type: cellText(row.cells[0]),
                name: (nameInput && nameInput.value.trim()) || cellText(row.cells[4])
            };
        }
        const [before, after] = arguments;
        if (before) {
            if (inputs.length !== before.length || inputs.length !== after.length) return [];
            for (const [i, input] of inputs.entries()) {
                const row = readRow(input);
                if (!row || row.name !== before[i].name || row.staff_no !== before[i].staff_no ||
                    row.leave_type !== before[i].leave_type) return [];
                if (row.staff_no !== after[i].staff_no && (input.disabled || input.readOnly)) return [];
            }
            inputs.forEach((input, i) => {
                if (before[i].staff_no !== after[i].staff_no) input.value = after[i].staff_no;
            });
        }
        return inputs.map(readRow).filter(Boolean);
    """, *number_plan) or []

class DutyNumberPopupOpenError(RuntimeError):
    """The read-only duty-number popup preflight did not reach a usable window."""

    def __init__(self, diagnostic):
        self.diagnostic = dict(diagnostic or {})
        super().__init__()

    def __str__(self):
        diagnostic = self.diagnostic
        yes_no = lambda value: "是" if value is True else "否" if value is False else "未知"
        retry_count = diagnostic.get("attempt", 1)
        retry_total = diagnostic.get("attempts", 2)
        return (
            "勤務番號設定視窗未開啟，已停止登打。"
            f"（按鈕：{yes_no(diagnostic.get('button_found'))}；"
            f"可見：{yes_no(diagnostic.get('button_visible'))}；"
            f"可用：{yes_no(diagnostic.get('button_enabled'))}；"
            f"已點擊：{yes_no(diagnostic.get('click_dispatched'))}；"
            f"視窗：{diagnostic.get('window_count_before', '?')}→{diagnostic.get('window_count_after', '?')}；"
            f"預檢重試：{retry_count}/{retry_total}；未開始勤務表刪除、填寫或儲存。）"
        )


def _click_duty_number_popup_button(driver):
    _site.probe(driver, "sinposmart_1._click_duty_number_popup_button.1")
    return driver.execute_script(r"""
        const targetId = arguments[0];
        function findById(win) {
            let element = null;
            try { element = win.document.getElementById(targetId); } catch (error) {}
            if (element) return element;
            for (let index = 0; index < win.frames.length; index += 1) {
                try {
                    const nested = findById(win.frames[index]);
                    if (nested) return nested;
                } catch (error) {}
            }
            return null;
        }
        const element = findById(window.top);
        if (!element) {
            return {button_found: false, button_visible: false, button_enabled: false, click_dispatched: false};
        }
        const style = element.ownerDocument.defaultView.getComputedStyle(element);
        const visible = element.getClientRects().length > 0 && style.display !== 'none' && style.visibility !== 'hidden';
        const enabled = !element.disabled && element.getAttribute('aria-disabled') !== 'true';
        if (!visible || !enabled || String(element.value || element.textContent).trim() !== "設定勤務番號") {
            return {button_found: true, button_visible: visible, button_enabled: enabled, click_dispatched: false};
        }
        element.click();
        return {button_found: true, button_visible: true, button_enabled: true, click_dispatched: true};
    """, "_btnOpenWinUserNo") or {}


def _duty_number_popup_window_count(driver, fallback=0):
    try:
        return len(driver.window_handles)
    except Exception:
        return fallback


def open_duty_number_popup(driver, wait):
    diagnostic = {}
    try:
        before_handles = list(driver.window_handles)
        diagnostic["window_count_before"] = len(before_handles)
        diagnostic.update(_click_duty_number_popup_button(driver))
    except Exception as error:
        diagnostic["click_error"] = type(error).__name__
        diagnostic.setdefault("window_count_before", 0)
        diagnostic.setdefault("window_count_after", diagnostic["window_count_before"])
        raise DutyNumberPopupOpenError(diagnostic) from error

    if not all(
        diagnostic.get(key) is True
        for key in ("button_found", "button_visible", "button_enabled", "click_dispatched")
    ):
        diagnostic["window_count_after"] = _duty_number_popup_window_count(
            driver,
            diagnostic["window_count_before"],
        )
        raise DutyNumberPopupOpenError(diagnostic)

    try:
        _site.probe(wait, "sinposmart_1.open_duty_number_popup.1")
        popup_handles = wait.until(
            lambda candidate: [
                handle for handle in candidate.window_handles if handle not in before_handles
            ]
            or False
        )
    except Exception as error:
        diagnostic["window_count_after"] = _duty_number_popup_window_count(
            driver,
            diagnostic["window_count_before"],
        )
        diagnostic["popup_wait_error"] = type(error).__name__
        raise DutyNumberPopupOpenError(diagnostic) from error

    popup_handle = popup_handles[0]
    try:
        driver.switch_to.window(popup_handle)
        _site.probe(driver, "sinposmart_1.open_duty_number_popup.2")
        WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.ID, "_btnSave")))
    except Exception as error:
        diagnostic["window_count_after"] = _duty_number_popup_window_count(
            driver,
            diagnostic["window_count_before"],
        )
        diagnostic["popup_ready_error"] = type(error).__name__
        raise DutyNumberPopupOpenError(diagnostic) from error

    diagnostic["window_count_after"] = _duty_number_popup_window_count(
        driver,
        diagnostic["window_count_before"],
    )
    return popup_handle, diagnostic


def preflight_duty_number_popup(driver, wait, daily_standby_numbers, excluded_numbers, workbook, crew_numbers):
    main_window = driver.current_window_handle
    _popup_handle, diagnostic = open_duty_number_popup(driver, wait)
    time.sleep(1.5)
    log_status("➡️ 輪休查找：比對每日備勤人員上班日...")
    try:
        leave_rows = read_duty_number_leave_rows(driver)
    except Exception as error:
        diagnostic["window_count_after"] = _duty_number_popup_window_count(
            driver,
            diagnostic["window_count_before"],
        )
        diagnostic["popup_read_error"] = type(error).__name__
        raise DutyNumberPopupOpenError(diagnostic) from error
    required = {normalize_staff_number(n) for n in daily_standby_numbers}
    required.difference_update(normalize_staff_number(n) for n in excluded_numbers)
    planned = plan_duty_numbers(workbook, leave_rows, required | crew_numbers)
    leave_issues = validate_daily_standby_against_duty_number_leave_types(
        daily_standby_numbers,
        planned,
        excluded_numbers,
    )
    if leave_issues:
        detail = "\n".join(leave_issues[:20])
        log_status(f"❌ 輪休查找未通過，共 {len(leave_issues)} 項，已停止登打")
        raise RuntimeError(
            "Excel 每日備勤與勤務番號維護休假別不一致，已停止登打。\n" + detail
        )
    log_status("✅ 輪休查找通過：每日備勤人員休假別均為空白")
    return main_window, (leave_rows, planned)


def retry_duty_number_popup_preflight(open_browser, preflight, cleanup=quit_driver, attempts=2):
    popup_attempts = max(1, min(int(attempts), 2))
    for attempt in range(1, popup_attempts + 1):
        driver = None
        try:
            driver = open_browser()
            preflight(driver)
        except (
            DutyNumberPopupOpenError,
            DutyQueryPrewriteTimeout,
            DutyExistingDeletePrewriteUnavailable,
        ) as error:
            if isinstance(error, DutyNumberPopupOpenError):
                error.diagnostic["attempt"] = attempt
                error.diagnostic["attempts"] = popup_attempts
            if driver is not None:
                try:
                    cleanup(driver)
                except Exception:
                    pass
            if attempt < popup_attempts:
                if isinstance(error, DutyQueryPrewriteTimeout):
                    log_status("⚠️ 勤務表首次查詢逾時，將以全新瀏覽器安全重試一次...")
                elif isinstance(error, DutyExistingDeletePrewriteUnavailable):
                    log_status("⚠️ 既有勤務表尚未刪除，將以全新瀏覽器安全重試一次...")
                else:
                    log_status("⚠️ 勤務番號小視窗預檢未通過，將以全新瀏覽器安全重試一次...")
                continue
            raise
        except Exception:
            if driver is not None:
                try:
                    cleanup(driver)
                except Exception:
                    pass
            raise
        if attempt > 1:
            log_status("✅ 勤務番號小視窗預檢已在全新瀏覽器恢復")
        return driver
    raise RuntimeError("勤務番號小視窗預檢未取得瀏覽器。")


def verify_saved_duty_numbers(driver, wait, main_window, planned):
    """儲存後重新開窗讀取，不使用儲存前的輸入值當作成功依據。"""
    def identities(rows):
        return sorted((normalize_header_text(row["name"]), row["staff_no"].lstrip("0"),
                       row["leave_type"].strip()) for row in rows)

    popup, _ = open_duty_number_popup(driver, wait)
    try:
        time.sleep(1.5)
        if identities(read_duty_number_leave_rows(driver)) != identities(planned):
            raise RuntimeError("勤務番號維護儲存後回查姓名、番號或休假別不符，已停止登打。")
    finally:
        driver.close()
        wait_for_popup_close_and_return_to_main(driver, wait, main_window, popup)
    log_status("✅ 勤務番號維護已儲存並回查通過")


def save_duty_number_popup(driver, wait, daily_commander, main_window):
    popup_window = driver.current_window_handle
    js_select_v2 = f"""
    (function() {{
        var commanderNo = "{daily_commander}".trim();
        var bossNo = "1";
        var allCbs = document.querySelectorAll('input[type="checkbox"]');
        for (var a = 0; a < allCbs.length; a++) {{ allCbs[a].checked = false; }}
        var rows = document.querySelectorAll('tr');
        for (var i = 0; i < rows.length; i++) {{
            var cells = rows[i].getElementsByTagName('td');
            if (cells.length < 4) continue;
            var inputNo = rows[i].querySelector('input[name^="_DESIGNATION"]');
            if (inputNo) {{
                var currentVal = inputNo.value.trim();
                var cbs = rows[i].querySelectorAll('input[type="checkbox"]');
                if (cbs.length < 2) continue;
                if (currentVal === bossNo || currentVal === "01") cbs[1].checked = true;
                if (commanderNo !== "" && (currentVal === commanderNo || currentVal === ("0"+commanderNo).slice(-2))) cbs[0].checked = true;
            }}
        }}
        return true;
    }})();
    """
    _site.probe(driver, "sinposmart_1.save_duty_number_popup.1")
    driver.execute_script(js_select_v2)
    time.sleep(0.5)
    _site.probe(driver, "sinposmart_1.save_duty_number_popup.2", ('_btnSave',), target="_btnSave")
    driver.find_element(By.ID, "_btnSave").click()
    accept_pending_alerts(driver, timeout=3)
    wait_for_popup_close_and_return_to_main(
        driver,
        wait,
        main_window,
        popup_window,
    )


def step_config_popups(driver, wait, out_duty_names, daily_commander, main_window, number_plan=None):
    if len(out_duty_names) > 5:
        raise RuntimeError("外勤項目超過 5 項，無法對應勤務設定第 2–6 欄，已停止登打。")
    # --- 1. 設定勤務番號 ---
    log_status("➡️ 正在設定勤務番號...")
    if number_plan:
        before, planned = number_plan
        if read_duty_number_leave_rows(driver, before, planned) != planned:
            raise RuntimeError("勤務番號維護名冊已變動或番號無法修改，未儲存。")
        changes = [f"{a['staff_no'] or '空白'}→{b['staff_no']}" for a, b in zip(before, planned)
                   if a["staff_no"] != b["staff_no"]]
        if changes:
            log_status("勤務番號依 Excel 更新：" + "、".join(changes))
    save_duty_number_popup(driver, wait, daily_commander, main_window)

    if not step_prepare_content(driver, wait):
        raise RuntimeError("勤務番號設定後，勤務基準表未重新載入。")
    if number_plan and changes:
        verify_saved_duty_numbers(driver, wait, main_window, planned)
        if not step_prepare_content(driver, wait):
            raise RuntimeError("勤務番號回查後，勤務基準表未重新載入。")

    # --- 2. 設定外勤項目 ---
    log_status(f"➡️ 開始設定外勤項目 (從 Excel 讀取到 {len(out_duty_names)} 項)...")
    before = set(driver.window_handles)
    click_duty_external_setup_button_when_ready(driver, wait)
    try:
        _site.probe(wait, "sinposmart_1.step_config_popups.1")
        opened = wait.until(lambda d: set(d.window_handles) - before)
    except TimeoutException as error:
        raise RuntimeError("外勤設定視窗未開啟，已停止登打。") from error
    if len(opened) != 1:
        raise RuntimeError("外勤設定視窗無法唯一辨識，已停止登打。")
    h = next(iter(opened))
    stage = "切換外勤視窗"
    try:
        driver.switch_to.window(h)
        stage = "等待外勤欄位"
        time.sleep(1.5)
        _site.probe(wait, "sinposmart_1.step_config_popups.2")
        item_inputs = {
            i: wait.until(EC.presence_of_element_located((By.ID, f"_txtNAME{i}")))
            for i in range(2, 9)
        }
        stage = "填寫外勤欄位"
        for i in range(2, 7):
            inp = item_inputs[i]
            inp.clear()
            if (i-2) < len(out_duty_names):
                raw_name = out_duty_names[i-2]
                task_name = truncate_external_duty_name(raw_name)
                if task_name != str(raw_name or ""):
                    log_status(f"外勤項目超過 12 個中文字限制，已截短：{task_name}")
                inp.send_keys(task_name)

        item_inputs[7].clear()
        item_inputs[8].clear()
        item_inputs[8].send_keys("緊急救護")

        time.sleep(0.5)
        stage = "等待儲存按鈕"
        _site.probe(wait, "sinposmart_1.step_config_popups.3", target="_btnSave")
        save = wait.until(EC.element_to_be_clickable((By.ID, "_btnSave")))
        stage = "按下儲存，結果待核對"
        save.click()
        stage = "儲存後等待主視窗，結果待核對"
        accept_pending_alerts(driver, timeout=3)
        wait_for_popup_close_and_return_to_main(
            driver,
            wait,
            main_window,
            h,
        )
    except Exception as error:
        reason = f"{stage}，{type(error).__name__}"
        log_status(f"   ❌ 外勤設定發生錯誤：{reason}")
        raise RuntimeError(f"外勤設定儲存失敗（{reason}），已停止登打。") from error

    if not step_prepare_content(driver, wait):
        raise RuntimeError("外勤設定後，勤務基準表未重新載入。")

def step_select_vehicles_popup(driver, wait, main_window, cars_dict, *, target_date=""):
    log_status("➡️ 正在鎖定車輛設定視窗...")

    def find_popup(candidate):
        handles = [handle for handle in candidate.window_handles if handle != main_window]
        return handles[0] if len(handles) == 1 else False

    try:
        _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.1")
        popup = wait.until(find_popup)
    except TimeoutException:
        raise RuntimeError("救災任務編組表車輛設定視窗未確認，已停止後續登打。") from None

    vehicle_form = r"""
    const [mode, values] = arguments;
    if (location.origin !== 'https://dutymgt.tyfd.gov.tw' ||
        !location.pathname.startsWith('/tyfd119/')) {
        return mode === 'fill' ? {rejection_code: 'unauthorized_origin'} : false;
    }
    if (document.readyState !== 'complete') {
        return mode === 'fill' ? {rejection_code: 'document_not_ready'} : false;
    }
    const ids = ['_selCALL_TYPEA', '_selCALL_TYPEB', '_selCALL_TYPEF', '_selCALL_TYPEG'];
    const selections = ids.map((id, index) => {
        const controls = document.querySelectorAll('[id="' + id + '"]');
        const field = controls.length === 1 ? controls[0] : null;
        const text = values[index].trim();
        const key = text.split(/[/／]/)[0].trim();
        if (!field || field.tagName !== 'SELECT' || field.disabled || !key) return null;
        const options = Array.from(field.options);
        const matching = options.filter(option => !option.disabled && option.text.includes(text));
        const matches = matching.length ? matching : options.filter(option =>
            !option.disabled && option.text.includes(key));
        return matches.length === 1 ? [field, matches[0]] : null;
    });
    const unavailable = ids.filter((id, index) => !selections[index]);
    if (unavailable.length) {
        return mode === 'fill'
            ? {rejection_code: 'vehicle_popup_options_unconfirmed', missing_ids: unavailable}
            : false;
    }
    if (mode === 'fill') {
        for (const [field, option] of selections) {
            if (field.selectedIndex === option.index) continue;
            field.selectedIndex = option.index;
            field.dispatchEvent(new Event('input', {bubbles:true}));
            field.dispatchEvent(new Event('change', {bubbles:true}));
        }
        document.__sinposmartVehicleSettingsFilled = true;
        return true;
    }
    if (!document.__sinposmartVehicleSettingsFilled ||
        selections.some(([field, option]) => field.selectedIndex !== option.index)) return false;
    const buttons = document.querySelectorAll('[id="_btnSave"]');
    const save = buttons.length === 1 ? buttons[0] : null;
    if (!save || save.disabled || save.getAttribute('aria-disabled') === 'true' ||
        !save.getClientRects().length || getComputedStyle(save).visibility === 'hidden') return false;
    save.click();
    return true;
    """
    values = [cars_dict[key] for key in ("attack", "stop", "amb1", "amb2")]

    state = {}

    def fill(candidate):
        nonlocal state
        _site.probe(candidate, "sinposmart_1.fill.1")
        result = candidate.execute_script(vehicle_form, "fill", values)
        state = result if isinstance(result, dict) else {}
        return result is True

    try:
        driver.switch_to.window(popup)
        try:
            _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.2")
            wait.until(fill)
        except TimeoutException:
            if not target_date or state.get("rejection_code") == "unauthorized_origin":
                raise _mission_failure("vehicle_options_unconfirmed", target_date, state, stage="vehicle_form_open") from None
            log_status("⚠️ 車輛設定選項未就緒，重新開啟小視窗再核對一次。")
            driver.close()
            driver.switch_to.window(main_window)
            step_open_mission_vehicle_settings(driver, target_date)
            _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.3")
            popup = wait.until(find_popup)
            driver.switch_to.window(popup)
            try:
                _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.4")
                wait.until(fill)
            except TimeoutException:
                raise _mission_failure("vehicle_options_unconfirmed", target_date, state, stage="vehicle_form_open") from None

        for attempt in range(3):
            driver.switch_to.window(popup)
            messages = []
            dispatched = False
            click_confirmed = False

            def submit(candidate):
                nonlocal dispatched, click_confirmed
                dispatched = True
                _site.probe(candidate, "sinposmart_1.submit.1")
                result = candidate.execute_script(vehicle_form, "save", values)
                click_confirmed = result is True
                if result is False:
                    dispatched = False
                return result is not False

            try:
                _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.5")
                wait.until(submit)
            except UnexpectedAlertPresentException as error:
                if error.alert_text:
                    messages.append(error.alert_text)
            except TimeoutException:
                if not dispatched:
                    raise RuntimeError("救災任務編組表車輛設定的儲存按鈕或選項未確認，未送出。") from None

            messages.extend(accept_pending_alerts(driver, timeout=2))
            rejected = bool(messages) and all(
                re.fullmatch(r"(?:車[輛輌辆]設定)?(?:儲存|存檔|保存)(?:資料)?失敗[。！!]*", message.strip())
                for message in messages
            )
            if not rejected:
                try:
                    wait_for_popup_close_and_return_to_main(driver, wait, main_window, popup)
                except RuntimeError:
                    pass
                else:
                    return
            if attempt < 2 and (click_confirmed or rejected) and popup in driver.window_handles:
                driver.switch_to.window(popup)
                try:
                    _site.probe(wait, "sinposmart_1.step_select_vehicles_popup.6")
                    wait.until(fill)
                except TimeoutException:
                    raise _mission_failure(
                        "vehicle_retry_options_unconfirmed", target_date, state, save_attempted=True, stage="vehicle_form_open",
                    ) from None
                log_status("⚠️ 車輛設定視窗仍開啟，重新核對原選項後再按確認送出。")
                continue
            if rejected:
                raise RuntimeError("救災任務編組表車輛設定儲存遭拒，已停止後續登打。")
            raise RuntimeError("救災任務編組表車輛設定視窗未確認關閉，已停止後續登打。")
    finally:
        try:
            driver.switch_to.window(main_window)
        except (NoSuchWindowException, UnexpectedAlertPresentException):
            pass


def resolve_duty_annotation_field(driver, *, target_date="", prewrite=False, setup=False, timeout=12):
    """唯讀確認正式附記欄位，僅回傳 ID 與 frame 路徑。"""
    script = """
    const fields = [];
    let unsafe = false;
    let loading = false;
    let inaccessible = false;
    let wrongDate = false;
    let notEditable = false;
    const requireEditable = arguments[1];
    const expected = String(arguments[0] || '').trim();
    let idCount = 0;
    const normalize = value => String(value || '').replace(/\\s/g, '').replace(/[：:]$/, '');
    function visit(win, path) {
        try {
            if (win.document.readyState === 'loading') loading = true;
            idCount += win.document.querySelectorAll('[id="_areMEMO"]').length;
            for (const row of win.document.querySelectorAll('tr')) {
                if (!row.cells.length || normalize(row.cells[0].textContent) !== '附記') continue;
                const inputs = Array.from(row.querySelectorAll('textarea,input')).filter(el =>
                    el.tagName.toLowerCase() === 'textarea' || String(el.type || 'text').toLowerCase() === 'text');
                if (inputs.length !== 1 || inputs[0].id !== '_areMEMO') {
                    unsafe = true;
                    continue;
                }
                if (expected) {
                    const date = win.document.getElementById('_txtTaskDate');
                    if (!date || !date.form || date.form.id !== 'frm' || date.form !== inputs[0].form ||
                        String(date.value).trim() !== expected) wrongDate = true;
                }
                if (requireEditable && (inputs[0].disabled || inputs[0].readOnly ||
                    !inputs[0].getClientRects().length || win.getComputedStyle(inputs[0]).visibility === 'hidden')) {
                    notEditable = true;
                }
                fields.push({field_id: inputs[0].id, frame_path: path});
            }
            for (let index = 0; index < win.frames.length; index++) visit(win.frames[index], path.concat(index));
        } catch (error) { inaccessible = true; }
    }
    visit(window.top, []);
    if (idCount > 1 || fields.length > 1) return {reason: 'duplicate'};
    if (inaccessible) return {reason: 'frame'};
    if (loading) return {reason: 'loading'};
    if (!idCount) return {reason: 'missing'};
    if (unsafe || fields.length !== 1) return {reason: 'label'};
    if (wrongDate) return {reason: 'date'};
    if (notEditable) return {reason: 'not_editable'};
    return fields[0];
    """
    stage = "查詢後" if prewrite else "填寫前"
    reasons = {
        "duplicate": "欄位重複", "frame": "部分網頁框架無法讀取",
        "loading": "頁面仍在載入", "missing": "找不到欄位",
        "not_editable": "欄位隱藏或無法編輯",
        "label": "標籤或欄位結構不符", "date": "欄位所屬表單或日期不符",
    }
    reason = ""

    def check(candidate):
        nonlocal reason
        _site.probe(candidate, "sinposmart_1.check.1")
        metadata = candidate.execute_script(script, target_date, not (prewrite and setup))
        if isinstance(metadata, dict):
            if metadata.get("field_id") == "_areMEMO" and isinstance(metadata.get("frame_path"), list):
                return metadata
            reason = metadata.get("reason")
            if reason in ("loading", "frame", "missing", "date", "not_editable"):
                return False
        detail = reasons.get(reason, "無法確認欄位")
        raise RuntimeError(f"勤務表附記（{stage}）{detail}，未執行登打。")

    try:
        _site.probe(driver, "sinposmart_1.resolve_duty_annotation_field.1")
        return WebDriverWait(driver, timeout, poll_frequency=0.4).until(check)
    except TimeoutException as error:
        failure = DutyQueryPrewriteTimeout if prewrite else RuntimeError
        detail = reasons.get(reason, "查詢逾時")
        raise failure(f"勤務表附記（{stage}）{detail}，未執行登打。") from error


def step_batch_fill_duty(driver, duty_map):
    """批次填寫勤務基準表"""
    if not duty_map:
        raise RuntimeError("勤務基準表沒有可填寫欄位，未執行儲存。")
    js_fill = """
    const data = arguments[0] || {};
    const targets = {};
    function collect(win) {
        for (const id of Object.keys(data)) {
            const el = win.document.getElementById(id);
            if (el) {
                if (targets[id] || el.disabled || el.readOnly) throw new Error('Required duty field unavailable');
                targets[id] = {el, win};
            }
        }
        for (let index = 0; index < win.frames.length; index++) collect(win.frames[index]);
    }
    collect(window.top);
    if (Object.keys(targets).length !== Object.keys(data).length) throw new Error('Required duty field missing');
    const filled = [];
    for (const id of Object.keys(data)) {
        const {el, win} = targets[id];
        const oldAlert = win.alert, oldConfirm = win.confirm;
        try {
            win.alert = function() {};
            win.confirm = function() { return true; };
            el.focus();
            el.value = data[id];
            const FieldEvent = win.Event || Event;
            for (const type of ['input', 'change', 'blur']) el.dispatchEvent(new FieldEvent(type, {bubbles: true}));
            filled.push(id);
        } finally {
            win.alert = oldAlert;
            win.confirm = oldConfirm;
        }
    }
    for (const id of Object.keys(data)) {
        if (String(targets[id].el.value).replace(/\\r\\n/g, '\\n') !== String(data[id]).replace(/\\r\\n/g, '\\n'))
            throw new Error('Duty field value changed during fill');
    }
    return {filled_ids: filled};
    """
    try:
        _site.probe(driver, "sinposmart_1.step_batch_fill_duty.1")
        result = driver.execute_script(js_fill, duty_map)
    except Exception as error:
        raise RuntimeError("勤務基準表欄位填寫失敗，未執行儲存。") from error
    if not isinstance(result, dict) or set(result.get("filled_ids", [])) != set(duty_map):
        raise RuntimeError("勤務基準表必要欄位未完整填入，未執行儲存。")
    return result


_DUTY_POSTBACK_FORM_JS = r"""
const forms = [];
let inaccessible = false;
function collectDutyForm(win) {
    try {
        const doc = win.document;
        const memo = doc.getElementById('_areMEMO');
        if (memo) {
            const date = doc.getElementById('_txtTaskDate');
            const query = doc.getElementById('_btnQuery');
            const form = memo.form;
            if (doc.querySelectorAll('[id="_areMEMO"]').length !== 1 || !form || form.id !== 'frm' ||
                !date || date.form !== form || !query || query.form !== form) inaccessible = true;
            else forms.push({win, doc, form, date, query});
        }
        for (let index = 0; index < win.frames.length; index++) collectDutyForm(win.frames[index]);
    } catch (error) { inaccessible = true; }
}
collectDutyForm(window.top);
const current = !inaccessible && forms.length === 1 ? forms[0] : null;
function buttonReady(button) {
    if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true' || !button.getClientRects().length) return false;
    const style = current.win.getComputedStyle(button);
    return style.display !== 'none' && style.visibility !== 'hidden';
}
"""


def start_duty_postback(driver, target_date, button_id):
    """標記精確勤務文件後只點一次；不重送結果未明的保存或查詢。"""
    action = "儲存" if button_id == "_btnSave" else "查詢"
    if button_id not in ("_btnSave", "_btnQuery"):
        raise ValueError("不支援的勤務表動作。")
    token = str(time.monotonic_ns())
    driver.switch_to.default_content()
    _site.probe(driver, "sinposmart_1.start_duty_postback.1")
    prepared = driver.execute_script(_DUTY_POSTBACK_FORM_JS + r"""
        const [expectedDate, token, buttonId] = arguments;
        if (!current || current.doc.readyState !== 'complete') return false;
        const button = current.doc.getElementById(buttonId);
        if (!button || button.form !== current.form || !buttonReady(button)) return false;
        if (buttonId === '_btnQuery') current.date.value = expectedDate;
        if (String(current.date.value).trim() !== expectedDate) return false;
        current.doc.__sinposmartDutyPostbackToken = token;
        return true;
    """, target_date, token, button_id)
    if prepared is not True:
        raise RuntimeError(f"勤務基準表{action}欄位尚未就緒，{action}未啟動。")
    try:
        _site.probe(driver, "sinposmart_1.start_duty_postback.2")
        clicked = driver.execute_script(_DUTY_POSTBACK_FORM_JS + r"""
            const [expectedDate, token, buttonId] = arguments;
            if (!current || current.doc.__sinposmartDutyPostbackToken !== token ||
                String(current.date.value).trim() !== expectedDate) return false;
            const button = current.doc.getElementById(buttonId);
            if (!button || button.form !== current.form || !buttonReady(button)) return false;
            button.click();
            return true;
        """, target_date, token, button_id)
    except UnexpectedAlertPresentException:
        clicked = None  # 點擊可能已觸發原生提醒；只等文件替換，不再次送出。
    if clicked is not True and clicked is not None:
        raise RuntimeError(f"勤務基準表{action}按鈕未啟動，已停止後續流程。")
    return token


def wait_for_duty_postback(driver, wait, target_date, token, *, field_ids=(), require_existing=False):
    """只接受標記文件被替換後，同一勤務表文件的欄位讀值。"""
    def read_fresh(candidate):
        candidate.switch_to.default_content()
        _site.probe(candidate, "sinposmart_1.read_fresh.1", ('_btnDelete', '_pln_8_1'))
        return candidate.execute_script(_DUTY_POSTBACK_FORM_JS + r"""
            const [expectedDate, token, fieldIds, requireExisting] = arguments;
            if (!current || current.doc.__sinposmartDutyPostbackToken === token ||
                current.doc.readyState !== 'complete' || String(current.date.value).trim() !== expectedDate ||
                !buttonReady(current.query)) return false;
            if (requireExisting && (!current.doc.getElementById('_pln_8_1') ||
                !buttonReady(current.doc.getElementById('_btnDelete')))) return false;
            const values = {};
            for (const id of fieldIds) {
                const elements = current.doc.querySelectorAll('[id="' + id + '"]');
                if (elements.length !== 1 || elements[0].form !== current.form) return false;
                values[id] = String(elements[0].value || '');
            }
            return {values};
        """, target_date, token, list(field_ids), require_existing)
    try:
        _site.probe(wait, "sinposmart_1.wait_for_duty_postback.1")
        result = wait.until(read_fresh)
    except TimeoutException as error:
        raise RuntimeError("勤務基準表已嘗試儲存，但重新載入或讀回逾時，尚未確認完成。") from error
    if not isinstance(result, dict) or not isinstance(result.get("values"), dict):
        raise RuntimeError("勤務基準表已嘗試儲存，但讀回結果無法確認。")
    return result["values"]


def verify_saved_duty_fields(driver, target_date, expected_fields, wait=None):
    """重新查詢指定日期，從第二份新文件核對已保存附記。"""
    token = start_duty_postback(driver, target_date, "_btnQuery")
    accept_pending_alerts(driver, timeout=0.2)
    values = wait_for_duty_postback(driver, wait or WebDriverWait(driver, 60, poll_frequency=0.5),
        target_date, token, field_ids=tuple(expected_fields), require_existing=True)
    if any(str(values.get(key, "")).replace("\r\n", "\n").strip() != str(expected).replace("\r\n", "\n").strip()
           for key, expected in expected_fields.items()):
        raise RuntimeError("勤務基準表儲存後附記或文字欄位不一致，已停止完成流程。")
    return True

_MISSION_FORM_JS = r"""
const [expectedDate, fieldIds, mode, token, data] = arguments;
const forms = [];
let originOK = true, rejectionCode = '', markerFound = false;
function reject(code) { if (!rejectionCode) rejectionCode = code; }
function rejectOrigin(code) { originOK = false; rejectionCode = code; }
function authorized(win) {
    const url = new URL(win.location.href);
    return url.origin === 'https://dutymgt.tyfd.gov.tw' && url.pathname.startsWith('/tyfd119/');
}
function collectMissionForm(win) {
    try {
        const doc = win.document;
        const markers = doc.querySelectorAll('[id="_btnOpenWinTaskCode"]');
        if (markers.length) {
            markerFound = true;
            const date = doc.getElementById('_txtTaskDate');
            const query = doc.getElementById('_btnQuery'), save = doc.getElementById('_btnSave');
            const form = date && date.form, documentForms = doc.querySelectorAll('form');
            if (!authorized(win)) rejectOrigin('unauthorized_origin');
            else if (!/(?:^|[^A-Za-z0-9_])RPS201099(?:$|[^A-Za-z0-9_])/i.test(doc.title || '')) reject('module_mismatch');
            else if (!form || documentForms.length !== 1 || documentForms[0] !== form) reject('form_not_unique');
            else if (Array.from(markers).some(marker => marker.form !== form)) reject('marker_form_mismatch');
            else if (!date || doc.querySelectorAll('[id="_txtTaskDate"]').length !== 1) reject('date_not_unique');
            else if (!query || query.form !== form || doc.querySelectorAll('[id="_btnQuery"]').length !== 1) reject('query_not_unique');
            else if (save && (save.form !== form || doc.querySelectorAll('[id="_btnSave"]').length !== 1)) reject('save_not_unique');
            else forms.push({win, doc, form, date, query, save, markers: Array.from(markers)});
        }
        for (let index = 0; index < win.frames.length; index++) collectMissionForm(win.frames[index]);
    } catch (error) { rejectOrigin('frame_inaccessible'); }
}
try { if (!authorized(window.top)) rejectOrigin('unauthorized_origin'); } catch (error) { rejectOrigin('frame_inaccessible'); }
collectMissionForm(window.top);
if (!rejectionCode && forms.length !== 1) reject(forms.length ? 'mission_form_not_unique' : 'mission_form_missing');
const current = originOK && !rejectionCode && forms.length === 1 ? forms[0] : null;
function available(el) {
    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true' || !el.getClientRects().length) return false;
    const style = current.win.getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
}
const targets = {}, missing = [], disabled = [], readOnly = [];
for (const id of fieldIds) {
    const elements = current ? current.doc.querySelectorAll('[id="' + id + '"]') : [];
    if (elements.length !== 1 || elements[0].form !== current.form)
        missing.push(id);
    else {
        targets[id] = elements[0];
        if (targets[id].disabled) disabled.push(id);
        if (targets[id].readOnly) readOnly.push(id);
    }
}
const state = {origin_ok: originOK, rejection_code: rejectionCode, form_count: forms.length, task_marker_found: markerFound,
    expected_count: fieldIds.length, found_count: Object.keys(targets).length, missing_ids: missing,
    fields_writable: !missing.length && !disabled.length && !readOnly.length,
    disabled_ids: disabled, read_only_ids: readOnly,
    document_ready: !!current && current.doc.readyState === 'complete',
    date_matches: !!current && String(current.date.value).trim() === expectedDate,
    save_found: !!current && !!current.save && current.save.form === current.form,
    save_ready: !!current && !!current.save && current.save.form === current.form && available(current.save),
    query_ready: !!current && available(current.query)};
const readReady = current && state.document_ready && state.date_matches && !missing.length;
const ready = readReady && state.fields_writable && state.save_ready;
const queryReady = current && state.document_ready && state.query_ready;
function readBlockCode() {
    if (rejectionCode) return rejectionCode;
    if (!state.document_ready) return 'document_not_ready';
    if (!state.date_matches) return 'date_mismatch';
    if (missing.length) return 'fields_missing';
    return '';
}
function writeBlockCode() {
    const readCode = readBlockCode();
    if (readCode) return readCode;
    if (!state.fields_writable) return 'fields_not_writable';
    return 'save_unavailable';
}
function blocked(code, details = {}) {
    return {...state, ...details, ready: false, rejection_code: code};
}
function mismatchedFields() {
    return fieldIds.filter(id => String(targets[id].value) !== String(data[id]));
}
if (mode === 'query_ready') return {...state, ready: !!queryReady};
if (mode === 'open_vehicles') {
    if (!readReady) return {...state, opened: false};
    const buttons = current.markers.filter(button => button.tagName === 'INPUT' &&
        String(button.type).toLowerCase() === 'button' && String(button.value).trim() === '勤務車輛設定');
    if (buttons.length !== 1) return {...state, opened: false, rejection_code: 'vehicle_button_not_unique'};
    if (!available(buttons[0])) return {...state, opened: false, rejection_code: 'vehicle_button_unavailable'};
    buttons[0].click();
    return {...state, opened: true};
}
if (mode === 'prepare_query') {
    if (!queryReady) return false;
    current.date.value = expectedDate;
    if (String(current.date.value).trim() !== expectedDate) return false;
    current.doc.__sinposmartMissionToken = token;
    current.query.click();
    return true;
}
if (mode === 'inspect') return ready ? {...state, ready: true} : blocked(writeBlockCode());
if (mode === 'read') {
    if (!readReady) return blocked(readBlockCode());
    if (current.doc.__sinposmartMissionToken === token) return {...state, rejection_code: 'document_not_replaced'};
    const values = {};
    for (const id of fieldIds) values[id] = String(targets[id].value || '');
    return {values, ...state};
}
if (mode === 'fill') {
    if (!ready) return blocked(writeBlockCode());
    let activeId = '', activeEvent = 'assign', failureCode = 'field_assignment_failed';
    let dialog = null;
    const originalAlert = current.win.alert, originalConfirm = current.win.confirm;
    function captureDialog(kind, text) {
        if (!dialog) dialog = {kind, text: String(text ?? '').slice(0, 1000), field_id: activeId, event: activeEvent};
    }
    try {
        current.win.alert = text => captureDialog('alert', text);
        current.win.confirm = text => { captureDialog('confirm', text); return false; };
        for (const id of fieldIds) {
            activeId = id;
            targets[id].value = String(data[id]);
            if (dialog) return blocked('field_dialog', {dialog});
        }
        activeId = '';
        failureCode = 'field_event_failed';
        const FieldEvent = current.win.Event;
        for (const id of fieldIds) {
            activeId = id;
            for (const type of ['input', 'change', 'blur']) {
                activeEvent = type;
                targets[id].dispatchEvent(new FieldEvent(type, {bubbles: true}));
                if (dialog) return blocked('field_dialog', {dialog});
            }
        }
    } catch {
        if (dialog) return blocked('field_dialog', {dialog});
        return blocked(failureCode, {failed_ids: activeId ? [activeId] : []});
    } finally {
        current.win.alert = originalAlert;
        current.win.confirm = originalConfirm;
    }
    const mismatched = mismatchedFields();
    if (mismatched.length) return blocked('field_value_mismatch', {mismatched_ids: mismatched});
    current.doc.__sinposmartMissionFillToken = token;
    return {ready: true, ...state};
}
if (mode === 'save' || mode === 'query') {
    if (mode === 'save') {
        if (!ready) return blocked(writeBlockCode(), {dispatched: false});
        if (current.doc.__sinposmartMissionFillToken !== token) {
            return blocked('fill_document_changed', {dispatched: false});
        }
        const mismatched = mismatchedFields();
        if (mismatched.length) {
            return blocked('field_value_mismatch', {dispatched: false, mismatched_ids: mismatched});
        }
    } else if (!readReady || !state.query_ready) {
        return blocked(readBlockCode() || 'query_unavailable');
    }
    current.doc.__sinposmartMissionToken = token;
    (mode === 'save' ? current.save : current.query).click();
    return true;
}
return false;
"""


def _mission_failure(reason, target_date, state=None, *, save_attempted=False, stage="vehicle_fill"):
    messages = {
        "navigation": "救災任務編組表導覽尚未確認，已停止後續登打。",
        "not_ready": "救災任務編組表尚未確認正確日期與完整欄位，未執行填寫或儲存。",
        "fill_failed": "救災任務編組表欄位填寫未完整確認，未執行儲存。",
        "field_dialog": "救災任務編組表欄位驗證出現網站提示，未執行儲存。",
        "browser_dialog": "網站提示視窗阻擋救災任務編組表檢查，未執行儲存。",
        "invalid_browser_reply": "救災任務編組表未收到完整的填寫回覆，未執行儲存。",
        "vehicle_options_unconfirmed": "救災任務編組表車輛設定選項未確認，未送出。",
        "vehicle_retry_options_unconfirmed": "救災任務編組表車輛設定重試前無法核對原選項，已停止後續登打。",
        "save_unknown": "救災任務編組表已嘗試儲存，但重新載入尚未確認，請勿重複送出。",
        "query_unknown": "救災任務編組表儲存後重新查詢尚未確認，未確認完成。",
        "readback_mismatch": "救災任務編組表重新查詢資料不一致，未確認完成。",
    }
    payload = {"schema_version": 1, "recorded_at": datetime.now().astimezone().isoformat(),
               "target_date": str(target_date) if re.fullmatch(r"\d{7}", str(target_date)) else "",
               "failure_stage": stage, "reason": reason, "save_attempted": bool(save_attempted)}
    state = state if isinstance(state, dict) else {}
    for key in ("origin_ok", "task_marker_found", "document_ready", "date_matches", "save_found", "save_ready", "query_ready", "fields_writable"):
        if type(state.get(key)) is bool:
            payload[key] = state[key]
    for key in ("form_count", "expected_count", "found_count"):
        if type(state.get(key)) is int and 0 <= state[key] <= 1000:
            payload[key] = state[key]
    code = state.get("rejection_code")
    if isinstance(code, str) and code in {
            "unauthorized_origin", "frame_inaccessible", "module_mismatch", "form_not_unique",
            "marker_form_mismatch", "date_not_unique", "query_not_unique", "save_not_unique",
            "mission_form_not_unique", "mission_form_missing", "document_not_replaced",
            "frame_unavailable", "menu_item_unconfirmed", "vehicle_popup_unconfirmed",
            "vehicle_button_not_unique", "vehicle_button_unavailable", "vehicle_popup_options_unconfirmed", "document_not_ready",
            "date_mismatch", "fields_missing", "fields_not_writable", "save_unavailable",
            "query_unavailable", "fill_document_changed", "field_value_mismatch", "field_assignment_failed",
            "field_event_failed", "browser_script_error", "invalid_browser_reply", "field_dialog", "browser_dialog"}:
        payload["rejection_code"] = code
    if state.get("navigation_phase") in {"menu_frame", "menu_click", "query_ready",
            "initial_query_start", "initial_query_readback", "vehicle_popup"}:
        payload["navigation_phase"] = state["navigation_phase"]
    operation = state.get("operation")
    if operation in ("inspect", "fill", "save", "query", "read"):
        payload["operation"] = operation
    if code in {"browser_script_error", "browser_dialog"}:
        exception_type = state.get("exception_type")
        safe_types = ("RuntimeError", "JavascriptException", "WebDriverException", "NoSuchWindowException",
                      "StaleElementReferenceException", "TimeoutException", "UnexpectedAlertPresentException")
        payload["exception_type"] = exception_type if exception_type in safe_types else "Exception"
    for key in ("missing_ids", "disabled_ids", "read_only_ids", "mismatched_ids", "failed_ids"):
        ids = state.get(key)
        if key == "missing_ids" or isinstance(ids, list):
            payload[key] = [value for value in (ids[:200] if isinstance(ids, list) else [])
                            if isinstance(value, str) and re.fullmatch(r"_pln_\d{1,2}_\d{1,2}|_selCALL_TYPE[ABFG]", value)]
    message = messages.get(reason, messages["not_ready"])
    dialog = state.get("dialog")
    if code in {"field_dialog", "browser_dialog"} and isinstance(dialog, dict):
        details = {}
        kind, event = dialog.get("kind"), dialog.get("event")
        if kind in ("alert", "confirm", "native"):
            details["kind"] = kind
        if event in ("assign", "input", "change", "blur"):
            details["event"] = event
        field_id = dialog.get("field_id", "")
        field = re.fullmatch(r"_pln_(\d{1,2})_(\d{1,2})", field_id) if isinstance(field_id, str) else None
        if field:
            details["field_id"] = field_id
            hour, column = map(int, field.groups())
            message += f" 觸發欄位 {hour:02d}:00 第 {column} 欄（{field_id}）。"
        text = dialog.get("text", "")
        if isinstance(text, str):
            text = " ".join(sanitize_diagnostic_value(text).split())[:240]
            if text:
                details["text"] = text
                message += f" 網站提示「{text}」。"
        payload["dialog"] = details
    temporary = None
    try:
        folder = PACKAGE_DIR / "runtime_outputs" / "browser"
        folder.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix="duty-sheet-", suffix=".tmp", dir=folder)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, folder / "duty_sheet_failure.json")
    except OSError:
        pass  # Diagnostic storage cannot turn an unconfirmed save into success.
    return RuntimeError(message)


def step_fill_mission_cells(driver, mission_map, target_date="", *, wait=None, stage_callback=None):
    """完整核對同一任務表單後只儲存一次，再從新的查詢文件驗證。"""
    wait = wait or WebDriverWait(driver, 60, poll_frequency=0.5)
    state = {}
    save_attempted = False
    stage = "vehicle_fill"
    reason = "not_ready"
    fields = list(mission_map)
    if (not re.fullmatch(r"\d{7}", str(target_date)) or not fields
            or any(not re.fullmatch(r"_pln_\d{1,2}_\d{1,2}", field) for field in fields)):
        raise _mission_failure(reason, target_date)

    def script(mode, token=""):
        nonlocal state
        state = {"operation": mode}
        try:
            driver.switch_to.default_content()
            _site.probe(driver, "sinposmart_1.script.1")
            observed = driver.execute_script(_MISSION_FORM_JS, target_date, fields, mode, token, mission_map)
        except UnexpectedAlertPresentException as exc:
            state.update(rejection_code="browser_script_error", exception_type=type(exc).__name__)
            if mode in ("inspect", "fill"):
                state.update(rejection_code="browser_dialog", dialog={"kind": "native", "text": exc.alert_text or ""})
            raise
        except Exception as exc:
            state.update(rejection_code="browser_script_error", exception_type=type(exc).__name__)
            raise
        if isinstance(observed, dict):
            state = {**observed, "operation": mode}
        elif mode in ("inspect", "fill", "read") or type(observed) is not bool:
            state["rejection_code"] = "invalid_browser_reply"
        return observed

    def ready(candidate):
        script("inspect")
        return state.get("ready") is True

    def fresh(token):
        def read(candidate):
            script("read", token)
            values = state.get("values")
            return values if isinstance(values, dict) else False
        _site.probe(wait, "sinposmart_1.fresh.1")
        return wait.until(read)

    def execute():
        nonlocal stage, reason, save_attempted
        for attempt in range(2):
            _site.probe(wait, "sinposmart_1.execute.1")
            wait.until(ready)
            reason = "fill_failed"
            token = str(time.monotonic_ns())
            filled = script("fill", token)
            if isinstance(filled, dict) and filled.get("ready") is True:
                break
            if attempt or state.get("rejection_code") != "invalid_browser_reply":
                return False
            log_status("⚠️ 救災任務編組表填寫回覆異常，儲存前重新核對並填寫一次。")
        stage, reason = "vehicle_save", "save_unknown"
        if callable(stage_callback):
            stage_callback(stage)
        save_attempted = True
        try:
            dispatched = script("save", token)
            if dispatched is False or (isinstance(dispatched, dict) and dispatched.get("dispatched") is False):
                save_attempted, reason = False, "fill_failed"
                return False
            if dispatched is not True:
                return False
        except UnexpectedAlertPresentException:
            pass  # A click may have reached the server; never submit it again.
        accept_pending_alerts(driver, timeout=0.5)
        fresh(token)
        stage, reason = "vehicle_verify", "query_unknown"
        if callable(stage_callback):
            stage_callback(stage)
        query_token = str(time.monotonic_ns())
        try:
            if script("query", query_token) is not True:
                return False
        except UnexpectedAlertPresentException:
            pass
        accept_pending_alerts(driver, timeout=0.5)
        actual_values = fresh(query_token)
        reason = "readback_mismatch"
        mismatched = _mission_cell_mismatch_ids(mission_map, actual_values)
        if mismatched:
            state.update(rejection_code="field_value_mismatch", mismatched_ids=mismatched)
            return False
        return True

    try:
        verified = execute()
    except Exception:
        verified = False
    if not verified:
        code = state.get("rejection_code")
        if not save_attempted and code in {"field_dialog", "browser_dialog", "invalid_browser_reply"}:
            reason = code
        raise _mission_failure(reason, target_date, state, save_attempted=save_attempted, stage=stage) from None
    return {"status": "saved", "verified": True, "found_ids": fields, "save_found": True}

def read_mission_cells(driver, mission_map):
    _site.probe(driver, "sinposmart_1.read_mission_cells.1")
    values = driver.execute_script(
        """
        const data = arguments[0] || {};
        function deepRead(win, data, values) {
            for (var id in data) {
                if (Object.prototype.hasOwnProperty.call(values, id)) continue;
                var el = win.document.getElementById(id);
                if (el) values[id] = String(el.value || '');
            }
            for (var i = 0; i < win.frames.length; i++) {
                try { deepRead(win.frames[i], data, values); } catch(e) {}
            }
        }
        var values = {};
        deepRead(window.top, data, values);
        return values;
        """,
        mission_map,
    )
    return values if isinstance(values, dict) else {}

def verify_mission_cells(driver, mission_map, timeout=10):
    deadline = time.monotonic() + max(1, int(timeout))
    issues = []
    while True:
        try:
            actual_values = read_mission_cells(driver, mission_map)
        except UnexpectedAlertPresentException:
            accept_pending_alerts(driver, timeout=0.5)
            actual_values = {}
        issues = validate_mission_cell_values(mission_map, actual_values)
        if not issues:
            return []
        if time.monotonic() >= deadline:
            return issues
        time.sleep(0.5)


# ==========================================
# [區塊六] 主控制流程 (Orchestrator - 流程大總管)
# 負責串聯 Excel 解析、網站填寫、截圖與通知。
# ==========================================

# 6-1. 單次勤務登打流程
def should_close_duty_driver(close_driver, keep_browser_open_on_success, submission_verified):
    return close_driver and not (keep_browser_open_on_success and submission_verified)


def sheet_staff(wb, sheet, day_int, log_status=lambda _: None):
    trainee_numbers = trainee_numbers_from_workbook(wb)
    excluded_numbers = set(trainee_numbers)
    if trainee_numbers:
        ordered_excluded = sorted(trainee_numbers, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
        log_status(f"ℹ️ 已略過實習生番號：{', '.join(ordered_excluded)}")
    daily_standby_numbers = expected_on_duty_numbers(wb, sheet, day_int, excluded_numbers)

    ex_map = {"時間": 2, "值班": 3}
    for r in [5, 6]:
        for c in range(1, 100):
            v = str(sheet.cell(row=r, column=c).value or "").strip()
            if r == 5 and normalize_header_text(v) == "休息": ex_map["休息_Excel"] = c
            if "備勤緊急救護" in v: ex_map["救護_Excel"] = c
            if "備勤救災" in v: ex_map["備勤_Excel"] = c
            if "指揮官" in v: ex_map["指揮官"] = c

    # 救護1車照每日勤務表的車組登打，輪休基準上的假別可能尚未反映停休。
    ambulance1_excluded_numbers = set(excluded_numbers)
    normal_on_duty = {normalize_staff_number(number) for number in daily_standby_numbers}
    if normal_on_duty:
        non_working_numbers = {
            number
            for row in range(10, 34)
            for col in range(ex_map["值班"], ex_map["指揮官"] + 1)
            for number in clean_to_list_excluding(get_merged_val(sheet, row, col), excluded_numbers)
            if normalize_staff_number(number) not in normal_on_duty
        }
        excluded_numbers.update(non_working_numbers)
        if non_working_numbers:
            ordered_non_working = sorted(non_working_numbers, key=lambda number: int(number))
            log_status(f"ℹ️ 救護1車照每日勤務表，其餘欄位依正常上班名單排除：{', '.join(ordered_non_working)}")

    cmd_all = []
    blank_commander_slots = []
    for r in range(10, 34):
        val = get_merged_val(sheet, r, ex_map["指揮官"])
        commanders = clean_to_list_excluding(val, excluded_numbers)
        if not commanders:
            slot = str(sheet.cell(row=r, column=ex_map["時間"]).value or "").strip()
            blank_commander_slots.append(slot or f"第 {r} 列")
        cmd_all.extend(int(number) for number in commanders if 1 <= int(number) <= 5)
    daily_commander = daily_commander_from_role_summary(sheet, normal_on_duty)
    if daily_commander is None:
        daily_commander = min(cmd_all) if cmd_all else ""
    return (trainee_numbers, excluded_numbers, daily_standby_numbers, ex_map,
            ambulance1_excluded_numbers, blank_commander_slots, daily_commander)


def sheet_annotation(wb, sheet, day_int, daily_commander, trainee_numbers, personnel_deductions):
    remark_val = clean_duty_text(sheet["C34"].value, "一")
    attendance = roster_attendance_for_date(wb, day_int)
    public_leave = daily_public_leave(sheet)
    attendance = [(number, kind) for number, kind in attendance
                  if kind != "輪休公假" and (kind != "公假" or public_leave is None)]
    attendance.extend((number, "公假") for number in public_leave or [])

    def make_annotation(verified_rotation=None, verified_stops=None):
        return build_duty_annotation(
            daily_commander, personnel_deductions, roster_attendance=attendance,
            remarks=remark_val, trainee_numbers=trainee_numbers, verified_rotation=verified_rotation,
            verified_stops=verified_stops,
        )

    return remark_val, make_annotation


def preview_annotation(wb, sheet, day_int, deductions):
    """只顯示選定設定對附記的影響，不帶入其他人員與每日帶隊官。"""
    text = build_duty_annotation("", deductions, trainee_numbers=trainee_numbers_from_workbook(wb))
    return "\n".join(line for line in text.splitlines()[1:] if line != "扣除人力情形：無")


@_site.observed("sinposmart_1.start_automation")
def start_automation(
    user_id,
    user_pwd,
    target_date,
    excel_path,
    cars_config,
    status_callback=None,
    success_callback=None,
    error_callback=None,
    show_dialogs=True,
    close_driver=False,
    keep_browser_open_on_success=False,
    raise_errors=False,
    stage_callback=None,
    personnel_deductions=(),
    annotation_callback=None,
    browser_window_rect=None,
    recalculated_workbook_callback=None,
):
    def report_stage(stage):
        if callable(stage_callback):
            stage_callback(stage)

    global _runtime_status_callback
    previous_status_callback = _runtime_status_callback
    _runtime_status_callback = status_callback
    # 紀錄流程開始的時間
    start_time = time.time()
    capture_executor = None
    capture_future = None
    driver = None
    submission_verified = False
    # ---------------- 1. 解析 Excel ----------------
    report_stage("source_load")
    day_int = int(target_date[-2:])
    log_status(f"📂 讀取 Excel {day_int}號 分頁...")
    wb = openpyxl.load_workbook(excel_path, data_only=True, keep_links=False)
    sheet_name = f"{day_int}號"
    sheet = wb[sheet_name]
    recalculated_workbook = None

    def reject_preflight(issues, guidance=""):
        global _runtime_status_callback
        try:
            log_status(f"❌ 勤務表檢查未通過，共 {len(issues)} 項，已停止登打")
            if callable(error_callback):
                error_callback(format_daily_sheet_preflight_message(issues, guidance))
        finally:
            wb.close()
            _runtime_status_callback = previous_status_callback
        return False

    formula_issues = daily_sheet_formula_issues(sheet)
    if formula_issues:
        report_stage("preflight")
        log_status("Excel 檔案的公式結果有錯，正在用本機 Excel 重算暫存副本。")
        guidance = (
            "本機 Excel 無法取得正確的勤務公式結果。"
            "請在 Excel 確認下列儲存格，完整重算並儲存同一份檔案後再登打。"
            "使用 XLOOKUP 的檔案需要支援該函數的 Excel。"
        )
        try:
            recalculated_workbook = recalculate_duty_workbook(excel_path)
            recalculated = openpyxl.load_workbook(BytesIO(recalculated_workbook), data_only=True, keep_links=False)
        except DutyWorkbookRecalculationError as exc:
            return reject_preflight(formula_issues, str(exc))
        except Exception:
            return reject_preflight(formula_issues, guidance)
        wb.close()
        wb = recalculated
        if sheet_name not in wb.sheetnames:
            return reject_preflight(formula_issues, guidance)
        sheet = wb[sheet_name]
        formula_issues = daily_sheet_formula_issues(sheet)
        if formula_issues:
            return reject_preflight(formula_issues, guidance)
        log_status("Excel 公式已重算，使用重算結果檢查勤務表。")

    (trainee_numbers, excluded_numbers, daily_standby_numbers, ex_map,
     ambulance1_excluded_numbers, blank_commander_slots, daily_commander) = sheet_staff(wb, sheet, day_int, log_status)

    out_names, out_excel_cols = [], []
    for c in range(ex_map["值班"] + 1, ex_map["休息_Excel"]):
        name = str(sheet.cell(row=5, column=c).value or "").strip()
        if name:
            out_names.append(name)
            out_excel_cols.append(c)

    num_out = len(out_names)
    web_idx = {
        "值班": 1, "外勤開始": 2,
        "緊急救護": 2 + num_out, "備勤": 3 + num_out, "休息": 4 + num_out,
    }

    log_status(f"✅ Excel 讀取完成：外勤 {num_out} 項，指揮官為番號 {daily_commander if daily_commander else '無'}")
    report_stage("preflight")
    preflight_issues = validate_daily_sheet_assignments(
        wb, sheet, day_int, excluded_numbers,
        ambulance1_columns=range(ex_map["救護_Excel"], ex_map["備勤_Excel"]),
        ambulance1_excluded_numbers=ambulance1_excluded_numbers,
    )
    if num_out > 5:
        preflight_issues.append(f"{sheet.title}：外勤項目超過 5 項，無法對應勤務設定第 2–6 欄，已停止登打。")
    if not daily_standby_numbers:
        preflight_issues.append(f"{sheet.title}：找不到輪休基準表或每日備勤名單的正常上班人員，無法比對勤務番號維護休假別。")
    daily_crews = {}
    for row in range(10, 34):
        time_cell = str(sheet.cell(row=row, column=ex_map["時間"]).value or "").strip()
        if "-" not in time_cell:
            continue
        ambulance1, standby, commanders = read_duty_row_crews(
            sheet, row, ex_map, excluded_numbers, ambulance1_excluded_numbers=ambulance1_excluded_numbers
        )
        external_columns = [
            clean_to_list_excluding(get_merged_val(sheet, row, col), excluded_numbers)
            for col in out_excel_cols
        ]
        external = [member for column in external_columns for member in column]
        mission_ambulance2 = select_ambulance2_members(standby + commanders, external, ambulance1)
        if len(mission_ambulance2) < 2:
            preflight_issues.append(
                f"{sheet.title} {time_cell}：救災任務編組表救護2車的合格備勤與同時段外勤不足2人，已停止登打。"
            )
        emergency = daily_emergency_crew(ambulance1, standby, commanders, external)
        if len(emergency) < 4:
            preflight_issues.append(
                f"{sheet.title} {time_cell}：緊急救護不足4人（含同時段外勤共{len(emergency)}人），已停止登打。"
            )
        assigned = {normalize_staff_number(member) for member in emergency}
        remaining = [
            [member for member in column if normalize_staff_number(member) not in assigned]
            for column in [unique_member_ids(standby + commanders), *external_columns]
        ]
        daily_crews[row] = emergency, remaining[0], remaining[1:]
    if preflight_issues:
        return reject_preflight(preflight_issues)
    if blank_commander_slots:
        slots = "、".join(blank_commander_slots)
        log_status(f"⚠️ 指揮官欄空白或番號已排除的時段為 {slots}，依原班表登打。")
    log_status("✅ 勤務表檢查通過，未發現重複或漏排")
    try:
        remark_val, make_annotation = sheet_annotation(
            wb, sheet, day_int, daily_commander, trainee_numbers, personnel_deductions)
    except ValueError as exc:
        return reject_preflight([str(exc)])
    duty_annotation = make_annotation(verified_stops={})

    def report_annotation(verification):
        if callable(annotation_callback):
            annotation_callback({"text": duty_annotation, "verification": verification,
                "target_date": f"{int(target_date[:3]) + 1911:04d}/{int(target_date[3:5]):02d}/{day_int:02d}",
                "deduction_count": len(personnel_deductions)})
    # ---------------- 2. 瀏覽器自動化 ----------------
    def initialize_browser(candidate: webdriver.Chrome) -> None:
        nonlocal duty_annotation
        if browser_window_rect and not position_browser_in_rect(candidate, browser_window_rect):
            log_status("勤務系統視窗無法自動排列，請手動調整至右側。")
        try:
            candidate.set_page_load_timeout(max(10, int(os.environ.get("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", "45"))))
        except Exception:
            pass
        try:
            candidate.set_script_timeout(max(10, int(os.environ.get("SELENIUM_SCRIPT_TIMEOUT_SECONDS", "45"))))
        except Exception:
            pass
        report_stage("login")
        step_login(candidate, user_id, user_pwd)
        report_stage("preflight")
        log_status("查詢勤務基準表，核對目標日輪休公假及停休…")
        rotation, stops = monthly_leave_members(wb, read_rotation_cells(candidate, target_date))
        checked = make_annotation(rotation, stops)
        if checked != duty_annotation:
            duty_annotation = checked
            report_annotation("prepared")
        report_stage("duty_form_open")
        step_navigate_menu(candidate, WebDriverWait(candidate, 20))
        if browser_window_rect and not position_browser_in_rect(candidate, browser_window_rect):
            log_status("勤務系統視窗無法自動排列，請手動調整至右側。")

    try:
        if recalculated_workbook is not None and callable(recalculated_workbook_callback):
            recalculated_workbook_callback(recalculated_workbook)
        report_annotation("prepared")
        capture_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sinposmart-duty-capture")
        if recalculated_workbook is None:
            capture_future = capture_executor.submit(capture_duty_sheet_images, excel_path, target_date)
        else:
            capture_future = capture_executor.submit(
                capture_duty_sheet_images, excel_path, target_date, recalculated_workbook=recalculated_workbook
            )
        log_status("勤務表截圖與網站登打同步進行...")
        report_stage("browser_start")
        popup_main_window = ""
        number_plan = None
        annotation_field = None
        delete_dispatched = False

        def open_duty_browser_for_popup_preflight():
            candidate = retry_duty_browser_session_open(
                lambda: build_driver(headless=False),
                initialize_browser,
                cleanup=quit_driver,
            )
            try:
                return prepare_duty_form(candidate)
            except Exception:
                quit_driver(candidate)
                raise

        def prepare_duty_form(candidate):
            nonlocal annotation_field, delete_dispatched
            candidate_wait = WebDriverWait(candidate, 20)
            if not step_prepare_content(candidate, candidate_wait):
                raise RuntimeError("勤務表頁面準備失敗，未執行登打。")
            if not super_js_execute(candidate, "_txtTaskDate", "set", target_date):
                raise RuntimeError("勤務基準表日期欄位未就緒，未執行登打。")
            query_wait = WebDriverWait(candidate, 60, poll_frequency=0.5)
            click_duty_query_button_when_ready(
                candidate,
                query_wait,
                target_date,
                prewrite=True,
            )
            query_mode = wait_for_duty_query_completion(
                candidate,
                query_wait,
                target_date=target_date,
                prewrite=True,
            )
            if delete_dispatched and query_mode == "existing":
                raise RuntimeError("已刪除過本日勤務表，重新查詢時又有資料，為避免覆蓋他人登打，不重複刪除。")
            annotation_field = resolve_duty_annotation_field(
                candidate, target_date=target_date, prewrite=True, setup=query_mode == "setup",
            )
            if query_mode == "existing":
                report_stage("duty_existing_data_delete")
                ensure_existing_duty_delete(candidate)
                delete_dispatched = True
                query_mode = wait_for_duty_query_completion(
                    candidate,
                    query_wait,
                    expected_mode="setup", target_date=target_date,
                )
                log_status("✅ 舊資料已刪除，設定頁已就緒")
            if query_mode != "setup":
                raise RuntimeError("勤務表查詢結果無法進入設定流程，未執行登打。")
            return candidate

        def verify_duty_number_popup(candidate):
            nonlocal popup_main_window, number_plan
            popup_main_window = ""
            report_stage("duty_number_popup_preflight")
            popup_main_window, number_plan = preflight_duty_number_popup(
                candidate,
                WebDriverWait(candidate, 20),
                daily_standby_numbers,
                excluded_numbers,
                wb,
                {normalize_staff_number(n) for emergency, _, _ in daily_crews.values() for n in emergency},
            )

        driver = retry_duty_number_popup_preflight(
            open_duty_browser_for_popup_preflight,
            verify_duty_number_popup,
            cleanup=quit_driver,
        )
        wait = WebDriverWait(driver, 20)
        if popup_main_window:
            report_stage("duty_number_popup_config")
            step_config_popups(
                driver,
                wait,
                out_names,
                daily_commander,
                popup_main_window,
                number_plan,
            )

            wait_for_duty_result_grid(
                driver,
                WebDriverWait(driver, 60, poll_frequency=0.5),
                expected_columns=web_idx["休息"],
            )
            current_annotation_field = resolve_duty_annotation_field(driver, target_date=target_date)
            if annotation_field is not None and current_annotation_field != annotation_field:
                raise RuntimeError("勤務表附記欄位位置已變更，未執行登打。")
            
            log_status("🧠 勤務基準表計算中...")
            
            # --- 收集基準表 24H 購物車 ---
            duty_map = {}
            for r in range(10, 34):
                time_cell = str(sheet.cell(row=r, column=ex_map["時間"]).value or "").strip()
                if "-" not in time_cell: continue
                hour = str(int(time_cell.split("-")[0].strip()))
                
                duty_map[f"_pln_{hour}_{web_idx['值班']}"] = clean_v_excluding(get_merged_val(sheet, r, ex_map["值班"]), excluded_numbers)
                emergency, remaining_standby, external_columns = daily_crews[r]
                for i, members in enumerate(external_columns):
                    duty_map[f"_pln_{hour}_{web_idx['外勤開始'] + i}"] = ",".join(members)
                duty_map[f"_pln_{hour}_{web_idx['緊急救護']}"] = ",".join(emergency)
                duty_map[f"_pln_{hour}_{web_idx['備勤']}"] = ",".join(remaining_standby)
                duty_map[f"_pln_{hour}_{web_idx['休息']}"] = clean_v_excluding(get_merged_val(sheet, r, ex_map["休息_Excel"]), excluded_numbers)

            duty_map[current_annotation_field["field_id"]] = duty_annotation
            team_tra_val = clean_duty_text(sheet["C35"].value, "二")
            if team_tra_val: duty_map["_areTeamTra"] = team_tra_val
            if remark_val: duty_map["_arePSREMARK"] = remark_val

            log_status(f"✅ 勤務基準表運算完畢，共填入 {len(duty_map)} 格")

            # --- 填入基準表並儲存 ---
            report_stage("duty_fill")
            step_batch_fill_duty(driver, duty_map)
            time.sleep(1)
            report_stage("duty_save")
            save_token = start_duty_postback(driver, target_date, "_btnSave")

            for _ in range(3): 
                try:
                    wait_alert = WebDriverWait(driver, 3)
                    wait_alert.until(EC.alert_is_present())
                    driver.switch_to.alert.accept()
                    time.sleep(1)
                except (NoAlertPresentException, TimeoutException):
                    break
            time.sleep(2)
            wait_for_duty_postback(driver, WebDriverWait(driver, 60, poll_frequency=0.5), target_date, save_token)
            report_stage("duty_verify")
            verify_saved_duty_fields(driver, target_date, {key: duty_map[key] for key in
                ("_areMEMO", "_arePSREMARK", "_areTeamTra") if key in duty_map})
            report_annotation("verified")
            log_status("✅ 勤務基準表重新查詢後附記驗證通過")
            
            # --- 進入救災任務編組表 ---
            report_stage("vehicle_form_open")
            step_navigate_to_task_table(driver, wait, target_date)
            
            step_open_mission_vehicle_settings(driver, target_date)
            step_select_vehicles_popup(driver, wait, driver.current_window_handle, cars_config, target_date=target_date)
            
            log_status("➡️ 等待救災任務編組表載入...")
            driver.switch_to.default_content()
            
            # 🌟 同樣回歸 JS 大法
            log_status("🧠 救災任務編組計算中...")
            
            # --- 收集編組 24H 購物車 ---
            mission_map = {}
            for r in range(10, 34):
                time_cell = str(sheet.cell(row=r, column=ex_map["時間"]).value or "").strip()
                if "-" not in time_cell: continue
                hour = str(int(time_cell.split("-")[0].strip()))
                
                amb1_members, standby_ids, commander_ids = read_duty_row_crews(
                    sheet, r, ex_map, excluded_numbers, ambulance1_excluded_numbers=ambulance1_excluded_numbers
                )
                disaster_ids = unique_member_ids(standby_ids + commander_ids)
                row_commander = commander_ids[0] if commander_ids else ""
                out_ids = []
                for col_idx in out_excel_cols:
                    out_ids.extend(clean_to_list_excluding(get_merged_val(sheet, r, col_idx), excluded_numbers))
                out_ids = unique_member_ids(out_ids)
                amb2_members = select_ambulance2_members(disaster_ids, out_ids, amb1_members)

                mission = calculate_fire_mission(amb1_members, disaster_ids, out_ids, row_commander)
                if mission:
                    mission_map[f"_pln_{hour}_1"] = mission['attack']
                    mission_map[f"_pln_{hour}_2"] = mission['relay']
                    mission_map[f"_pln_{hour}_6"] = ",".join(amb1_members)
                    mission_map[f"_pln_{hour}_7"] = ",".join(amb2_members)

            if not mission_map:
                raise RuntimeError("救災任務編組表沒有可登打資料，已停止完成流程。")
            log_status(f"✅ 救災任務編組運算完畢，共填入 {len(mission_map)} 格")
            report_stage("vehicle_fill")
            mission_result = step_fill_mission_cells(driver, mission_map, target_date, stage_callback=report_stage)
            alert_messages = accept_pending_alerts(driver, timeout=2)
            for message in alert_messages:
                log_status(f"⚠️ 救災任務編組表提示：{message}")
            if mission_result.get("status") != "saved" or mission_result.get("verified") is not True:
                raise RuntimeError("救災任務編組表未找到完整欄位或儲存按鈕，已停止完成流程。")
            verification_issues = verify_mission_cells(driver, mission_map)
            if verification_issues:
                detail = "\n".join(verification_issues[:20])
                raise RuntimeError(f"救災任務編組表儲存後資料驗證失敗，已停止完成流程。\n{detail}")
            log_status("✅ 救災任務編組表儲存後資料驗證通過")
            submission_verified = True
            
            report_stage("report")
            notification_status = ""
            notification_config = load_config().get("notification", {})
            try:
                log_status("等待勤務表截圖完成...")
                if capture_future is None:
                    daily_preview, night_preview = capture_duty_sheet_images(
                        excel_path, target_date, recalculated_workbook=recalculated_workbook
                    )
                else:
                    daily_preview, night_preview = capture_future.result()
                image_path = daily_preview["image_path"]
                log_status(f"勤務表截圖完成：{daily_preview['capture_range']}")
                log_status(f"夜間勤務截圖完成：{night_preview['capture_range']}")
            except Exception as capture_error:
                notification_status = f"\n勤務表截圖保存失敗：{capture_error}"
                log_status(f"勤務表截圖保存失敗：{capture_error}")
            else:
                if notification_config.get("enabled"):
                    log_status("開始上傳截圖並發送 LINE 通知...")
                    try:
                        notification_result = send_group_notification(
                            image_path,
                            target_date,
                            notification_config
                        )
                    except Exception as notify_error:
                        notification_status = f"\nLINE 截圖通知失敗：{notify_error}"
                        log_status(f"LINE 截圖通知失敗：{notify_error}")
                    else:
                        notification_status = "\n勤務表截圖已完成，並已發送 LINE 通知。"
                        log_status(
                            f"{notification_result['provider']} 通知已送出，共 {len(notification_result['image_urls'])} 張圖片"
                        )
                else:
                    notification_status = "\n勤務表截圖已完成，未發送 LINE 通知。"

            # 計算總花費秒數
            end_time = time.time()
            elapsed_time = round(end_time - start_time, 1)
            
            log_status(f"🎉 全部完成！耗時 {elapsed_time} 秒")
            
            # 將秒數加入到最後的彈出視窗中
            success_msg = f"已登打並存檔完畢！{notification_status}\n本次自動化總共花費：{elapsed_time} 秒\n請回網頁做最後的複查。"
            if callable(success_callback):
                success_callback(success_msg)
            return True

        error_message = "勤務表頁面準備失敗，未執行登打。"
        log_status(error_message)
        if callable(error_callback):
            error_callback(error_message)
        return False

    except Exception as e:
        log_status(f"❌ 流程中斷：{e}")
        if callable(error_callback):
            error_callback(str(e))
        if raise_errors:
            raise
        return False
    finally:
        wb.close()
        if capture_executor is not None:
            capture_executor.shutdown(
                wait=bool(capture_future is not None and capture_future.done()),
                cancel_futures=True,
            )
        if should_close_duty_driver(close_driver, keep_browser_open_on_success, submission_verified):
            try:
                quit_driver(driver)
            except Exception:
                pass
        elif keep_browser_open_on_success and submission_verified and driver is not None:
            retain_browser_for_seconds(driver)
        _runtime_status_callback = previous_status_callback
