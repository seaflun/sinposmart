"""Read-only duty and personal attendance adapters for the duty desktop."""
import calendar
import ctypes
from ctypes import wintypes
import subprocess
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from selenium import webdriver
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import Select, WebDriverWait

from app_core.overtime import Person


# Match the rescue Worker's Windows service (ambulance_bot/chrome_startup.py).
# Keep it in the duty package; never import executable code from a heartbeat path.
class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
    ]


class _DesktopProcess:
    """The process operations Selenium's Windows Service uses on ChromeDriver."""

    stdin = stdout = stderr = None

    def __init__(self, args: list[str], desktop: str):
        import _winapi

        create_process = ctypes.WinDLL("kernel32", use_last_error=True).CreateProcessW
        create_process.argtypes = (
            wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInformation),
        )
        create_process.restype = wintypes.BOOL
        startup = _StartupInfo(cb=ctypes.sizeof(_StartupInfo), lpDesktop=desktop)
        process = _ProcessInformation()
        command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(args))
        if not create_process(
            args[0], command_line, None, None, False, subprocess.CREATE_NO_WINDOW,
            None, None, ctypes.byref(startup), ctypes.byref(process),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        _winapi.CloseHandle(process.hThread)
        self._winapi = _winapi
        self._handle = process.hProcess
        self._exit_code: int | None = None
        self.args = args
        self.pid = process.dwProcessId

    def poll(self) -> int | None:
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def wait(self, timeout: float | None = None) -> int:
        if self._handle is not None:
            infinite = self._winapi.INFINITE
            millis = infinite if timeout is None else min(max(0, int(timeout * 1000)), infinite - 1)
            if self._winapi.WaitForSingleObject(self._handle, millis) == self._winapi.WAIT_TIMEOUT:
                raise subprocess.TimeoutExpired(self.args, timeout)
            self._exit_code = self._winapi.GetExitCodeProcess(self._handle)
            self._winapi.CloseHandle(self._handle)
            self._handle = None
        return self._exit_code

    def terminate(self) -> None:
        if self.poll() is None:
            try:
                self._winapi.TerminateProcess(self._handle, 1)
            except OSError:
                if self.poll() is None:
                    raise

    kill = terminate


class _BackgroundChromeService(ChromeService):
    def __init__(self) -> None:
        self.process = None
        self._desktop = None
        self._close_desktop = None
        super().__init__()

    def _start_process(self, path: str) -> None:
        import uuid

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        create_desktop = user32.CreateDesktopW
        create_desktop.argtypes = (
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        )
        create_desktop.restype = wintypes.HANDLE
        self._close_desktop = user32.CloseDesktop
        self._close_desktop.argtypes = (wintypes.HANDLE,)
        self._close_desktop.restype = wintypes.BOOL
        name = "SinpoSmartWorker-" + uuid.uuid4().hex
        # DESKTOP_CREATEWINDOW is required by CreateDesktopW. The desktop stays inactive.
        self._desktop = create_desktop(name, None, None, 0, 0x0002, None)
        if not self._desktop:
            raise ctypes.WinError(ctypes.get_last_error())
        self.process = _DesktopProcess([path, *self.command_line_args()], name)

    def stop(self) -> None:
        try:
            super().stop()
        finally:
            if self._desktop:
                self._close_desktop(self._desktop)
                self._desktop = None


def background_driver():
    """ChromeDriver and Chrome stay on an inactive desktop even during startup."""
    options = webdriver.ChromeOptions()
    for flag in ("--headless=new", "--no-first-run", "--no-default-browser-check",
                 "--disable-popup-blocking", "--window-size=1280,900",
                 "--disable-backgrounding-occluded-windows", "--disable-background-timer-throttling",
                 "--disable-renderer-backgrounding"):
        options.add_argument(flag)
    service = _BackgroundChromeService()
    try:
        driver = webdriver.Chrome(service=service, options=options)
    except BaseException:
        service.stop()
        raise
    try:
        driver.set_page_load_timeout(45)
        driver.set_script_timeout(45)
        return driver
    except BaseException:
        driver.quit()
        raise


def parse_base(rows, days):
    people = []
    if not rows or len(rows) % 2:
        raise ValueError("雙列不完整")
    for (meta, top), (second, lower) in zip(rows[::2], rows[1::2]):
        if (len(meta) < 5 or meta[0] != "新坡分隊" or not meta[2] or len(top) != days
                or len(lower) != days or (second and second[0] == "新坡分隊")):
            raise ValueError("基準表單位或日期不符")
        name = "".join(meta[2].split())
        if not (re.fullmatch(r"[\u3400-\u9fff\U00020000-\U000323afA-Za-z·・]{1,30}", name)
                and re.search(r"[\u3400-\u9fff\U00020000-\U000323af]", name)):
            raise ValueError("基準表姓名欄異常")
        p = Person(name, meta[1], top, lower)
        p.workdays = int(meta[3]) if meta[3].isdigit() else None
        p.rest_total = int(meta[4]) if meta[4].isdigit() else None
        people.append(p)
    if len(set(p.name for p in people)) != len(people):
        raise ValueError("同名人員需人工比對")
    return people


def attach_stats(people, rows, year, month):
    results = defaultdict(list)
    for row in rows:
        dt, unit, _, name, total, paid = row
        y, m, d = map(int, dt.split("/"))
        if unit != "新坡分隊" or (y, m) != (year, month) or not 1 <= d <= calendar.monthrange(y+1911, m)[1]:
            raise ValueError("統計範圍錯誤")
        name = "".join(name.split())
        if name not in {p.name for p in people}:
            raise ValueError("統計人員無法對應")
        results[name, d].append((int(total), int(paid) if paid.isdigit() else None))
    for p in people:
        p.stats = {d: v for (name, d), v in results.items() if name == p.name}


def read_schedule(people, path, year, month):
    import openpyxl
    import rest_time_automation as rt
    from io import BytesIO
    source = Path(path)
    before = source.stat().st_mtime_ns
    content = source.read_bytes()
    if source.stat().st_mtime_ns != before:
        raise ValueError("讀取期間勤務表已變更")
    wb = openpyxl.load_workbook(BytesIO(content), data_only=True, read_only=True, keep_links=False)
    try:
        if rt.workbook_date_info(wb)[:2] != (year, month):
            raise ValueError("Excel 年月不符")
        roster = next(sheet for sheet in wb if "輪休" in sheet.title)
        numbers, names = list(roster.iter_rows(min_row=4, max_row=5, values_only=True))
        index = {}
        for p in people:
            ids = [str(int(a)) for a, n in zip(numbers, names)
                   if "".join(str(n).split()) == p.name and str(a).isdigit()]
            if len(ids) != 1 or ids[0] in index:
                p.warnings.append("Excel 輪休表姓名或番號無法唯一對應")
                continue
            index[ids[0]] = p
        for day in range(1, len(people[0].top)+1):
            if f"{day}號" not in wb.sheetnames:
                continue
            sheet = wb[f"{day}號"]
            col = next((i for row in sheet.iter_rows(min_row=5, max_row=7, values_only=True)
                        for i, value in enumerate(row, 1) if "休息" in str(value or "")), None)
            if not col:
                continue
            slots = defaultdict(set)
            for row in sheet.iter_rows(min_row=10, max_row=33, max_col=max(col, 2), values_only=True):
                slot = rt.parse_slot(str(row[1]))
                if slot:
                    for no in rt.split_numbers(row[col-1]):
                        slots[no].add(slot)
            for no, spans in slots.items():
                if no in index:
                    index[no].plan[day] = sum(e.hours for e in rt.group_rest_entries(
                        {day: list(spans)}, len(people[0].top)))
        for no, p in index.items():
            p.number = no
    finally:
        wb.close()


def table_rows(driver):
    return driver.execute_script("""
        return Array.from(document.querySelectorAll('tr')).filter(r => r.offsetWidth &&
          !r.querySelector('table') && !r.querySelector('#_btnInsert')).map(r => Array.from(r.cells, c => {
            const input = c.querySelector('input[type=text], input:not([type]), textarea');
            const select = c.querySelector('select');
            if (select?.offsetWidth) return (select.selectedOptions[0]?.text || '').trim();
            return c.innerText.trim() || (input?.offsetWidth ? input.value.trim() : '');
          }));
    """)


def query_statistics(driver, people, year, month):
    from duty_rehearsal import open_ap
    open_ap(driver, "wap119.RPS105102")
    wait = WebDriverWait(driver, 20)
    wait.until(lambda b: "人員停休統計表" in b.find_element(By.TAG_NAME, "body").text)
    for wanted in (str(year), f"{month:02}"):
        choices = [Select(e) for e in driver.find_elements(By.TAG_NAME, "select") if e.is_displayed()]
        matches = [s for s in choices if wanted in [o.text.strip() for o in s.options]]
        if len(matches) != 1:
            raise ValueError("統計年月選單不明")
        matches[0].select_by_visible_text(wanted)
    query, = [e for e in driver.find_elements(By.CSS_SELECTOR, 'input[value="查詢"],input[name="_btnQuery"]')
              if e.is_displayed() and e.get_attribute("value").strip() == "查詢"]
    query.click()
    wait.until(lambda b: "查詢完成" in b.find_element(By.TAG_NAME, "body").text)
    rows = table_rows(driver)
    header = ["申請日期","單位","職稱","姓名","停休時數","報支時數"]
    if header not in rows:
        raise ValueError("未確認統計欄位")
    data = [row for row in rows if row and re.fullmatch(r"\d{3}/\d{2}/\d{2}", row[0])]
    if not data:
        raise ValueError("查無統計列")
    attach_stats(people, data, year, month)


def collect(year, month, credentials, path, progress, cancelled):
    import rest_time_automation as rt
    from duty_rehearsal import login
    driver = background_driver()
    try:
        if cancelled():
            return []
        progress("登入勤務系統")
        login(driver, *credentials)
        if cancelled():
            return []
        rt.open_duty_base_table(driver)
        if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
            rt.select_base_month(driver, year, month, acknowledge_alerts=True)
        if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
            raise ValueError("基準表月份未確認")
        days = calendar.monthrange(year+1911, month)[1]
        rows = driver.execute_script("""
            return Array.from(document.querySelectorAll('tr')).filter(r=>r.offsetWidth &&
              !r.querySelector('table') && r.querySelectorAll('textarea').length>=28).map(r=>{
              const cells=Array.from(r.cells);
              const meta=cells.slice(0,5).map((c,i)=>{
                if(i<3)return c.innerText.trim();
                const field=c.querySelector('input[type=text],input:not([type])');
                return (field?.offsetWidth ? field.value : c.innerText).trim();
              });
              return [meta, Array.from(r.querySelectorAll('textarea'),e=>e.value.trim())];
            });
        """)
        people = parse_base(rows, days)
        main = driver.current_window_handle
        links = ["".join(e.text.split()) for e in driver.find_elements(By.CSS_SELECTOR, "a._name")]
        for p in people:
            if cancelled():
                return []
            if links.count(p.name) != 1:
                if re.search("[公●□路停]", "".join(p.top + p.lower)):
                    p.warnings.append("個人連結重複" if p.name in links else "此帳號未顯示個人明細連結")
                continue
            progress("核對個人明細　" + p.name)
            try:
                link = rt.find_person_link(driver, "", target_name=p.name, strict_target_name=True)
                rt.open_person_popup(driver, link)
                text = re.sub(r"\s+", "", driver.find_element(By.TAG_NAME, "body").text)
                if (not re.search(r"姓名[:：]?" + re.escape(p.name) + r"月份", text)
                        or f"{year}{month:02}" not in text):
                    raise ValueError("個人月份不符")
                for row in table_rows(driver):
                    if len(row) < 7 or not row[2].isdigit() or not row[1] or not 1 <= int(row[2]) <= days:
                        continue
                    _, kind, day, start, end, h, reason = row[:7]
                    if kind == "停休" and len(row) > 7 and row[7] not in ("通過", "核准"):
                        p.warnings.append(f"{day}日停休審核狀態待核")
                        continue
                    p.details.setdefault(int(day), []).append((kind, start+"–"+end, h, reason))
            except Exception:
                p.warnings.append("個人明細未完整讀取")
            finally:
                if driver.current_window_handle != main:
                    driver.close()
                driver.switch_to.window(main)
        if cancelled():
            return []
        progress("比對人員停休統計表")
        try:
            query_statistics(driver, people, year, month)
        except Exception as exc:
            known = {"查無統計列", "未確認統計欄位", "統計年月選單不明", "統計人員無法對應", "統計範圍錯誤"}
            reason = str(exc) if str(exc) in known else "請核對本人單"
            for p in people:
                p.warnings.append("統計查詢未確認，" + reason)
    finally:
        driver.quit()
    if path:
        progress("讀取 Excel 原排休息")
        try:
            read_schedule(people, path, year, month)
        except OSError:
            for p in people:
                p.warnings.append("無法讀取 Excel 勤務表，請確認網路及權限")
        except Exception:
            for p in people:
                p.plan.clear()
                p.warnings.append("Excel 年月、名冊或班表不符，未採用原排時數")
    else:
        for p in people:
            p.warnings.append("找不到當月 Excel 勤務表，請確認固定目錄與讀取權限")
    return people


def approved(rows, name, date):
    result = []
    for row in rows:
        if len(row) != 9 or row[0] != "新坡分隊" or row[2] != name or not row[4].startswith(date+" "):
            continue
        start, end = [datetime.strptime(x.strip(), "%Y-%m-%d %H:%M") for x in row[4].split("~")]
        if row[5] != row[6] or (end-start).total_seconds() != int(row[6])*3600:
            raise ValueError("時數需人工核對")
        result.append((int(row[6]), row[8], f"{start:%H:%M}–{end:%H:%M}", row[7]))
    return result


def worker_login(root, name):
    from app_core.credential_repository import create_default_credential_repository
    folder = Path(root).resolve()
    if not root or str(folder).startswith("\\\\") or not (folder / "worker_gui.py").is_file():
        raise ValueError("請指定公務機的 Worker 安裝資料夾")
    path = folder / "local_data" / "DutyAutomation" / "saved_login.json"
    if not path.resolve().is_relative_to(folder):
        raise ValueError("非本機 Worker")
    accounts = json.loads(path.read_text(encoding="utf-8-sig"))["accounts"]
    account, = [a for a in accounts if name and str(a.get("name") or a.get("person_name") or "").strip() == name]
    password = create_default_credential_repository().unprotect_password(account.get("password_dpapi", ""))
    if not password or not account.get("user_id"):
        raise ValueError("無本人入口網帳密")
    return account["user_id"], password


def is_flow(url):
    u = urlsplit(url)
    return u.scheme == "https" and u.netloc == "flow.tyfd.gov.tw" and u.path.startswith("/EIP/")


def find_frame(driver, marker, depth=0, read=None):
    if depth > 4:
        return False
    if is_flow(driver.execute_script("return location.href")) and driver.execute_script(
            "return document.body.innerText.includes(arguments[0])", marker):
        result = read(driver) if read else True
        if result:
            return result
    for frame in driver.find_elements(By.CSS_SELECTOR, "frame,iframe"):
        driver.switch_to.frame(frame)
        result = find_frame(driver, marker, depth+1, read)
        if result:
            return result
        driver.switch_to.parent_frame()
    return False


def documents(driver, name, prefix, wanted):
    rows = driver.find_elements(By.CSS_SELECTOR, "tr")
    found = {}
    for row in rows:
        cells = row.find_elements(By.XPATH, "./td")
        if len(cells) != 8:
            continue
        doc, unit, person, kind, reason, period, status = [c.text.strip() for c in cells[:7]]
        if unit != "新坡分隊" or person != name or kind != "加班(停休)" or status != "核准":
            continue
        if not period.startswith(prefix) or not period[8:10].isdigit() or int(period[8:10]) not in wanted:
            continue
        buttons = cells[-1].find_elements(By.CSS_SELECTOR, "input[type=image],a,button")
        if doc and len(buttons) == 1 and cells[-1].is_displayed():
            found[doc] = (period[:10], buttons[0])
    return found


def open_menu(browser, label, allowed, depth=0):
    if depth > 4 or not allowed(browser.execute_script("return location.href")):
        return False
    controls = browser.find_elements(By.CSS_SELECTOR, "a,button,[onclick],input[type=button]")
    matches = [e for e in controls if e.is_displayed() and e.is_enabled() and
               label in (e.text.strip(), e.get_attribute("title"), e.get_attribute("value"))]
    if len(matches) == 1:
        matches[0].click()
        return True
    for frame in browser.find_elements(By.CSS_SELECTOR, "frame,iframe"):
        browser.switch_to.frame(frame)
        if open_menu(browser, label, allowed, depth+1):
            return True
        browser.switch_to.parent_frame()
    return False


def personal(root, name, year, month, wanted, progress, cancelled):
    """Use the duty GUI login in a separate browser for this employee only."""
    from selenium.common.exceptions import StaleElementReferenceException
    from app_core.login_verifier import run_oa_login
    account, password = worker_login(root, name)
    prefix = f"{year+1911}-{month:02}-"
    driver = background_driver()
    try:
        if cancelled():
            return {}
        def check_session():
            if cancelled():
                raise InterruptedError

        progress("查核本人差勤")
        run_oa_login(driver, account, password, attempts=3, submit_limit=1, before_submit=check_session)
        check_session()
        wait = WebDriverWait(driver, 30, ignored_exceptions=(StaleElementReferenceException,))

        opened = set()

        def oa(url):
            return urlsplit(url).scheme == "https" and urlsplit(url).netloc == "oa.tyfd.gov.tw"

        def ready(browser):
            if cancelled():
                raise InterruptedError
            for handle in browser.window_handles:
                browser.switch_to.window(handle)
                url = browser.current_url
                if oa(url) and "oa" not in opened and not browser.find_elements(By.ID, "login_name"):
                    if open_menu(browser, "差勤系統", oa):
                        opened.add("oa")
                        return False
                if not is_flow(url):
                    continue
                opened.add("oa")
                records = find_frame(browser, "已結案文件列表",
                                     read=lambda frame: documents(frame, name, prefix, wanted))
                if records:
                    return records
                browser.switch_to.default_content()
                if "flow" not in opened and open_menu(browser, "已結案文件列表", is_flow):
                    opened.add("flow")
                    return False
            return False

        selected = wait.until(ready)
        results = defaultdict(list)
        for doc in list(selected):
            if cancelled():
                return {}
            dt, view = wait.until(ready)[doc]
            view.click()

            def loaded(browser):
                if cancelled():
                    raise InterruptedError
                browser.switch_to.default_content()
                return find_frame(browser, "用途別") and "加班(停休)申請單" in browser.find_element(By.TAG_NAME, "body").text

            WebDriverWait(driver, 20, ignored_exceptions=(StaleElementReferenceException,)).until(loaded)
            rows = table_rows(driver)
            if not is_flow(driver.current_url):
                raise ValueError("本人單來源未確認")
            evidence = approved(rows, name, dt)
            if evidence:
                results[int(dt[-2:])].extend(evidence)
            back, = driver.find_elements(By.CSS_SELECTOR, 'input[value="回列表頁"]')
            back.click()
        return dict(results)
    finally:
        driver.quit()
