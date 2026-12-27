"""Duty-PC civil-power attendance automation.

IO selectors, pagination and confirmation helpers extracted from rescue civilpower.py.
No ambulance task, Worker, NAS execution or sibling runtime imports.
"""
from __future__ import annotations

from app_core import site_observation as _site
import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from selenium.common.exceptions import (
    NoAlertPresentException, NoSuchElementException, StaleElementReferenceException,
    TimeoutException, UnexpectedAlertPresentException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait
from duty_rehearsal import RETAINED_BROWSER_DRIVERS as RETAINED_DRIVERS, retain_browser_for_seconds

from app_core.civilpower_service import (
    AttendancePlan, AttendanceRequest, CivilpowerError, CIVILPOWER_LOGIN_MESSAGES,
    PENDING_ATTENDANCE_VERIFICATION, _write_json,
)

OA_LOGIN_URL = "https://oa.tyfd.gov.tw/login.php"
CIVILPOWER_SSO_LOGIN_URL = "https://civilpower.tyfd.gov.tw/TYCC/Home/SSOLogin"
IO_WORK_LOG_URL = "https://civilpower.tyfd.gov.tw/TYCC/Home/IOWorkLog"
OUT_STATUS = "出"
DEFAULT_WAIT_SECONDS = 30
IO_QUERY_SETTLE_SECONDS = 5
CIVILPOWER_STAGE_LABELS = {
    "civilpower_open": "開啟民力系統…",
    "io_query": "查詢既有出入紀錄…", "io_add": "填寫出入登記…",
    "io_unit": "確認所屬及服勤單位…", "io_person": "選擇義消…",
    "io_save_verify": "等待網站儲存回覆…",
    "io_readback": "重新查詢出入登記簿…",
}
_SAVE_SUCCESS_MARKERS = ("新增成功", "編輯成功", "儲存成功", "存檔成功", "操作成功")
_SAVE_FAILURE_MARKERS = ("失敗", "錯誤", "無法", "尚未", "未成功", "未新增", "未儲存",
                         "未編輯", "未存檔", "未完成", "不能", "不可", "不允許")
_DATE_PATTERN = re.compile(r"(?<!\d)\d{1,4}[/-]\d{1,2}[/-]\d{1,2}(?!\d)")
_DATETIME_PATTERN = re.compile(r"(?<!\d)(\d{1,4})[/-](\d{1,2})[/-](\d{1,2})[ T]+(?:(上午|下午)[ T]*)?(\d{1,2})[:：](\d{1,2})(?!\d)")


def _login_once(driver, request: AttendanceRequest, recognizer, *, before_submit=None) -> None:
    from app_core.login_verifier import run_oa_login

    run_oa_login(driver, request.user_id, request.password, recognizer,
                 attempts=3, submit_limit=1, before_submit=before_submit)


@_site.observed("civilpower_automation.login_attendance", completed=True)
def login_attendance(driver, request: AttendanceRequest, recognizer, progress, *, diagnostic_state=None) -> None:
    from app_core.login_verifier import LoginVerificationError, OASessionExpiredError

    state = diagnostic_state if diagnostic_state is not None else {}
    state.update(login_submit_attempts=0, oa_authenticated=False)

    def before_submit():
        state["login_submit_attempts"] = 1

    progress("使用本次值班人員帳號登入民力入口網…")
    try:
        _login_once(driver, request, recognizer, before_submit=before_submit)
    except Exception as exc:
        code = ("oa_session_expired" if isinstance(exc, OASessionExpiredError) else
                getattr(exc, "reason_code", "") if isinstance(exc, LoginVerificationError) else "")
        code = code if isinstance(code, str) and code in CIVILPOWER_LOGIN_MESSAGES else "oa_login_failed"
        raise CivilpowerError(CIVILPOWER_LOGIN_MESSAGES[code], failure_stage="login", error_code=code) from None
    state["oa_authenticated"] = True
    progress(CIVILPOWER_STAGE_LABELS["civilpower_open"])
    try:
        open_civilpower_from_oa_dashboard(driver, WebDriverWait(driver, DEFAULT_WAIT_SECONDS))
    except Exception as exc:
        code = "civilpower_sso_timeout" if isinstance(exc, TimeoutException) else "civilpower_sso_failed"
        raise CivilpowerError(CIVILPOWER_LOGIN_MESSAGES[code], failure_stage="civilpower_open", error_code=code) from None


def _save_failure_diagnostic(package_root, error, state, checkpoint, record_verified, source_error=None):
    """Persist bounded technical state without page content, identities or credentials."""
    source = source_error if source_error is not None else error
    if isinstance(source, CivilpowerError) and source.__context__ is not None:
        source = source.__context__
    exception_type = type(source).__name__
    if exception_type not in {"CivilpowerError", "TimeoutException", "StaleElementReferenceException",
                              "NoSuchElementException", "OSError", "RuntimeError", "LoginVerificationError",
                              "UnexpectedAlertPresentException", "_IncompleteQueryError", "_AmbiguousSelectionError"}:
        exception_type = "OtherError"
    payload = {
        "schema_version": 1, "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "failure_stage": error.failure_stage if error.failure_stage in {
            "browser_start", "login", *CIVILPOWER_STAGE_LABELS,
        } else "unknown",
        "error_code": error.error_code, "exception_type": exception_type,
        "login_submit_attempts": int(state.get("login_submit_attempts") == 1),
        "oa_authenticated": state.get("oa_authenticated") is True,
        "record_state": "verified" if record_verified else "pending_verification" if any(
            checkpoint.get(key) == "pending_verification" for key in ("out_save_state", "in_save_state")
        ) else "not_attempted",
    }
    try:
        _write_json(Path(package_root) / "runtime_outputs" / "browser" / "civilpower_failure.json", payload)
    except (OSError, TypeError, ValueError):
        pass


@_site.observed("civilpower_automation.run_attendance")
def run_attendance(package_root: Path, request: AttendanceRequest, plan: AttendancePlan, progress) -> str:
    from app_core.login_verifier import create_login_webdriver, configure_login_webdriver_timeouts
    from selenium.webdriver.chrome.options import Options

    # Persist only record identity and original actor, never the password.
    identity = json.dumps([plan.member_id, plan.date_text, plan.time_text, plan.status, plan.reason], ensure_ascii=False)
    ledger = Path(package_root) / "runtime_outputs" / "civilpower" / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
    try:
        previous = json.loads(ledger.read_text(encoding="utf-8")) if ledger.exists() else {}
    except (OSError, ValueError):
        raise CivilpowerError("此筆登打查核紀錄無法讀取，請先人工確認網站紀錄。") from None
    readback_only = previous.get("state") == "pending_verification"
    if readback_only and previous.get("user_id") != request.user_id:
        raise CivilpowerError("此筆儲存結果待回查，請由原登打帳號查詢。",
                              failure_stage="io_readback", error_code=PENDING_ATTENDANCE_VERIFICATION)
    if previous.get("state") == "verified":
        return f"{plan.member_name} {plan.date_text} {plan.time_text[:2]}:{plan.time_text[2:]} {plan.reason}：此筆已確認完成，未重複新增。"
    driver = None
    checkpoint = {}
    login_state = {"login_submit_attempts": 0, "oa_authenticated": False}
    record_verified = False
    current_stage = "browser_start"

    def report_progress(message):
        nonlocal current_stage
        for stage, label in CIVILPOWER_STAGE_LABELS.items():
            if message == label:
                current_stage = stage
                break
        progress(message)

    try:
        try:
            import ddddocr
            recognizer = ddddocr.DdddOcr(show_ad=False)
        except Exception:
            raise CivilpowerError(CIVILPOWER_LOGIN_MESSAGES["oa_ocr_unavailable"],
                                  failure_stage="login", error_code="oa_ocr_unavailable") from None
        options = Options()
        options.add_argument("--window-size=1280,900")
        driver = create_login_webdriver(options, profile_root=Path(package_root) / "runtime_outputs" / "civilpower_profiles",
                                        prune_profiles=False, write_diagnostics=False)
        configure_login_webdriver_timeouts(driver)
        current_stage = "login"
        login_attendance(driver, request, recognizer, report_progress, diagnostic_state=login_state)

        def before_save():
            _write_json(ledger, {"state": "pending_verification", "user_id": request.user_id,
                                 "updated_at": datetime.now().isoformat(timespec="seconds")})

        created = _ensure_io_record(driver, plan, plan.status, checkpoint, cancel_check=None,
                                    require_lookup_confirmation=True, progress=report_progress, before_save=before_save,
                                    readback_only=readback_only)
        record_verified = True
        record_id = checkpoint.get("record_id", "")
        verified = {"state": "verified", "user_id": request.user_id, "record_id": record_id,
                    "updated_at": datetime.now().isoformat(timespec="seconds")}
        _write_json(ledger, verified)
        identity_label = f"{plan.member_name} {plan.date_text} {plan.time_text[:2]}:{plan.time_text[2:]} {plan.reason}"
        result = "已儲存並回查確認" if created else "網站已有相同紀錄，未重複新增"
        return f"{identity_label}：{result}" + (f"（紀錄 #{record_id}）。" if record_id else "。")
    except CivilpowerError as exc:
        error = exc
        if exc.failure_stage == "unknown":
            error = CivilpowerError(str(exc), failure_stage=current_stage, error_code=exc.error_code)
        _save_failure_diagnostic(package_root, error, login_state, checkpoint, record_verified)
        if error is not exc:
            raise error from None
        raise
    except Exception as exc:
        if checkpoint.get("out_save_state") == "pending_verification" or checkpoint.get("in_save_state") == "pending_verification":
            error = CivilpowerError("儲存結果待回查。請使用原值班帳號、同一人員與時間查詢。",
                                    failure_stage=current_stage, error_code=PENDING_ATTENDANCE_VERIFICATION)
        elif record_verified:
            error = CivilpowerError("網站紀錄已回查確認，但本機查核紀錄無法寫入；請確認磁碟狀態，勿另建不同時間的紀錄。",
                                    failure_stage="io_save_verify")
        else:
            stage_label = {"browser_start": "啟動瀏覽器", "login": "登入民力系統"}.get(
                current_stage, CIVILPOWER_STAGE_LABELS.get(current_stage, "登打").rstrip("…"))
            reason = ("等待逾時" if isinstance(exc, TimeoutException) else
                      "頁面節點已被替換" if isinstance(exc, StaleElementReferenceException) else
                      "查詢未完成" if isinstance(exc, _IncompleteQueryError) else
                      "查詢結果不唯一" if isinstance(exc, _AmbiguousSelectionError) else "操作未完成")
            error = CivilpowerError(f"民力系統「{stage_label}」{reason}；查詢不明時不會新增紀錄，請使用相同人員與時間重試。",
                                    failure_stage=current_stage)
        _save_failure_diagnostic(package_root, error, login_state, checkpoint, record_verified, source_error=exc)
        raise error from None
    finally:
        if driver is not None:
            if record_verified:
                retain_browser_for_seconds(driver)
            else:
                try:
                    driver.quit()
                except Exception:
                    pass


class _AmbiguousSelectionError(RuntimeError):
    pass


class _IncompleteQueryError(RuntimeError):
    pass


def open_civilpower_from_oa_dashboard(driver, wait: WebDriverWait) -> None:
    _click(wait, "#moduleBox_other")
    _site.probe(wait, "civilpower_automation.open_civilpower_from_oa_dashboard.1")
    sso_entry = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, ".custom_icon[onclick*='SSOLogin']"))
    )
    existing_handles = set(driver.window_handles)
    sso_entry.click()
    _site.probe(wait, "civilpower_automation.open_civilpower_from_oa_dashboard.2")
    wait.until(
        lambda current: any(handle not in existing_handles for handle in current.window_handles)
        or CIVILPOWER_SSO_LOGIN_URL in str(current.current_url or "")
    )
    new_handles = [handle for handle in driver.window_handles if handle not in existing_handles]
    if new_handles:
        driver.switch_to.window(new_handles[-1])
    _wait_for_civilpower_page(driver, wait)


def _is_oa_login_page(driver) -> bool:
    _site.probe(driver, "civilpower_automation._is_oa_login_page.1", ('loginBtn', 'login_name', 'verify_code'))
    return bool(driver.find_elements(By.CSS_SELECTOR, "#login_name, #verify_code, #loginBtn"))


def _wait_for_civilpower_page(driver, wait: WebDriverWait) -> None:
    def ready(current) -> bool:
        if _is_oa_login_page(current) or _is_civilpower_login_page(current):
            return False
        _site.probe(current, "civilpower_automation.ready.1")
        body_text = _clean_text(current.find_element(By.TAG_NAME, "body").text)
        return "民力運用" in body_text or "/TYCC/" in str(current.current_url or "")

    _site.probe(wait, "civilpower_automation._wait_for_civilpower_page.1")
    wait.until(ready)


def _is_civilpower_login_page(driver) -> bool:
    return _clean_text(getattr(driver, "title", "")).lower() == "login"


def _ensure_io_record(
    driver,
    plan: AttendancePlan,
    status: str,
    checkpoint: dict[str, object],
    *,
    cancel_check: Callable[[], None] | None,
    require_lookup_confirmation: bool = False,
    progress: Callable[[str], None] | None = None,
    before_save: Callable[[], None] | None = None,
    readback_only: bool = False,
) -> bool:
    marker = "out" if status == OUT_STATUS else "in"
    lookup_kwargs = {"raise_on_timeout": True} if require_lookup_confirmation else {}
    _raise_if_cancelled(cancel_check)
    if readback_only:
        checkpoint[f"{marker}_save_state"] = "pending_verification"
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_readback" if readback_only else "io_query"])
    record_id = _find_io_record(
        driver,
        plan,
        status,
        wait_for_match=False,
        require_query_confirmation=True,
        **lookup_kwargs,
    )
    if record_id:
        checkpoint["record_id"] = record_id
        checkpoint[f"{marker}_verified"] = True
        checkpoint[f"{marker}_save_state"] = "verified"
        return False
    if readback_only:
        raise _IncompleteQueryError("尚未在出入登記簿找到相同紀錄。")
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_add"])
    _click(wait, "#btn_Add")
    _wait_visible(wait, "#jqxAddWindow")
    _select_jqx_combobox(driver, wait, "#txt_AddUnit", plan.home_unit)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_unit"])
    _wait_for_io_form_dependencies(driver, wait, plan)
    _select_jqx_combobox(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_person"])
    _select_io_person(driver, wait, plan)
    date_text = plan.date_text
    time_text = plan.time_text
    _set_input(wait, "#txt_AddLogDate", date_text)
    _set_input(wait, "#txt_AddLogHour", time_text[:2])
    _set_input(wait, "#txt_AddLogMin", time_text[2:])
    _select_jqx_combobox(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _select_option_containing(wait, "#ddl_AddIO", status)
    _set_input(wait, "#txt_AddReason", plan.reason)
    _wait_for_io_record_form_values(driver, wait, plan, status)
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_save_verify"])
    if before_save is not None:
        before_save()
    checkpoint[f"{marker}_save_state"] = "pending_verification"
    _click(wait, "#btn_IOWorkLogAdd")
    _wait_after_save(driver, wait, "#jqxAddWindow")
    _raise_if_cancelled(cancel_check)
    _report_progress(progress, CIVILPOWER_STAGE_LABELS["io_readback"])
    record_id = _find_io_record(
        driver,
        plan,
        status,
        wait_for_match=True,
        **lookup_kwargs,
    )
    if not record_id:
        raise RuntimeError(f"出入登記簿儲存後回查不到{status}／{plan.reason}紀錄。")
    checkpoint["record_id"] = record_id
    checkpoint[f"{marker}_verified"] = True
    checkpoint[f"{marker}_save_state"] = "verified"
    return True


def _open_io_work_log(driver) -> None:
    driver.get(IO_WORK_LOG_URL)
    _site.probe(driver, "civilpower_automation._open_io_work_log.open.1")
    _wait_for_civilpower_page(driver, WebDriverWait(driver, DEFAULT_WAIT_SECONDS))


def _find_io_record(
    driver,
    plan: AttendancePlan,
    status: str,
    *,
    wait_for_match: bool = False,
    reload_page: bool = True,
    raise_on_timeout: bool = False,
    require_query_confirmation: bool = False,
) -> str | None:
    def query(current):
        return _find_io_record_row(
            current, plan, status, reload_page=reload_page,
            raise_on_timeout=raise_on_timeout, require_query_confirmation=require_query_confirmation,
        )

    if not wait_for_match:
        return query(driver)
    try:
        _site.probe(driver, "civilpower_automation._find_io_record.1")
        return WebDriverWait(driver, DEFAULT_WAIT_SECONDS, poll_frequency=1).until(query)
    except TimeoutException:
        if raise_on_timeout:
            raise
        return None


def _find_io_record_row(
    driver,
    plan: AttendancePlan,
    status: str,
    *,
    reload_page: bool = True,
    raise_on_timeout: bool = False,
    require_query_confirmation: bool = False,
) -> str | None:
    if reload_page:
        _open_io_work_log(driver)
    wait = WebDriverWait(driver, DEFAULT_WAIT_SECONDS)
    day = datetime.strptime(plan.date_text, "%Y/%m/%d")
    values = {
        "#txt_Name": plan.member_name,
        "#txt_Date_S": plan.date_text,
        "#txt_Date_E": (day + timedelta(days=1)).strftime("%Y/%m/%d"),
    }
    for selector, value in values.items():
        _set_input(wait, selector, value)
        if not _same_value(_control_value(driver, selector), value):
            raise _IncompleteQueryError("民力查詢條件未正確帶入，尚未確認紀錄。")
    _select_option_containing(wait, "#ddl_IO", status)
    previous_result_signature = _io_result_grid_signature(driver)
    previous_result_sentinel = _io_result_grid_sentinel(driver)
    _click(wait, "#btn_Query")
    query_result_confirmed = _wait_for_io_query_result_grid(
        driver,
        [],
        previous_result_signature,
        previous_result_sentinel,
    )
    if not query_result_confirmed:
        if require_query_confirmation or raise_on_timeout:
            raise RuntimeError("出入登記簿查詢結果未完成更新，為避免重複新增，請保持原登入帳號後重試。")
        return None
    rows = _find_paginated_table_rows(
        driver, wait, [], match_page=lambda: _matching_io_record_ids(driver, plan, status),
    )
    if len(rows) > 1:
        raise RuntimeError(f"出入登記簿找到多筆相同{status}紀錄，無法安全判定。")
    return rows[0] if rows else None


def _matching_io_record_ids(driver, plan: AttendancePlan, status: str) -> list[str]:
    _site.probe(driver, "civilpower_automation._matching_io_record_ids.1", ('tableresult',))
    rows = driver.execute_script("""
        const grid = document.querySelector('#tableresult');
        if (!grid) return null;
        return Array.from(grid.querySelectorAll('tr')).filter(row => row.getClientRects().length && row.cells.length)
            .map(row => ({
                cells: Array.from(row.cells, cell => cell.innerText),
                ids: Array.from(new Set(Array.from(row.querySelectorAll("input[type='checkbox'][value], [data-id]"),
                    element => element.getAttribute('data-id') || element.getAttribute('value'))
                    .filter(value => /^\\d+$/.test(value))))
            }));
    """)
    required = {"時間", "服勤單位", "所屬單位", "姓名", "職稱", "狀態", "事由"}
    expected_time = _datetime_parts(_DATETIME_PATTERN.fullmatch(_datetime_token(plan.date_text, plan.time_text)))
    headers = None
    matches = []
    data_rows = 0
    if not isinstance(rows, list):
        raise _IncompleteQueryError("民力查詢結果表無法讀取。")
    for row in rows:
        cells = [_clean_text(value) for value in row["cells"]]
        if required.issubset(cells):
            names = [cell for cell in cells if cell]
            if len(names) != len(set(names)) or (headers is not None and headers != cells):
                raise _IncompleteQueryError("民力查詢結果表欄位不唯一。")
            headers = cells
            continue
        if headers is not None and len(rows) == 2 and cells in (["無資料"], ["查無資料"], ["沒有資料"]):
            break
        if headers is None or len(cells) != len(headers):
            raise _IncompleteQueryError("民力查詢結果表欠缺完整欄位。")
        data_rows += 1
        fields = dict(zip(headers, cells))
        identity = (fields["姓名"], fields["所屬單位"], fields["服勤單位"], fields["狀態"])
        if identity != (plan.member_name, plan.home_unit, plan.serve_unit, status):
            continue
        time_match = _DATETIME_PATTERN.match(fields["時間"])
        actual_time = _datetime_parts(time_match) if time_match else None
        if actual_time is None:
            raise _IncompleteQueryError("同一人員的出入時間無法確認。")
        if actual_time != expected_time:
            continue
        if fields["事由"] != plan.reason or (plan.member_title and fields["職稱"] != plan.member_title):
            raise _AmbiguousSelectionError("同一人員與時間已有資料，事由或職稱不同，請確認原紀錄。")
        identifiers = row["ids"]
        if len(identifiers) != 1:
            raise _IncompleteQueryError("符合條件的民力紀錄缺少唯一編號。")
        matches.append(identifiers[0])
    if headers is None or (not data_rows and _pagination_links(driver, "next")):
        raise _IncompleteQueryError("民力查詢結果表或分頁不完整。")
    return matches


def _io_result_grid_signature(driver) -> str | None:
    find_element = getattr(driver, "find_element", None)
    if not callable(find_element):
        return None
    try:
        result_grid = find_element(By.CSS_SELECTOR, "#tableresult")
        return str(result_grid.get_attribute("innerHTML") or "")
    except (NoSuchElementException, StaleElementReferenceException):
        return None


def _io_result_grid_sentinel(driver):
    find_elements = getattr(driver, "find_elements", None)
    if not callable(find_elements):
        return None
    try:
        children = find_elements(By.CSS_SELECTOR, "#tableresult > *")
    except (NoSuchElementException, StaleElementReferenceException):
        return None
    if not isinstance(children, (list, tuple)) or not children:
        return None
    return children[0]


def _wait_for_io_query_result_grid(
    driver,
    tokens: list[str],
    previous_signature: str | None,
    previous_sentinel=None,
) -> bool:
    # Existing rows are not evidence that the latest query has finished.
    if previous_signature is None and previous_sentinel is None:
        return False

    def sentinel_replaced() -> bool:
        if previous_sentinel is None:
            return False
        try:
            return bool(EC.staleness_of(previous_sentinel)(driver))
        except (NoSuchElementException, StaleElementReferenceException):
            return True

    def query_result_ready(current) -> bool:
        execute_script = getattr(current, "execute_script", None)
        if callable(execute_script) and execute_script("return Boolean(window.jQuery && window.jQuery.active);") is True:
            return False
        if sentinel_replaced():
            return True
        current_signature = _io_result_grid_signature(current)
        return previous_signature is not None and current_signature is not None and current_signature != previous_signature

    try:
        _site.probe(driver, "civilpower_automation._wait_for_io_query_result_grid.1")
        WebDriverWait(driver, IO_QUERY_SETTLE_SECONDS, poll_frequency=0.2).until(query_result_ready)
        return True
    except TimeoutException:
        return False


def _select_io_person(driver, wait: WebDriverWait, plan: AttendancePlan) -> None:
    _click(wait, "#btn_AddSltMan")
    tokens = [plan.home_unit, plan.member_name]
    if plan.member_title:
        tokens.append(plan.member_title)
    dialog, row = _wait_for_io_person_dialog_row(driver, wait, tokens)
    _click_dialog_row(driver, row)
    _confirm_dialog(driver, wait, dialog)
    _wait_for_io_person_value(driver, wait, plan.member_name)


def _wait_for_io_person_dialog_row(driver, wait: WebDriverWait, tokens: list[str]):
    def find_row(current):
        try:
            _site.probe(current, "civilpower_automation.find_row.1", ('jqxSltWindow',))
            dialogs = [
                dialog
                for dialog in current.find_elements(By.CSS_SELECTOR, "#jqxSltWindow")
                if dialog.is_displayed()
            ]
        except StaleElementReferenceException:
            return False
        if not dialogs:
            return False
        dialog = dialogs[-1]
        rows = _find_paginated_table_rows(dialog, wait, tokens)
        if len(rows) > 1:
            raise RuntimeError("人員選取視窗找到多筆符合條件的紀錄，無法安全選取：" + "、".join(tokens))
        if not rows:
            return False
        return dialog, rows[0]

    _site.probe(wait, "civilpower_automation._wait_for_io_person_dialog_row.1")
    return wait.until(find_row)


def _wait_for_io_person_value(driver, wait: WebDriverWait, member_name: str) -> None:
    _site.probe(wait, "civilpower_automation._wait_for_io_person_value.1", ('txt_AddVolFMan',))
    wait.until(lambda current: member_name in _control_value(current, "#txt_AddVolFMan"))


def _click_dialog_row_action(driver, row, action_text: str) -> bool:
    expected_text = _clean_text(action_text).replace(" ", "")
    try:
        _site.probe(row, "civilpower_automation._click_dialog_row_action.1")
        candidates = row.find_elements(
            By.CSS_SELECTOR,
            "input[type='button'], input[type='submit'], button, a, [role='button'], .jqx-button",
        )
    except (NoSuchElementException, StaleElementReferenceException):
        return False
    for candidate in candidates:
        try:
            candidate_texts = [
                str(candidate.get_attribute(attribute) or "")
                for attribute in ("value", "title", "aria-label", "innerText", "textContent")
            ]
            candidate_texts.append(str(candidate.text or ""))
            selectable = candidate.is_displayed() and candidate.is_enabled()
        except Exception:
            continue
        if not selectable or not any(
            _clean_text(candidate_text).replace(" ", "") == expected_text
            for candidate_text in candidate_texts
        ):
            continue
        try:
            candidate.click()
        except Exception:
            try:
                _site.probe(driver, "civilpower_automation._click_dialog_row_action.2", target=candidate)
                clicked = driver.execute_script("arguments[0].click(); return true;", candidate)
            except Exception as exc:
                raise RuntimeError(f"選取視窗的「{action_text}」按鈕無法點選。") from exc
            if not clicked:
                raise RuntimeError(f"選取視窗的「{action_text}」按鈕無法點選。")
        return True
    return False


def _click_dialog_row(driver, row) -> None:
    _site.probe(row, "civilpower_automation._click_dialog_row.1")
    controls = row.find_elements(By.CSS_SELECTOR, "input[type='checkbox'], input[type='radio'], button, input[type='button']")
    for control in controls:
        try:
            if control.is_displayed() and control.is_enabled():
                control.click()
                return
        except Exception:
            continue
    try:
        row.click()
        return
    except Exception:
        pass
    try:
        _site.probe(driver, "civilpower_automation._click_dialog_row.2")
        dispatched = driver.execute_script(
            """
            const row = arguments[0];
            const cells = Array.from(row.querySelectorAll("[role='gridcell'], .jqx-grid-cell"));
            const target = cells.find((cell) => cell.getClientRects().length) || row;
            if (!target || !target.isConnected) return false;
            target.scrollIntoView({block: 'center', inline: 'nearest'});
            for (const type of ['mousedown', 'mouseup', 'click']) {
              target.dispatchEvent(new MouseEvent(type, {
                bubbles: true,
                cancelable: true,
                view: window,
                button: 0,
                buttons: type === 'mousedown' ? 1 : 0,
              }));
            }
            return true;
            """,
            row,
        )
        if dispatched:
            return
    except Exception as exc:
        raise RuntimeError("選取視窗的符合紀錄無法選取。") from exc
    raise RuntimeError("選取視窗的符合紀錄無法選取。")


def _confirm_dialog(driver, wait: WebDriverWait, dialog) -> None:
    if _is_stale(dialog) or not dialog.is_displayed():
        return
    _site.probe(driver, "civilpower_automation._confirm_dialog.1")
    candidates = driver.find_elements(
        By.CSS_SELECTOR,
        "input[type='button'], input[type='submit'], button, a, [role='button'], .jqx-button",
    )
    for candidate in candidates:
        try:
            text = _clean_text(
                " ".join(
                    str(candidate.get_attribute(attribute) or "")
                    for attribute in ("value", "title", "aria-label")
                )
                + " "
                + str(candidate.text or "")
            )
            selectable = candidate.is_displayed() and candidate.is_enabled()
        except Exception:
            continue
        if selectable and "確認選取" in text.replace(" ", ""):
            try:
                candidate.click()
            except Exception:
                try:
                    _site.probe(driver, "civilpower_automation._confirm_dialog.2", target=candidate)
                    clicked = driver.execute_script("arguments[0].click(); return true;", candidate)
                except Exception as exc:
                    raise RuntimeError("選取視窗的確認按鈕無法點選。") from exc
                if not clicked:
                    raise RuntimeError("選取視窗的確認按鈕無法點選。")
            _wait_for_dialog_close(wait, dialog)
            return
    raise RuntimeError("選取視窗找不到「確認選取」按鈕。")


def _wait_for_dialog_close(wait: WebDriverWait, dialog) -> None:
    _site.probe(wait, "civilpower_automation._wait_for_dialog_close.1")
    wait.until(lambda _current: _is_stale(dialog) or not dialog.is_displayed())


def _wait_after_save(driver, wait: WebDriverWait, modal_selector: str) -> None:
    def save_reply_ready(current):
        try:
            try:
                alert = current.switch_to.alert
            except NoAlertPresentException:
                return _visible_save_success_dialog(current) is not None or not _element_displayed(current, modal_selector)
        except UnexpectedAlertPresentException:
            return False  # The native reply appeared between the alert check and the DOM read.
        if not _is_save_success(_clean_text(alert.text)):
            raise RuntimeError("民力網站的儲存提示需人工確認。")
        alert.accept()
        return True

    _site.probe(wait, "civilpower_automation._wait_after_save.1")
    wait.until(save_reply_ready)
    _dismiss_save_success_dialog(driver, wait)
    _site.probe(wait, "civilpower_automation._wait_after_save.2")
    wait.until(lambda current: not _element_displayed(current, modal_selector))


def _is_save_success(text: str) -> bool:
    return any(marker in text for marker in _SAVE_SUCCESS_MARKERS) and not any(
        marker in text for marker in _SAVE_FAILURE_MARKERS
    )


def _dismiss_save_success_dialog(driver, wait: WebDriverWait) -> None:
    dialog = _visible_save_success_dialog(driver)
    if dialog is None:
        try:
            short_wait = WebDriverWait(driver, min(3, DEFAULT_WAIT_SECONDS))
            _site.probe(short_wait, "civilpower_automation._dismiss_save_success_dialog.1")
            dialog = short_wait.until(lambda current: _visible_save_success_dialog(current) or False)
        except TimeoutException:
            return
    try:
        clicked = _click_dialog_row_action(driver, dialog, "確定")
    except RuntimeError as exc:
        raise RuntimeError("民力系統新增成功提示的「確定」按鈕無法點選。") from exc
    if not clicked:
        raise RuntimeError("民力系統顯示新增成功，但找不到「確定」按鈕。")
    _wait_for_dialog_close(wait, dialog)


def _visible_save_success_dialog(driver):
    _site.probe(driver, "civilpower_automation._visible_save_success_dialog.1")
    candidates = driver.find_elements(By.CSS_SELECTOR, ".swal2-popup, .sweet-alert, [role='dialog']")
    for candidate in candidates:
        try:
            text = _clean_text(candidate.text)
            if candidate.is_displayed() and _is_save_success(text):
                return candidate
        except Exception:
            continue
    return None


def _pagination_links(root, direction: str) -> list[object]:
    finder = getattr(root, "find_elements", None)
    if not callable(finder):
        return []
    links = finder(By.CSS_SELECTOR, f".pagination li:not(.disabled) a[rel='{direction}']")
    return [link for link in links if link.is_displayed()] if isinstance(links, (list, tuple)) else []


def _pagination_signature(root) -> tuple:
    _site.probe(root, "civilpower_automation._pagination_signature.1")
    pages = root.find_elements(By.CSS_SELECTOR, ".pagination .active")
    return tuple(row.text for row in _table_rows(root)), tuple(page.text for page in pages)


def _change_result_page(root, wait: WebDriverWait, direction: str) -> None:
    links = _pagination_links(root, direction)
    if len(links) != 1:
        raise _IncompleteQueryError("民力查詢翻頁按鈕無法唯一定位，已停止避免漏查或重複新增。")
    previous = _pagination_signature(root)
    links[0].click()

    def ready(driver):
        try:
            _site.probe(driver, "civilpower_automation.ready.2")
            if driver.execute_script("return Boolean(window.jQuery && window.jQuery.active);") is True:
                return False
            return _pagination_signature(root) != previous
        except (NoSuchElementException, StaleElementReferenceException):
            return False

    try:
        _site.probe(wait, "civilpower_automation._change_result_page.1")
        wait.until(ready)
    except TimeoutException as exc:
        raise _IncompleteQueryError("民力查詢翻頁後資料未完成更新，已停止避免漏查或重複新增。") from exc


def _find_paginated_table_rows(
    root, wait: WebDriverWait, required_tokens: list[str], *, match_page=None
) -> list[object]:
    def matching_rows():
        return match_page() if match_page is not None else _matching_table_rows(root, required_tokens)

    rows = matching_rows()
    if not _pagination_links(root, "next"):
        return rows
    matched_count = len(rows)
    matched_page = 0 if rows else None
    page = 0
    signatures = [_pagination_signature(root)]
    seen = {signatures[0]}
    while _pagination_links(root, "next"):
        if page >= 99:
            raise _IncompleteQueryError("民力查詢超過 100 頁，請縮小日期範圍後重試；尚未確認紀錄不存在。")
        _change_result_page(root, wait, "next")
        page += 1
        signature = _pagination_signature(root)
        if signature in seen:
            raise _IncompleteQueryError("民力查詢翻頁重複回到已讀頁面，已停止避免漏查。")
        seen.add(signature)
        signatures.append(signature)
        rows = matching_rows()
        if rows:
            matched_count += len(rows)
            matched_page = page
        if matched_count > 1:
            raise _AmbiguousSelectionError("民力查詢找到多筆符合條件的紀錄，無法安全選取：" + "、".join(required_tokens))
    # Selenium rows from earlier pages are stale. Return to the match and acquire it again.
    # A miss returns to the starting page so a different lookup criterion can scan all pages.
    target_page = matched_page if matched_page is not None else 0
    while page > target_page:
        _change_result_page(root, wait, "prev")
        page -= 1
        if _pagination_signature(root) != signatures[page]:
            raise _IncompleteQueryError("民力查詢翻頁期間資料已變動，請重新查詢；尚未確認紀錄不存在。")
    if not matched_count:
        return []
    rows = matching_rows()
    if len(rows) != 1:
        raise _IncompleteQueryError("民力查詢返回符合頁面後資料已變動，請重新查詢；尚未確認紀錄不存在。")
    return rows


def _matching_table_rows(driver, required_tokens: list[str]) -> list[object]:
    matches: list[object] = []
    for _ in range(2):
        matches = []
        refreshed = False
        try:
            table_rows = _table_rows(driver)
        except StaleElementReferenceException:
            continue
        for row in table_rows:
            try:
                row_text = _clean_text(row.text)
            except StaleElementReferenceException:
                refreshed = True
                continue
            if all(_token_matches(row_text, token) for token in required_tokens if token):
                matches.append(row)
        if not refreshed:
            return matches
    return matches


def _table_rows(driver) -> list[object]:
    rows: list[object] = []
    selectors = "table tbody tr, table tr, [role='row'], .jqx-grid-row"
    seen_ids: set[str] = set()
    _site.probe(driver, "civilpower_automation._table_rows.1")
    for row in driver.find_elements(By.CSS_SELECTOR, selectors):
        try:
            row_id = str(getattr(row, "id", "") or "")
            if row_id and row_id in seen_ids:
                continue
            if row_id:
                seen_ids.add(row_id)
            if row.is_displayed() and _row_cells(row):
                rows.append(row)
        except StaleElementReferenceException:
            raise
        except Exception:
            continue
    return rows


def _row_cells(row) -> list[object]:
    _site.probe(row, "civilpower_automation._row_cells.1")
    return row.find_elements(By.CSS_SELECTOR, "td, [role='gridcell'], .jqx-grid-cell")


def _wait_for_io_form_dependencies(
    driver,
    wait: WebDriverWait,
    plan: AttendancePlan,
) -> None:
    _wait_for_jqx_combobox_option(driver, wait, "#txt_AddServeUnit", plan.serve_unit)
    _site.probe(wait, "civilpower_automation._wait_for_io_form_dependencies.1", ('btn_AddSltMan',))
    wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#btn_AddSltMan")))


def _wait_for_jqx_combobox_option(driver, wait: WebDriverWait, selector: str, text: str) -> None:
    _site.probe(wait, "civilpower_automation._wait_for_jqx_combobox_option.1")
    wait.until(lambda current: _jqx_combobox_option_ready(current, selector, text))


def _jqx_combobox_option_ready(driver, selector: str, text: str) -> bool:
    try:
        _site.probe(driver, "civilpower_automation._jqx_combobox_option_ready.1")
        element = driver.find_element(By.CSS_SELECTOR, selector)
    except NoSuchElementException:
        return False
    try:
        _site.probe(driver, "civilpower_automation._jqx_combobox_option_ready.2")
        return bool(
            driver.execute_script(
                """
                const outer = arguments[0];
                const expected = arguments[1].replace(/\\s+/g, ' ').trim();
                const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                if (!window.jQuery || !window.jQuery.fn || !window.jQuery.fn.jqxComboBox) return true;
                try {
                  const widget = window.jQuery(outer);
                  if (widget.jqxComboBox('disabled')) return false;
                  const items = widget.jqxComboBox('getItems') || [];
                  return items.some((item) => clean(item.label) === expected || clean(item.value) === expected);
                } catch (_) {
                  return false;
                }
                """,
                element,
                text,
            )
        )
    except StaleElementReferenceException:
        return False


def _select_jqx_combobox(driver, wait: WebDriverWait, selector: str, text: str) -> None:
    _wait_for_jqx_combobox_option(driver, wait, selector, text)
    def select_option(current) -> bool:
        try:
            _site.probe(current, "civilpower_automation.select_option.1")
            element = current.find_element(By.CSS_SELECTOR, selector)
            _site.probe(current, "civilpower_automation.select_option.2")
            return bool(
                current.execute_script(
                    """
                    const outer = arguments[0];
                    const expected = arguments[1].replace(/\\s+/g, ' ').trim();
                    const clean = (value) => String(value || '').replace(/\\s+/g, ' ').trim();
                    const input = outer.matches('input') ? outer : outer.querySelector('input');
                    if (window.jQuery && window.jQuery.fn && window.jQuery.fn.jqxComboBox) {
                      const widget = window.jQuery(outer);
                      try {
                        if (widget.jqxComboBox('disabled')) return false;
                        const items = widget.jqxComboBox('getItems') || [];
                        const item = items.find((candidate) => clean(candidate.label) === expected || clean(candidate.value) === expected);
                        if (!item) return false;
                        widget.jqxComboBox('selectItem', item);
                        widget.jqxComboBox('val', item.value);
                        if (input) input.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                      } catch (_) {
                        return false;
                      }
                    }
                    if (input) {
                      input.focus();
                      input.value = expected;
                      input.dispatchEvent(new Event('input', {bubbles: true}));
                      input.dispatchEvent(new Event('change', {bubbles: true}));
                      input.blur();
                      return true;
                    }
                    return false;
                    """,
                    element,
                    text,
                )
            )
        except (NoSuchElementException, StaleElementReferenceException):
            return False

    _site.probe(wait, "civilpower_automation._select_jqx_combobox.1")
    wait.until(select_option)
    _site.probe(wait, "civilpower_automation._select_jqx_combobox.2")
    wait.until(lambda current: _token_matches(_control_value(current, selector), text))


def _wait_for_io_record_form_values(
    driver,
    wait: WebDriverWait,
    plan: AttendancePlan,
    status: str,
) -> None:
    expected_values = {
        "#txt_AddLogDate": plan.date_text,
        "#txt_AddLogHour": plan.time_text[:2],
        "#txt_AddLogMin": plan.time_text[2:],
        "#txt_AddUnit": plan.home_unit,
        "#txt_AddServeUnit": plan.serve_unit,
        "#txt_AddReason": plan.reason,
    }
    for selector, expected_value in expected_values.items():
        _site.probe(wait, "civilpower_automation._wait_for_io_record_form_values.1")
        wait.until(
            lambda current, selector=selector, expected_value=expected_value: _same_value(
                _control_value(current, selector),
                expected_value,
            )
        )
    _site.probe(wait, "civilpower_automation._wait_for_io_record_form_values.2", ('txt_AddVolFMan',))
    wait.until(lambda current: plan.member_name in _control_value(current, "#txt_AddVolFMan"))
    _site.probe(wait, "civilpower_automation._wait_for_io_record_form_values.3", ('ddl_AddIO',))
    wait.until(lambda current: _selected_option_text(current, "#ddl_AddIO") == status)


def _selected_option_text(driver, selector: str) -> str:
    try:
        _site.probe(driver, "civilpower_automation._selected_option_text.1")
        return _clean_text(Select(driver.find_element(By.CSS_SELECTOR, selector)).first_selected_option.text)
    except NoSuchElementException:
        return ""


def _select_option_containing(wait: WebDriverWait, selector: str, text: str, *, clear_others: bool = False) -> None:
    _site.probe(wait, "civilpower_automation._select_option_containing.1")
    element = wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, selector)))
    select = Select(element)
    if clear_others and select.is_multiple:
        select.deselect_all()
    matches = [option for option in select.options if _token_matches(_clean_text(option.text), text)]
    if len(matches) != 1:
        raise RuntimeError(f"下拉選單找不到唯一選項：{selector}={text}")
    select.select_by_visible_text(matches[0].text)


def _set_input(wait: WebDriverWait, selector: str, value: str) -> None:
    _site.probe(wait, "civilpower_automation._set_input.1")
    element = wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, selector)))
    element.clear()
    element.send_keys(value)
    element.send_keys("\t")


def _click(wait: WebDriverWait, selector: str) -> None:
    _site.probe(wait, "civilpower_automation._click.1")
    wait.until(EC.element_to_be_clickable((By.CSS_SELECTOR, selector))).click()


def _wait_visible(wait: WebDriverWait, selector: str):
    _site.probe(wait, "civilpower_automation._wait_visible.1")
    return wait.until(EC.visibility_of_element_located((By.CSS_SELECTOR, selector)))


def _control_value(driver, selector: str) -> str:
    try:
        _site.probe(driver, "civilpower_automation._control_value.1")
        element = driver.find_element(By.CSS_SELECTOR, selector)
        value = element.get_attribute("value")
        if value:
            return _clean_text(value)
        if selector.startswith("#txt_"):
            nested = element.find_elements(By.CSS_SELECTOR, "input")
            if nested:
                return _clean_text(nested[0].get_attribute("value"))
        return _clean_text(element.text)
    except (NoSuchElementException, StaleElementReferenceException):
        return ""


def _element_displayed(driver, selector: str) -> bool:
    _site.probe(driver, "civilpower_automation._element_displayed.1")
    elements = driver.find_elements(By.CSS_SELECTOR, selector)
    return any(element.is_displayed() for element in elements)


def _same_value(actual: str, expected: str) -> bool:
    actual_date = _date_parts(actual)
    expected_date = _date_parts(expected)
    if actual_date is not None and expected_date is not None:
        return actual_date == expected_date
    clean_actual = _clean_text(actual)
    clean_expected = _clean_text(expected)
    if clean_actual.isdigit() and clean_expected.isdigit():
        return int(clean_actual) == int(clean_expected)
    return clean_actual == clean_expected


def _date_parts(value: object) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"(\d{1,4})\D+(\d{1,2})\D+(\d{1,2})", _clean_text(value))
    if match is None:
        return None
    year, month, day = map(int, match.groups())
    if year == 0:
        return None
    # List rows use ROC years; query controls and imported fields use Gregorian years.
    if len(match.group(1)) < 4:
        year += 1911
    try:
        parsed = datetime(year, month, day)
    except ValueError:
        return None
    return parsed.year, parsed.month, parsed.day


def _datetime_parts(match) -> tuple[int, int, int, int, int] | None:
    parts = _date_parts("/".join(match.groups()[:3]))
    meridiem = match.group(4) or ""
    hour, minute = map(int, match.groups()[4:])
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        if meridiem == "上午":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    if parts is None or not (0 <= hour < 24 and 0 <= minute < 60):
        return None
    return (*parts, hour, minute)


def _token_matches(text: str, token: str) -> bool:
    actual = _clean_text(text)
    expected = _clean_text(token)
    if not expected:
        return True
    if expected in {"入", "出", "服勤", "到勤", "退勤"}:
        return expected in actual.split()
    expected_datetime = _DATETIME_PATTERN.fullmatch(expected)
    if expected_datetime:
        parts = _datetime_parts(expected_datetime)
        return parts is not None and any(
            _datetime_parts(match) == parts for match in _DATETIME_PATTERN.finditer(actual)
        )
    expected_date = _date_parts(expected)
    if expected_date:
        return any(_date_parts(match.group()) == expected_date for match in _DATE_PATTERN.finditer(actual))
    if _valid_hhmm(expected):
        times = re.findall(r"(?<![\d:/])([01]?\d|2[0-3])[:：]([0-5]?\d)(?!\d)", actual)
        return any(_time_from_parts(hour, minute) == expected for hour, minute in times) or expected in actual.split()
    if expected.isdigit():
        return re.search(r"(?<!\d)" + re.escape(expected) + r"(?!\d)", actual) is not None
    return expected in actual


def _datetime_token(date_text: str, hhmm: str) -> str:
    return f"{date_text} {hhmm[:2]}:{hhmm[2:]}"


def _time_from_parts(hour: str, minute: str) -> str:
    hour, minute = _clean_text(hour), _clean_text(minute)
    if not re.fullmatch(r"\d{1,2}", hour) or not re.fullmatch(r"\d{1,2}", minute):
        return ""
    if int(hour) > 23 or int(minute) > 59:
        return ""
    return f"{int(hour):02d}{int(minute):02d}"


def _valid_hhmm(value: str) -> bool:
    return bool(re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", value))


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _raise_if_cancelled(cancel_check: Callable[[], None] | None) -> None:
    if cancel_check is not None:
        cancel_check()


def _report_progress(progress: Callable[[str], None] | None, stage: str) -> None:
    if progress is not None:
        progress(stage)


def _is_stale(element) -> bool:
    try:
        _ = element.is_displayed()
        return False
    except Exception:
        return True
