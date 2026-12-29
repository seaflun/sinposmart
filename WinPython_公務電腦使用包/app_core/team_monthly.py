"""Two-stage duty desk entry. Only confirmed provisional entries may be replaced."""
from app_core import site_observation as _site
import calendar
import csv
import hashlib
import io
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import openpyxl
import rest_time_automation as rt
from app_core.overtime_browser import background_driver
from duty_rehearsal import login


OFFICE_CODES = ("△","○","補","公","喪","病","❤")


def office_edge(values, expected, reverse):
    """Read only contiguous leave at the neighbouring edge of the duty first row."""
    if not reverse and (values is None or
                        isinstance(values,list) and all(isinstance(v,str) and not v.strip() for v in values)):
        return [],False
    if not isinstance(values,list) or len(values)!=expected:
        return [],True
    result = []
    uncertain = False
    for raw in reversed(values) if reverse else values:
        value = compact(raw).replace("請","△") if isinstance(raw,str) else ""
        if value.removeprefix("連") not in OFFICE_CODES:
            if not re.fullmatch(r"(休\d+)+",value):
                uncertain = True
            break
        # A converted red day can conceal the original leave endpoint.
        uncertain = value=="連○"
        result.append(value.removeprefix("連"))
    return result[::-1] if reverse else result,uncertain


def office_initial(symbols, year, month, rule, *, pending=None):
    """Keep each verified leave type. Only ordinary rest between anchors can inherit it."""
    days = calendar.monthrange(year+1911,month)[1]
    result = symbols.copy()
    rule = rule or {}
    minimum = rule.get("minimum",7)
    if type(minimum)!=int or not 1<=minimum<=31:
        raise ValueError("內勤連假門檻待核")
    codes = symbols.copy()
    left = right = False
    if "previous" in rule or "following" in rule:
        prev_days = calendar.monthrange(year+1911-(month==1),month-1 or 12)[1]
        next_days = calendar.monthrange(year+1911+(month==12),month%12+1)[1]
        previous,left = office_edge(rule.get("previous"),prev_days,True)
        following,right = office_edge(rule.get("following"),next_days,False)
        codes.update(enumerate(previous,1-len(previous)))
        codes.update(enumerate(following,days+1))
    start = min(1,min(codes,default=1))
    last = max(days,max(codes,default=days))
    for end in range(start,last+2):
        if codes.get(end):
            continue
        begin,start = start,end+1
        if end<=1 or begin>days:
            continue
        anchors = [day for day in range(begin,end) if codes[day] not in ("○","⊙","消")]
        if not anchors:
            continue
        first,finish = anchors[0],anchors[-1]
        enough = finish-first+1>=minimum
        unsure = set()
        if left and begin<=1 and begin==min(codes):
            unsure.update(range(1,min(days+1,first if enough else finish+1)))
        if right and end==last+1:
            unsure.update(range(max(1,finish+1 if enough else first),days+1))
        if unsure:
            if pending is None:
                raise ValueError("跨月內勤連假待核")
            pending.update(unsure)
        if not enough:
            continue
        span = range(first,finish+1)
        if not any(codes[d] in OFFICE_CODES and codes[d]!="○" for d in span):
            continue
        if any(codes[d] not in OFFICE_CODES for d in span):
            raise ValueError("內勤連假含其他假別，請人工核對")
        red = rule.get("red")
        if (rule.get("month")!=f"{year}-{month:02d}" or not isinstance(red,list) or not red
                or not all(type(d)==int and 1<=d<=days for d in red) or len(set(red))!=len(red)):
            raise ValueError("內勤連假缺有效辦公日曆")
        for day in range(max(1,first),min(days,finish)+1):
            kind = codes[day]
            if kind=="○" and day not in red:
                left_kind=next((codes[i] for i in range(day-1,first-1,-1) if codes[i]!="○"),None)
                right_kind=next((codes[i] for i in range(day+1,finish+1) if codes[i]!="○"),None)
                if left_kind!=right_kind:
                    if pending is None:
                        raise ValueError("內勤輪休前後假別不同，請核對")
                    pending.add(day)
                    continue
                kind=left_kind
            result[day] = "連○" if day in red else "連"+kind
    return result


def provisional(year, kind, day):
    return rt.RestEntry(day, day, 8, day, 12 if year >= 116 and kind == "幹部" else 10)


def decide(top, lower, symbol, planned, actual, saved, correction):
    if correction and not planned:
        return "keep"
    if symbol and top == symbol and not actual:
        return "keep"
    if lower.strip() and lower.strip() != symbol:
        return "skip"
    if not correction:
        if top or actual:
            return "keep" if not symbol and top == f"休{planned[0].hours}" and actual == (
                (planned[0], planned[0].hours, True),) else "skip"
        return "leave" if symbol else "insert"
    if Counter(actual) == Counter((e, e.hours, True) for e in planned) and top == "".join(
            f"休{e.hours}" for e in planned):
        return "keep"
    if saved and top == f"休{saved.hours}" and actual == ((saved, saved.hours, True),):
        return "replace"
    return "skip"


def manual_action(top, lower, entries, actual, saved, blocked):
    if blocked or saved or lower or top!="休2" or len(actual)!=1 or not entries:
        return "keep"
    prior = provisional(115, "隊員", entries[0].duty_day)
    old, hours, valid = actual[0]
    if not valid or old.hours!=2 or hours!=2 or old.duty_day!=prior.duty_day or entries==(old,):
        return "keep"
    if sum(e.hours for e in entries) not in ((2,3,4) if old==prior else (2,)):
        return "keep"
    return "manual"


def compact(value):
    return "".join(str(value or "").split())


def roster(book):
    sheet, = [s for s in book if "輪休" in s.title]
    rows = list(sheet.values)
    header, = [i for i, row in enumerate(rows) if {"番號","姓名","班表欄位"} <= set(map(compact, row))]
    titles = list(map(compact, rows[header]))
    cols = [titles.index(k) for k in ("番號", "姓名", "班表欄位")]
    result = []
    for row in rows[header+1:]:
        no, name, kind = [compact(row[i]) for i in cols]
        if no.isdigit() and int(no) and name:
            result.append((int(no), name, kind))
    return sorted(result)


def source(path, year, month, correction):
    n = calendar.monthrange(year+1911, month)[1]
    if isinstance(path, bytes):
        content = path
    else:
        before = path.stat().st_mtime_ns
        content = path.read_bytes()
        if path.stat().st_mtime_ns != before:
            raise ValueError("勤務表讀取期間已變動")
    book = openpyxl.load_workbook(io.BytesIO(content), data_only=True, keep_links=False,
                                  read_only=not correction)
    try:
        if rt.workbook_date_info(book) != (year, month, n):
            raise ValueError("Excel 年月或天數不符")
        members = roster(book)
        google = None
        if not correction:
            google = list(csv.reader(io.StringIO(rt.download_monthly_base_csv())))
            if rt.monthly_base_source_month(google) != (year, month):
                raise ValueError("Google 輪休基準表年月不符")
        names = Counter(name for _, name, _ in members)
        numbers = Counter(no for no, _, _ in members)
        plans, skipped = [], []
        for no, name, kind in members:
            if kind not in ("幹部", "A班", "B班", "隊員") or names[name] != 1 or numbers[no] != 1:
                skipped.append(f"{no} 番　非正式人員或名冊重複")
                continue
            if correction:
                symbols = dict.fromkeys(range(1, n+1), "")
                slots = {}
                for d in symbols:
                    if f"{d}號" in book.sheetnames:
                        hours = rt.read_duty_day_rest(book[f"{d}號"], str(no))
                        if hours:
                            slots[d] = hours
                rests = rt.group_rest_entries(slots, n)
            else:
                try:
                    plan = rt.monthly_plan_from_rows(google, str(no), name)
                    if plan.days != n or len(plan.day_symbols) != n or int(plan.actor_no) != no:
                        raise ValueError
                except (ValueError, RuntimeError):
                    skipped.append(f"{no} 番　Google 姓名、番號或假別不符")
                    continue
                symbols = plan.day_symbols
                rests = [provisional(year, kind, d) for d, s in symbols.items() if not s]
            by_day = defaultdict(list)
            for entry in rests:
                by_day[entry.duty_day].append(entry)
            plans.append((no, name, kind, symbols, dict(by_day)))
        return plans, skipped
    finally:
        book.close()


@dataclass(frozen=True)
class Change:
    day: int
    action: str
    symbol: str
    entries: tuple
    prior: tuple
    top: str
    lower: str

    def label(self):
        def span(e):
            return (("翌日 " if e.start_day!=e.duty_day else "") + f"{e.start_hour:02}–" +
                    ("翌日 " if e.end_day!=e.start_day else "") + f"{e.end_hour:02}")
        old = span(self.prior[0][0]) + " → " if self.action in ("replace","manual") else ""
        return f"{self.day}日 " + (self.symbol or old + "、".join(map(span, self.entries)))


def page_rows(driver, year, month):
    if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
        raise ValueError("月份不符")
    _site.probe(driver, "team_monthly.page_rows.1")
    rows = driver.execute_script("""
        return Array.from(document.querySelectorAll('tr')).filter(r=>r.offsetWidth &&
          !r.querySelector('table') && r.querySelectorAll('textarea').length>=28).map(r=>[
          r.cells[0].innerText.trim(), r.cells[1].innerText.trim(),
          r.cells[2].querySelector('a._name')?.innerText.trim() || '',
          Array.from(r.querySelectorAll('textarea'),e=>e.value.trim()),
          ...[3,4].map(i=>{
            const c=r.cells[i], field=c?.querySelector('input[type=text],input:not([type])');
            return (field?.offsetWidth?field.value:c?.innerText||'').trim();
          })]);
    """)
    n = calendar.monthrange(year+1911, month)[1]
    if not rows or len(rows) % 2:
        raise ValueError("幹部雙列不完整")
    result = {}
    for upper, lower in zip(rows[::2], rows[1::2]):
        unit, role, name, top, *totals = upper
        if unit != "新坡分隊" or lower[0] == unit or len(top) != n or len(lower[3]) != n:
            raise ValueError("雙列不符")
        if name:
            result[name] = (role, top, lower[3], *(int(n) if n.isdigit() else None for n in totals)) if name not in result else None
    return result


def popup(driver, name, year, month):
    person = rt.find_person_link(driver, "", target_name=name, strict_target_name=True)
    rt.open_person_popup(driver, person)
    _site.probe(driver, "team_monthly.popup.1")
    header = compact(driver.find_element("tag name", "body").text)
    if not re.search(r"姓名[:：]?" + re.escape(name) + rf"月份[:：]?{year}{month:02}(?!\d)", header):
        raise ValueError("姓名月份未確認")
    return rt.wait_for_rest_popup(driver, year, month)


def key(year, month, name, d):
    return hashlib.sha256(f"{year}/{month}/{name}/{d}".encode()).hexdigest()


def saved_entries(db, year, month, name, n):
    saved = {}
    for d in range(1, n+1):
        row = db.execute("SELECT hours FROM provisional WHERE id=?", (key(year, month, name, d),)).fetchone()
        if row and row[0] in (2, 4):
            saved[d] = rt.RestEntry(d, d, 8, d, 8+row[0])
    return saved


def verified_zero_days(plan,pair,rows,item):
    """Release only the exact prior zero days proved by the selected review and live rows."""
    verified=set()
    for proof in item.get("settled",[]):
        missed,paid=proof["missed"],proof["paid"]
        start,end=missed[0],paid[0]
        if (not 1<=start<end<item["day"] or missed[2]!="missed" or paid[2]!="paid"
                or not missed[5] or missed[3:]!=paid[3:] or len(missed[1])!=len(paid[1])):
            continue
        for d,hours,expected in ((start,[],sorted(missed[1])),(end,proof["hours"],proof["hours"])):
            entries=plan[4].get(d,())
            original=sorted(h for e in entries for h in range(rt.duty_relative_hour(e.start_hour),
                            rt.duty_relative_hour(e.start_hour)+e.hours))
            live=[r.key for r in rows if r.entry.duty_day==d]
            slots=sorted(h for e,_,_ in live for h in range(rt.duty_relative_hour(e.start_hour),
                         rt.duty_relative_hour(e.start_hour)+e.hours))
            if (not expected or original!=expected or slots!=hours or not live or plan[3].get(d)
                    or any(not valid or e.hours!=n for e,n,valid in live)
                    or compact(pair[1][d-1])!=f"休{len(hours)}" or compact(pair[2][d-1])
                    or not set(paid[1])<=set(proof["hours"])):
                break
        else:
            verified.add(start)
    return verified


def compare(plan, pair, actual, saved, correction, protected=(), *, review=()):
    no, name, kind, symbols, rests = plan
    if not pair or (pair[0] not in ("分隊長","副分隊長","小隊長","副小隊長")
                    if kind == "幹部" else pair[0] != "隊員"):
        return (), f"{no} 番 {name}　姓名連結或職稱無法唯一確認，跳過"
    changes, conflicts = [], []
    for d, symbol in symbols.items():
        top, lower = compact(pair[1][d-1]), compact(pair[2][d-1])
        if (correction and symbol) or (correction is False and d in protected):
            continue
        entries = tuple(rests.get(d, ()))
        prior = tuple(r.key for r in actual if r.entry.duty_day == d)
        zeros={i for i,v in enumerate(pair[1][:d-1],1) if "休0" in compact(v)}
        if correction=="rest" and zeros:
            item=next((r for r in review if r["day"]==d),{})
            zeros-=verified_zero_days(plan,pair,actual,item)
        blocked = d in protected or bool(zeros) and sum(e.hours for e in entries)>2
        if (correction=="rest" and top=="休4" and not lower and not blocked and len(entries)==1
                and entries[0].hours==2 and len(prior)==1 and prior[0][1:]==(4,True)
                and prior[0][0].hours==4 and not zeros):
            action = "shorten"
        elif correction=="manual" or (correction=="rest" and not saved.get(d)):
            action = manual_action(top, lower, entries, prior, saved.get(d), blocked)
        else:
            action = decide(top, lower, symbol, entries, prior, saved.get(d), correction)
            if correction and blocked and action=="replace":
                action = "skip"
        if action == "skip":
            conflicts.append(str(d))
        elif action != "keep":
            changes.append(Change(d, action, symbol, entries, prior, top, lower))
    line = f"{no} 番 {name}　" + ("、".join(c.label() for c in changes) or "無可登打項目")
    if conflicts:
        line += "\n  保留既有或衝突日　" + "、".join(conflicts)
    return tuple(changes), line


def month_safe(items,pair,year=None,month=None,today=None):
    from datetime import datetime, timedelta, timezone
    today = today or datetime.now(timezone(timedelta(hours=8)))
    if isinstance(today,datetime):
        today = (today-timedelta(hours=8)).date()
    closed = year is not None and month is not None and (year,month)<(today.year-1911,today.month)
    for item in items:
        if any(r[2]=="missed" and not r[5] for r in item.get("changes",[])) and bool(item.get("restore"))!=closed:
            return False
    open_month = (year,month)==(today.year-1911,today.month)
    cuts = [item for item in items if item["old"]>len(item["hours"])]
    if not cuts:
        return True
    if not pair or len(pair)<5 or any(type(n)!=int for n in pair[3:5]):
        return False
    days,total = pair[3:5]
    after = total-sum(item["old"]-len(item["hours"]) for item in cuts)
    return all(item.get("total")==total and item.get("workdays")==days
               and type(item.get("floor"))==int and (open_month or after>=item["floor"]) for item in cuts)


def linked_hours_match(pair,rows,item):
    """Check the other days of a linked repayment before changing any row."""
    for day,expected in item.get("linkedHours",[]):
        live=[r.key for r in rows if r.entry.duty_day==day]
        if (not live or compact(pair[2][day-1]) or not re.fullmatch(r"(休\d+)+",compact(pair[1][day-1]))
                or sum(map(int,re.findall(r"\d+",pair[1][day-1])))!=len(expected)
                or any(not ok or entry.hours!=hours for entry,hours,ok in live)):
            return False
        actual=sorted(h for entry,_,_ in live for h in range(rt.duty_relative_hour(entry.start_hour),
                      rt.duty_relative_hour(entry.start_hour)+entry.hours))
        if actual!=expected:
            return False
    return True


def calendar_change(plan,pair,rows,item):
    """Rebuild a reviewed cut or restoration from the exact duty-day slots."""
    d = item["day"]
    if (not pair or pair[0]!=item["role"] or compact(pair[1][d-1])!=item["top"]
            or compact(pair[2][d-1]) or item["lower"] or not re.fullmatch(r"休0|(休[1-9]\d*)+",item["top"])):
        return
    def slots(entries):
        return sorted(h for e in entries for h in range(rt.duty_relative_hour(e.start_hour),
                                                       rt.duty_relative_hour(e.start_hour)+e.hours))
    prior = tuple(r.key for r in rows if r.entry.duty_day==d)
    original = slots(plan[4].get(d,()))
    repayment = item.get("repayment",False)
    restore = item.get("restore",False) or repayment
    if (not prior or any(not ok or e.hours!=h or h<0 for e,h,ok in prior)
            or original!=item["original"] or len(set(original))!=len(original)
            or sum(map(int,re.findall(r"\d+",item["top"])))!=item["old"]):
        return
    if item.get("exact"):
        before=slots([e for e,_,_ in prior])
        if (item.get("changes") or before!=item.get("beforeHours") or not original
                or item["hours"]!=original or len(before)!=item["old"] or before==original
                or any(h==0 for _,h,_ in prior) and (len(prior)!=1 or item["top"]!="休0")):
            return
        return Change(d,"calendar","",tuple(plan[4][d]),prior,item["top"],"")
    seen,cut = set(),set()
    missed=[r for r in item["changes"] if r[2]=="missed"]
    if (not restore and len(missed)==1 and missed[0][5] and original and item["hours"]==original
            and not set(missed[0][1]).intersection(original)):
        # The live detail must still equal the exact pre-edit schedule.
        original=sorted(original+missed[0][1])
    for day,span,kind,_,_,dest in item["changes"]:
        if day!=d or seen.intersection(span) or not set(span)<=set(original):
            return
        seen.update(span)
        if repayment:
            if kind!="paid" or not dest or not item["old"]:
                return
            cut.update(span)
        elif restore:
            if kind!="away" and not (kind=="missed" and not dest):
                return
            cut.update(span)
        elif kind in ("missed","return"):
            cut.update(span)
    reduced = sorted(set(original)-cut)
    expected,target = (reduced,original) if restore else (original,reduced)
    if (not cut or target!=item["hours"] or item["old"]!=len(expected)
            or slots([e for e,_,_ in prior])!=expected):
        return
    if any(h==0 for _,h,_ in prior) and (not restore or len(prior)!=1 or item["top"]!="休0"
            or rt.duty_relative_hour(prior[0][0].start_hour) not in original):
        return
    if restore:
        entries = plan[4][d]
    elif target:
        entries = rt.group_rest_entries({d:[(h%24,(h+1)%24) for h in target]},len(plan[3]))
    else:
        # A cancelled rest is a real zero-hour row, never an empty date.
        first = prior[0][0]
        hour = first.start_hour
        entries = [rt.RestEntry(d,first.start_day,hour,first.start_day,hour)]
    if slots(entries)!=target:
        return
    return Change(d,"calendar","",tuple(entries),prior,item["top"],"")


def matches_review(change, item):
    if change.action not in ("manual","replace","shorten") or len(change.prior)!=1:
        return False
    old, hours, valid = change.prior[0]
    slots = [h for e in change.entries for h in range(rt.duty_relative_hour(e.start_hour),
                                                      rt.duty_relative_hour(e.start_hour)+e.hours)]
    if change.action=="shorten":
        return (valid and "floor" in item and old.hours==hours==item["old"]==4
                and item.get("time")==f"{old.start_hour:02}–{old.end_hour:02}"
                and change.top==item["top"]=="休4" and change.lower==item["lower"]==""
                and slots==item["hours"] and len(slots)==2)
    expected = item.get("time",f"08–{8+item['old']:02}")
    return (valid and expected==f"{old.start_hour:02}–{old.end_hour:02}" and old.hours==hours==item["old"]
            and old.duty_day==change.day
            and change.top==item["top"] and change.lower==item["lower"] and slots==item["hours"])


class RestPreflightError(ValueError):
    """A single-row edit stopped before its update button was pressed."""
    def __init__(self,day,reason):
        self.day = day
        super().__init__(reason)


def edit_single_rest(driver, old, entry, check, before_submit=None, *, month_days=None):
    from app_core.overtime_browser import rest_edit_button, rest_form_values, rest_form_check, REST_FORM_MATCH
    # The row's 修改 control opens the form. Only _btnUpdate can confirm this change.
    button = rest_edit_button(old)
    if button is None:
        raise RestPreflightError(entry.duty_day,"修改按鈕不唯一或不可用")
    _site.probe(driver, "team_monthly.edit_single_rest.1", target=button)
    button.click()

    def matches(expected, *, original=False):
        _site.probe(driver, "team_monthly.values.1")
        code,_ = rest_form_check(rest_form_values(driver),expected)
        # The editor can reopen a verified 22–00 row with the duty day on both dates.
        # Never accept this ambiguous representation for a newly filled target.
        if original and code=="sameDay00" and month_days:
            return (old.calendar_matches and old.recorded_hours==2 and 1<=entry.duty_day<=month_days
                    and old.entry==rt.build_entry(entry.duty_day,22,0,month_days))
        return code in REST_FORM_MATCH

    try:
        rt.WebDriverWait(driver,10).until(lambda _: matches(old.entry,original=True))
    except rt.TimeoutException:
        raise RestPreflightError(entry.duty_day,"原休息日期、時段或欄位未確認") from None
    try:
        rt.set_form_values(driver,entry)
    except (rt.TimeoutException,RuntimeError):
        raise RestPreflightError(entry.duty_day,"目標時段設定未確認") from None
    if not matches(entry):
        raise RestPreflightError(entry.duty_day,"修改欄位未確認")
    check()
    if before_submit:
        before_submit()
    if not rt.js_click(driver,"_btnUpdate"):
        raise ValueError("未確認修改按鈕")


def save_person(driver, db, year, month, plan, changes, check, *, direct=False, review=()):
    no, name, _, symbols, _ = plan
    main = driver.current_window_handle
    leave = {c.day:c.symbol for c in changes if c.action == "leave"}
    rest = [c for c in changes if c.action != "leave"]
    if leave:
        check()
        pair = page_rows(driver, year, month)[name]
        if not pair or any(compact(pair[1][c.day-1]) != c.top or compact(pair[2][c.day-1]) != c.lower
                           for c in changes):
            raise ValueError("勤務資料已變更")
        current = rt.read_monthly_base_row(driver, name, len(symbols))
        if any(current[d].strip() for d in leave):
            raise ValueError("假別已變更")
        rt.fill_monthly_base_row(driver, name, leave, len(symbols))
        if rt.read_monthly_base_row(driver, name, len(symbols)) != {**current, **leave}:
            raise ValueError("非預期欄位變更")
        check()
        rt.click_person_row_save(driver, name)
        target = rt.MonthlyBasePlan(year, month, str(no), name, symbols)
        if rt.read_requeried_monthly_row(driver, target) != {**current, **leave}:
            raise ValueError("假別回查不符")
    if not rest:
        return
    check()
    current = page_rows(driver, year, month)[name]
    if any(c.action in ("shorten","calendar") for c in rest):
        if not direct or not review or not month_safe(review,current,year,month):
            raise ValueError("校正後月休息時數不足或已變更")
        if any(c.action=="shorten" and not any(i["day"]==c.day and matches_review(c,i) for i in review) for c in rest):
            raise ValueError("未確認休4調整")
        for c in rest:
            if c.action=="calendar" and not any(i["day"]==c.day and i.get("changes")
                    and calendar_change(plan,current,[rt.RestPopupRow(e,h,None,ok) for e,h,ok in c.prior],i)==c
                    for i in review):
                raise ValueError("異動時段未確認")
    if any((compact(current[1][c.day-1]), compact(current[2][c.day-1])) != (c.top, c.lower) for c in rest):
        raise ValueError("休息來源變更")
    rows = popup(driver, name, year, month)
    expected = rt.rest_row_counts(rows)
    for c in rest:
        check()
        today = [r for r in rows if r.entry.duty_day == c.day]
        if tuple(r.key for r in today) != c.prior:
            raise ValueError("暫排已變更")
        receipt = key(year, month, name, c.day)
        if c.action=="calendar":
            from app_core.overtime_browser import table_rows
            fresh = [r for r in table_rows(driver) if len(r)>=7 and r[2].isdigit() and int(r[2])==c.day]
            if (len(fresh)!=len(today) or any(r[1]!="休息" or r[6].strip() for r in fresh)
                    or any(r.delete_button is None for r in today)):
                raise ValueError("異動事由或明細已變更")
            db.execute("DELETE FROM provisional WHERE id=?", (receipt,))
            db.commit()
            pending = list(c.entries)
            unchanged = {prior[0] for prior in c.prior if prior[0] in pending}
            pending = [entry for entry in pending if entry not in unchanged]
            for prior in c.prior:
                if prior[0] in unchanged:
                    continue
                old, = [r for r in rows if r.key==prior]
                check()
                if pending:
                    entry = pending.pop(0)
                    edit_single_rest(driver,old,entry,check)
                    expected.update([(entry,entry.hours,True)])
                else:
                    try:
                        _site.probe(driver, "team_monthly.save_person.1", target=old.delete_button)
                        old.delete_button.click()
                    except rt.UnexpectedAlertPresentException:
                        pass
                    rt.wait_for_alert_if_any(driver)
                expected.subtract([prior])
                rows = rt.wait_for_rest_popup(driver,year,month,+expected)
            for entry in pending:
                check()
                rt.fill_and_insert_entry(driver,entry)
                expected.update([(entry,entry.hours,True)])
                rows = rt.wait_for_rest_popup(driver,year,month,+expected)
            continue
        if c.action in ("replace","manual","shorten"):
            old, = today
            saved = saved_entries(db, year, month, name, c.day).get(c.day)
            if c.action=="manual" and manual_action(c.top,c.lower,c.entries,c.prior,saved,False)!="manual":
                raise ValueError("人工暫排已變更")
            if direct and c.top=="休2":
                from app_core.overtime_browser import table_rows
                fresh = [r for r in table_rows(driver) if len(r)>=7 and r[2].isdigit() and int(r[2])==c.day]
                if len(fresh)!=1 or fresh[0][1]!="休息" or fresh[0][6].strip():
                    raise ValueError("休息事由或明細已變更")
            if c.action=="manual" and old.entry.start_hour!=8 and not direct:
                raise ValueError("非暫排時段限勾選核對")
            if old.delete_button is None or (c.action=="replace" and saved != old.entry):
                raise ValueError("暫排無法確認")
            # Consume ownership before a destructive step. Never retry an uncertain submission.
            db.execute("DELETE FROM provisional WHERE id=?", (receipt,))
            db.commit()
            check()
            if direct and len(c.entries)==1:
                entry, = c.entries
                edit_single_rest(driver,old,entry,check)
                expected.subtract([old.key])
                expected.update([(entry,entry.hours,True)])
                rows = rt.wait_for_rest_popup(driver,year,month,+expected)
                continue
            try:
                _site.probe(driver, "team_monthly.save_person.2", target=old.delete_button)
                old.delete_button.click()
            except rt.UnexpectedAlertPresentException:
                pass
            rt.wait_for_alert_if_any(driver)
            expected.subtract([old.key])
            rows = rt.wait_for_rest_popup(driver, year, month, +expected)
        for entry in c.entries:
            check()
            rt.fill_and_insert_entry(driver, entry)
            expected.update([(entry, entry.hours, True)])
            rows = rt.wait_for_rest_popup(driver, year, month, +expected)
    rt.close_current_popup(driver, main)
    rt.select_base_month(driver, year, month, acknowledge_alerts=True)
    refreshed = popup(driver, name, year, month)
    if rt.rest_row_counts(refreshed) != +expected:
        raise ValueError("休息回查不符")
    rt.close_current_popup(driver, main)
    for c in rest:
        if c.action == "insert":
            db.execute("INSERT OR REPLACE INTO provisional VALUES (?,?)",
                       (key(year, month, name, c.day), c.entries[0].hours))
    db.commit()


@_site.observed("team_monthly.run_team")
def run_team(auth, path, year, month, correction, approved, status, check, ledger, protected=None, verified=None):
    """A preview never submits. A confirmed run can only perform the exact reviewed changes."""
    check()
    status("核對名冊與來源月份…")
    plans, lines = source(path, year, month, correction)
    if not plans:
        return {}, "\n".join(lines or ["沒有可確認的正式名冊"])
    ledger.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ledger)
    driver = None
    preview = {}
    completed = 0
    try:
        db.execute("CREATE TABLE IF NOT EXISTS provisional(id TEXT PRIMARY KEY,hours INTEGER)")
        check()
        status("啟動背景瀏覽器")
        driver = background_driver()
        status("登入勤務系統")
        login(driver, *auth)
        status("核對勤務基準表月份與雙列")
        rt.open_duty_base_table(driver)
        rt.select_base_month(driver, year, month, acknowledge_alerts=True)
        main = driver.current_window_handle
        pairs = page_rows(driver, year, month)
        if approved is not None and not set(approved).issubset({(p[0], p[1]) for p in plans}):
            raise ValueError("名冊已變更")
        for i, plan in enumerate(plans, 1):
            check()
            no, name, _, symbols, _ = plan
            if approved is not None and (no, name) not in approved:
                continue
            status(f"{'預覽' if approved is None else '核對'} {i}／{len(plans)}　{no} 番")
            if approved is not None:
                rt.select_base_month(driver, year, month, acknowledge_alerts=True)
                pairs = page_rows(driver, year, month)
            pair = pairs.get(name)
            rows = []
            if pair:
                rows = popup(driver, name, year, month)
                rt.close_current_popup(driver, main)
            saved = saved_entries(db, year, month, name, len(symbols))
            blocked = (protected or {}).get(name,[])
            changes, line = compare(plan, pair, rows, saved, correction, blocked)
            if correction=="rest" and approved is not None:
                reviewed = approved[no,name]
                chosen = {item["day"]:item for item in reviewed}
                changes = tuple(c for c in changes if c.day in chosen and not chosen[c.day].get("changes") and pair[0]==chosen[c.day]["role"]
                                and matches_review(c,chosen[c.day]))
                for item in reviewed:
                    if item.get("changes"):
                        candidate = calendar_change(plan,pair,rows,item)
                        if candidate:
                            changes += (candidate,)
                if len(changes)!=len(chosen) or not month_safe(reviewed,pair,year,month):
                    lines.append(f"{no} 番　時段、假別或來源已變動，該員已跳過")
                    continue
            if correction=="manual" and approved is not None:
                selected_days = {c.day for c in approved[no, name]}
                changes = tuple(c for c in changes if c.day in selected_days)
            if approved is None:
                lines.append(line)
                if changes:
                    preview[no, name] = changes
                continue
            if correction!="rest" and changes != approved[no, name]:
                lines.append(f"{no} 番 {name}　預覽後有變動，已跳過")
                continue
            try:
                if correction=="rest":
                    status(f"校正 {no} 番 " + "、".join(f"{c.day}日" for c in changes))
                    save_person(driver,db,year,month,plan,changes,check,direct=True,review=reviewed)
                else:
                    save_person(driver, db, year, month, plan, changes, check)
            except Exception as exc:
                dates = "、".join(str(c.day) for c in changes)
                lines.append(f"{no} 番 {name}　{dates} 日 · {type(exc).__name__} · 登打或回查未確認，已停止。可能部分寫入，請重查，勿重送。")
                break
            if correction=="rest" and verified is not None:
                verified.extend([no,c.day] for c in changes)
            completed += 1
            lines.append(f"{no} 番 {name}　已回查 {len(changes)} 日")
        heading = (f"預計登打 {len(preview)} 人，共 {sum(map(len, preview.values()))} 人日" if approved is None
                   else f"回查完成 {completed}／{len(approved)} 人")
        return preview, "\n".join([heading, *lines])
    except Exception:
        if approved is None:
            raise
        lines.append("作業中止，未確認的項目請先回查，勿重送。")
        return {}, "\n".join([f"回查完成 {completed}／{len(approved)} 人", *lines])
    finally:
        db.close()
        if driver:
            driver.quit()


@dataclass(frozen=True)
class Removal:
    no: int
    name: str
    role: str
    day: int
    top: str
    lower: str
    key: tuple
    other: tuple

    def label(self):
        return f"{self.no} 番 {self.name} · {self.day} 日 · {self.top} → {without_rest(self.top)}"


def without_rest(top):
    return re.sub(r"休[0-9]+", "", top)


def cleanup_members(path, year, month):
    book = openpyxl.load_workbook(io.BytesIO(path if isinstance(path, bytes) else path.read_bytes()), read_only=True, data_only=True, keep_links=False)
    try:
        if rt.workbook_date_info(book) != (year, month, calendar.monthrange(year+1911, month)[1]):
            raise ValueError
        members = roster(book)
    finally:
        book.close()
    names = Counter(name for _, name, _ in members)
    numbers = Counter(no for no, _, _ in members)
    return [(no, name) for no, name, kind in members
            if kind in ("幹部", "隊員", "A班", "B班") and names[name] == numbers[no] == 1
            and re.fullmatch(r"[\u3400-\u9fffA-Za-z·・]{1,20}", name)]


def protected_rows(driver, day):
    from app_core.overtime_browser import table_rows
    return tuple(sorted(tuple(row[:8]) for row in table_rows(driver)
                        if len(row) >= 7 and row[2].isdigit() and int(row[2]) == day and row[1] != "休息"))


def candidate(no, name, pair, day, rows, other):
    role, top, lower = pair[:3]
    value = compact(top[day-1])
    if (not re.fullmatch(r"連?[○⊙](?:停[0-9]+)*休[0-9]+(?:停[0-9]+)*", value)
            or "實習" in role):
        return None
    stops = [r[5] for r in other if r[1] == "停休"]
    if any(not h.isdigit() for h in stops) or sum(map(int, stops)) != sum(map(int, re.findall(r"停(\d+)", value))):
        return None
    matches = [r for r in rows if r.entry.duty_day == day]
    if len(matches) != 1:
        return None
    row = matches[0]
    if (not row.calendar_matches or row.delete_button is None
            or row.recorded_hours != int(re.search(r"休(\d+)", value)[1])):
        return None
    return Removal(no, name, role, day, value, lower[day-1], row.key, other)


def remove_one(driver, main, year, month, item, status, check):
    def fresh():
        rt.select_base_month(driver, year, month, acknowledge_alerts=True)
        pair = page_rows(driver, year, month).get(item.name)
        if not pair:
            raise ValueError
        rows = popup(driver, item.name, year, month)
        return pair, rows, protected_rows(driver, item.day)

    pair, rows, other = fresh()
    if candidate(item.no, item.name, pair, item.day, rows, other) != item:
        rt.close_current_popup(driver, main)
        return False
    target, = [r for r in rows if r.key == item.key]
    expected = rt.rest_row_counts(rows)
    expected.subtract([item.key])
    status(f"逐筆核對中　{item.no} 番 {item.day} 日")
    check()
    try:
        _site.probe(driver, "team_monthly.remove_one.1", target=target.delete_button)
        target.delete_button.click()
    except Exception:
        # A lost response can still mean a committed change. Never click twice.
        pass
    rt.wait_for_alert_if_any(driver)
    rt.close_current_popup(driver, main)
    (role, top, lower), after, protected = fresh()
    rt.close_current_popup(driver, main)
    if (role != item.role or compact(top[item.day-1]) != without_rest(item.top)
            or lower[item.day-1] != item.lower or protected != item.other or rt.rest_row_counts(after) != +expected):
        raise ValueError("刪除後回查不符")
    return True


@_site.observed("team_monthly.run_cleanup")
def run_cleanup(auth, path, year, month, approved, status, check, verified=None):
    import secrets
    members = cleanup_members(path, year, month)
    check()
    status("啟動背景瀏覽器")
    driver = background_driver()
    choices, lines = {}, []
    try:
        status("登入勤務系統")
        login(driver, *auth)
        status("核對勤務基準表月份與雙列")
        rt.open_duty_base_table(driver)
        main = driver.current_window_handle
        if approved is None:
            rt.select_base_month(driver, year, month, acknowledge_alerts=True)
            pairs = page_rows(driver, year, month)
            for no, name in members:
                check()
                pair = pairs.get(name)
                if not pair:
                    lines.append(f"{no} 番　姓名無法唯一比對")
                    continue
                days = [i for i, cell in enumerate(pair[1], 1)
                        if re.search("[○⊙]", cell) and re.search(r"休\s*\d", cell)]
                if not days:
                    continue
                status(f"核對 {no} 番休息與停休明細")
                rows = popup(driver, name, year, month)
                for day in days:
                    item = candidate(no, name, pair, day, rows, protected_rows(driver, day))
                    if item:
                        choices[secrets.token_hex(16)] = item
                    else:
                        lines.append(f"{no} 番 {day} 日　明細無法唯一核對，跳過")
                rt.close_current_popup(driver, main)
            return choices, "\n".join([f"可勾選 {len(choices)} 筆，尚未刪除。", *lines])
        for index, item in enumerate(approved):
            if isinstance(item,dict):
                no, name, day = item["no"],item["name"],item["day"]
                status(f"核對 {no} 番 {day} 日輪休明細")
                rt.select_base_month(driver, year, month, acknowledge_alerts=True)
                pair = page_rows(driver,year,month).get(name)
                if (no,name) not in members or not pair or pair[0]!=item["role"]:
                    lines.append(f"{no} 番 {day} 日　名冊變動，跳過")
                    continue
                rows = popup(driver,name,year,month)
                fresh = candidate(no,name,pair,day,rows,protected_rows(driver,day))
                rt.close_current_popup(driver,main)
                if (not fresh or fresh.top!=item["top"] or compact(fresh.lower)!=item["lower"]
                        or fresh.key[1]!=item["old"]
                        or f"{fresh.key[0].start_hour:02}–{fresh.key[0].end_hour:02}"!=item["time"]):
                    lines.append(f"{no} 番 {day} 日　明細變動，跳過")
                    continue
                item = fresh
            label = f"{item.no} 番 {item.name} · {item.day} 日"
            try:
                check()
                done = (item.no, item.name) in members and remove_one(driver, main, year, month, item, status, check)
            except Exception:
                lines.append(f"{label}　未確認，請勿重送。其餘 {len(approved)-index-1} 筆未執行。")
                break
            if done and verified is not None:
                verified.append([item.no,item.day])
            lines.append(label + ("　已回查，休息已刪、輪休及停休保留" if done else "　資料變動，跳過"))
        return {}, "\n".join(lines)
    finally:
        driver.quit()
