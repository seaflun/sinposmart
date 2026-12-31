"""Duty queries synchronize attendance before reading the base and stop hours for team queries."""
import calendar
import csv
import ctypes
from ctypes import wintypes
import subprocess
from collections import defaultdict
from datetime import datetime, timedelta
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


BASE_ROWS_SCRIPT = r"""
    const target=arguments[0];
    const visible=r=>r && r.tagName==='TR' && r.offsetWidth && !r.querySelector('table');
    let rows=Array.from(document.querySelectorAll('tr')).filter(visible);
    const bases=new Set();
    for(const row of rows){
      for(const cell of row.cells){
        if(cell.innerText.replace(/\s/g,"")!=="基本工時")continue;
        const next=cell.nextElementSibling;
        const value=(next?.querySelector('input[type=text]')?.value||next?.innerText||"").trim();
        if(/^\d{1,3}$/.test(value))bases.add(value);
      }
    }
    if(target){
      // A personal page shows single rows for peers. Never pair by global row parity.
      const compact=e=>e?.innerText.replace(/\s/g,'');
      const mine=rows.filter(r=>compact(r.cells[2])===target);
      if(mine.length!==1)return [];
      const top=mine[0], lower=top.nextElementSibling;
      const links=top.cells[2].querySelectorAll('a._name');
      if(links.length!==1 || compact(links[0])!==target || !visible(lower)
          || lower.querySelector('a._name') || lower.cells[0]?.innerText.trim()==='新坡分隊')return [];
      rows=[top,lower];
    }else{
      rows=rows.filter(r=>r.querySelectorAll('textarea').length>=28);
    }
    return rows.map(r=>{
      const meta=Array.from(r.cells).slice(0,5).map((c,i)=>{
        if(i<3)return c.innerText.trim();
        const field=c.querySelector('input[type=text],input:not([type])');
        return (field?.offsetWidth ? field.value : c.innerText).trim();
      });
      // The two totals follow the last day and precede the row save button.
      const days=Array.from(r.querySelectorAll('textarea'));
      const last=days.at(-1)?.closest('td');
      if(meta[0]==='新坡分隊' && last){
        for(const cell of [last.nextElementSibling,last.nextElementSibling?.nextElementSibling]){
          const input=cell?.querySelector('input:not([type=button]):not([type=submit]):not([type=hidden])');
          meta.push((input?.value||cell?.innerText||'').trim());
        }
      }
      if(meta.length===7)meta.push(bases.size===1?[...bases][0]:"");
      return [meta,days.map(e=>e.value.trim())];
    });
"""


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
        if len(meta)>7 and re.fullmatch(r"[0-9]{1,3}",meta[7]) and int(meta[7])<=744:
            p.basic_hours = int(meta[7])
        p.workdays = int(meta[3]) if meta[3].isdigit() else None
        p.rest_total = int(meta[4]) if meta[4].isdigit() else None
        for key,value in zip(("overtime_hours","duty_hours"),meta[5:7]):
            if re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,2})?",value):
                setattr(p,key,float(value) if "." in value else int(value))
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


def excel_rotation(content,year,month,workbook):
    """Read literal day codes only. An uncached formula must never become a workday."""
    from io import BytesIO
    import openpyxl
    import rest_time_automation as rt

    days = calendar.monthrange(year+1911,month)[1]
    book = openpyxl.load_workbook(BytesIO(content),read_only=True,data_only=False,keep_links=False)
    try:
        sheet, = [s for s in book if "輪休" in s.title]
        # The title and dates are formulas in the duty workbook. Check their cached
        # values against the requested month, but reject formulas in leave cells.
        cached = workbook[sheet.title]
        headers = list(cached.iter_rows(max_row=5+days,values_only=True))
        dates = [r[2] for r in headers[2:] if len(r)>=3]
        rows = list(sheet.iter_rows(max_row=5+days,values_only=True))
    finally:
        book.close()
    if len(rows)!=5+days or len(dates)!=3+days or len(rows[2])<5:
        return {}
    title = re.search(r"(\d{2,3})年\s*(\d{1,2})月份",str(dates[0]))
    if not title or tuple(map(int,title.groups()))!=(year,month):
        return {}
    if any(str(v).strip()!=str(d) for d,v in enumerate(dates[3:],1)):
        return {}
    end = next((i for i,v in enumerate(headers[4]) if v=="番號"),len(headers[4]))
    names = ["".join(str(v or "").split()) for v in headers[4][4:end]]
    numbers = [str(int(v)) if str(v).isdigit() else "" for v in headers[3][4:end]]
    result = {}
    for col,(no,name) in enumerate(zip(numbers,names),4):
        if not no.isdigit() or not name or names.count(name)!=1 or numbers.count(no)!=1:
            continue
        codes = [str(row[col]).strip() if row[col] is not None else "" for row in rows[5:]]
        if all(code in rt.MONTHLY_BASE_SYMBOLS for code in codes):
            result[no,name] = {d:rt.MONTHLY_BASE_SYMBOLS[v] for d,v in enumerate(codes,1)}
    return result


def read_schedule(people, path, year, month):
    import openpyxl
    import rest_time_automation as rt
    from io import BytesIO
    if isinstance(path, bytes):
        content = path
    else:
        source = Path(path)
        before = source.stat().st_mtime_ns
        content = source.read_bytes()
        if source.stat().st_mtime_ns != before:
            raise ValueError("讀取期間勤務表已變更")
    from app_core.overtime import hourly_kind
    hourly = {d for p in people for d,(top,low) in enumerate(zip(p.top,p.lower),1) if hourly_kind(top,low)}
    wb = openpyxl.load_workbook(BytesIO(content), data_only=True, read_only=not hourly, keep_links=False)
    try:
        if rt.workbook_date_info(wb)[:2] != (year, month):
            raise ValueError("Excel 年月不符")
        roster = next(sheet for sheet in wb if "輪休" in sheet.title)
        numbers, names = list(roster.iter_rows(min_row=4, max_row=5, values_only=True))
        rotation = excel_rotation(content,year,month,wb)
        index = {}
        for p in people:
            ids = [str(int(a)) for a, n in zip(numbers, names)
                   if "".join(str(n).split()) == p.name and str(a).isdigit()]
            if len(ids) != 1 or ids[0] in index:
                p.warnings.append("Excel 輪休表姓名或番號無法唯一對應")
                continue
            index[ids[0]] = p
            p._excel_leave = rotation.get((ids[0],p.name))
            # Transient source evidence, excluded from the serialized person snapshot.
            p._rest_slots = {}
        for day in range(1, len(people[0].top)+1):
            if f"{day}號" not in wb.sheetnames:
                continue
            sheet = wb[f"{day}號"]
            col = next((i for row in sheet.iter_rows(min_row=5, max_row=7, values_only=True)
                        for i, value in enumerate(row, 1) if "休息" in str(value or "")), None)
            if not col:
                continue
            if day in hourly:
                # The printed duty area ends before the roster. Expand merged training slots.
                stop = next((c.column for c in sheet[5] if "勤務輪流順序" in str(c.value)), None)
                if stop and col < stop:
                    merged = {}
                    for area in sheet.merged_cells.ranges:
                        if 10<=area.min_row<=area.max_row<=33 and 3<=area.min_col<stop:
                            for r in range(area.min_row,area.max_row+1):
                                merged[r,area.min_col] = sheet.cell(area.min_row,area.min_col).value
                    shifts = defaultdict(set)
                    for r in range(10,34):
                        slot = rt.parse_slot(str(sheet.cell(r,2).value))
                        if not slot or slot[0]!=(r-2)%24 or slot[1]%24!=(r-1)%24:
                            break
                        for c in range(3,stop):
                            value = merged.get((r,c),sheet.cell(r,c).value)
                            if c!=col and re.fullmatch(r"[\d,，、.．;；\s]+",str(value or "")):
                                for no in rt.split_numbers(value):
                                    shifts[no].add(r-2)
                    else:
                        for no,work in shifts.items():
                            if no in index:
                                index[no].duty_slots[day] = sorted(work)
            slots = defaultdict(set)
            for row in sheet.iter_rows(min_row=10, max_row=33, max_col=max(col, 2), values_only=True):
                slot = rt.parse_slot(str(row[1]))
                if slot:
                    for no in rt.split_numbers(row[col-1]):
                        slots[no].add(slot)
            for no, spans in slots.items():
                if no in index:
                    index[no]._rest_slots[day] = sorted(rt.duty_relative_hour(start) for start,_ in spans)
                    index[no].plan[day] = sum(e.hours for e in rt.group_rest_entries(
                        {day: list(spans)}, len(people[0].top)))
        for no, p in index.items():
            p.number = no
    finally:
        wb.close()


def revision_detail(code,record):
    if len(record)<7 or record[6].strip():
        return False
    label = record[1].replace("（","(").replace("）",")")
    labels = {"連補":("連休(補休)",),"連公":("連休(公假)",),"○":("輪休",),"⊙":("月輪休","月休"),"△":("請假","請休","休假","請假(休假)","請假(請休)"),
              "連△":("連休(請休)","連休(休假)","連休(請假)","連請"),"連○":("連休","連休(輪休)","連續輪休")}
    labels.update({"補":("補休","補假"),"公":("公假",),"病":("病假",),"喪":("喪假",),"消":("消防節","消防節假"),
                   "❤":("身心調適假",),"連病":("連休(病假)",),"連喪":("連休(喪假)",),"連❤":("連休(身心調適假)",)})
    if code.startswith("休"):
        return label=="休息"
    valid_hours=("8","12") if code=="補" else ("8",)
    return label in labels.get(code,()) and record[3:5]==["08","20"] and record[5] in valid_hours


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


def stats_range(year, month, today=None):
    from datetime import timezone
    today = today or (datetime.now(timezone(timedelta(hours=8)))-timedelta(hours=8)).date()
    first = today.replace(day=1)
    end = today if (year+1911,month)==(today.year,today.month) else first-timedelta(days=1)
    if (year+1911,month)!=(end.year,end.month) or (end!=today and today.day>5):
        return None
    return f"{year:03}{month:02}01",f"{year:03}{month:02}{end.day:02}"


def sync_statistics(driver, dates, cancelled):
    """Submit once. A matching period prompt alone is not proof of success."""
    from selenium.common.exceptions import NoAlertPresentException, TimeoutException
    if cancelled():
        raise InterruptedError
    # Never click a calendar field. Locate the two visible inputs beside the sync control.
    button = driver.execute_script(r"""
        const visible=e=>e.getClientRects().length && !e.disabled && getComputedStyle(e).visibility!=='hidden';
        const buttons=Array.from(document.querySelectorAll('input[type=button],input[type=submit],button,a'))
          .filter(e=>visible(e)&&(e.innerText||e.value||'').replace(/\s/g,'')==='資料同步');
        if(buttons.length!==1 || !document.body.innerText.includes('人員停休統計表'))return null;
        const btn=buttons[0];
        for(let root=btn.parentElement;root;root=root.parentElement){
          if(!root.innerText.replace(/\s/g,'').includes('更新人員停補休時數'))continue;
          const fields=Array.from(root.querySelectorAll('input')).filter(e=>visible(e)&&['text','tel','number'].includes(e.type));
          if(fields.length!==2)return null;
          for(let i=0;i<2;i++){
            const el=fields[i];
            el.value=arguments[i];
            el.dispatchEvent(new Event('input',{bubbles:true}));
            el.dispatchEvent(new Event('change',{bubbles:true}));
          }
          return fields.every((el,i)=>el.isConnected&&el.value===arguments[i])?btn:null;
        }
        return null;
    """,*dates)
    if not button:
        return "unavailable"
    if cancelled():
        raise InterruptedError
    def display(d):
        return d[:3]+"/"+d[3:5]+"/"+d[5:]
    period = "同步期間:"+display(dates[0])+"~"+display(dates[1])
    def reply(browser):
        try:
            return browser.switch_to.alert
        except NoAlertPresentException:
            return False
    success = r"return /(^|\n)\s*(資料)?同步(成功|完成)[!！。]?\s*($|\n)/.test(document.body.innerText)"
    already_shown = driver.execute_script(success)
    accepted = False
    try:
        button.click()
        alert = WebDriverWait(driver,8,0.2).until(reply)
        message = re.sub(r"\s+","",alert.text).replace("：",":").replace("～","~")
        if message!=period or cancelled():
            alert.dismiss()
            if cancelled():
                raise InterruptedError
            return "mismatch"
        alert.accept()
        accepted = True
        def finished(browser):
            result = reply(browser)
            if result:
                text = result.text.strip()
                if re.fullmatch(r"(?:資料)?同步(?:完成|成功)[!！。]?",text):
                    result.accept()
                    return "confirmed"
                result.dismiss()
                return "unknown"
            return "confirmed" if not already_shown and browser.execute_script(success) else False
        return WebDriverWait(driver,5,0.25).until(finished)
    except TimeoutException:
        return "submitted" if accepted else "unknown"


def query_statistics(driver, people, year, month, *, only_selected=False, sync=None, cancelled=None):
    from duty_rehearsal import open_ap
    open_ap(driver, "wap119.RPS105102")
    wait = WebDriverWait(driver, 20)
    wait.until(lambda b: "人員停休統計表" in b.find_element(By.TAG_NAME, "body").text)
    if sync is not None and not only_selected:
        dates = stats_range(year,month)
        if not dates:
            sync["state"] = "outside"
        elif urlsplit(driver.current_url).scheme=="https" and urlsplit(driver.current_url).hostname=="dutymgt.tyfd.gov.tw":
            sync.update(start=dates[0],end=dates[1],state="unknown")
            try:
                sync["state"] = sync_statistics(driver,dates,cancelled)
            except InterruptedError:
                raise
            except Exception:
                # Never repeat a sync after an ambiguous response.
                sync["state"] = "unknown"
            if cancelled():
                raise InterruptedError
            # A fresh GET avoids resubmitting a POST or reading a stale table.
            open_ap(driver,"wap119.RPS105102")
            wait.until(lambda b: "人員停休統計表" in b.find_element(By.TAG_NAME,"body").text)
    if cancelled and cancelled():
        raise InterruptedError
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
    if only_selected:
        names = {p.name for p in people}
        data = [r for r in data if len(r)==6 and "".join(r[3].split()) in names]
    attach_stats(people, data, year, month)
    if not only_selected and sync is not None and sync.get("state")=="submitted":
        sync["state"] = "reread"


def rest_edit_button(row):
    if row.delete_button is None:
        return None
    buttons = row.delete_button.find_elements("xpath",
        "./ancestor::tr[1]//*[self::input or self::button][@value='修改' or normalize-space(.)='修改']")
    return buttons[0] if len(buttons)==1 and buttons[0].is_enabled() else None


def rest_form_values(driver):
    return driver.execute_script("""
        const ids = ['_selOFFTYPE','_selLEAVETYPE','_selTASKDATE','_selDATES','_selTASKHOURS',
                     '_selDATEE','_selTASKHOURE','_txtSumHour','_txtNoqkMemo','_btnUpdate'];
        return ids.map(id => {
            const e = document.getElementById(id);
            if (!e || e.disabled || !e.offsetWidth) return null;
            return (e.selectedOptions?.[0]?.text ?? e.value).trim();
        });
    """)


def rest_form_check(values, entry):
    """Compare explicit form fields. Only an end at 24:00 may roll to the next date."""
    if not isinstance(values,list) or len(values)!=10 or None in values:
        return "disabled", []
    if values[:2]!=["小時假","休息"]:
        return "controls", []
    if values[8]!="" or values[9]!="確定":
        return ("reason" if values[8] else "buttonText"), []
    day = r"([0-9]{1,2})(?:日|號)?"
    hour = r"([0-9]{1,2})(?::00|時|點)?"
    fields = []
    for pattern,text in zip((day,day,hour,day,hour,r"([0-9]{1,2})"),values[2:8]):
        match = re.fullmatch(pattern,text)
        if not match or int(match[1])>31:
            return "format", []
        fields.append(int(match[1]))
    d,start,h,end,k,total = fields
    if (d,start,h)!=(entry.duty_day,entry.start_day,entry.start_hour):
        return "originalMismatch", fields
    if total!=entry.hours:
        return "hours", fields
    midnight = entry.end_hour==0 and entry.end_day!=entry.duty_day
    if midnight and (end,k)==(entry.duty_day,24):
        return "midnight24", fields
    if (end,k)!=(entry.end_day,entry.end_hour):
        return ("sameDay00" if midnight and (end,k)==(d,0) else "time"), fields
    return ("midnight00" if midnight else "match"), fields


REST_FORM_MATCH = {"match","midnight00","midnight24"}


def inspect_rest_row(driver, rows, day):
    """Inspect the original fields in a disconnected popup. No target values or save path."""
    result = dict(day=day,code="rowMismatch")
    matches = [r for r in rows if r.entry.duty_day==day]
    if len(matches)!=1 or not matches[0].calendar_matches or matches[0].entry.hours!=matches[0].recorded_hours:
        return result
    row = matches[0]
    fresh = [r for r in table_rows(driver) if len(r)>=7 and r[2].isdigit() and int(r[2])==day]
    if len(fresh)!=1 or fresh[0][1]!="休息" or fresh[0][6].strip():
        return dict(day=day,code="reason")
    button = rest_edit_button(row)
    if button is None:
        return dict(day=day,code="noDelete" if row.delete_button is None else "noEdit")
    driver.execute_cdp_cmd("Network.enable",{})
    driver.execute_cdp_cmd("Network.setBlockedURLs",{"urls":["*"]})
    driver.execute_cdp_cmd("Network.emulateNetworkConditions",
                           dict(offline=True,latency=0,downloadThroughput=0,uploadThroughput=0))
    if driver.execute_script("""
        if (navigator.onLine !== false) return false;
        window.addEventListener('submit', e => e.preventDefault(), true);
        HTMLFormElement.prototype.submit = function(){};
        HTMLFormElement.prototype.requestSubmit = function(){};
        return true;
    """) is not True:
        return dict(day=day,code="networkBlocked")
    button.click()
    def loaded(browser):
        values = rest_form_values(browser)
        return values if values and values[-1] is not None else False
    import rest_time_automation as rt
    try:
        result["code"],fields = rest_form_check(WebDriverWait(driver,4).until(loaded),row.entry)
    except rt.TimeoutException:
        return dict(day=day,code="formTimeout")
    if fields:
        result["fields"] = fields
    return result


def inspect_rest_forms(person, credentials, year, month, days, cancelled):
    import rest_time_automation as rt
    from duty_rehearsal import login, query_authenticated_person_name
    driver = background_driver()
    try:
        if cancelled():
            raise InterruptedError
        login(driver,*credentials)
        actual = rt.current_login_name(driver) or query_authenticated_person_name(driver,credentials[0])
        if not actual or "".join(actual.split())!=person.name:
            raise ValueError("identity")
        rt.open_duty_base_table(driver)
        if rt.extract_base_month_from_text(rt.current_page_text(driver))!=(year,month):
            rt.select_base_month(driver,year,month,acknowledge_alerts=True)
        if rt.extract_base_month_from_text(rt.current_page_text(driver))!=(year,month):
            raise ValueError("invalid")
        main = driver.current_window_handle
        inspected = []
        for day in days:
            if cancelled():
                raise InterruptedError
            link = rt.find_person_link(driver,"",target_name=person.name,strict_target_name=True)
            rt.open_person_popup(driver,link)
            try:
                header = re.sub(r"\s+","",driver.find_element(By.TAG_NAME,"body").text)
                if not re.search(r"姓名[:：]?"+re.escape(person.name)+rf"月份[:：]?{year}{month:02}(?!\d)",header):
                    raise ValueError("identity")
                rows = rt.wait_for_rest_popup(driver,year,month)
                inspected.append(inspect_rest_row(driver,rows,day))
            finally:
                if driver.current_window_handle!=main:
                    driver.close()
                driver.switch_to.window(main)
        return dict(inspection=inspected)
    finally:
        driver.quit()


def rest_check(driver, year, month, person=None):
    """Read the desk parser's input. Never send free text, identifiers or controls."""
    import rest_time_automation as rt
    from app_core.overtime import rest_time_fields

    class Inspect:
        def execute_script(self, script):
            rows = driver.execute_script(script)
            # An older desk can still be waiting for its handoff update.
            for row in rows or []:
                row["fields"] = rest_time_fields(row["fields"])
            return rows

    try:
        rows = rt.read_rest_popup(Inspect(),year,month)
    except (KeyError,TypeError,RuntimeError):
        return "休息明細格式待核"
    if rows is None:
        return "休息明細缺少編輯欄位"
    if person is not None:
        from app_core.overtime import rotation_rest_error
        from app_core.team_monthly import candidate, protected_rows
        for day,cell in enumerate(person.top,1):
            if not rotation_rest_error(cell):
                continue
            pair = (person.role,person.top,person.lower)
            match = candidate(person.number,person.name,pair,day,rows,protected_rows(driver,day))
            if not match:
                return f"{day} 日輪休明細或刪除按鈕待核"
    if any(r.recorded_hours==0 and r.delete_button is None for r in rows):
        return "休0 缺少唯一刪除按鈕"
    return ""


class BaseReadError(ValueError):
    """Only bounded structural counts and fixed stage codes may leave the desktop."""


ATTENDANCE_STATE = r"""
    const [year,month,days,checkValues]=arguments;
    const text=document.body?.innerText||'';
    const period=text.match(/(?:目前)?編輯月份為[:：]?\s*(\d{2,3})年\s*(\d{1,2})月/);
    if(document.readyState!=='complete'||!period||!text.includes('勤務基準表'))return null;
    if(+period[1]!==year||+period[2]!==month)return false;
    for(const [name,want] of [['_selYEAR',year],['_selMONTH',month]]){
      const control=document.querySelector('select[name="'+name+'"]');
      if(control && +control.value!==want && +control.selectedOptions[0]?.text!==want)return false;
    }
    const buttons=document.querySelectorAll('#_btnSyncNoqk');
    const button=buttons[0];
    if(/只有主管權限能做此動作/.test(text))return "permission";
    if(/同步.{0,12}(?:失敗|異常|錯誤|未完成)|無法同步|權限不足/.test(text))return false;
    if(buttons.length!==1||!button.matches('input[type=button][name="_btnSyncNoqk"]')||
       !button.offsetWidth||getComputedStyle(button).visibility!=='visible')return null;
    if(button.disabled||/差勤(?:資料)?同步中/.test(text)||/同步中/.test(button.value))return "busy";
    if(button.value.trim()!=='差勤同步'||document.querySelector('[aria-busy=true]')||
       window.jQuery?.active>0||/同步中|資料處理中/.test(text))return null;
    const daily=r=>r?.offsetWidth&&!r.querySelector('table')&&r.querySelectorAll('textarea').length===days;
    const rows=Array.from(document.querySelectorAll('tr')).filter(daily);
    const top=rows.find(r=>r.cells[0]?.innerText.trim()==='新坡分隊' && daily(r.nextElementSibling) &&
                           r.nextElementSibling.cells[0]?.innerText.trim()!=='新坡分隊');
    if(!top)return null;
    const done=/(^|\n)\s*(?:差勤(?:資料)?)?同步(?:成功|完成)[!！。]?\s*($|\n)/.test(text);
    // The same nodes can still be receiving new values after the sync control is enabled.
    const values=checkValues?rows.map(r=>Array.from(r.querySelectorAll('textarea'),e=>e.value)):null;
    return [button,[top,top.nextElementSibling],rows.length,done,values];
"""


def sync_attendance(driver, year, month, cancelled):
    """One click per query or correction. A pre-existing table or notice is not completion."""
    from selenium.common.exceptions import NoAlertPresentException, StaleElementReferenceException, WebDriverException
    days = calendar.monthrange(year+1911,month)[1]
    def check():
        if cancelled():
            raise InterruptedError

    confirmed = accepted = busy = False
    previous = None
    def ready(browser):
        nonlocal confirmed,accepted,busy,previous
        check()
        try:
            alert = browser.switch_to.alert
        except NoAlertPresentException:
            pass
        else:
            previous = None
            message = re.sub(r"\s+","",alert.text)
            if not accepted and not confirmed and re.fullmatch(
                    r"(?:是否|確定|是否確定)(?:要|執行)?(?:同步差勤(?:資料)?|差勤同步)[?？]?",message):
                accepted = True
            elif re.fullmatch(r"(?:差勤(?:資料)?)?同步(?:成功|完成)[!！。]?",message):
                confirmed = True
            else:
                alert.dismiss()
                if "只有主管權限能做此動作" in message or "權限不足" in message:
                    raise BaseReadError("permission")
                raise BaseReadError("sync")
            check()
            alert.accept()
            return False
        try:
            current = browser.execute_script(ATTENDANCE_STATE,year,month,days,previous is not None)
        except StaleElementReferenceException:
            current = None
        if current=="permission":
            raise BaseReadError("permission")
        if current is False:
            raise BaseReadError("sync")
        if current=="busy":
            busy = True
            previous = None
            return False
        if not current or current[2]!=before[2]:
            previous = None
            return False
        refreshed = all(old!=new for old,new in zip(before[1],current[1]))
        if not (confirmed or busy or refreshed or (current[3] and not before[3])):
            previous = None
            return False
        stable = current == previous
        previous = current
        return stable

    check()
    try:
        before = driver.execute_script(ATTENDANCE_STATE,year,month,days)
        if before=="permission":
            raise BaseReadError("permission")
        if not before or before=="busy":
            raise BaseReadError("sync")
        check()
        before[0].click()
        WebDriverWait(driver,60,0.4).until(ready)
        check()
    except WebDriverException:
        raise BaseReadError("sync") from None


def base_failure(driver, selected, stage):
    if not selected or len(selected)!=1:
        return BaseReadError(stage)
    try:
        shape = driver.execute_script(r"""
            const all=Array.from(document.querySelectorAll("tr")).filter(r=>r.offsetWidth && !r.querySelector("table"));
            const rows=all.filter(r=>r.querySelectorAll("textarea").length>=28);
            const name=arguments[0];
            const targets=all.filter(r=>r.cells[2]?.innerText.replace(/\s/g,"")===name);
            const row=targets[0], next=row?.nextElementSibling;
            return [rows.length,targets.length,document.querySelectorAll("a._name").length,
                    row?.querySelectorAll("textarea").length||0,next?.querySelectorAll("textarea").length||0,
                    row?.cells.length||0];
        """, next(iter(selected)))
        if isinstance(shape,list) and len(shape)==6 and all(type(n)==int and 0<=n<=999 for n in shape):
            stage += "_"+"_".join(map(str, shape))
    except Exception:
        pass
    return BaseReadError(stage)


def preview_leave(driver, year, month, first, check):
    """Read only relevant leave windows. Never send free-text reasons to the preview."""
    import rest_time_automation as rt
    result = {}
    for _,name,top in first:
        days = {d for d,value in enumerate(top,1) if value.strip() and
                (d==1 or ("休" in top[d-2] and not re.search("[○⊙消]",top[d-2]))) and
                not re.fullmatch(r"(?:休\d+|停\d+|連?[○⊙消]|月補|消防節假?|\s)+",value)}
        if not days:
            result[name] = []
            continue
        check()
        main = driver.current_window_handle
        try:
            link = rt.find_person_link(driver,"",target_name=name,strict_target_name=True)
            rt.open_person_popup(driver,link)
            header = re.sub(r"\s+","",driver.find_element(By.TAG_NAME,"body").text)
            if not re.search(r"姓名[:：]?"+re.escape(name)+rf"月份[:：]?{year}{month:02}(?!\d)",header):
                continue
            windows,seen = [],set()
            records=list(table_rows(driver))
            for d in tuple(days):
                if d==1 or re.fullmatch(r"(?:休\d+)+","".join(top[d-2].split())):
                    continue
                prior=[r for r in records if len(r)>=7 and r[2].isdigit() and int(r[2])==d-1]
                if not prior:
                    days.remove(d)
                    continue
                if any(re.fullmatch(r"0?8(?::00)?|0?7:59",r[4]) and r[1] not in ("休息","停休")
                       for r in prior):
                    days.remove(d)
            for row in records:
                if len(row)<7 or not row[2].isdigit() or int(row[2]) not in days:
                    continue
                _,kind,day,start,end = row[:5]
                if not kind or kind in ("休息","停休") or "輪休" in kind or "消防節" in kind or "月補" in kind:
                    continue
                if not re.fullmatch(r"(?:[01]?\d|2[0-3])(?::[0-5]\d)?",start):
                    continue
                day = int(day)
                if not re.fullmatch(r"0?8(?::00)?",start):
                    seen.add(day)
                    continue
                if not re.fullmatch(r"(?:[01]?\d|2[0-3])(?::[0-5]\d)?|24(?::00)?",end):
                    continue
                seen.add(day)
                hour,_,minute = end.partition(":")
                windows.append([day,kind,hour.zfill(2)+(":"+minute if minute and minute!="00" else "")])
            result[name] = windows + [[day] for day in sorted(days-seen)]
        except InterruptedError:
            raise
        except Exception:
            continue  # Missing evidence leaves this member unchecked, never a false all-clear.
        finally:
            if driver.current_window_handle != main:
                rt.close_current_popup(driver,main)
    return result


def collect(year, month, credentials, path, progress, cancelled, selected=None, *, include_stats=False,
            sync=None, base_only=False, sync_leader=None, leave_at_eight=None, read_only=False):
    import rest_time_automation as rt
    from duty_rehearsal import login

    def sign_in(browser, account, expected):
        if cancelled():
            raise InterruptedError
        progress("登入勤務系統")
        try:
            login(browser, *account)
        except InterruptedError:
            raise
        except Exception as exc:
            from duty_rehearsal import DutyCredentialsRejectedError
            raise LoginFailure("duty_credentials" if isinstance(exc,DutyCredentialsRejectedError) else "duty_login") from None
        if expected is not None:
            from duty_rehearsal import query_authenticated_person_name
            actual = rt.current_login_name(browser) or query_authenticated_person_name(browser,account[0])
            if not actual or {"".join(actual.split())}!=expected:
                raise ValueError("identity")

    def open_month(browser, synchronize):
        if cancelled():
            raise InterruptedError
        progress("讀取勤務基準表")
        stage = "open"
        try:
            rt.open_duty_base_table(browser)
            stage = "month"
            if rt.extract_base_month_from_text(rt.current_page_text(browser)) != (year, month):
                rt.select_base_month(browser, year, month, acknowledge_alerts=True)
            if rt.extract_base_month_from_text(rt.current_page_text(browser)) != (year, month):
                raise BaseReadError("month")
        except (InterruptedError, BaseReadError):
            raise
        except Exception:
            raise BaseReadError(stage) from None
        if synchronize:
            progress("同步基準表差勤")
            sync_attendance(browser, year, month, cancelled)

    separate = False
    if include_stats:
        if not sync_leader:
            raise BaseReadError("permission")
        leader, account = sync_leader
        same_account = account[0].casefold()==credentials[0].casefold()
        if not selected or len(selected)!=1 or same_account!=(leader in selected):
            raise ValueError("identity")
        separate = not same_account
    progress("啟動背景瀏覽器")
    driver = background_driver()
    try:
        if cancelled():
            return []
        sign_in(driver,credentials,selected if include_stats else None)
        if cancelled():
            return []
        if separate:
            # Never read personal details in the officer's session or sync as a member.
            officer = background_driver()
            try:
                sign_in(officer,account,{leader})
                open_month(officer,True)
            finally:
                officer.quit()
        open_month(driver,not separate and not read_only)
        if cancelled():
            return []
        try:
            notice = ""
            days = calendar.monthrange(year+1911, month)[1]
            stage = "table"
            target = next(iter(selected)) if include_stats else None
            rows = driver.execute_script(BASE_ROWS_SCRIPT,target)
            stage = "pairs"
            people = parse_base(rows, days)
            if base_only:
                if leave_at_eight is not None:
                    def check():
                        if cancelled():
                            raise InterruptedError
                    first = [(None,p.name,p.top) for p in people]
                    leave_at_eight.update(preview_leave(driver,year,month,first,check))
                return people
            if selected is not None:
                people = [p for p in people if p.name in selected]
                if len(people)!=len(selected):
                    stage = "target"
                    raise ValueError("invalid")
        except (InterruptedError, BaseReadError):
            raise
        except Exception as exc:
            if not include_stats:
                raise
            stage = {"基準表單位或日期不符":"columns","基準表姓名欄異常":"name",
                     "同名人員需人工比對":"duplicate"}.get(str(exc),stage)
            if type(exc).__name__=="UnexpectedAlertPresentException":
                stage = "alert"
            raise base_failure(driver,selected,stage) from None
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
                    p.duty_slots.clear()
                    p.warnings.append("Excel 年月、名冊或班表不符，未採用原排時數")
        else:
            for p in people:
                p.warnings.append("找不到當月 Excel 勤務表，請確認固定目錄與讀取權限")
        main = driver.current_window_handle
        links = ["".join(e.text.split()) for e in driver.find_elements(By.CSS_SELECTOR, "a._name")]
        for index,p in enumerate(people):
            if cancelled():
                return []
            progress(("members",index,len(people),str(p.number or "")))
            if links.count(p.name) != 1:
                if include_stats:
                    raise base_failure(driver,selected,"link")
                if re.search("[公●□路停]", "".join(p.top + p.lower)):
                    p.warnings.append("個人連結重複" if p.name in links else "此帳號未顯示個人明細連結")
                continue
            try:
                link = rt.find_person_link(driver, "", target_name=p.name, strict_target_name=True)
                rt.open_person_popup(driver, link)
                text = re.sub(r"\s+", "", driver.find_element(By.TAG_NAME, "body").text)
                if (not re.search(r"姓名[:：]?" + re.escape(p.name) + r"月份", text)
                        or f"{year}{month:02}" not in text):
                    raise ValueError("個人月份不符")
                if p.role=="分隊長":
                    # Keep the duty identifier out of dataclass snapshots and the wire format.
                    p._duty_staff_no = link.staff_no
                if include_stats:
                    notice = rest_check(driver,year,month,p)
                for row in table_rows(driver):
                    if len(row) < 7 or not row[2].isdigit() or not row[1] or not 1 <= int(row[2]) <= days:
                        continue
                    _, kind, day, start, end, h, reason = row[:7]
                    if kind == "停休" and len(row) > 7 and row[7] not in ("通過", "核准"):
                        p.warnings.append(f"{day}日停休審核狀態待核")
                        continue
                    p.details.setdefault(int(day), []).append((kind, start+"–"+end, h, reason))
            except Exception:
                if include_stats:
                    raise BaseReadError("popup") from None
                p.warnings.append("個人明細未完整讀取")
            finally:
                if driver.current_window_handle != main:
                    driver.close()
                driver.switch_to.window(main)
        if cancelled():
            return []
        if selected is not None:
            if include_stats and any(p.warnings or not p.details for p in people):
                raise BaseReadError("warning" if any(p.warnings for p in people) else "empty")
            if any(p.warnings or not p.details for p in people):
                raise ValueError("unavailable")
            if not include_stats:
                return people
            if notice:
                people[0].warnings.append(notice)
        progress("比對人員停休統計表")
        try:
            query_statistics(driver, people, year, month, only_selected=include_stats,
                             sync=sync if selected is None else None,cancelled=cancelled)
        except InterruptedError:
            raise
        except Exception as exc:
            known = {"查無統計列", "未確認統計欄位", "統計年月選單不明", "統計人員無法對應", "統計範圍錯誤"}
            reason = str(exc) if str(exc) in known else "請核對本人單"
            for p in people:
                p.warnings.append("統計查詢未確認，" + reason)
    finally:
        driver.quit()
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


def combined_rows(body, rows, name, doc, period):
    compact = "".join(body.split())
    if ("綜合請假單" not in compact or "單位新坡分隊" not in compact
            or "申請人"+name+"預定請假期間" not in compact):
        return []
    bounds = re.findall(r"\d{4}-\d\d-\d\d\s+\d\d:\d\d", period)
    if len(bounds)!=2:
        return []
    start, end = bounds
    result = []
    for row in rows:
        if len(row)!=3 or "開始時間" not in row[0]:
            continue
        match = re.fullmatch(r"開始時間\s*(\d{4}-\d\d-\d\d \d\d:\d\d)\s*結束時間\s*"
                             r"(\d{4}-\d\d-\d\d \d\d:\d\d)\s*共計\s*(\d+)\s*時",row[0].strip())
        if not match:
            return []
        x,y,hours = match.groups()
        if x!=start or y<=x or y>end or not row[2].strip():
            return []
        try:
            if datetime.fromisoformat(y)-datetime.fromisoformat(x)!=timedelta(hours=int(hours)):
                return []
        except (ValueError, OverflowError):
            return []
        result.append([doc,"新坡分隊",name,row[2],"",x+" ~ "+y,"核准",""])
        start = y
    return result if start==end else []


def documents(driver, name, prefix, wanted, form="加班(停休)", *, covered=None):
    rows = driver.find_elements(By.CSS_SELECTOR, "tr")
    found = {}
    for row in rows:
        cells = row.find_elements(By.XPATH, "./td")
        if len(cells) != 8 and not (form=="綜合假單" and len(cells)==7):
            continue
        doc, unit, person, kind = [c.text.strip() for c in cells[:4]]
        period, status = [c.text.strip() for c in cells[-3:-1]]
        if unit != "新坡分隊" or person != name or kind != form or status != "核准":
            continue
        if not period.startswith(prefix) or not period[8:10].isdigit() or int(period[8:10]) not in wanted:
            continue
        if covered and form=="加班(停休)":
            times = re.findall(r"(?<!\d)([01]\d|2[0-3]):(\d\d)(?!\d)",period)
            if (len(times)==2 and all(m=="00" for _,m in times)
                    and tuple(int(h) for h,_ in times) in covered.get(int(period[8:10]),())):
                continue
        buttons = cells[-1].find_elements(By.CSS_SELECTOR, "input[type=image],a,button")
        if doc and len(buttons) == 1 and cells[-1].is_displayed():
            found[doc] = (period if form=="綜合假單" else period[:10], buttons[0])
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


def sent_range(year, month):
    first = datetime(year+1911, month, 1)
    prior = (first - timedelta(days=1)).replace(day=1)
    return prior.date().isoformat(), first.replace(day=calendar.monthrange(first.year, month)[1]).date().isoformat()


def header_matches(text, name):
    return bool(name and re.search(r"新坡分隊\s*" + re.escape(name) + r"\s*\d{4}-\d\d-\d\d\b", text))


class PortalError(RuntimeError):
    pass


LOGIN_ERRORS = {"oa_credentials":"入口網明確拒絕帳號或密碼","oa_captcha":"入口網驗證碼未通過或未完成辨識",
    "oa_password":"入口網密碼到期或須更新","oa_locked":"入口網帳號鎖定或停用",
    "oa_timeout":"入口網頁面載入或登入確認逾時","oa_unknown":"入口網登入未完成，未確認是帳密錯誤",
    "oa_mfa":"本人尚未授權或本機無法使用個人驗證，請本人到值班台「帳號」確認",
    "oa_profile":"已儲存驗證，目前 Windows 帳號無法解鎖，本次未更新本人差勤",
    "oa_saved":"無法讀取唯一的本人入口網帳號","duty_credentials":"勤務系統明確拒絕帳號或密碼",
    "duty_login":"勤務登入未完成，未確認是帳密錯誤"}


class LoginFailure(PortalError):
    def __init__(self, code):
        super().__init__(LOGIN_ERRORS[code])
        self.code = code


def login_failure(exc):
    reason = getattr(exc, "reason_code", "")
    code = {"oa_credentials_rejected":"oa_credentials","oa_account_locked":"oa_locked",
            "oa_password_change_required":"oa_password","oa_password_expired":"oa_password",
            "oa_login_page_failed":"oa_timeout","oa_login_form_timeout":"oa_timeout",
            "oa_login_verification_timeout":"oa_timeout"}.get(reason, "oa_unknown")
    if str(reason).startswith("oa_captcha_") or reason=="oa_ocr_unavailable":
        code = "oa_captcha"
    return LoginFailure(code)


def _duty_parts(a,b):
    anchor = (a-timedelta(hours=8)).replace(hour=8,minute=0)
    while anchor < b:
        following = anchor + timedelta(days=1)
        yield anchor,max(a,anchor),min(b,following)
        anchor = following


def _leave_minutes(start,end):
    # The portal may record the last minute of the duty day inclusively.
    return int((end-start).total_seconds()/60) + int(end.hour==7 and end.minute==59)


def _daily_parts(a,b,year,month,wanted,*,fire_start=False):
    # Only split a multi-date range if every day independently agrees with the
    # approved clock pair. A full-day label or missing day cannot prove recurrence.
    if a.date()==b.date() or a.time()>=b.time():
        return []
    if fire_start:
        # Some forms label the first pre-08:00 segment with its duty date.
        # Only accept this interpretation if all labels on every day match.
        if (a.hour>=8 or b.hour<=8 or a.day<=1 or a.day-1 in wanted
                or (a.year,a.month)!=(year+1911,month)):
            return []
        a += timedelta(days=1)
    parts = []
    expected = defaultdict(list)
    for offset in range((b.date()-a.date()).days+1):
        start = a+timedelta(days=offset)
        end = start.replace(hour=b.hour,minute=b.minute)
        for anchor,x,y in _duty_parts(start,end):
            if (anchor.year,anchor.month)!=(year+1911,month):
                return []
            expected[anchor.day].append(_leave_minutes(x,y))
            parts.append((anchor,x,y))
    for day,minutes in expected.items():
        labels = re.findall(r"公假?(\d*)",wanted.get(day,""))
        if not all(labels) or sorted(60*int(h) for h in labels)!=sorted(minutes):
            return []
    return parts


def public_periods(rows, name, year, month, wanted, warnings=None, reasons=None):
    """Only match the employee's approved leave, never derive times from the duty plan."""
    groups = defaultdict(dict)
    hourly = defaultdict(dict)
    titles = defaultdict(set)
    for row in rows:
        if len(row)==7:
            row = [*row[:4],"",*row[4:]]
        if len(row) != 8:
            continue
        doc, unit, person, kind, reason, period, status, _ = (v.strip() for v in row)
        kind = "".join(kind.split()).replace("（","(").replace("）",")").replace("／","/")
        if (not doc or unit != "新坡分隊" or person != name or status != "核准"
                or kind not in ("超勤補休","加班(停休)補休","休假/慰勞假","公假","輪休公假","請假(公假)","請假（公假）","補休","補休假","請休","休假",
                                "請假(補休)","請假(休假)","請假(補休假)","請假(請休)","請假（補休）","請假（休假）")):
            continue
        parts = re.fullmatch(r"(\d{4}[-/]\d\d[-/]\d\d)\s+(\d\d:\d\d)\s*[~～至–-]\s*"
                             r"(?:(\d{4}[-/]\d\d[-/]\d\d)\s+)?(\d\d:\d\d)",period)
        if not parts:
            continue
        date, start, until, end = parts.groups()
        def stamp(day, clock):
            return datetime.strptime(day.replace("/","-")+" "+clock,"%Y-%m-%d %H:%M")
        try:
            a,b = stamp(date,start),stamp(until or date,end)
        except ValueError:
            continue
        if not a < b <= a+timedelta(days=62):
            continue
        if "公假" not in kind:
            symbol = "補" if "補" in kind else "△"
            for anchor,x,y in _duty_parts(a,b):
                if (anchor.year,anchor.month)==(year+1911,month) and wanted.get(anchor.day,"").startswith(symbol):
                    hourly[anchor.day][doc,x,y] = (x,y)
            continue
        daily = _daily_parts(a,b,year,month,wanted)
        shifted = not daily and _daily_parts(a,b,year,month,wanted,fire_start=True)
        if shifted:
            daily = shifted
        for anchor,x,y in daily or _duty_parts(a,b):
            if (anchor.year,anchor.month)==(year+1911,month) and anchor.day in wanted:
                groups[anchor.day][doc,x,y] = (x,y)
                titles[anchor.day].add(reason)
        if warnings is not None and (a.year,a.month)==(year+1911,month):
            label = f"公假核准區間 {a:%m/%d %H:%M}～{b:%m/%d %H:%M}"
            if shifted:
                label += "（起日按消防日，依差勤每日時數核對分段）"
            elif daily:
                label += "（依差勤每日時數核對分段）"
            if label not in warnings:
                warnings.append(label)
    result = {}
    for day, records in hourly.items():
        spans = sorted(records.values())
        if any(b>c for (_,b),(c,_) in zip(spans,spans[1:])):
            continue
        def display(dt):
            return dt.strftime("%H:%M" if dt.minute else "%H")
        result[day] = [display(x)+"-"+display(y) for x,y in spans]
    for day, records in groups.items():
        spans = sorted(records.values())
        if any(b > c for (_,b),(c,_) in zip(spans,spans[1:])):
            continue
        labels = re.findall(r"公假?(\d*)",wanted[day])
        if not labels or len(labels) not in (1,len(spans)):
            continue
        minutes = [_leave_minutes(a,b) for a,b in spans]
        if len(labels)==1:
            minutes = [sum(minutes)]
        if len(labels)>1 and all(labels):
            remaining = list(spans)
            spans = []
            for h in labels:
                match = next((pair for pair in remaining if _leave_minutes(*pair)==60*int(h)), None)
                if not match:
                    break
                remaining.remove(match)
                spans.append(match)
            if remaining:
                continue
        elif any(h and int(h)*60!=duration for h,duration in zip(labels,minutes)):
            continue
        def clock(dt):
            return dt.strftime("%H:%M" if dt.minute else "%H")
        if reasons is not None and len(titles[day])==1:
            title = next(iter(titles[day]))
            if title and len(title)<=240:
                reasons[day] = title
        result[day] = [("翌日 " if a.day!=day else "")+clock(a)+"-"+("翌日 " if b.date()!=a.date() else "")+clock(b) for a,b in spans]
    if warnings is not None:
        for day, code in wanted.items():
            if code not in ("補","△") or day in result:
                continue
            date = f"{year+1911}-{month:02}-{day:02}"
            matching = [r for r in rows if len(r) in (7,8) and r[1:3]==["新坡分隊",name]
                        and r[-2]=="核准" and date in r[-3]]
            reason = "未見當日核准紀錄"
            if hourly.get(day):
                reason = "時段重疊"
            elif any(r[3]=="綜合假單" for r in matching):
                reason = "綜合假單明細待核"
            elif matching:
                reason = "假別或時段格式待核"
            warnings.append(f"小時假未見相符核准時段：{day}日（{reason}）")
    return result


def wait_for_attendance(driver, check, timeout=30):
    from selenium.common.exceptions import NoSuchWindowException, StaleElementReferenceException
    opened = False

    def dashboard(_):
        nonlocal opened
        check()
        handles = driver.window_handles
        for handle in handles:
            driver.switch_to.window(handle)
            url = driver.current_url
            if not is_flow(url):
                continue
            # The SSO redirect also lives under /EIP/. Wait for the actual frame set.
            opened = True
            if (not urlsplit(url).path.lower().startswith("/eip/login/")
                    and len(driver.find_elements(By.CSS_SELECTOR, "frame[name=ap_frame]")) == 1
                    and len(driver.find_elements(By.CSS_SELECTOR, "frame[name=subap_frame]")) == 1):
                return True
        if opened:
            return False
        for handle in handles:
            driver.switch_to.window(handle)
            url = urlsplit(driver.current_url)
            if url.scheme != "https" or url.netloc != "oa.tyfd.gov.tw":
                continue
            if driver.find_elements(By.ID, "login_name"):
                continue
            if url.path == "/company/tyfd_dashboard/tyfd_dashboard.php":
                tiles = [tile for tile in driver.find_elements(By.CSS_SELECTOR, "div.megaMenuItemA[onclick]")
                         if tile.is_displayed() and tile.is_enabled() and
                         any(p.text.strip() == "差勤管理作業" for p in tile.find_elements(By.CSS_SELECTOR, ".icon_menu p"))]
                if len(tiles) == 1:
                    check()
                    tiles[0].click()
                    opened = True
                    return False
            elif url.path in ("", "/", "/index.php"):
                check()
                if open_menu(driver, "差勤管理作業", lambda u: urlsplit(u).scheme == "https"
                             and urlsplit(u).netloc == "oa.tyfd.gov.tw"):
                    opened = True
                    return False
        return False

    WebDriverWait(driver, timeout, ignored_exceptions=(NoSuchWindowException, StaleElementReferenceException)).until(dashboard)


def supplemental_stops(rows, name, year, month, wanted, periods):
    # 補登核准的列表僅顯示「補登」，明細沒有用途別。只保留本人時段供核對。
    for row in rows:
        if len(row) != 8:
            continue
        doc, unit, person, kind, _, period, status, _ = row
        if (not doc or unit != "新坡分隊" or person != name or kind != "加班(停休)"
                or status not in ("補登", "補登核准")):
            continue
        match = re.fullmatch(r"(\d{4}-\d\d-\d\d \d\d:\d\d)\s*[~～]\s*(\d{4}-\d\d-\d\d \d\d:\d\d)", period)
        if not match:
            continue
        try:
            start, end = map(datetime.fromisoformat, match.groups())
        except ValueError:
            continue
        if not timedelta() < end - start <= timedelta(days=1):
            continue
        for anchor, a, b in _duty_parts(start, end):
            if (anchor.year, anchor.month) != (year + 1911, month) or anchor.day not in wanted:
                continue
            span = f"{a:%H:%M}–{b:%H:%M}"
            day = periods.setdefault(anchor.day, [])
            if span not in day:
                day.append(span)


def completed_records(driver, name, year, month, wanted, check, leave=None, public_leave=None, warnings=None, reasons=None,
                      *, supplemental=None, entry_timeout=30, covered=None):
    from selenium.common.exceptions import StaleElementReferenceException, NoSuchFrameException
    wait = WebDriverWait(driver, 30, ignored_exceptions=(StaleElementReferenceException, NoSuchFrameException))

    def unique(selector):
        visible = [e for e in driver.find_elements(By.CSS_SELECTOR, selector) if e.is_displayed() and e.is_enabled()]
        return visible[0] if len(visible) == 1 else None

    def frame(selector):
        frames = driver.find_elements(By.CSS_SELECTOR, selector)
        if len(frames) != 1:
            return False
        driver.switch_to.frame(frames[0])
        return is_flow(driver.execute_script("return location.href"))

    def scope(level):
        check()
        driver.switch_to.default_content()
        if not is_flow(driver.current_url) or not frame("frame[name=ap_frame]"):
            return False
        text = driver.find_element(By.TAG_NAME, "body").text
        if not header_matches(text, name):
            if re.search(r"\d{4}-\d\d-\d\d", text):
                raise PortalError("右上角單位或姓名不符，已停止")
            return False
        if level == "header":
            return True
        driver.switch_to.default_content()
        return frame("frame[name=subap_frame]") and (level == "menu" or frame("iframe#main"))

    def lookup(level, read):
        return wait.until(lambda _: scope(level) and read())

    def menu(label):
        matches = driver.find_elements(By.XPATH, "//*[normalize-space(translate(text(),' ',' '))='"+label+"']")
        visible = [e for e in matches if e.is_displayed()]
        return visible[0] if len(visible) == 1 else None

    stage = "入口網差勤管理作業"
    try:
        wait_for_attendance(driver, check, entry_timeout)
        stage = "右上角單位與姓名核對"
        lookup("header", lambda: True)
        stage = "差勤首頁"
        if not (scope("menu") and menu("簽核作業")):
            lookup("main", lambda: menu("差勤")).click()
        stage = "簽核作業"
        lookup("menu", lambda: menu("簽核作業")).click()
        stage = "已完成文件列表"
        lookup("menu", lambda: menu("已完成文件列表")).click()
        stage = "送件期間"
        dates = sent_range(year, month)
        selectors = ["input[id$='_sdate_txt_Date']", "input[id$='_edate_txt_Date']"]
        for selector, value in zip(selectors, dates):
            field = lookup("main", lambda: unique(selector))
            field.clear()
            field.send_keys(value, "\ue004")
        # 保留已完成文件預設全選，從結果逐筆核對本人、假別與核准狀態。
        stage = "本人已完成文件查詢"
        submit = lookup("main", lambda: unique("input[id$='_Button_Submit'][value='確定']"))
        if tuple(unique(s).get_attribute("value") for s in selectors) != dates:
            raise PortalError("送件期間回讀不符")
        submit.click()
        stage = "已結案文件查詢結果"
        prefix = f"{year+1911}-{month:02}-"
        results = defaultdict(list)
        seen = set()
        leave_rows = []

        def listing():
            body = driver.find_element(By.TAG_NAME, "body").text
            if "已結案文件列表" not in body:
                return False
            if "文件代號" in body and "簽核狀態" in body:
                return True
            return any(word in body for word in ("無資料", "查無", "沒有符合"))

        for page in range(1, 101):
            lookup("main", listing)
            if leave or (wanted and supplemental is not None):
                page_rows = table_rows(driver)
            if wanted and supplemental is not None:
                supplemental_stops(page_rows, name, year, month, wanted, supplemental)
            if leave:
                leave_rows.extend(page_rows)
                if any("綜合假單" in row for row in page_rows):
                    def combined():
                        return documents(driver, name, prefix, leave, "綜合假單")
                    for doc in combined():
                        if doc in seen:
                            continue
                        stage = "綜合假單檢視"
                        period, view = lookup("main", lambda: combined().get(doc))
                        view.click()
                        def detail_leave():
                            text = driver.find_element(By.TAG_NAME, "body").text
                            return "綜合請假單" in text and unique("input[value='回列表頁']")
                        back = lookup("main", detail_leave)
                        body = driver.find_element(By.TAG_NAME, "body").text
                        leave_rows.extend(combined_rows(body, table_rows(driver), name, doc, period))
                        seen.add(doc)
                        stage = "綜合假單回列表頁"
                        back.click()
                        lookup("main", listing)
            selected = documents(driver, name, prefix, wanted, covered=covered)
            for doc in selected:
                if doc in seen:
                    continue
                stage = "核准單檢視"
                dt, view = lookup("main", lambda: documents(driver, name, prefix, wanted, covered=covered).get(doc))
                view.click()
                stage = "本人用途別與時數"
                def detail():
                    text = driver.find_element(By.TAG_NAME, "body").text
                    return "加班(停休)申請單" in text and "用途別" in text and unique("input[value='回列表頁']")
                back = lookup("main", detail)
                rows = approved(table_rows(driver), name, dt)
                if not rows:
                    raise PortalError("核准單未見同名同日明細")
                results[int(dt[-2:])].extend(rows)
                seen.add(doc)
                stage = "回列表頁"
                back.click()
                lookup("main", listing)
            stage = "文件翻頁"
            links = driver.find_elements(By.CSS_SELECTOR, "a[href*='Page$'],a[href*='Page%24']")
            more = [e for e in links if e.is_displayed() and e.text.strip() == str(page+1)]
            if not more:
                more = [e for e in links if e.is_displayed() and e.text.strip() in ("下一頁", ">", "›", "下頁")]
            if not more:
                if leave and public_leave is not None:
                    public_leave.update(public_periods(leave_rows, name, year, month, leave, warnings, reasons))
                return dict(results)
            next_link, = more
            next_link.click()
            from selenium.webdriver.support.expected_conditions import staleness_of
            wait.until(staleness_of(next_link))
        raise PortalError("文件頁數超出上限")
    except (InterruptedError, PortalError):
        raise
    except Exception as exc:
        raise PortalError(stage+"未完成") from exc


def personal(root, name, year, month, wanted, progress, cancelled, leave=None, public_leave=None, warnings=None,
             *, check_account=None, reasons=None, supplemental=None, covered=None):
    from app_core import login_verifier

    def check():
        if cancelled():
            raise InterruptedError

    check()
    try:
        account, password = worker_login(root, name)
        if check_account is None or not check_account(account):
            raise ValueError("identity")
    except Exception as exc:
        raise LoginFailure("oa_saved") from None
    if (not hasattr(login_verifier, "personal_oa_authorization")
            or not hasattr(login_verifier, "personal_oa_ready")):
        raise LoginFailure("oa_mfa")

    def check_authorization():
        check()
        if login_verifier.personal_oa_ready(account):
            return
        from app_core import credential_repository
        record = getattr(credential_repository, "personal_totp_record", None)
        if callable(record) and record(account)[0] == "locked":
            raise LoginFailure("oa_profile")
        raise LoginFailure("oa_mfa")

    check_authorization()
    driver = background_driver()
    try:
        progress("查核本人差勤")
        try:
            with login_verifier.personal_oa_authorization("overtime", account, lambda: not cancelled()):
                login_verifier.run_oa_login(driver, account, password, attempts=3, submit_limit=1,
                                            before_submit=check_authorization)
        except LoginFailure:
            raise
        except InterruptedError as exc:
            if not cancelled() and getattr(exc, "reason_code", "") in ("mfa_required", "mfa_unconfirmed"):
                raise LoginFailure("oa_mfa") from None
            raise
        except Exception as exc:
            raise login_failure(exc) from None
        check_authorization()
        # A grant may be withdrawn while the portal is loading a page.
        periods, notes, titles = {}, [], {}
        options = {"supplemental": {}} if supplemental is not None else {}
        if covered:
            options["covered"] = covered
        result = completed_records(driver, name, year, month, wanted, check_authorization, leave,
                                   periods if public_leave is not None else None,
                                   notes if warnings is not None else None,
                                   titles if reasons is not None else None, **options)
        check_authorization()
        if supplemental is not None:
            supplemental.update(options["supplemental"])
        if public_leave is not None:
            public_leave.update(periods)
        if warnings is not None:
            warnings.extend(notes)
        if reasons is not None:
            reasons.update(titles)
        return result
    finally:
        driver.quit()


# Only the independent process installs the existing read-only monthly link resolver.
notice_link = None


def export_book(url):
    import io
    import urllib.request
    import zipfile
    import openpyxl
    match = re.fullmatch(r"https://docs\.google\.com/spreadsheets/d/([\w-]{20,128})/edit",url)
    if not match:
        raise ValueError
    with urllib.request.urlopen(url[:-4]+"export?format=xlsx",timeout=20) as response:
        if not response.geturl().startswith("https://"):
            raise ValueError
        raw = response.read(8388609)
    if len(raw)>8388608:
        raise ValueError
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if sum(item.file_size for item in archive.infolist())>64000000:
            raise ValueError
    return openpyxl.load_workbook(io.BytesIO(raw),read_only=True,data_only=True,keep_links=False),match[1]


def change_date(value, year):
    from datetime import date
    if isinstance(value,date):
        return date(value.year,value.month,value.day)
    m = re.fullmatch(r"(?:(\d{3,4})[./-])?(\d{1,2})[./-](\d{1,2})",str(value).strip())
    if not m:
        raise ValueError
    y = int(m[1] or year)
    return date(y+1911 if y<1000 else y,int(m[2]),int(m[3]))


def calendar_days(text, year, month):
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text)))
    if rows[:2] != [["國定假日匯入"],["日期"]]:
        return []
    dates = [datetime.strptime(r[0].strip(),"%Y/%m/%d") for r in rows[2:] if r and r[0].strip()]
    days = sorted({d.day for d in dates if (d.year,d.month)==(year+1911,month)})
    return days if len(days)>=4 else []


def history_rows(year,month):
    import io
    import rest_time_automation as rt

    rows = csv.reader(io.StringIO(rt.download_monthly_base_csv(rt.HISTORY_BASE_GID)))
    return rt.history_month_rows((year,month),list(rows))


def check_history_leave(people, year, month, *, saved_only=False):
    """Use definite whole-day attendance first, Excel for rotations, history for comparison."""
    from app_core.overtime import hourly_kind
    import rest_time_automation as rt

    def label(code):
        return {"":"上班","○":"輪休","⊙":"月輪休","△":"請假","補":"補休","公":"公假","喪":"喪假"}.get(code,code)

    leave = set(rt.MONTHLY_BASE_SYMBOLS.values()) - {"","○","⊙"}
    valid = []
    for p in people:
        if saved_only:
            # Older snapshots contain GSheet values only on differing days.
            codes = dict(getattr(p,"_history",{}))
            symbols = {label(code):code for code in rt.MONTHLY_BASE_SYMBOLS.values()}
            for warning in p.warnings:
                match = re.fullmatch(r"(\d+)日班表來源差異：Excel .+，GSheet (.+)",warning)
                if match:
                    day, value = match.groups()
                    if value not in symbols or codes.get(day,symbols[value])!=symbols[value]:
                        raise ValueError("book")
                    codes[day] = symbols[value]
            p._history = codes
            p.warnings = [w for w in p.warnings if not w.startswith("Excel輪休基準表")
                          and not re.match(r"\d+日(?:班表來源差異|臨時請假|勤務登打錯誤|差勤待確認)：",w)]
        else:
            p._history = {}
        excel = getattr(p,"_excel_leave",None)
        if not excel or len(excel)!=len(p.top):
            p.warnings.append("Excel輪休基準表月份、姓名或假別無法核對")
            continue
        valid.append(p)
        changed, labels = [], []
        for day,expected in excel.items():
            top = "".join(p.top[day-1].split()).replace("\ufe0f","")
            lower = "".join(p.lower[day-1].split()).replace("\ufe0f","")
            actual = top.removeprefix("連")
            if re.fullmatch(r"(?:休\d+)+",actual):
                actual = ""
            elif not actual or actual not in leave|{"○","⊙"}:
                continue  # Blank, mixed and hourly records have separate checks.
            if lower in leave:
                if lower!=actual:
                    p.warnings.append(f"{day}日勤務登打錯誤：差勤為{label(lower)}，勤務為{label(actual)}")
                elif expected!=lower:
                    p.warnings.append(f"{day}日臨時請假：Excel {label(expected)}，差勤與勤務均為{label(lower)}")
                continue
            if lower:
                if not re.fullmatch(r"(?:停\d+)+",lower) and not hourly_kind(top,lower):
                    p.warnings.append(f"{day}日差勤待確認：差勤為分段或未確認紀錄")
                continue
            if expected in leave or actual in leave:
                p.warnings.append(f"{day}日差勤待確認：原排{label(expected)}，未見整日差勤紀錄")
                continue
            if actual!=expected:
                changed.append(str(day))
                labels.append(label(expected))
        if changed:
            p.warnings.append("Excel輪休基準表與勤務系統整日假別不同："+"、".join(changed)
                              +" 日（班表："+"、".join(labels)+"）")
    if not valid:
        return
    def compare(p):
        for day,expected in p._excel_leave.items():
            other = p._history.get(str(day))
            if other is not None and other!=expected:
                p.warnings.append(f"{day}日班表來源差異：Excel {label(expected)}，GSheet {label(other)}")

    if saved_only:
        for p in valid:
            compare(p)
        return
    try:
        rows = history_rows(year,month)
    except (OSError,RuntimeError,ValueError,csv.Error):
        for p in valid:
            p.warnings.append("歷史紀錄區未能核對，仍以 Excel 為準")
        return
    for p in valid:
        try:
            plan = rt.monthly_plan_from_rows(rows,"",p.name)
            if set(plan.day_symbols)!=set(p._excel_leave):
                raise ValueError
        except (ValueError,RuntimeError):
            p.warnings.append("歷史紀錄區姓名或假別無法核對")
            continue
        p._history = {str(d):code for d,code in plan.day_symbols.items()}
        compare(p)


def read_red_days(year, month):
    from urllib.request import urlopen
    from rest_time_automation import MONTHLY_BASE_SHEET_ID
    # Matches the conditional formatting in 輪休基準表 column B.
    url = (f"https://docs.google.com/spreadsheets/d/{MONTHLY_BASE_SHEET_ID}/gviz/tq?"
           "tqx=out:csv&gid=2105620352&range=BM1:BM500&headers=0")
    with urlopen(url,timeout=10) as response:
        return calendar_days(response.read(131072).decode("utf-8-sig"),year,month)


def calendar_span(date, period):
    """Civil 00–08 belongs to the previous duty date, including Jan 1."""
    span = re.fullmatch(r"(\d{1,2})(?::?00)?\s*[-/~～–至]\s*(\d{1,2})(?::?00)?",str(period).strip())
    if not span:
        raise ValueError
    start,end = map(int,span.groups())
    h = (end-start)%24
    pos = start+24 if start<8 else start
    if start>23 or end>24 or not h or pos+h>32:
        raise ValueError
    return date-timedelta(days=int(start<8)),list(range(pos,pos+h))


def match_rest_day(person,written,converted,slots,local,edges,reserve=0):
    """Accept duty or civil dates only when Excel resolves them uniquely."""
    if not reserve and not (local(written) or local(converted)):
        return converted
    matched=[]
    for date in dict.fromkeys((written,converted)):
        if local(date):
            hours = getattr(person,"_rest_slots",{}).get(date.day,[])
        else:
            hours = edges.get(date.isoformat(),{}).get(person.name)
            if hours is None:
                continue
        if isinstance(hours,list) and set(slots)<=set(hours) and len(set(hours))-len(slots)>=reserve:
            matched.append(date)
    if len(matched)==1:
        return matched[0]
    raise ValueError("原班表時段或加休時數不符或日期不唯一")


def read_changes(key,people,year,month,edges=None,rule=None):
    from app_core.overtime import defaults
    rules = {**defaults(year),**(rule or {})}
    def daily(person,date):
        active = rules if date.year==year+1911 else defaults(date.year-1911)
        return active["member" if person.role=="隊員" else "officer"]
    book,_ = export_book(f"https://docs.google.com/spreadsheets/d/{key}/edit")
    records,changes,credits = defaultdict(list),defaultdict(list),defaultdict(list)
    def local(date):
        return date is not None and (date.year,date.month)==(year+1911,month)
    try:
        if f"{year}年" not in book.sheetnames:
            raise ValueError
        for tab in range(year-int(month==1),year+1+int(month==12)):
            if f"{tab}年" not in book.sheetnames:
                continue
            rows = book[f"{tab}年"].iter_rows(max_col=12,values_only=True)
            header = [re.sub(r"^(未休日期|補回日期|日期)\s*[（(]\s*勤務表日\s*[）)]$",r"\1",str(c or "").strip())
                      for c in next(rows,())]
            label = "未休日期" if "未休日期" in header else "日期"
            if any(header.count(c)!=1 for c in (label,"姓名","未休時段","原因","補回日期")):
                raise ValueError("rest_header")
            for i,row in enumerate(rows,2):
                if i>10000:
                    raise ValueError
                if "範例" in row or not any(row):
                    continue
                data = dict(zip(header,row))
                matches = [p for p in people if p.name=="".join(str(data["姓名"]).split())]
                if len(matches)!=1 or not data[label]:
                    continue
                p, = matches
                try:
                    civil = change_date(data[label],tab)
                    start,slots = calendar_span(civil,data["未休時段"])
                    def lines(value):
                        if value is None or value=="":
                            return []
                        return value.strip().splitlines() if isinstance(value,str) else [value]
                    dates,spans=lines(data["補回日期"]),lines(data.get("補回時段"))
                    precise="補回時段" in header
                    if len(dates)>24 or (precise and len(dates)!=len(spans)):
                        raise ValueError
                    portions=[]
                    for j,paid in enumerate(dates):
                        dest=change_date(paid,tab)
                        if (civil.month==12 and dest.month==1 and dest.year==civil.year
                                and re.fullmatch(r"\d{1,2}[./-]\d{1,2}",str(paid).strip())):
                            dest=dest.replace(year=civil.year+1)
                        end,returned=calendar_span(dest,spans[j]) if precise else (dest,[])
                        portions.append((dest,end,returned))
                    if not any(local(d) for d in (civil,start)) and not any(
                            local(d) or local(e) for d,e,_ in portions):
                        continue
                    why=str(data["原因"] or "").strip()
                    if (not why or len(why)>40 or not why.isprintable()
                            or (data.get("時數") not in (None,"") and float(data["時數"])!=len(slots))):
                        raise ValueError
                    if not precise:
                        if len(portions)>1:
                            raise ValueError
                        end=portions[0][1] if portions else None
                        if local(start):
                            records[p.name].append([start.day,len(slots),why,end.day if local(end) else 0])
                            if end and not local(end):
                                p.warnings.append(f"{start.day}日異動表跨月補回，缺補回時段待核")
                        continue
                    # A scheduler may have removed the missed slots from Excel already.
                    # Defer the daily balance check until all rows (in any order) are known.
                    plan=getattr(p,"_rest_slots",{}).get(start.day)
                    removed=(local(start) and start==civil and plan and not set(plan).intersection(slots)
                             and len(portions)==1 and local(portions[0][1]) and len(portions[0][2])==len(slots))
                    if not removed:
                        start=match_rest_day(p,civil,start,slots,local,edges or {})
                    pieces=[]
                    offset=0
                    for dest,end,returned in portions:
                        if local(dest) or local(end) or local(start):
                            reserve=0 if dest==end and local(end) else daily(p,dest)
                            end=match_rest_day(p,dest,end,returned,local,edges or {},reserve)
                        if end<=start or offset+len(returned)>len(slots):
                            raise ValueError
                        pieces.append((end,returned,slots[offset:offset+len(returned)]))
                        offset+=len(returned)
                    if offset<len(slots):
                        pieces.append((None,[],slots[offset:]))
                    # Validate the entire row before exposing any portion to a correction.
                    for end,returned,missed in pieces:
                        evidence=[why,start.isoformat(),end.isoformat() if end else ""]
                        if returned and (local(start) or local(end)):
                            credits[p.name].append((end,returned,tuple(evidence)))
                        if local(start):
                            cross=end and not local(end)
                            changes[p.name].append([start.day,missed,"away" if cross else "missed",*evidence])
                            if not cross:
                                records[p.name].append([start.day,len(missed),why,end.day if end else 0])
                        if local(end):
                            changes[p.name].append([end.day,returned,"paid" if local(start) else "return",*evidence])
                except (ValueError,TypeError,OverflowError):
                    p.warnings.append(f"休息異動表{tab}年第 {i} 列日期、時段或時數待核")
    finally:
        book.close()
    for p in people:
        seen=set()
        for day,hours,*_ in changes[p.name]:
            if any((day,h) in seen for h in hours):
                p.warnings.append(f"休息異動表{day}日異動時段重疊，待核")
                break
            seen.update((day,h) for h in hours)
        by_day = defaultdict(list)
        for date,span,_ in credits[p.name]:
            by_day[date].extend(span)
        conflicts = set()
        restored={}
        for day,span,kind,_,start,end in changes[p.name]:
            if kind!="missed":
                continue
            plan=p._rest_slots.get(day,[])
            if set(span)<=set(plan):
                continue
            date=datetime.fromisoformat(start).date()
            paid=by_day.get(date,[])
            if (not end or not plan or set(span).intersection(plan) or day in restored
                    or sum(r[0]==day and r[2]=="missed" for r in changes[p.name])!=1
                    or len(set(plan))+len(span)!=daily(p,date)+len(paid)):
                conflicts.add(date)
                p.warnings.append(f"休息異動表{day}日未休與已調整班表無法核對")
            else:
                restored[day]=len(span)
        for date,hours in by_day.items():
            plan = p._rest_slots[date.day] if local(date) else edges[date.isoformat()][p.name]
            capacity=len(set(plan))+(restored.get(date.day,0) if local(date) else 0)
            if len(set(hours))!=len(hours) or len(hours)+daily(p,date)>capacity:
                conflicts.add(date)
                p.warnings.append(f"休息異動表{date:%m/%d}補回重疊或合計超過原排加休，待核")
        blocked = {key for date,_,key in credits[p.name] if date in conflicts}
        bad_days = {date.day for date in conflicts if local(date)}
        blocked.update(tuple(r[3:]) for r in changes[p.name] if r[0] in bad_days)
        p.rest_sheet = [r for r in records[p.name] if r[0] not in bad_days and r[3] not in bad_days]
        p.rest_changes = [r for r in changes[p.name] if tuple(r[3:]) not in blocked]


def notice_rows(year, month, *, include_titles=False):
    book,key = export_book(notice_link(datetime(year+1911,month,1,12)))
    rows = []
    try:
        for d in range(1,calendar.monthrange(year+1911,month)[1]+1):
            sheet = book[f"{d}號"]
            for r,(title,body) in enumerate(sheet.iter_rows(min_row=3,max_row=250,min_col=4,max_col=5,
                                                           values_only=True),3):
                if title and (body or include_titles):
                    rows.append((f"{year}-{month:02}",d,r,key,str(title),str(body or "")))
    finally:
        book.close()
    return rows


def training_key(text):
    import unicodedata
    text = unicodedata.normalize("NFKC",text).replace("化學災害","化災").replace("防火宣導","宣導")
    return re.sub(r"\d{3,4}年度?|訓練|課程|實戰|講習|本局|[^\w]","",text).lower()


def training_dates(text, year, month):
    import unicodedata
    text = re.sub(r"\s+|\(星期.\)|\(.\)", "", unicodedata.normalize("NFKC",text))
    dates = {}
    for m in re.finditer(r"(?:(\d{3,4})年)?(?<!\d)(\d{1,2})[月/](\d{1,2}(?:[、,或]\d{1,2})*)日?"
                         r"(?:[至~–-](?:(\d{1,2})[月/])?(\d{1,2})日?)?", text):
        y,mo,ds,end_month,end = m.groups()
        if y and int(y) not in (year,year+1911):
            continue
        if int(mo)!=month or end_month and int(end_month)!=month:
            continue
        for value in re.split("[、,或]",ds):
            start = int(value)
            for d in range(start,min(31,int(end or start))+1):
                dates.setdefault(d,d-start+1)
    return dates


def notice_hours(body, ordinal):
    import unicodedata
    body = unicodedata.normalize("NFKC",body)
    for line in body.splitlines():
        line = re.sub(r"\s+", "",line)
        if "工時" not in line and not re.search(r"第\d+日.*時段",line):
            continue
        days = re.search(r"第(\d+)日(?:及|至)第(\d+)日",line)
        if days and not int(days[1])<=ordinal<=int(days[2]):
            continue
        if "訓練日" in line and "共識營" in line:
            line = line.split("訓練日")[-1]
        elif "核予工時" in line and "(" in line:
            line = line.split("核予工時")[0].split("(")[-1]
        elif "工時" in line:
            line = line.split("工時",1)[1]
        slots = []
        for ap,a,bp,b in re.findall(r"(上午|下午|晚間)?(\d{1,2})(?:時|:00)?[至~–-](上午|下午|晚間)?(\d{1,2})(?:時|:00)",line):
            a,b = int(a),int(b)
            if ap in ("下午","晚間") and a<12:
                a += 12
            if (bp or ap) in ("下午","晚間") and b<12:
                b += 12
            if not 0<=a<b<=24:
                return []
            slots.append(f"{a:02}-{b:02}")
        if slots:
            return slots
    return []


def full_public_day(entries, slots):
    if (len(entries)!=1 or entries[0][0]!="連休(公假)" or str(entries[0][2])!="8"):
        return False
    work = set()
    for slot in slots:
        if not re.fullmatch(r"\d\d-\d\d",slot):
            return False
        start,end = map(int,slot.split("-"))
        if not 0<=start<end<=24 or work.intersection(range(start,end)):
            return False
        work.update(range(start,end))
    return len(work)>=8


def notice_match(rows, year, month, day, reason, entries):
    roles = r"教官|助教|講師|工作人員|器材支援|支援所需"
    role = re.search(roles,reason)
    key = training_key(re.sub(roles,"",reason))
    matches = []
    if len(key)>=4:
        for ym,tab,row,identifier,title,body in rows:
            if key not in training_key(title):
                continue
            staff = re.search(roles,title)
            if staff and (not role or role[0] not in title):
                continue
            specific=[line for line in body.splitlines() if "工時" in line and re.search(roles,line)]
            if role and not staff and not any(role[0] in line for line in specific):
                continue
            if role and specific:
                hours_text="\n".join(line for line in specific if role[0] in line)
            elif role:
                hours_text=body
            else:
                hours_text="\n".join(line for line in body.splitlines() if line not in specific)
            if role and not hours_text:
                continue
            ordinal = training_dates(body,year,month).get(day)
            if not ordinal:
                continue
            slots = notice_hours(hours_text,ordinal)
            if role and len({tuple(notice_hours(line,ordinal)) for line in hours_text.splitlines()
                             if "工時" in line and notice_hours(line,ordinal)})>1:
                return dict(state="通報衝突")
            if not title.strip() or re.search(r"[a-z][1289]\d{8}|tyfd\d+|https?://",title,re.I):
                continue
            excerpt = " ".join(line.strip() for line in body.splitlines()
                               if re.search("工時|公假|第.+日之時段",line)
                               and not re.search(r"網址|https?://|電話|名冊|聯絡|電子信箱|@|\d{8}|tyfd",line,re.I))
            matches.append(dict(source=identifier,month=ym,tab=tab,row=row,title=title.strip()[:160],excerpt=excerpt[:480],
                                hours=slots[:12]))
    if not matches:
        return dict(state="查無通報")
    # Latest dated notice first. Never infer working hours from the duration of leave.
    matches.sort(key=lambda m:(m["month"],m["tab"],m["row"]),reverse=True)
    ref = matches[0]
    actual = sorted(t.replace("–","-").replace(":00","") for _,t,_,_ in entries)
    status = "工時待確認"
    schedules = {tuple(x["hours"]) for x in matches if x["hours"]}
    if len(schedules)>1 or any("取消" in m["title"] or "延期" in m["title"] for m in matches):
        status = "通報衝突"
    elif ref["hours"] and actual:
        matches_hours = full_public_day(entries,ref["hours"]) if entries[0][0]=="連休(公假)" else sorted(ref["hours"])==actual
        status = "符合" if matches_hours else "工時不符"
    return dict(ref,state=status)


notice_root = None


def signed_record(rows, ref):
    stamp = f"{ref['month']}-{ref['tab']:02}"
    normalize = lambda v: "".join(v.split())
    matches = [r for r in rows if r.get("date")==stamp
               and normalize(r.get("subject",""))==normalize(ref["title"])]
    if len(matches)==1 and matches[0].get("isUnread") is False:
        return matches[0]


def signed_schedule(pages, reason, year, month, day):
    key = training_key(reason)
    text = "".join(pages)
    if len(key)<4 or key not in training_key(text) or re.search("取消辦理|停止辦理|延期辦理",text):
        return None
    dates = re.sub(r"日(?:及|、)(?=\d{1,2}日)", "、", text)
    if day not in training_dates(dates,year,month):
        return None
    schedules = {}
    for number,page in enumerate(pages,1):
        for part in re.findall(r"(?:核予|核給)工時時段(?:為|[:：])[^。；，\n]{1,100}",page):
            slots = notice_hours(part,1)
            if not slots or "第" in part:
                return None
            schedules[tuple(slots)] = number
    if len(schedules)!=1:
        return None
    slots,number = next(iter(schedules.items()))
    if len(slots)>12 or any(x[3:]>y[:2] for x,y in zip(slots,slots[1:])):
        return None
    totals = {int(x) for x in re.findall(r"工時計算為(\d+)小時",text)}
    if totals and totals!={sum(int(t[3:])-int(t[:2]) for t in slots)}:
        return None
    return number,list(slots)


def signed_pdf_pages(raw):
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtPdf import QPdfDocument
    if not raw.startswith(b"%PDF-") or len(raw)>8388608:
        return []
    stream = QBuffer()
    stream.setData(raw)
    stream.open(QIODevice.ReadOnly)
    pdf = QPdfDocument(None)
    try:
        pdf.load(stream)
        if pdf.status()!=QPdfDocument.Status.Ready or not 1<=pdf.pageCount()<=25:
            return []
        return [re.sub(r"\s+","",pdf.getAllText(i).text()) for i in range(pdf.pageCount())]
    finally:
        pdf.close()
        stream.close()


_SIGNED_DOCUMENT = """
const [id,title,done]=arguments;
(async()=>{
  const origin="https://oa.tyfd.gov.tw";
  if(location.origin!==origin || !/^\\d+$/.test(id))return;
  async function read(url,limit){
    const res=await fetch(url,{mode:"same-origin",redirect:"error",cache:"no-store",credentials:"same-origin",
      signal:AbortSignal.timeout(8500)});
    if(!res.ok || Number(res.headers.get("Content-Length"))>limit)throw Error();
    const reader=res.body.getReader(), parts=[];
    let length=0;
    while(true){
      const {value,done}=await reader.read();
      if(done)break;
      if((length+=value.length)>limit){await reader.cancel();throw Error();}
      parts.push(value);
    }
    return new Blob(parts);
  }
  const html=await read(origin+"/bulletin/bulletin.php?action=bulletin_read&id="+id,2097152);
  const template=document.createElement("template");
  template.innerHTML=await html.text();
  const doc=template.content, heading=doc.querySelector("h1")?.textContent?.split("公告對象")[0];
  if(!heading || heading.replace(/\\s/g,"")!==title.replace(/\\s/g,""))return;
  const frame=doc.querySelector(".knowledgeContent iframe#content");
  if(!frame || new URL(frame.getAttribute("src"),origin).searchParams.get("id")!==id)return;
  const rows=[...doc.querySelectorAll("table.new_table_style tr")].filter(row=>
    row.cells[0]?.textContent.trim()==="簽准文");
  if(rows.length!==1)return;
  const links=rows[0].querySelectorAll("a[href]");
  if(links.length!==1 || !/\\/PDF\\.png$/i.test(links[0].querySelector("img")?.getAttribute("src")||""))return;
  const url=new URL(links[0].getAttribute("href"),origin);
  if(url.origin!==origin||url.pathname!=="/download_file.php"||url.username||url.password||url.hash||
     [...url.searchParams.keys()].sort().join(",")!=="f,g")return;
  const pdf=await read(url.href,8388608);
  if(await pdf.slice(0,5).text()!=="%PDF-")return;
  const data=new Uint8Array(await pdf.arrayBuffer());
  let s="";
  for(let i=0;i<data.length;i+=16384)s+=String.fromCharCode(...data.subarray(i,i+16384));
  return btoa(s);
})().then(v=>done(v||null),()=>done(null));
"""


def supplement_signed_hours(work,year,month,cancelled):
    import base64
    from app_core.credential_repository import create_default_credential_repository
    from app_core.notice_collection_browser import NoticeBrowser, FIXED_NOTICE_ACCOUNT
    candidates = []
    for p,day,entries in work:
        refs = p.notices[day]
        if len(refs)==1 and refs[0]["state"]=="工時待確認" and entries and not refs[0]["hours"]:
            candidates.append((refs[0],day,entries))
    if not candidates:
        return
    repo = create_default_credential_repository()
    store = repo.notice_repository()
    saved = (store if store.path.exists() or getattr(store,"uses_shared_storage",False) else repo).load()
    if saved.invalid_file or not saved.can_persist:
        return
    password, = [v["password"] for v in saved.accounts if v.get("user_id")==FIXED_NOTICE_ACCOUNT and v.get("password")]
    browser = NoticeBrowser(notice_root,driver_factory=background_driver)
    cache = {}
    try:
        for ref,day,entries in candidates:
            if cancelled():
                raise InterruptedError
            stamp = f"{ref['month']}-{ref['tab']:02}"
            key = (stamp,ref["title"])
            if key not in cache:
                if len(cache)>=5:
                    break
                cache[key] = []
                rows = browser._scan_with_login(password,cancelled,read_filter=2,date_range=(stamp,stamp))
                row = signed_record(rows,ref)
                if not row:
                    continue
                browser._validated_content_url(row)
                browser._assert_identity(browser._snapshot())
                browser._check_cancel(cancelled)
                payload = browser._driver.execute_async_script(_SIGNED_DOCUMENT,row["noticeId"],ref["title"])
                browser._assert_identity(browser._snapshot())
                if payload:
                    cache[key]=signed_pdf_pages(base64.b64decode(payload,validate=True))
            approved = signed_schedule(cache[key],entries[0][3],year,month,day)
            if not approved:
                continue
            number,slots = approved
            actual = sorted(e[1].replace("–","-").replace(":00","") for e in entries)
            matches = full_public_day(entries,slots) if entries[0][0]=="連休(公假)" else actual==slots
            ref.update(state="符合" if matches else "工時不符",hours=slots,
                       excerpt=f"簽准文第 {number} 頁核准工時 "+"、".join(slots))
    finally:
        browser.close()


def check_notices(people, year, month, progress, cancelled, reasons=None):
    if notice_link is None:
        return
    work = []
    previous = {id(p):p.notices for p in people}
    for p in people:
        p.notices = {}
        for day,cell in enumerate(p.top,1):
            entries = [e for e in p.details.get(day,[]) if "公假" in e[0]]
            if entries or re.search("[公□●路]",cell+p.lower[day-1]):
                work.append((p,day,entries))
    if not work:
        return
    rows = []
    incomplete = False
    for offset in range(3):
        if cancelled():
            raise InterruptedError
        progress(("notice",offset,3,""))
        yr,mo = divmod(year*12+month-1-offset,12)
        try:
            rows.extend(notice_rows(yr,mo+1))
        except Exception:
            incomplete = True
    for p,day,entries in work:
        if cancelled():
            raise InterruptedError
        groups = defaultdict(list)
        for entry in entries:
            groups[entry[3].strip()].append(entry)
        if not groups:
            # Travel may fall on the preceding duty date with no training entry of its own.
            next_reasons = {e[3].strip() for e in p.details.get(day+1,[]) if "公假" in e[0]}
            periods=p.public_leave.get(day,[])
            possible_travel=(not periods and re.fullmatch(r"公(?:[1-9]|1\d|2[0-3])",p.lower[day-1].strip())
                             and not re.search("[公□●]",p.top[day-1])
                             and not (reasons or {}).get(p.name,{}).get(day))
            if len(next_reasons)==1 and (possible_travel or any(
                    t.startswith("翌日 ") or t.endswith("-翌日 08") for t in periods)):
                match = notice_match(rows,year,month,day+1,next_reasons.pop(),[])
                if match.get("source"):
                    match["state"] = "路程待確認"
                p.notices[day] = [match]
            else:
                reason = (reasons or {}).get(p.name,{}).get(day)
                p.notices[day] = [notice_match(rows,year,month,day,reason,[]) if reason else {"state":"查無通報"}]
        else:
            refs = [notice_match(rows,year,month,day,k,v) for k,v in groups.items()]
            if len(refs)==1 and refs[0]["state"]=="查無通報":
                prior = previous[id(p)].get(day,[])
                reason = (reasons or {}).get(p.name,{}).get(day)
                if (not entries[0][3].strip() and len(prior)==1 and prior[0].get("source")
                        and prior[0]["state"]=="符合" and full_public_day(entries,prior[0].get("hours",[]))):
                    refs = [dict(prior[0])]
                elif reason:
                    refs = [notice_match(rows,year,month,day,reason,entries)]
                    if refs[0].get("source"):
                        entries[:] = [(*e[:3],reason) for e in entries]
            p.notices[day] = refs
        for ref in p.notices[day]:
            if incomplete and ref["state"] in ("查無通報","符合"):
                ref["state"] = "通報讀取不完整"
    if notice_root and not incomplete:
        try:
            supplement_signed_hours(work,year,month,cancelled)
        except InterruptedError:
            raise
        except Exception:
            # An unavailable mailbox or unreadable PDF must leave the original review open.
            if cancelled():
                raise InterruptedError from None


def filing_downloads(period, leader, credentials, cancelled):
    """Use the officer session for the two exports only. No sync, save or submission."""
    import tempfile
    from duty_rehearsal import login, open_ap, query_authenticated_person_name
    import rest_time_automation as rt
    year, month = map(int,period.split("-"))
    with tempfile.TemporaryDirectory(prefix="sinpo-month-") as folder:
        driver = background_driver()
        try:
            driver.execute_cdp_cmd("Page.setDownloadBehavior",{"behavior":"allow","downloadPath":folder})
            login(driver,*credentials)
            actual = rt.current_login_name(driver) or query_authenticated_person_name(driver,credentials[0])
            if not leader or "".join((actual or "").split())!=leader:
                raise ValueError("officer identity")
            wait = WebDriverWait(driver,40)
            def button(text):
                if cancelled():
                    raise InterruptedError
                if urlsplit(driver.current_url).hostname!="dutymgt.tyfd.gov.tw":
                    raise ValueError("unexpected export site")
                return next((e for e in driver.find_elements(By.CSS_SELECTOR,"input[type=button],input[type=submit],button")
                             if e.is_displayed() and e.is_enabled() and
                             re.sub(r"\s+","",e.get_attribute("value") or e.text).lower()==text),None)

            def download(label, extension):
                control=wait.until(lambda _: button(label))
                control.click()
                def complete(_):
                    if cancelled():
                        raise InterruptedError
                    paths=list(Path(folder).glob("*."+extension))
                    if len(paths)==1 and not list(Path(folder).glob("*.crdownload")):
                        return paths[0]
                path=wait.until(complete)
                if not 0<path.stat().st_size<=5000000:
                    raise ValueError("export size")
                return path.read_bytes()

            rt.open_duty_base_table(driver)
            if rt.extract_base_month_from_text(rt.current_page_text(driver))!=(year,month):
                rt.select_base_month(driver,year,month,acknowledge_alerts=True)
            if rt.extract_base_month_from_text(rt.current_page_text(driver))!=(year,month):
                raise ValueError("duty month")
            duty=download("匯出(ods)","ods")
            open_ap(driver,"wap119.RPS105030")
            wait.until(lambda b:"超勤統計表" in b.find_element(By.TAG_NAME,"body").text)
            for wanted in (year,month):
                options=[(e,opt) for e in driver.find_elements(By.TAG_NAME,"select") if e.is_displayed()
                         for opt in Select(e).options if opt.text.strip().isdigit() and int(opt.text.strip())==wanted]
                (element,option),=options
                Select(element).select_by_visible_text(option.text)
            if not any(Select(e).first_selected_option.text.strip()=="新坡分隊"
                       for e in driver.find_elements(By.TAG_NAME,"select") if e.is_displayed()):
                raise ValueError("unit")
            wait.until(lambda _:button("查詢")).click()
            return duty,download("匯出(xlsx)","xlsx")
        finally:
            driver.quit()
