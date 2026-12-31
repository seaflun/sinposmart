"""Two-stage duty desk entry. Only confirmed provisional entries may be replaced."""
import calendar
import hashlib
import io
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import openpyxl
import rest_time_automation as rt
from app_core.overtime_browser import BaseReadError, background_driver, excel_rotation, revision_detail, sync_attendance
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
        rotation = excel_rotation(content,year,month,book)
        names = Counter(name for _, name, _ in members)
        numbers = Counter(no for no, _, _ in members)
        plans, skipped = [], []
        for no, name, kind in members:
            if kind not in ("幹部", "A班", "B班", "隊員") or names[name] != 1 or numbers[no] != 1:
                skipped.append(f"{no} 番　非正式人員或名冊重複")
                continue
            symbols = rotation.get((str(no),name))
            if not symbols:
                skipped.append(f"{no} 番　Excel 輪休基準表日期、姓名或假別不符")
                continue
            if correction:
                slots = {}
                for d in symbols:
                    if f"{d}號" in book.sheetnames:
                        hours = rt.read_duty_day_rest(book[f"{d}號"], str(no))
                        if hours or (correction=="schedule" and hours is not None):
                            slots[d] = hours
                rests = rt.group_rest_entries(slots, n)
            else:
                rests = [provisional(year, kind, d) for d, s in symbols.items() if not s]
            by_day = defaultdict(list)
            for entry in rests:
                by_day[entry.duty_day].append(entry)
            if correction=="schedule":
                for d in slots:
                    by_day.setdefault(d,[])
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

    def target_hours(self):
        return rest_slots(self.entries)

    def label(self):
        def span(e):
            return (("翌日 " if e.start_day!=e.duty_day else "") + f"{e.start_hour:02}–" +
                    ("翌日 " if e.end_day!=e.start_day else "") + f"{e.end_hour:02}")
        old = span(self.prior[0][0]) + " → " if self.action in ("replace","manual") else ""
        return f"{self.day}日 " + (self.symbol or old + "、".join(map(span, self.entries)))


def page_rows(driver, year, month):
    if rt.extract_base_month_from_text(rt.current_page_text(driver)) != (year, month):
        raise ValueError("月份不符")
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
    button.click()

    def matches(expected, *, original=False):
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
    if direct and review and any(i.get("byName") or i.get("settled") for i in review):
        if not current or any(current[0]!=i["role"] or compact(current[1][i["day"]-1])!=i["top"]
                              or compact(current[2][i["day"]-1])!=i["lower"] for i in review):
            raise ValueError("送出前勤務或假別已變動")
    if any(c.action in ("shorten","calendar") for c in rest):
        if not direct or not review or not month_safe(review,current,year,month):
            raise ValueError("校正後月休息時數不足或已變更")
        if any(c.action=="shorten" and not any(i["day"]==c.day and matches_review(c,i) for i in review) for c in rest):
            raise ValueError("未確認休4調整")
        for c in rest:
            if c.action=="calendar" and not any(i["day"]==c.day and (i.get("changes") or i.get("exact"))
                    and calendar_change(plan,current,[rt.RestPopupRow(e,h,None,ok) for e,h,ok in c.prior],i)==c
                    for i in review):
                raise ValueError("異動時段未確認")
    if any((compact(current[1][c.day-1]), compact(current[2][c.day-1])) != (c.top, c.lower) for c in rest):
        raise ValueError("休息來源變更")
    rows = popup(driver, name, year, month)
    if direct and review:
        for item in review:
            if not linked_hours_match(current,rows,item):
                raise ValueError("連動日期的休息明細已變動")
            if item.get("settled"):
                prior={d for d,v in enumerate(current[1][:item["day"]-1],1) if "休0" in compact(v)}
                if prior!=verified_zero_days(plan,current,rows,item):
                    raise ValueError("補回紀錄已變動")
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
                    raise RestPreflightError(c.day,"休息事由或明細已變更")
            if c.action=="manual" and old.entry.start_hour!=8 and not direct:
                raise ValueError("非暫排時段限勾選核對")
            if direct and old.delete_button is None:
                raise RestPreflightError(c.day,"休息列缺少唯一操作按鈕")
            if old.delete_button is None or (c.action=="replace" and saved != old.entry):
                raise ValueError("暫排無法確認")
            def consume_receipt():
                db.execute("DELETE FROM provisional WHERE id=?", (receipt,))
                db.commit()
            check()
            if direct and len(c.entries)==1:
                entry, = c.entries
                edit_single_rest(driver,old,entry,check,consume_receipt,
                                 month_days=calendar.monthrange(year+1911,month)[1])
                expected.subtract([old.key])
                expected.update([(entry,entry.hours,True)])
                rows = rt.wait_for_rest_popup(driver,year,month,+expected)
                continue
            consume_receipt()
            try:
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


def save_reviewed_rest(driver, db, year, month, plan, changes, check, review, rows, main, pair,
                       check_duty=None):
    name = plan[1]

    def verify_identity():
        if any(i.get("byName") for i in review):
            if not pair or any(not i.get("byName") or i.get("personId") or i["name"]!=name
                               or i["no"]!=plan[0] or i["role"]!=pair[0] for i in review):
                raise ValueError("勤務姓名、番號或職稱不符")
            link=rt.find_person_link(driver,"",target_name=name,strict_target_name=True)
            if compact(link.name)!=name or not re.fullmatch(r"[0-9]{1,32}",str(link.staff_no)):
                raise ValueError("勤務人員連結無法核對")
        if check_duty and any(item.get("role")=="分隊長" for item in review):
            link = rt.find_person_link(driver,"",target_name=name,strict_target_name=True)
            if pair[0]!="分隊長" or not all(check_duty(item,link.staff_no) for item in review):
                raise ValueError("勤務人員識別不符")

    verify_identity()
    try:
        save_person(driver,db,year,month,plan,changes,check,direct=True,review=review)
        return False
    except (rt.TimeoutException,rt.DutyBaseReadbackUnavailable):
        # A submission can have succeeded even when the browser did not acknowledge it.
        # Never click again. Verify all rows, including days outside this selection.
        check()
        expected = rt.rest_row_counts(rows)
        for change in changes:
            expected.subtract(change.prior)
            expected.update((entry,entry.hours,True) for entry in change.entries)
        if any(n<0 for n in expected.values()) or +expected==rt.rest_row_counts(rows):
            raise ValueError("無法確認校正前後差異")
        if driver.current_window_handle!=main:
            rt.close_current_popup(driver,main)
        if set(driver.window_handles)!={main}:
            raise ValueError("勤務視窗未確認")
        rt.select_base_month(driver,year,month,acknowledge_alerts=True)
        current = page_rows(driver,year,month).get(name)
        if not current or current[0]!=pair[0] or current[2]!=pair[2]:
            raise ValueError("人員或假別變動")
        verify_identity()
        check()
        refreshed = popup(driver,name,year,month)
        if rt.rest_row_counts(refreshed)!=+expected:
            raise ValueError("逾時後休息回查不符")
        rt.close_current_popup(driver,main)
        check()
        return True


def rest_slots(entries):
    return [h for entry in entries for h in range(rt.duty_relative_hour(entry.start_hour),
            rt.duty_relative_hour(entry.start_hour)+entry.hours)]


SHEET_LEAVE = {"○","⊙","△","補","公","消","喪","病","❤","連△","連○","連補","連公","連喪","連病","連❤"}


WHOLE_LEAVE = SHEET_LEAVE - {"○","⊙","連○"}


@dataclass(frozen=True)
class Revision:
    day: int
    top: str
    symbol: str
    before: tuple
    hours: tuple
    role: str
    original: str
    future_swap: bool = False
    open_sheet: bool = False
    attendance: bool = False

    def label(self):
        def span(hours):
            return f"休息 {hours[0]%24:02d}–{(hours[-1]+1)%24:02d}"
        before = span(self.before) if self.before else self.top
        if self.attendance:
            return f"{self.day:02d}日　{before} → {self.symbol}（依差勤第二列）"
        if self.open_sheet:
            after = self.symbol or "上班，"+span(self.hours)
            return f"{self.day:02d}日　{before} → {after}（結單前依 GSheet）"
        if self.future_swap:
            after = self.symbol or "上班，"+span(self.hours)
            return f"{self.day:02d}日　{before} → {after}（未來調假）"
        after = self.symbol or "上班，恢復"+span(self.hours)
        return f"{self.day:02d}日　{before} → {after}（原排 {self.original or '上班'}）"


def revision_items(plan,pair,baseline,year,month,protected,allow_future_swap=False,public_days=(),*,today=None,open_sheet=False,attendance=False):
    from datetime import datetime,timedelta,timezone
    if today is None:
        today = int((datetime.now(timezone(timedelta(hours=8)))-timedelta(hours=8)).strftime("%Y%m%d"))
    no,name,kind,symbols,by_day = plan
    if not pair or (pair[0] not in ("隊員","小隊長","副小隊長","分隊長","副分隊長")
                    or (pair[0]=="隊員")!=(kind!="幹部")):
        return (),["姓名或職稱無法唯一核對"]
    role,top,lower = pair[:3]
    choices,blocked = [],[]
    allowed = {"","△","○","⊙","連△","連○"}
    for d,target in symbols.items():
        actual = compact(top[d-1])
        # A plain full-day approval wins even when the roster still matches the first row.
        approved = compact(lower[d-1])
        # 差勤整日假別不帶勤務列的「連」。保留連假與時數，不產生移除前綴的校正。
        if (attendance and approved in WHOLE_LEAVE and actual in WHOLE_LEAVE
                and actual=="連"+approved and not by_day.get(d)
                and target in (actual,approved)):
            continue
        if (attendance and approved in WHOLE_LEAVE and actual in WHOLE_LEAVE
                and actual not in (approved,"連"+approved) and d not in protected and not by_day.get(d)
                and (year+1911)*10000+month*100+d>=today):
            choices.append(Revision(d,actual,approved,(),(),role,target,open_sheet=open_sheet,attendance=True))
            continue
        resize = (open_sheet and year>=116 and not target and actual in ("休2","休4")
                  and actual!=f"休{provisional(year,kind,d).hours}")
        if actual==target or (not target and re.fullmatch(r"休\d+",actual) and not resize):
            continue
        proof = baseline.get(str(d))
        slots = rest_slots(by_day.get(d,[]))
        reason = ""
        date = (year+1911)*10000+month*100+d
        if (str(d) in public_days and target=="連公" and actual=="連補" and lower[d-1]=="公8"
                and not slots and proof and proof[1]==actual and not proof[2]):
            choices.append(Revision(d,actual,target,(),(),role,proof[0]))
            continue
        if date<today:
            reason = "已過日期"
        elif lower[d-1].strip() or d in protected:
            reason = "差勤、停休或人工異動"
        elif open_sheet and date>today:
            # In the open preplan window the sheet replaces the ownership snapshot,
            # but only a whole leave or a verified provisional rest may be changed.
            entry = provisional(year,kind,d)
            hours = tuple(rest_slots([entry]))
            if resize and by_day.get(d)==[entry]:
                before = tuple(range(8,8+int(actual[1])))
                choices.append(Revision(d,actual,"",before,hours,role,actual,open_sheet=True))
                continue
            if (actual not in SHEET_LEAVE and actual!=f"休{entry.hours}" or
                    target and (target not in SHEET_LEAVE or slots) or
                    not target and (actual not in SHEET_LEAVE or by_day.get(d)!=[entry])):
                reason = "預排假別或休息時段待核"
            else:
                choices.append(Revision(d,actual,target,hours if actual.startswith("休") else (),
                                        () if target else hours,role,actual,open_sheet=True))
                continue
        elif not proof:
            # A legacy month has no proof of ownership. Never infer an exception for
            # a stale snapshot, an ordinary leave, or a different shift/time.
            if allow_future_swap is True and date>today and str(d) not in baseline:
                entry = provisional(year,kind,d)
                hours = tuple(rest_slots([entry]))
                if actual=="○" and target=="" and by_day.get(d)==[entry]:
                    choices.append(Revision(d,actual,target,(),hours,role,"",future_swap=True))
                    continue
                if actual==f"休{entry.hours}" and target=="○" and not by_day.get(d):
                    choices.append(Revision(d,actual,target,hours,(),role,"",future_swap=True))
                    continue
            reason = "無已驗證預排快照"
        elif proof[1]!=actual:
            reason = "勤務與上次回查不同，可能已人工修改"
        elif target not in allowed or proof[0] not in allowed or actual not in allowed|{"休2","休3","休4"}:
            reason = "公假或特殊假別"
        elif ((not target and (len(by_day.get(d,[]))!=1 or len(slots) not in (2,3,4)))
              or (target and slots) or (not proof[0] and actual!=f"休{len(proof[2])}")):
            reason = "休息時段不明或衝突"
        elif not target and not proof[0]:
            reason = "請用休息時間校正"
        if reason:
            blocked.append(f"{d:02d}日 {actual or '空白'} → {target or '上班'} · {reason}")
        else:
            choices.append(Revision(d,actual,target,tuple(proof[2]),tuple(slots),role,proof[0]))
    return tuple(choices),blocked


def save_schedule(driver,db,year,month,plan,review,pair,check,*,revision=False,before_write=None):
    """One person's confirmed workday/rotation changes. Never retry a write."""
    from app_core.overtime_browser import table_rows

    no,name,_,symbols,by_day = plan
    days = len(symbols)
    main = driver.current_window_handle
    if not pair or not review or days!=calendar.monthrange(year+1911,month)[1]:
        raise ValueError("無法核對 Excel 輪休基準表或勤務列")
    role,top,lower = pair[:3]
    expected = dict(enumerate(top,1))
    edits,remove,insert = {},{},{}
    for item in review:
        d,target = item["day"],item["target"]
        sheet_edit=revision and item.get("open_sheet") is True
        allowed=SHEET_LEAVE|{""} if sheet_edit else (("","○","⊙","△","連△","連○") if revision else ("","○"))
        attendance=(revision and item.get("attendance") is True and expected[d] in WHOLE_LEAVE
                    and target in WHOLE_LEAVE and expected[d] not in (target,"連"+target)
                    and target==lower[d-1]==item["lower"])
        conversion=revision and not sheet_edit and target=="連公" and expected[d]=="連補" and lower[d-1]=="公8" and item["lower"]=="公8"
        if (item["no"]!=no or item["name"]!=name or (not revision and not item.get("personId")) or item["role"]!=role
                or d in edits or (not attendance and symbols[d]!=target) or expected[d]!=item["top"]
                or not (conversion or attendance) and (target not in allowed
                                       or lower[d-1] or item["lower"])
                or (d not in by_day and not (revision and target))):
            raise ValueError("身分、班表或勤務已變動")
        old_leave = attendance or conversion or revision and expected[d] in (SHEET_LEAVE if sheet_edit else ("○","⊙","△","連△","連○"))
        if old_leave and target:
            if by_day.get(d) or item["hours"] or item["before"]!="none":
                raise ValueError("假別時段不符")
            edits[d] = target
            continue
        if sheet_edit and not target and expected[d] in ("休2","休4"):
            planned = provisional(year,plan[2],d)
            prior = rt.build_entry(d,8,8+int(expected[d][1]),days)
            if (year<116 or (role=="隊員")!=(plan[2]=="隊員") or planned==prior
                    or by_day.get(d)!=[planned] or item["before"]!=rest_slots([prior])
                    or item["hours"]!=rest_slots([planned])):
                raise ValueError("預排休息時段不符")
            remove[d],insert[d] = prior,planned
            edits[d] = ""
            continue
        slots = item["before"] if target else item["hours"]
        if (not isinstance(slots,list) or len(slots) not in (2,3,4) or not 8<=slots[0]<=slots[-1]<32
                or slots!=list(range(slots[0],slots[0]+len(slots)))):
            raise ValueError("休息時段不明")
        entry = rt.build_entry(d,slots[0]%24,(slots[-1]+1)%24,days)
        if target:
            if expected[d]!=f"休{len(slots)}" or by_day.get(d) or item["hours"]:
                raise ValueError("輪休日有其他原排")
            remove[d] = entry
        else:
            if (not old_leave and expected[d]!="○") or item["before"]!="none" or by_day[d]!=[entry]:
                raise ValueError("上班日原排不符")
            insert[d] = entry
        edits[d] = target

    def inspect():
        check()
        rt.select_base_month(driver,year,month,acknowledge_alerts=True)
        current = page_rows(driver,year,month).get(name)
        if (not current or current[0]!=role or current[2]!=lower or list(expected.values())!=current[1]
                or rt.read_monthly_base_row(driver,name,days)!=expected):
            raise ValueError("勤務基準表回查不符")
        rows = popup(driver,name,year,month)
        raw = table_rows(driver)
        for d in edits:
            details = [r for r in raw if len(r)>=3 and r[2].isdigit() and int(r[2])==d]
            rests = [r for r in rows if r.entry.duty_day==d]
            if expected[d]=="":
                if details or rests:
                    raise ValueError("當日仍有明細")
                continue
            if len(details)!=1 or len(details[0])<7 or details[0][6].strip():
                raise ValueError("明細非唯一或有註記")
            row = details[0]
            if revision and not expected[d].startswith("休"):
                if rests or not revision_detail(expected[d],row):
                    raise ValueError("假別明細不符")
            elif expected[d]=="○":
                if rests or row[1]!="輪休" or row[3:6]!=["08","20","8"]:
                    raise ValueError("輪休明細不符")
            else:
                entry = (insert[d] if d in insert and expected[d]==f"休{insert[d].hours}" else remove[d])
                if (row[1]!="休息" or len(rests)!=1 or rests[0].key!=(entry,entry.hours,True)
                        or d in remove and rests[0].delete_button is None):
                    raise ValueError("休息明細不符")
        return rows

    def return_to_month():
        if driver.current_window_handle!=main:
            rt.close_current_popup(driver,main)

    def read_after_write():
        # Only repeat observation, never the save, delete or insert.
        for attempt in range(2):
            try:
                fresh = inspect()
                if rt.rest_row_counts(fresh)!=+counts:
                    raise ValueError("休息清單回查不符")
                return fresh
            except (ValueError,rt.TimeoutException):
                return_to_month()
                if attempt or not before_write:
                    raise

    rows = inspect()
    if before_write:
        try:
            before_write()
        except Exception:
            return_to_month()
            raise
    counts = rt.rest_row_counts(rows)
    def refresh():
        rt.wait_for_rest_popup(driver,year,month,+counts)
        rt.close_current_popup(driver,main)
        return read_after_write()

    check()
    db.executemany("DELETE FROM provisional WHERE id=?",[(key(year,month,name,d),) for d in edits])
    db.commit()
    for d,entry in remove.items():
        old, = [r for r in rows if r.entry==entry]
        check()
        try:
            old.delete_button.click()
        except rt.UnexpectedAlertPresentException:
            pass
        rt.wait_for_alert_if_any(driver)
        counts.subtract([old.key])
        expected[d] = ""
        rows = refresh()
    # Resizing a rest uses only the detail controls. Never save a blank day.
    base_edits = {d:v for d,v in edits.items() if d not in remove or d not in insert}
    if base_edits:
        rt.close_current_popup(driver,main)
        check()
        if rt.read_monthly_base_row(driver,name,days)!=expected:
            raise ValueError("儲存前資料已變動")
        rt.fill_monthly_base_row(driver,name,base_edits,days)
        expected.update(base_edits)
        if rt.read_monthly_base_row(driver,name,days)!=expected:
            raise ValueError("非預期欄位變動")
        check()
        rt.click_person_row_save(driver,name)
        read_after_write()
    for d,entry in insert.items():
        check()
        rt.fill_and_insert_entry(driver,entry)
        counts.update([(entry,entry.hours,True)])
        expected[d] = f"休{entry.hours}"
        refresh()
    rt.close_current_popup(driver,main)


def run_team(auth, path, year, month, correction, approved, status, check, ledger, protected=None,
             verified=None, check_duty=None, readback=None, office_rule=None, baseline=None, check_source=None, smart_notes=None, smart_observed=None):
    """A preview never submits. A confirmed run can only perform the exact reviewed changes."""
    check()
    status("核對名冊與來源月份…")
    if correction=="schedule" and not approved:
        raise ValueError("須先確認勾選的班表差異")
    revision = correction=="revision"
    confirmed_days = []
    from_sheet = isinstance(path,list) and (correction is False or revision)
    plans, lines = (path,[]) if from_sheet else source(path, year, month, "schedule" if revision else correction)
    if not plans:
        return {}, "\n".join(lines or ["沒有可確認的正式名冊"])
    ledger.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(ledger)
    driver = None
    preview = {}
    completed = 0
    checked_people = 0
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
        status("同步基準表差勤")
        sync_attendance(driver, year, month, check)
        main = driver.current_window_handle
        pairs = page_rows(driver, year, month)
        if from_sheet:
            plans = []
            for no,name,symbols in path:
                pair = pairs.get(name)
                if not pair or pair[0] not in ("分隊長","副分隊長","小隊長","副小隊長","隊員"):
                    lines.append(f"{no} 番 {name}　姓名連結或職稱無法唯一確認，跳過")
                    continue
                kind = "隊員" if pair[0]=="隊員" else "幹部"
                rests = {d:[provisional(year,kind,d)] for d,symbol in symbols.items() if not symbol}
                plans.append((no,name,kind,symbols,rests))
        original_plans = plans
        pending_days = {}
        allow_future_swap = revision and (office_rule or {}).get("allowFutureSwap") is True
        open_sheet = bool(revision and from_sheet and (office_rule or {}).get("cutoff"))
        if correction is False or revision:
            initial = []
            for no,name,kind,symbols,rests in plans:
                try:
                    rule = office_rule or {}
                    if "adjacent" in rule:
                        edges = rule["adjacent"].get(name,{})
                        rule = dict(rule,previous=edges.get("previous"),following=edges.get("following"))
                    pending = set()
                    planned = office_initial(symbols,year,month,rule,pending=pending)
                except ValueError as exc:
                    if smart_notes is not None:
                        smart_notes.append(dict(name=name,day=0,reason=str(exc)))
                    lines.append(f"{no} 番 {name}　{exc}，該員跳過")
                    continue
                if pending:
                    pending_days[name] = pending
                    dates = "、".join(map(str,sorted(pending)))
                    lines.append(f"{no} 番 {name}　{dates} 日 跨月內勤連假待核，略過這些日期")
                    if smart_notes is not None:
                        smart_notes.extend(dict(name=name,day=d,reason="跨月內勤連假待核") for d in sorted(pending))
                initial.append((no,name,kind,planned,rests))
            plans = initial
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
            if approved is None and pair and (pair[0] in ("分隊長","副分隊長","小隊長","副小隊長")
                                              if plan[2]=="幹部" else pair[0]=="隊員"):
                checked_people += 1
            if revision:
                from app_core.overtime_browser import table_rows
                if smart_observed is not None and pair and (pair[0]=="隊員")==(plan[2]!="幹部"):
                    smart_observed[name]=[no,pair[0],list(pair[1]),list(pair[2]),
                                          [symbols[d] for d in range(1,len(symbols)+1)]]
                candidates = {d:s for d,s in symbols.items() if d not in pending_days.get(name,())}
                review_plan = (no,name,plan[2],candidates,plan[4])
                options,blocked = revision_items(review_plan,pair,(baseline or {}).get(name,{}),year,month,
                                                 (protected or {}).get(name,[]),allow_future_swap,
                                                 (office_rule or {}).get("publicConversions",{}).get(name,[]),
                                                 **({"attendance":True} if (office_rule or {}).get("attendanceLeave") else {}),
                                                 **({"open_sheet":True} if open_sheet else {}))
                if options:
                    records = popup(driver,name,year,month)
                    raw = table_rows(driver)
                    rt.close_current_popup(driver,main)
                    eligible = []
                    for c in options:
                        details = [r for r in raw if len(r)>=3 and r[2].isdigit() and int(r[2])==c.day]
                        rest = [r for r in records if r.entry.duty_day==c.day]
                        valid = len(details)==1 and revision_detail(c.top,details[0])
                        if c.before:
                            valid = (valid and len(rest)==1 and rest[0].delete_button is not None
                                     and rest[0].key[1:]==(len(c.before),True)
                                     and rest_slots([rest[0].entry])==list(c.before))
                        elif rest:
                            valid = False
                        if valid:
                            eligible.append(c)
                        else:
                            blocked.append(f"{c.day:02d}日 明細或註記待核")
                    options = eligible
                if approved is None:
                    if options:
                        preview[no,name] = tuple(options)
                    if smart_notes is not None:
                        for reason in blocked:
                            day=re.match(r"(\d+)日",reason)
                            smart_notes.append(dict(name=name,day=int(day[1]) if day else 0,reason=reason,
                                advisory=any(s in reason for s in ("已過日期","無已驗證預排快照","差勤、停休或人工異動"))))
                    if blocked:
                        lines.append(f"{no} 番 {name}　待確認："+"、".join(blocked))
                    continue
                chosen = approved[no,name]
                if not chosen or not all(c in options for c in chosen):
                    lines.append(f"{no} 番 {name}　勤務或保護條件已變動，該員跳過")
                    continue
                review = [dict(no=no,name=name,role=c.role,day=c.day,target=c.symbol,top=c.top,open_sheet=c.open_sheet,
                               attendance=c.attendance,
                               lower=c.symbol if c.attendance else "公8" if c.symbol=="連公" and not c.open_sheet else "",
                               before=list(c.before) if c.before else "none",hours=list(c.hours)) for c in chosen]
                try:
                    check()
                    if not open_sheet:
                        check_source()
                    save_schedule(driver,db,year,month,plan,review,pair,check,revision=True,
                                  **({"before_write":check_source} if open_sheet else {}))
                except Exception as exc:
                    if driver.current_window_handle!=main:
                        rt.close_current_popup(driver,main)
                    safe = {"勤務基準表回查不符","當日仍有明細","明細非唯一或有註記","假別明細不符",
                            "休息明細不符","休息清單回查不符","預排休息時段不符","儲存前資料已變動",
                            "非預期欄位變動","身分、班表或勤務已變動","來源已變動","假別時段不符"}
                    reason = str(exc) if str(exc) in safe else {
                        "sheet_changed":"調假表或結單時間已變更"}.get(str(exc),"勤務或來源核對未完成")
                    dates = "、".join(str(c.day) for c in chosen)
                    lines.append(f"{no} 番 {name}　{dates}日 {reason} · 異動未確認，已停止。請先回查，勿重送。")
                    break
                confirmed_days.extend([name,c.day,list(c.hours)] for c in chosen)
                completed += 1
                lines.append(f"{no} 番 {name}　已回查 "+"、".join(str(c.day) for c in chosen)+" 日")
                continue
            if correction=="schedule":
                review = approved[no,name]
                dates = "、".join(str(i["day"]) for i in review)
                status(f"班表差異校正 {no} 番 {dates} 日")
                try:
                    save_schedule(driver,db,year,month,plan,review,pair,check)
                except Exception as exc:
                    lines.append(f"{no} 番 {dates} 日 · {type(exc).__name__} · 班表、勤務或回查未確認，已停止。請重查，勿重送。")
                    break
                if verified is not None:
                    verified.extend([no,item["day"]] for item in review)
                completed += 1
                lines.append(f"{no} 番 {dates} 日　已回查班表差異與休息")
                continue
            rows = []
            if pair:
                rows = popup(driver, name, year, month)
                rt.close_current_popup(driver, main)
            saved = saved_entries(db, year, month, name, len(symbols))
            blocked = pending_days.get(name,()) if correction is False else (protected or {}).get(name,[])
            reviewed=approved[no,name] if correction=="rest" and approved is not None else ()
            changes, line = compare(plan, pair, rows, saved, correction, blocked, review=reviewed)
            if correction is False:
                converted = [d for d,s in symbols.items() if s.startswith("連")]
                blanks = {c.day for c in changes if c.action=="leave"}
                if any(d not in blanks and (not pair or compact(pair[1][d-1])!=symbols[d]) for d in converted):
                    lines.append(f"{no} 番 {name}　內勤連假與既有紀錄衝突，該員跳過")
                    continue
            if correction=="rest" and approved is not None:
                chosen = {item["day"]:item for item in reviewed}
                changes = tuple(c for c in changes if c.day in chosen and not chosen[c.day].get("changes") and not chosen[c.day].get("exact") and pair[0]==chosen[c.day]["role"]
                                and matches_review(c,chosen[c.day]))
                for item in reviewed:
                    if (item.get("changes") or item.get("exact")) and not symbols[item["day"]]:
                        candidate = calendar_change(plan,pair,rows,item)
                        if candidate:
                            changes += (candidate,)
                if any(d not in chosen or v["day"] not in chosen[d].get("partners",[chosen[d].get("partner")])
                       for v in reviewed for d in v.get("partners",[v.get("partner")]) if d):
                    raise ValueError("未休及補回須一併校正")
                changes=tuple(sorted(changes,key=lambda c:not chosen[c.day].get("repayment")))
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
                    if save_reviewed_rest(driver,db,year,month,plan,changes,check,reviewed,rows,main,pair,check_duty):
                        lines.append(f"{no} 番　逾時後重新查詢相符，未重送")
                else:
                    save_person(driver, db, year, month, plan, changes, check)
            except RestPreflightError as exc:
                index = next(i for i,c in enumerate(changes) if c.day==exc.day)
                earlier = "、".join(str(c.day) for c in changes[:index])
                later = "、".join(str(c.day) for c in changes[index+1:])
                line = f"{no} 番　{exc.day} 日 · {exc}，本次修改未送出。"
                if changes[index].action=="calendar":
                    line += "同日其他時段請回查。"
                if earlier:
                    line += f"{earlier} 日請回查，勿重送。"
                if later:
                    line += f"{later} 日尚未執行。"
                lines.append(line)
                break
            except Exception as exc:
                dates = "、".join(str(c.day) for c in changes)
                lines.append(f"{no} 番 {name}　{dates} 日 · {type(exc).__name__} · 登打或回查未確認，已停止。可能部分寫入，請重查，勿重送。")
                break
            if correction=="rest" and verified is not None:
                verified.extend([no,c.day] for c in changes)
            if correction is False:
                confirmed_days.extend([name,c.day,rest_slots(c.entries)] for c in changes)
            completed += 1
            lines.append(f"{no} 番 {name}　已回查 {len(changes)} 日")
        heading = (f"預計登打 {len(preview)} 人，共 {sum(map(len, preview.values()))} 人日" if approved is None
                   else f"回查完成 {completed}／{len(approved)} 人")
        if revision and approved is None:
            heading = f"預排異動 {len(preview)} 人，共 {sum(map(len,preview.values()))} 筆可選"
            if not baseline and not open_sheet:
                lines.insert(0,"無預排快照，只能勾選已核對的未來輪休與上班互換。" if allow_future_swap else
                             "沒有已驗證的預排快照，僅列出差異，不能覆寫既有勤務。")
        if readback is not None and approved is None:
            readback["checkedPeople"] = checked_people
        if readback is not None and approved and (completed or revision):
            def read_first_rows():
                check()
                status("重新讀取勤務基準表第一列…")
                rt.select_base_month(driver, year, month, acknowledge_alerts=True)
                pairs = page_rows(driver, year, month)
                # The roster includes skipped members. Only a uniquely matched duty row is observed.
                roster = path if from_sheet else [(no,name,symbols) for no,name,_,symbols,_ in original_plans]
                reference = [[no,name,[symbols[i] for i in range(1,len(symbols)+1)]]
                             for no,name,symbols in roster]
                first = []
                for no,name,kind,_,_ in original_plans:
                    pair = pairs.get(name)
                    if pair and (pair[0] in ("分隊長","副分隊長","小隊長","副小隊長")
                                 if kind=="幹部" else pair[0]=="隊員"):
                        first.append([no,name,list(pair[1])])
                observed = {name:top for _,name,top in first}
                targets = {name:dict(symbols) for _,name,_,symbols,_ in plans}
                if revision and approved:
                    for (_,name),changes in approved.items():
                        for change in changes:
                            if change.attendance:
                                targets[name][change.day]=change.symbol
                verified_days = [[name,day,hours] for name,day,hours in confirmed_days if name in observed
                                 and observed[name][day-1]==(targets[name][day] or f"休{len(hours)}")]
                return first,reference,verified_days
            try:
                for attempt in range(2):
                    try:
                        first,reference,verified_days = read_first_rows()
                    except (ValueError,BaseReadError,rt.TimeoutException):
                        if attempt or not open_sheet:
                            raise
                        continue
                    if not open_sheet or len(verified_days)==len(confirmed_days):
                        break
                if len(verified_days)!=len(confirmed_days):
                    lines.append("部分日期回讀未確認，請使用查詢勤務系統，勿重送。")
                readback.update(firstRows=first,reference=reference,confirmedDays=verified_days)
            except Exception:
                lines.append("第一列回讀未確認，請使用查詢勤務系統，勿重送。")
            else:
                from app_core.overtime_browser import preview_leave
                try:
                    readback["leaveAtEight"] = preview_leave(driver,year,month,first,check)
                except Exception:
                    lines.append("勤務第一列已讀取，請假時段尚待查詢。")
        return preview, "\n".join([heading, *lines])
    except BaseReadError:
        raise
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
    content = path if isinstance(path,bytes) else path.read_bytes()
    book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        if rt.workbook_date_info(book) != (year, month, calendar.monthrange(year+1911, month)[1]):
            raise ValueError
        members = roster(book)
        rotation = excel_rotation(content,year,month,book)
    finally:
        book.close()
    names = Counter(name for _, name, _ in members)
    numbers = Counter(no for no, _, _ in members)
    return {(no,name):rotation[str(no),name] for no,name,kind in members if (str(no),name) in rotation
            if kind in ("幹部", "隊員", "A班", "B班") and names[name] == numbers[no] == 1
            and re.fullmatch(r"[\u3400-\u9fffA-Za-z·・]{1,20}", name)}


def protected_rows(driver, day):
    from app_core.overtime_browser import table_rows
    return tuple(sorted(tuple(row[:8]) for row in table_rows(driver)
                        if len(row) >= 7 and row[2].isdigit() and int(row[2]) == day and row[1] != "休息"))


def candidate(no, name, pair, day, rows, other):
    role, top, lower = pair[:3]
    value = compact(top[day-1])
    if (not re.fullmatch(r"連?[○⊙](?:停[0-9]+)*休[0-9]+(?:停[0-9]+)*", value)
            or not re.fullmatch(r"(?:停\d+)*",compact(lower[day-1])) or "實習" in role):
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
        target.delete_button.click()
    except Exception:
        # A lost response can still mean a committed change. Never click twice.
        pass
    rt.wait_for_alert_if_any(driver)
    rt.close_current_popup(driver, main)
    pair, after, protected = fresh()
    role,top,lower=pair[:3]
    rt.close_current_popup(driver, main)
    if (role != item.role or compact(top[item.day-1]) != without_rest(item.top)
            or lower[item.day-1] != item.lower or protected != item.other or rt.rest_row_counts(after) != +expected):
        raise ValueError("刪除後回查不符")
    return True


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
        rt.select_base_month(driver, year, month, acknowledge_alerts=True)
        status("同步基準表差勤")
        sync_attendance(driver, year, month, check)
        main = driver.current_window_handle
        if approved is None:
            pairs = page_rows(driver, year, month)
            for no, name in members:
                check()
                pair = pairs.get(name)
                if not pair:
                    lines.append(f"{no} 番　姓名無法唯一比對")
                    continue
                days = [i for i, cell in enumerate(pair[1], 1)
                        if members[no,name].get(i) in ("○","⊙") and members[no,name][i] in cell and re.search(r"休\s*\d", cell)]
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
                symbol = members.get((no,name),{}).get(day)
                if symbol not in ("○","⊙") or symbol not in item["top"]:
                    lines.append(f"{no} 番 {day} 日　Excel 未確認輪休，跳過")
                    continue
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
