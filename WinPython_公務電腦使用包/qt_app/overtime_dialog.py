"""Automatic duty desk discovery and background processing for NAS overtime requests."""
from dataclasses import asdict, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import calendar
import base64
import hashlib
import json
import os
import sys
import subprocess
import re
import threading
import time

from PySide6.QtCore import QObject, QTimer

from app_core.overtime import Person, audit, defaults, pending_days, reports, rest_days, hourly_kind


def collect(*args, **options):
    from app_core.overtime_browser import collect as query
    return query(*args, **options)


def personal(*args, **options):
    from app_core.overtime_browser import personal as verify
    return verify(*args, **options)


def restore_person(raw):
    values = {f.name: raw[f.name] for f in fields(Person) if f.name not in ("attendance_checked","rest_changes","rest_sheet","hourly_leave","duty_slots","public_leave","notices","duty_hours","overtime_hours","basic_hours")}
    for key in ("duty_hours","overtime_hours","basic_hours"):
        values[key] = raw.get(key)
    values["attendance_checked"] = dict(raw.get("attendance_checked",{}))
    values["rest_changes"] = raw.get("rest_changes",[])
    values["rest_sheet"] = raw.get("rest_sheet",[])
    values["public_leave"] = raw.get("public_leave", {})
    values["notices"] = raw.get("notices", {})
    for key in ("hourly_leave","duty_slots"):
        values[key] = raw.get(key,{})
    for k in ("hourly_leave","duty_slots","plan","stats","details","approvals","public_leave","notices"):
        values[k] = {int(d): v for d, v in values[k].items()}
    person = Person(**values)
    person._history = raw.get("historyCodes",{})
    return person


def covered_stops(p, day):
    """Only skip forms whose duty periods are uniquely accounted for by statistics."""
    rows = p.stats.get(day,[])
    if not rows:
        return set()
    details = [(span,str(h)) for kind,span,h,_ in p.details.get(day,[]) if kind=="停休"]
    periods = []
    used = set()
    for span,h in details:
        m = re.fullmatch(r"(\d{1,2})[-–~～](\d{1,2})",re.sub(r"翌日|:00|\s","",span))
        if not m or not h.isdecimal() or not 0<int(h)<=24:
            return set()
        a,b = map(int,m.groups())
        slots = {(a+i)%24 for i in range(int(h))}
        if a>=24 or b>24 or (a+int(h))%24!=b%24 or used & slots:
            return set()
        used.update(slots)
        periods.append((a,b%24))
    hours = [int(h) for _,h in details]
    total = sum(hours)
    if not total or any(sum(map(int,re.findall(r"停(\d+)",cells[day-1])))!=total for cells in (p.top,p.lower)):
        return set()
    if len(rows)==1 and rows[0][0]==total:
        paid = rows[0][1]
        if type(paid)!=int or not 0<=paid<=total:
            return set()
        # Mixed totals cover all periods only if there is exactly one paid subset.
        ways = {0:1}
        for h in hours:
            for n,count in list(ways.items()):
                ways[n+h] = ways.get(n+h,0)+count
        return set(periods) if ways.get(paid)==1 else set()
    grouped = {}
    for h,paid in rows:
        if type(h)!=int or type(paid)!=int or paid not in (0,h):
            return set()
        grouped.setdefault(h,[]).append(paid)
    if any(hours.count(h)!=len(amounts) or len(set(amounts))!=1 for h,amounts in grouped.items()):
        return set()
    return {span for span,h in zip(periods,hours) if h in grouped}


def personal_stop_days(p, days):
    return {d for d in days if not (covered:=covered_stops(p,d)) or
            len(covered)!=sum(row[0]=="停休" for row in p.details.get(d,[]))}


def stop_checks(p):
    """Resolve uniform usage from statistics and matching duty detail before personal lookup."""
    days = pending_days(p)
    if p.role != "分隊長":
        for d,rows in p.stats.items():
            approved = p.approvals.get(d,[])
            paid = sum(a[0] for a in approved if a[1]=="超勤加班費")
            detail = [str(h) for kind,_,h,_ in p.details.get(d,[]) if kind=="停休"]
            if not approved and d in days and not personal_stop_days(p,{d}):
                days.discard(d)
            elif not approved:
                # pending_days already checks the two rows, detail total and paid allocation.
                if not detail or any(not h.isdigit() or int(h)<=0 for h in detail):
                    days.add(d)
            elif len(rows)!=1 or tuple(rows[0])!=(sum(a[0] for a in approved),paid):
                days.add(d)
    return days


def estimated_days(p, prior):
    """Reconcile freshly retrieved statistics with the server's unassigned monthly total."""
    balance = prior.get("stopBalance")
    if not balance:
        return set()
    missing = {int(d):h for d,h in balance["hours"].items()}
    remaining = balance["comp"]
    before = {int(d):rows for d,rows in prior["stats"].items()}
    if before.keys()-p.stats.keys():
        return set()
    confirmed = set()
    for day,rows in p.stats.items():
        if day not in missing:
            if list(map(tuple,rows))!=list(map(tuple,before.get(day,[]))):
                return set()
            if (not p.details and not p.approvals.get(day) and len(rows)==1
                    and rows[0][1] in (0,rows[0][0])):
                confirmed.add(day)
            continue
        hours = missing.pop(day)
        if (len(rows)!=1 or rows[0][0]!=hours or type(rows[0][1])!=int
                or not 0<=rows[0][1]<=hours):
            return set()
        remaining -= hours-rows[0][1]
    if not 0<=remaining<=sum(missing.values()):
        return set()
    return confirmed | (set(missing) if remaining in (0,sum(missing.values())) else set())


def refresh_stop_statistics(requests, auth, year, month, progress, cancelled, directory):
    if auth or not directory:
        if progress:
            progress("比對人員停休統計表")
        read_stop_statistics(requests,auth,year,month,cancelled)
        return
    # Autonomous polling can have a verified staff directory but no current officer.
    # Restrict each personal duty session to the same employee's rows.
    from app_core.credential_repository import create_default_credential_repository
    saved = create_default_credential_repository().load()
    identities = identity_map(saved.accounts,identity_seed()) if saved.can_persist and not saved.invalid_file else {}
    for index,(p,days) in enumerate(requests):
        if cancelled():
            raise InterruptedError
        if progress:
            progress(("statistics",index,len(requests),str(p.number or "")))
        credentials = saved_person(saved,p.name) if (directory.get(p.name)
                        and identities.get(p.name)==directory[p.name]) else None
        selected = {p.name:credentials} if credentials else {}
        read_stop_statistics([(p,days)],selected,year,month,cancelled)


def read_stop_statistics(requests, auth, year, month, cancelled):
    from app_core.overtime_browser import background_driver, query_statistics
    from duty_rehearsal import login, query_authenticated_person_name
    from rest_time_automation import current_login_name
    if cancelled():
        raise InterruptedError
    copies = [Person(p.name,p.role,[],[]) for p,days in requests]
    prefix = "停休統計補查未確認"
    for p,days in requests:
        p.warnings = [w for w in p.warnings if not w.startswith(prefix)]
    try:
        if not auth or len({p.name for p in copies})!=len(copies):
            raise ValueError("identity")
        leader, credentials = next(iter(auth.items()))
        driver = background_driver()
        try:
            login(driver,*credentials)
            actual = current_login_name(driver) or query_authenticated_person_name(driver,credentials[0])
            if not actual or "".join(actual.split())!=leader:
                raise ValueError("identity")
            query_statistics(driver,copies,year,month,only_selected=True,cancelled=cancelled)
        finally:
            driver.quit()
    except InterruptedError:
        raise
    except Exception:
        for p,days in requests:
            p.warnings.append(prefix+"，保留原統計")
        return
    for (p,days),fresh in zip(requests,copies):
        for d in sorted(days):
            if fresh.stats.get(d):
                p.stats[d] = fresh.stats[d]
            else:
                p.warnings.append(prefix+f"：{d} 日未見統計列")


def snapshot(p, month, rule):
    summary, _ = audit(p, rule)
    gaps, capacity, notes = rest_days(p, rule)
    evidence = {"historyCodes":p._history} if getattr(p,"_history",None) else {}
    return dict(asdict(p), **evidence, pending=sorted(stop_checks(p)), summary=summary,
                reports=list(reports(p, month, rule)), gaps=gaps, capacity=capacity, notes=notes)


def receive_book(send, task):
    content = bytearray()
    digest = None
    try:
        while True:
            part = send(dict(action="book", job=task["job"], lease=task["lease"], offset=len(content)))
            chunk = base64.b64decode(part["chunk"], validate=True)
            if digest is None:
                digest, size = part["digest"], part["size"]
            if not chunk or part["digest"] != digest or part["size"] != size or not 0 < size <= 16*1024*1024:
                raise ValueError
            content.extend(chunk)
            if len(content) >= size:
                if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError
                return bytes(content)
    except Exception as exc:
        raise ValueError("book") from exc


def fixed_workbook(year, month):
    for address in ("10.18.65.30", "100.114.126.58"):
        root = Path(rf"\\{address}\nas\公務同仁用資料夾\☆★勤務表家★☆")
        candidate = root / str(year) / f"{month}月" / f"新坡勤務表{year}年{month}月.xlsm"
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def approved_refresh(task, person):
    # Only the operator-approved snapshot is eligible. Normal web jobs never carry this field.
    source = task.get("refreshSource")
    end = task.get("refreshUntil")
    if (not isinstance(source,str) or not re.fullmatch("[0-9a-f]{32}",source)
            or type(end)!=int or not time.time()<end<=time.time()+600):
        return False
    scope = "|".join((source,task["month"],str(person.number),person.name))
    return hashlib.sha256(scope.encode()).hexdigest()=="24136694dfc2e5a1ba55c33cbc9769e2e33edf3f1defa2e3e3a69c705393b3c1"


def identity_map(accounts, key):
    """Only the stable account identifier enters the keyed digest, never the password or shift number."""
    import hmac
    from collections import Counter
    pairs = [("".join(str(r.get("name") or r.get("person_name") or "").split()),
              str(r.get("user_id") or "").strip().casefold()) for r in accounts]
    names = Counter(n for n,_ in pairs)
    ids = Counter(uid for _,uid in pairs)
    # Alphabetic encoding cannot be mistaken for a national ID by the web result filter.
    alphabet = str.maketrans("0123456789abcdef","abcdefghijklmnop")
    return {name:hmac.new(key,("overtime:v1:"+uid).encode(),hashlib.sha256).hexdigest()[:32].translate(alphabet)
            for name,uid in pairs if name and uid and names[name]==ids[uid]==1}


def identity_seed():
    local = Path(os.environ["LOCALAPPDATA"])/"SinpoSmartOvertime"
    local.mkdir(parents=True,exist_ok=True)
    seed = local/"staff-v1.key"
    if not seed.exists():
        try:
            with seed.open("xb") as output:
                output.write(os.urandom(32))
        except FileExistsError:
            pass
    key = seed.read_bytes()
    if len(key)!=32:
        raise ValueError("identity")
    return key


def staff_directory(root):
    folder = Path(root).resolve()
    path = folder / "local_data" / "DutyAutomation" / "saved_login.json"
    if not path.resolve().is_relative_to(folder) or not (folder/"worker_gui.py").is_file():
        raise ValueError("identity")
    accounts = json.loads(path.read_text("utf-8-sig"))["accounts"]
    key = identity_seed()
    return identity_map(accounts,key)


def duty_identity(staff_no):
    import hmac
    if not re.fullmatch(r"[0-9]{1,32}",str(staff_no)):
        raise ValueError("identity")
    raw = hmac.new(identity_seed(),("overtime:duty:v1:"+str(staff_no)).encode(),hashlib.sha256)
    return raw.hexdigest()[:32].translate(str.maketrans("0123456789abcdef","abcdefghijklmnop"))


def add_duty_identities(people,directory):
    if directory is None:
        return
    for p in people:
        staff_no = getattr(p,"_duty_staff_no",None)
        if p.role!="分隊長" or not staff_no or directory.get(p.name):
            continue
        value = duty_identity(staff_no)
        if value in directory.values() or sum(x.name==p.name for x in people)!=1:
            raise ValueError("identity")
        directory[p.name] = value


def check_duty_identity(item,staff_no):
    return item.get("role")=="分隊長" and item.get("personId")==duty_identity(staff_no)


def same_person(old, name, number, directory):
    if old["name"]!=name:
        return False
    if directory is None:
        return "personId" not in old and str(old["number"])==str(number)
    return bool(old.get("personId") and old["personId"]==directory.get(name))


def bind_task(task, directory):
    people = (task.get("previous") or {}).get("people",[])
    if task["action"] in ("verify","duty","restInspect","signed","review"):
        person = people[task["index"]]
        if not same_person(person,person["name"],person["number"],directory):
            raise ValueError("identity")
    for no,name,_ in task.get("teamDays",[]):
        if (task.get("action")=="query" and (not task.get("scheduleRefresh") or
                (task.get("smartBoard") and not any(r[0]==name for r in task["smartBoard"])))
                and name in task.get("restNames",[]) and not directory.get(name)):
            candidates=[p for p in people if p["name"]==name]
            if (len(candidates)!=1 or candidates[0].get("personId")!="" or str(candidates[0]["number"])!=str(no)
                    or not candidates[0].get("historyCodes")
                    or len(candidates[0]["historyCodes"])!=len(candidates[0]["top"])):
                raise ValueError("identity")
            continue
        matches = [p for p in people if p["name"]==name and p.get("personId")]
        if len(matches)!=1:
            raise ValueError("identity")
        p = matches[0]
        if (p["personId"]!=directory.get(name) and not (task["action"]=="query"
                and not directory.get(name) and p.get("role")=="分隊長" and str(p["number"])==str(no))):
            raise ValueError("identity")
    for item in task.get("review",[]):
        known = directory.get(item["name"])
        if item.get("byName"):
            if (known or item.get("personId") or task["action"]!="confirm" or task.get("mode")!="rest"
                    or not item["name"].strip() or item.get("role")=="分隊長"):
                raise ValueError("identity")
            continue
        if (not known and task["action"]=="confirm" and task.get("mode")=="rest"
                and item.get("role")=="分隊長" and re.fullmatch("[a-p]{32}",item.get("personId") or "")):
            # The duty-only ID is verified against the live duty row before any edit.
            task["_check_duty"] = check_duty_identity
            continue
        if not item.get("personId") or item["personId"]!=known:
            raise ValueError("identity")
    task["_staff"] = directory


def attendance_today():
    return (datetime.now(timezone(timedelta(hours=8)))-timedelta(hours=8)).date()


def reuse_attendance(before,fresh):
    """Keep only the same person's unchanged daily entries. Rest edits are independent."""
    def leave(p,d):
        return (re.sub(r"休\s*\d+|\s+","",p.top[d-1]),"".join(p.lower[d-1].split()))
    def stop(p,d):
        detail = [tuple(row) for row in p.details.get(d,[]) if row and row[0]=="停休"]
        return (tuple(tuple(r) for r in p.stats.get(d,[])),detail)
    def spans(p,d):
        # Rest corrections and reason edits do not change the approved leave.
        return sorted(tuple(map(str,r[:3])) for r in p.details.get(d,[])
                      if r and r[0] not in ("休息","停休","輪休","月輪休"))
    for field in ("public_leave","hourly_leave","approvals"):
        for d,value in getattr(before,field).items():
            if not 1<=d<=min(len(fresh.top),len(before.top)) or leave(before,d)!=leave(fresh,d):
                continue
            if field=="approvals":
                if stop(before,d)!=stop(fresh,d):
                    continue
            elif spans(before,d)!=spans(fresh,d):
                continue
            getattr(fresh,field)[d]=value
            key=f"{field}:{d}"
            if key in before.attendance_checked:
                fresh.attendance_checked[key]=before.attendance_checked[key]


def check_refresh_roster(task,previous,roster):
    # Excel numbers locate this workbook's slots. Partial results belong to the saved month.
    if len(previous)!=len(roster):
        raise ValueError("book")
    directory=task.get("_staff")
    names, numbers = set(), set()
    for raw,current in zip(previous,roster):
        if (not current.name or raw["name"]!=current.name or current.name in names
                or not raw["number"] or not current.number or str(current.number) in numbers):
            raise ValueError("book")
        names.add(current.name)
        numbers.add(str(current.number))
        if str(raw["number"])!=str(current.number) and not same_person(raw,current.name,current.number,directory):
            raise ValueError("identity")


def excel_only(task,old,workbook,year,month,rule,progress,cancelled):
    from app_core.overtime_browser import read_schedule, check_history_leave
    if not task.get("nasBook") or not old.get("people") or old.get("month",task["month"])!=task["month"]:
        raise ValueError("book")
    people = [restore_person(raw) for raw in old["people"]]
    progress(("sheet",0,0,""))
    for p in people:
        p.plan, p.duty_slots = {}, {}
    read_schedule(people,workbook(year,month),year,month)
    if cancelled():
        raise InterruptedError
    check_refresh_roster(task,old["people"],people)
    for p in people:
        if set(getattr(p,"_excel_leave",None) or {})!=set(range(1,len(p.top)+1)):
            raise ValueError("book")
    check_history_leave(people,year,month,saved_only=True)
    for raw,p in zip(old["people"],people):
        p.number=raw["number"]
    return dict(old,people=[snapshot(p,month,rule) for p in people])


def rest_sheet_only(task,old,workbook,year,month,rule,progress,cancelled):
    from app_core.overtime_browser import read_changes, read_schedule
    if (not task.get("nasBook") or not task.get("restSheet") or not old.get("people")
            or old.get("month",task["month"])!=task["month"]):
        raise ValueError("book")
    people=[restore_person(raw) for raw in old["people"]]
    roster=[Person(p.name,p.role,p.top,p.lower) for p in people]
    progress(("sheet",0,0,""))
    read_schedule(roster,workbook(year,month),year,month)
    if cancelled():
        raise InterruptedError
    if any(not hasattr(p,"_rest_slots") for p in roster):
        raise ValueError("book")
    check_refresh_roster(task,old["people"],roster)
    read_changes(task["restSheet"],roster,year,month,task.get("restEdges"),rule)
    for p,source in zip(people,roster):
        p.plan,p.duty_slots=source.plan,source.duty_slots
        p.rest_changes,p.rest_sheet=source.rest_changes,source.rest_sheet
        p.warnings=[w for w in p.warnings if not w.startswith("休息異動表")]+source.warnings
    return dict(month=task["month"],queried=old["queried"],rule=rule,
                people=[snapshot(p,month,rule) for p in people])


def process(task, auth, root, workbook, progress, cancelled):
    year, month = map(int, task["month"].split("-"))
    old = task.get("previous") or {}
    directory = task.get("_staff")
    rule = defaults(year)
    saved = task.get("rule") or old.get("rule") or {}
    rule.update({key: saved[key] for key in rule if key in saved})
    action = task["action"]
    queried = old.get("queried")
    sync = None
    if action=="excelOnly":
        return excel_only(task,old,workbook,year,month,rule,progress,cancelled)
    if action=="restSheet":
        return rest_sheet_only(task,old,workbook,year,month,rule,progress,cancelled)
    if action in ("verify","duty","restInspect") and old["people"][task["index"]].get("role")=="分隊長":
        raise ValueError("account")
    if action=="signed":
        from app_core.overtime_browser import supplement_signed_hours
        index,day = task["index"], task["day"]
        p = restore_person(old["people"][index])
        entries = [e for e in p.details[day] if "公假" in e[0]]
        if not entries or len(p.notices[day])!=1 or p.notices[day][0]["state"]!="工時待確認":
            raise ValueError("invalid")
        progress(("notice",0,1,str(p.number)))
        try:
            supplement_signed_hours([(p,day,entries)],year,month,cancelled)
        except InterruptedError:
            raise
        except Exception:
            raise ValueError("signed_unavailable") from None
        return old
    if action in ("duty","restInspect"):
        from app_core.credential_repository import create_default_credential_repository
        index = task["index"]
        before = restore_person(old["people"][index])
        repo = create_default_credential_repository()
        saved = repo.load()
        credentials = saved_person(saved,before.name)
        refresh = "refreshSource" in task
        if refresh:
            if not approved_refresh(task,before) or not credentials:
                raise ValueError("account")
            from app_core.overtime_browser import worker_login
            try:
                proposed = worker_login(root,before.name)
            except Exception:
                raise ValueError("account") from None
            indices = [i for i,v in enumerate(saved.accounts)
                       if v["user_id"].casefold()==proposed[0].casefold()]
            if len(indices)!=1 or credentials[0].casefold()!=proposed[0].casefold() or not proposed[1]:
                raise ValueError("identity")
            credentials = proposed
        if not credentials:
            raise ValueError("account")
        if directory is not None and staff_directory(root).get(before.name)!=directory.get(before.name):
            raise ValueError("identity")
        if action=="restInspect":
            from app_core.overtime_browser import inspect_rest_forms
            days = task.get("days")
            if (not directory or not same_person(old["people"][index],before.name,before.number,directory)
                    or refresh or not isinstance(days,list) or not 1<=len(days)<=2
                    or any(type(d)!=int or not 1<=d<=len(before.top) for d in days)
                    or len(set(days))!=len(days)):
                raise ValueError("invalid")
            account_id = identity_map([dict(name=before.name,user_id=credentials[0])],identity_seed())
            if account_id.get(before.name)!=directory[before.name]:
                raise ValueError("identity")
            if progress:
                progress(("members",0,1,str(before.number)))
            return inspect_rest_forms(before,credentials,year,month,days,cancelled)
        from app_core.overtime_browser import BaseReadError
        # Older jobs and automatic readbacks have no UI selection. Only use a current officer.
        if not auth:
            raise BaseReadError("permission")
        leader = task.get("syncLeader",before.name if before.name in auth else next(iter(auth)))
        if leader not in auth or (leader==before.name and before.role=="隊員"):
            raise BaseReadError("permission")
        path = workbook(year,month)
        fresh, = collect(year,month,credentials,path,progress,cancelled,selected={before.name},
                         include_stats=True,sync_leader=(leader,auth[leader]))
        if (not fresh.number or fresh.role!=before.role or
                not same_person(old["people"][index],fresh.name,fresh.number,directory)):
            raise ValueError("identity")
        fresh.moves = before.moves
        fresh.rest_sheet = before.rest_sheet
        fresh.rest_changes = before.rest_changes
        fresh.warnings.extend(w for w in before.warnings if w.startswith("休息異動表"))
        reuse_attendance(before,fresh)
        for day,value in enumerate(fresh.lower,1):
            if value!=before.lower[day-1]:
                continue
            if fresh.top[day-1]==before.top[day-1]:
                if day in before.notices and json.dumps(fresh.details.get(day))==json.dumps(before.details.get(day)):
                    fresh.notices[day] = before.notices[day]
        people = list(old["people"])
        from app_core.overtime_browser import check_history_leave
        check_history_leave([fresh],year,month)
        people[index] = snapshot(fresh,month,rule)
        if refresh:
            if cancelled() or not approved_refresh(task,before):
                raise InterruptedError
            try:
                if repo.load()!=saved:
                    raise ValueError
                updated = list(saved.accounts)
                updated[indices[0]] = dict(updated[indices[0]],password=credentials[1],user_id=credentials[0])
                if updated!=saved.accounts and not repo.save(updated,saved.last_selected):
                    raise ValueError
                check = repo.load()
                if (check.invalid_file or check.accounts!=updated or check.last_selected!=saved.last_selected
                        or saved_person(check,before.name)!=credentials):
                    raise ValueError
            except Exception:
                raise ValueError("storage_check") from None
        progress(("finish",0,0,""))
        return dict(month=task["month"],queried=queried,rule=rule,people=people)
    if action == "query":
        if progress:
            progress(("fetch",0,0,""))
        path = workbook(year, month)
        if task.get("leader") not in auth:
            raise ValueError("account")
        if task.get("teamDays"):
            selected = {name for _,name,_ in task["teamDays"]}
            refreshed = collect(year,month,auth[task["leader"]],path,progress,cancelled,selected,read_only=True)
            add_duty_identities(refreshed,directory)
            people = [restore_person(raw) for raw in old["people"]]
            prior = {(raw.get("personId") if directory is not None else str(p.number),p.name):p
                     for raw,p in zip(old["people"],people)}
            fresh = {(str(p.number),p.name):p for p in refreshed}
            board={(name,d):kind for name,d,kind in task.get("smartBoard",[])}
            for no,name,day in task["teamDays"]:
                key = (directory.get(name,"") if directory is not None else str(no)),name
                if name in task.get("restNames",[]) and sum(p.name==name for p in refreshed)!=1:
                    raise ValueError("identity")
                if (str(no),name) not in fresh or key not in prior:
                    raise ValueError("invalid")
                p, current = prior[key],fresh[str(no),name]
                p.number = current.number
                if p.role!=current.role or p.lower[day-1]!=current.lower[day-1]:
                    raise ValueError("invalid")
                other = lambda obj: sorted(tuple(x) for x in obj.details.get(day,[]) if x[0]!="休息")
                if task.get("scheduleRefresh") and (not board or (name,day) in board):
                    for person in (p,current):
                        rows = person.details.get(day,[])
                        cell = person.top[day-1]
                        if len(rows)!=1 or len(rows[0])!=4 or rows[0][3].strip():
                            raise ValueError("invalid")
                        kind,span,hours,_ = rows[0]
                        if board.get((name,day))=="revision" and cell in ("○","△","⊙","補","消","公","喪","病","❤","連○","連△","連補","連公","連喪","連病","連❤"):
                            from app_core.overtime_browser import revision_detail
                            if span!="08–20" or not revision_detail(cell,["",kind,str(day),"08","20",hours,""]):
                                raise ValueError("invalid")
                        elif cell=="○":
                            if (kind,span,hours)!=("輪休","08–20","8"):
                                raise ValueError("invalid")
                        elif kind!="休息" or hours not in ("2","3","4") or cell!="休"+hours:
                            raise ValueError("invalid")
                elif other(p)!=other(current):
                    raise ValueError("invalid")
                p.top[day-1] = current.top[day-1]
                p.details[day] = current.details.get(day,[])
                if day in current.plan:
                    p.plan[day] = current.plan[day]
                p.workdays,p.rest_total = current.workdays,current.rest_total
                p.duty_hours,p.overtime_hours = current.duty_hours,current.overtime_hours
                p.basic_hours = current.basic_hours
            if task.get("scheduleRefresh"):
                from app_core.overtime_browser import check_history_leave
                names={name for name,_ in board} if board else selected
                targets = [p for p in people if p.name in names]
                for p in targets:
                    p._excel_leave = getattr(fresh[str(p.number),p.name],"_excel_leave",None)
                    if not p._excel_leave:
                        raise ValueError("invalid")
                    p.warnings = [w for w in p.warnings if not w.startswith(("歷史紀錄區","Excel輪休基準表"))
                                  and not re.match(r"\d+日(?:班表來源差異|臨時請假|勤務登打錯誤|差勤待確認)：",w)]
                check_history_leave(targets,year,month)
            progress(("finish",0,0,""))
            return dict(old,month=task["month"],queried=queried,rule=rule,
                        people=[snapshot(p,month,rule) for p in people])
        if task.get("syncStats") is True and not task.get("targets"):
            sync = {"state":"unavailable"}
        people = collect(year, month, auth[task["leader"]], path, progress, cancelled,
                         **({"sync":sync} if sync is not None else {}))
        if not people or cancelled():
            raise InterruptedError
        queried = datetime.now().isoformat(timespec="seconds")
        add_duty_identities(people,directory)
        prior = {raw.get("personId") if directory is not None else raw["name"]:raw
                 for raw in old.get("people",[]) if directory is None or raw.get("personId")}
        for p in people:
            raw = prior.get(directory.get(p.name) if directory is not None else p.name)
            if directory is not None and any(x.get("personId") and
                    ((x["name"]==p.name)!=(x["personId"]==directory.get(p.name))) for x in old.get("people",[])):
                raise ValueError("identity")
            if raw and same_person(raw,p.name,p.number,directory):
                previous = restore_person(raw)
                reuse_attendance(previous,p)
                if (previous.top, previous.lower, previous.plan) == (p.top, p.lower, p.plan):
                    p.moves = previous.moves
                elif previous.moves:
                    p.warnings.append("原始資料變更，請重核遞補與本人單")
        action = "missing"
    else:
        people = [restore_person(raw) for raw in old["people"]]
    if action not in ("rules", "review", "verify", "missing"):
        raise ValueError("invalid")
    if action in ("rules", "review"):
        if action == "review":
            people[task["index"]].moves = task["moves"]
        if action == "review" and "無效" in audit(people[task["index"]], rule)[0]:
            raise ValueError("invalid")
    elif action in ("verify","missing"):
        targets = people if action == "missing" else [people[task["index"]]]
        if "targets" in task:
            targets = [p for p in people if [(directory.get(p.name) if directory is not None else str(p.number)),p.name] in task["targets"]]
            if not targets or len(targets) != len(task["targets"]) or len({p.name for p in targets}) != len(targets):
                raise ValueError("invalid")
        if task["action"] in ("verify","missing") and task.get("nasBook"):
            from app_core.overtime_browser import read_schedule
            from copy import deepcopy
            hourly_people = [p for p in targets if any(hourly_kind(x,y) for x,y in zip(p.top,p.lower))]
            if hourly_people:
                copies = deepcopy(hourly_people)
                for copy in copies:
                    copy.number = ""
                    copy.duty_slots = {}
                    copy.plan = {}
                try:
                    read_schedule(copies,workbook(year,month),year,month)
                except InterruptedError:
                    raise
                except Exception:
                    copies = [None]*len(hourly_people)
                for p,copy in zip(hourly_people,copies):
                    p.duty_slots = {}
                    if copy and copy.number and (directory is not None or str(copy.number)==str(p.number)):
                        p.duty_slots = copy.duty_slots
                        for day in copy.plan:
                            if hourly_kind(p.top[day-1],p.lower[day-1]):
                                p.duty_slots.pop(day,None)
        checks = []
        notice_reasons = {}
        today = attendance_today()
        force = action=="verify" or "targets" in task
        eligible = []
        statistics = []
        automatic = task["action"]=="missing" and not force
        for p in targets:
            if task["action"]=="query" or p.role=="分隊長":
                continue
            if directory is not None:
                stored = next((x for x in old.get("people",[]) if x["name"]==p.name),None)
                if not directory.get(p.name) or (task["action"]!="query" and
                        (not stored or not same_person(stored,p.name,p.number,directory))):
                    p.warnings.append("固定身分待核，已略過本人補查")
                    continue
            if cancelled():
                raise InterruptedError
            stops = {d for d,row in enumerate(p.lower,1) if "停" in row+p.top[d-1] or d in p.stats}
            if automatic:
                stops = {d for d in stops if date(year+1911,month,d)<=today}
                needed = stops & (stop_checks(p) | {d for d in stops if not p.stats.get(d)})
                if needed:
                    statistics.append((p,needed))
            eligible.append((p,stops))
        if statistics:
            refresh_stop_statistics(statistics,auth,year,month,progress,cancelled,directory)
        for p,stops in eligible:
            if automatic:
                days = stops & stop_checks(p)
            else:
                days = stops if action=="verify" else stop_checks(p)
            days = personal_stop_days(p,days)
            if days:
                prior = next((raw for raw in old.get("people",[]) if (raw.get("manualStops") or raw.get("stopBalance"))
                              and same_person(raw,p.name,p.number,directory) and raw["name"]==p.name),None)
                if prior and task["action"]=="missing":
                    days.difference_update(estimated_days(p,prior))
                if prior and prior.get("manualStops"):
                    before = restore_person(prior)
                    for d in prior["manualStops"]:
                        if (d in days and not p.stats.get(d) and not p.approvals.get(d)
                                and before.top[d-1]==p.top[d-1] and before.lower[d-1]==p.lower[d-1]
                                and [list(r[:3]) for r in before.details.get(d,[]) if r[0]=="停休"]==
                                    [list(r[:3]) for r in p.details.get(d,[]) if r[0]=="停休"]):
                            days.discard(d)
            leave = {d:row for d,row in enumerate(p.lower,1)
                     if "公" in row and (force or not p.public_leave.get(d))}
            for d,(top,low) in enumerate(zip(p.top,p.lower),1):
                kind = hourly_kind(top,low)
                if kind and "公" not in low and (force or not p.hourly_leave.get(d)):
                    leave[d] = kind
            if days or leave:
                checks.append((p,days,leave))
        for index,(p,days,leave) in enumerate(checks):
            if cancelled():
                raise InterruptedError
            if progress:
                progress(("portal",index,len(checks),str(p.number or "")))
            p.warnings = [s for s in p.warnings if not s.startswith(("本人補查","沿用上次本人單","公假時段待核","公假核准區間","小時假未見"))]
            requested = [("approvals",d) for d in days]+[
                ("hourly_leave" if kind in ("補","△") else "public_leave",d) for d,kind in leave.items()]
            # Do not invalidate a verified record before the portal actually responds.
            try:
                # Include previously verified neighbours when checking a multi-day application.
                periods = {}
                all_leave = {d:r for d,r in enumerate(p.lower,1) if "公" in r} if leave else {}
                all_leave.update({d:k for d,k in leave.items() if k in ("補","△")})
                sources = []
                extra = (all_leave,periods,sources) if leave else ()
                options = {}
                if directory is not None:
                    options["check_account"] = lambda uid: identity_map(
                        [dict(name=p.name,user_id=uid)],identity_seed()).get(p.name)==directory[p.name]
                    if days:
                        options["supplemental"] = {}
                # Keep application text in memory only, for this verified employee and run.
                if any(kind not in ("補","△") for kind in leave.values()):
                    options["reasons"] = {}
                covered = {day:spans for day in days if (spans:=covered_stops(p,day))}
                if covered:
                    options["covered"] = covered
                results = personal(root, p.name, year, month, days, progress, cancelled, *extra, **options)
                supplements = options.get("supplemental", {})
                notice_reasons[p.name] = {day:title for day,title in options.get("reasons",{}).items()
                                          if day in leave and day in periods}
                for field,d in requested:
                    if field == "approvals" and d in supplements and not results.get(d):
                        continue  # 補登沒有用途別，不能拿來清除或重認既有明細。
                    p.attendance_checked.pop(f"{field}:{d}",None)
                    if not (automatic and field=="approvals"):
                        getattr(p,field).pop(d,None)
                    value = (results if field=="approvals" else periods).get(d)
                    if value:
                        getattr(p,field)[d] = value
                        if field!="approvals" or d not in stop_checks(p):
                            p.attendance_checked[f"{field}:{d}"] = today.isoformat()
                absent = any(k not in ("補","△") and d not in p.public_leave for d,k in leave.items())
                p.warnings.extend(s for s in sources
                                  if (absent or "每日時數" in s or s.startswith("小時假未見"))
                                  and not s.endswith("（未見當日核准紀錄）"))
                for day, spans in sorted(supplements.items()):
                    p.warnings.append(f"本人補查 {day} 日停休補登核准 {'、'.join(spans)}，用途別待核")
                missing = days.difference(results, supplements)
                if missing:
                    p.warnings.append("本人補查未見核准列 " + "、".join(map(str,sorted(missing))) + " 日")
            except InterruptedError:
                raise
            except Exception as exc:
                from app_core.overtime_browser import LoginFailure, PortalError
                retained = isinstance(exc,LoginFailure) and all(getattr(p,field).get(d) for field,d in requested)
                if action=="verify" and not retained:
                    if isinstance(exc,LoginFailure):
                        raise
                    raise ValueError("attendance") from None
                prefix = "本人補查未完成，沿用已查證紀錄：" if retained else "本人補查："
                p.warnings.append(prefix + (str(exc) if isinstance(exc, PortalError) else "背景查詢未完成"))
    if cancelled():
        raise InterruptedError
    if action in ("missing","verify"):
        from app_core.overtime_browser import check_notices
        saved = {v["name"]:v for v in old.get("people",[]) if v.get("personId")}
        for p in targets:
            before = saved.get(p.name)
            if not before or not directory or before["personId"]!=directory.get(p.name):
                continue
            for d,cell in enumerate(p.top,1):
                key = str(d)
                if cell.strip()!="連公":
                    continue
                if not p.public_leave.get(d):
                    p.notices.pop(d,None)
                    continue
                if (before["lower"][d-1]==p.lower[d-1] and
                        before.get("public_leave",{}).get(key)==p.public_leave[d]):
                    refs = before.get("notices",{}).get(key)
                    if refs:
                        p.notices[d] = refs
                else:
                    p.notices.pop(d,None)
        check_notices(targets, year, month, progress, cancelled, notice_reasons)
        if task.get("restSheet") and task["action"]=="query":
            from app_core.overtime_browser import read_changes
            try:
                read_changes(task["restSheet"],targets,year,month,task.get("restEdges"),rule)
            except InterruptedError:
                raise
            except Exception as exc:
                for p in targets:
                    p.warnings.append("休息異動表欄名缺少或重複，請核對日期、姓名、時段及原因" if str(exc)=="rest_header"
                                      else "休息異動表未讀取，請核對年度分頁及檢視權限")
    if task.get("readCalendar") and task["action"] == "query":
        from app_core.overtime_browser import check_history_leave
        check_history_leave(people, year, month)
    if progress:
        progress(("finish",0,0,""))
    result = dict(month=task["month"], queried=queried, rule=rule,
                  people=[snapshot(p, month, rule) for p in people])
    if sync is not None:
        result["statsSync"] = sync
    if task.get("readCalendar") and task["action"]=="query":
        from app_core.overtime_browser import read_red_days
        try:
            result["redDays"] = read_red_days(year,month)
        except Exception:
            result["redDays"] = []  # Website uses the official calendar or flags review.
    return result


# Keep the reviewed changes on this duty PC only. A restart invalidates confirmation.
_team_cache = {}
_worker_team = None


def run_smart(send,task,auth,cancelled,workbook,directory):
    """One confirmed selection, preserving each writer's identity checks and readback."""
    ticket={key:task[key] for key in ("job","lease")}
    result=dict(ticket,action="team_result",ready=False,verified=[])
    summaries=[]
    def collect(message):
        if message["action"]!="team_result":
            return send(message)
        summaries.append(message["text"])
        if part["mode"]=="revision":
            numbers={name:no for no,name,_ in message.get("firstRows",[])}
            days=message.get("confirmedDays",[])
            if any((numbers.get(name),name,day) not in revision_days for name,day,_ in days):
                raise ValueError("revision scope")
            report=[[numbers[name],day] for name,day,_ in days]
        else:
            report=message.get("verified",[])
        if (not isinstance(report,list) or any(not isinstance(pair,list) or len(pair)!=2
                or not all(type(n)==int for n in pair) or tuple(pair) not in expected for pair in report)
                or len({tuple(pair) for pair in report})!=len(report)):
            raise ValueError("unexpected readback")
        result["verified"].extend(report)
        if part["mode"]=="revision":
            for key in ("firstRows","reference","confirmedDays","source","leaveAtEight"):
                if key in message:
                    result[key]=message[key]
    try:
        groups=[]
        if task["selected"]:
            revision_days={tuple(row) for row in task["revisionDays"]}
            groups.append((task,{(no,day) for no,_,day in revision_days},len(task["selected"])))
        for mode in ("schedule","rotation","rest"):
            review=task["batches"].get(mode)
            if not review:
                continue
            if not task["nasBook"] or directory is None:
                raise ValueError("identity")
            part=dict(task,mode=mode,review=review,selected=[])
            bind_task(part,directory)
            groups.append((part,{(v["no"],v["day"]) for v in review},len(review)))
        if len(set().union(*(dates for _,dates,_ in groups)))!=sum(n for _,_,n in groups):
            raise ValueError("duplicate day")
        for part,expected,count in groups:
            if cancelled():
                raise InterruptedError
            before=len(result["verified"])
            run_web_team(collect,part,auth,cancelled,workbook)
            if len(result["verified"])-before!=count:
                summaries.append("有項目未回查確認，後續校正已停止。請先核對，勿重送。")
                break
    except Exception:
        summaries.append("來源、身分或回查範圍未確認，後續校正已停止。請先核對，勿重送。")
    result["text"]="\n".join(summaries)
    count=len(task["selected"])+sum(len(items) for items in task["batches"].values())
    result["outcome"]=("verified" if count and len(result["verified"])==count else
                       "partial" if result["verified"] else "failed")
    send(result)


def run_web_team(send, task, auth, cancelled, workbook=None):
    if _worker_team is None:
        from app_core.team_monthly import run_team, run_cleanup
    else:
        run_team, run_cleanup = _worker_team
    ticket = {k:task[k] for k in ("job","lease")}
    key = tuple(task[k] for k in ("job","month","leader","mode"))
    revision = task["mode"]=="revision"
    if revision:
        key += (task.get("revisionBook"),hashlib.sha256(json.dumps(task.get("baseline"),sort_keys=True).encode()).digest())
    if task["mode"] in ("initial","sheetInitial","revision"):
        key += (json.dumps(task.get("officeRule"),sort_keys=True),)
    preview = task["action"] == "preview"
    prior = _team_cache.pop(key, None)
    _team_cache.clear()
    checked = time.monotonic()
    stage = "讀取勤務表"

    def progress(text):
        nonlocal checked, stage
        if text!="公務機核對中，請稍候":
            stage = text
        if cancelled():
            raise InterruptedError
        send(dict(ticket, action="team_progress", text=text))
        checked = time.monotonic()

    def check():
        if cancelled():
            raise InterruptedError
        if time.monotonic()-checked >= 10:
            progress("公務機核對中，請稍候")

    ready = False
    extra = {}
    outcome = "failed"
    try:
        direct = task["mode"] in ("rest","rotation","schedule")
        board = task["mode"]=="schedule" or (revision and bool(task.get("review")))
        if board and (task["action"]!="confirm" or not task.get("_staff")
                or any(not i.get("personId") or task["_staff"].get(i["name"])!=i["personId"] for i in task["review"])):
            raise ValueError("identity")
        if direct:
            extra["verified"] = []
        if direct and (preview or not task.get("review") or not task.get("nasBook")):
            raise ValueError("invalid")
        if not direct and not preview and (not prior or time.monotonic()-prior[0] > 1200):
            raise ValueError
        year, month = map(int, task["month"].split("-"))
        sheet_mode = task["mode"]=="sheetInitial" or (revision and not task["nasBook"])
        if revision:
            if (task.get("officeRule") or {}).get("allowFutureSwap") is True and task.get("smart") is not True:
                raise ValueError("invalid")
            if bool(task["nasBook"])!=bool(task["revisionBook"]):
                raise ValueError("book")
            extra["source"] = "GSheet" if sheet_mode else "Excel"
        if sheet_mode:
            stage = "核對 GSheet"
            rule = task.get("officeRule") or {}
            def read_plan():
                if revision and rule.get("cutoff"):
                    if not task.get("smart"):
                        raise ValueError("sheet_changed")
                    return adjustment_plan(year,month,rule)
                return sheet_initial(year,month)
            path,digest = read_plan()
            if not preview and digest!=prior[2]:
                raise ValueError("sheet_changed")
            stage = "核對勤務基準表"
        else:
            path = receive_book(send, task) if task.get("nasBook") else (workbook or fixed_workbook)(year, month)
            if task["mode"]=="manual" and not isinstance(path,bytes):
                raise ValueError("book")
            digest = hashlib.sha256(path).digest() if isinstance(path, bytes) else None
        if direct and task.get("smart") and send(dict(ticket,action="revisionSource")).get("revisionBook")!=task["revisionBook"]:
            raise ValueError("book")
        if direct and (not digest or digest.hex()!=task.get("digest")):
            raise ValueError("book")
        if not direct and not preview and digest != prior[2]:
            raise ValueError("book")
        if direct and any(i.get("settled") or i.get("byName") for i in task["review"]):
            if task["mode"]!="rest" or not task.get("restSheet") or "_staff" not in task:
                raise ValueError("identity")
        if (direct or board) and (task.get("restSheet") or any(i.get("changes") for i in task["review"])):
            from app_core.overtime_browser import read_changes, read_schedule
            progress("重新核對休息異動表")
            days = calendar.monthrange(year+1911,month)[1]
            members = {i["name"]:Person(i["name"],i["role"],[""]*days,[""]*days) for i in task["review"]}
            if not re.fullmatch(r"[\w-]{20,128}",task.get("restSheet","")):
                raise ValueError("restSheet")
            read_schedule(list(members.values()),path,year,month)
            read_changes(task["restSheet"],list(members.values()),year,month,task.get("restEdges"),task.get("rule"))
            for item in task["review"]:
                p = members[item["name"]]
                if board and any(item["day"] in (r[0],r[3]) for r in p.rest_sheet):
                    raise ValueError("restSheet")
                if p.warnings or [r for r in p.rest_changes if r[0]==item["day"]]!=item.get("changes",[]):
                    raise ValueError("restSheet")
                linked=item.get("linkedChanges",[])
                if linked:
                    linked_days={r[0] for r in linked}
                    if [r for r in p.rest_changes if r[0] in linked_days]!=linked:
                        raise ValueError("restSheet")
                for proof in item.get("settled",[]):
                    missed,paid=proof["missed"],proof["paid"]
                    if ([r for r in p.rest_changes if r[0]==missed[0]]!=[missed]
                            or [r for r in p.rest_changes if r[0]==paid[0]]!=[paid]
                            or not any(tuple(r)==(missed[0],len(missed[1]),missed[3],paid[0]) for r in p.rest_sheet)):
                        raise ValueError("restSheet")
            named={i["name"] for i in task["review"] if i.get("byName")}
            if named:
                from app_core.overtime_browser import check_history_leave
                check_history_leave([members[name] for name in named],year,month)
                if any(len(getattr(members[name],"_history",{}))!=days for name in named):
                    raise ValueError("identity")
            progress("已核對 Excel 與休息異動表")
        if not path:
            text = "找不到當月 Excel 名冊，未執行。"
        else:
            check()
            if task["mode"] in ("cleanup","rotation"):
                approved = task["review"] if direct else None
                if not direct and not preview:
                    ids = task["selected"]
                    if not ids or len(ids) != len(set(ids)):
                        raise ValueError
                    approved = [prior[1][token] for token in ids]
                changes, text = run_cleanup(auth[task["leader"]], path, year, month, approved, progress, check,
                                            verified=extra.get("verified"))
                if preview:
                    extra["choices"] = {token:item.label() for token,item in changes.items()}
            else:
                base = Path(sys.argv[1]).parent if _worker_team else Path(__file__).resolve().parents[2]
                ledger = base / "local_data/DutyAutomation/team_provisional.sqlite"
                manual = task["mode"]=="manual" or revision
                approved = None if preview or direct else prior[1]
                if direct:
                    approved = {}
                    for item in task["review"]:
                        approved.setdefault((item["no"],item["name"]),[]).append(item)
                if manual and not preview:
                    ids = task["selected"]
                    if not ids or len(ids)!=len(set(ids)) or not set(ids)<=set(approved):
                        raise ValueError
                    chosen = {}
                    for token,(person,c) in approved.items():
                        if token in ids:
                            chosen[person] = chosen.get(person,())+(c,)
                    approved = chosen
                def check_source():
                    latest = read_plan()[1] if sheet_mode else hashlib.sha256(receive_book(send,task)).digest()
                    current = send(dict(ticket,action="revisionSource"))
                    if latest!=digest or current.get("revisionBook")!=task["revisionBook"]:
                        raise ValueError("來源已變動")
                if task["mode"] not in ("initial","sheetInitial","revision","correct","manual","rest","schedule"):
                    raise ValueError
                notes,observed=[],{}
                changes, text = run_team(auth[task["leader"]], path, year, month,
                                         task["mode"] if direct or revision else "manual" if manual else task["mode"]=="correct",
                                         approved, progress, check, ledger, verified=extra.get("verified"),
                                         **({"office_rule":task["officeRule"]} if "officeRule" in task else {}),
                                         **({"smart_notes":notes,"smart_observed":observed} if revision and task.get("smart") and preview else {}),
                                         **({"baseline":task["baseline"],"check_source":check_source} if revision else {}),
                                         **({"readback":extra} if task["mode"] in ("initial","sheetInitial","revision") else {}),
                                         **({"check_duty":task["_check_duty"]} if "_check_duty" in task else {}),
                                         **({"protected":task["protected"]}
                                         if "protected" in task else {}))
                if revision:
                    text = extra["source"]+" · "+text
                elif sheet_mode:
                    text = "GSheet 當月輪休基準表 · "+text
                if manual and preview:
                    import secrets
                    changes = {secrets.token_hex(16):(person,c) for person,items in changes.items() for c in items}
                    if revision and task.get("smart"):
                        extra.update(smartDigest="" if sheet_mode else digest.hex(),smartBlocked=notes,smartObserved=observed,
                                     smartRows={token:dict(no=no,name=name,day=c.day,top=c.top,target=c.symbol,
                                                           before=list(c.before),hours=list(c.hours),futureSwap=c.future_swap,
                                                           openSheet=c.open_sheet,attendance=c.attendance)
                                                for token,((no,name),c) in changes.items()})
                    extra["choices"] = {token:f"{no} 番 {name}　{c.label()}"
                                        for token,((no,name),c) in changes.items()}
            if preview and changes and task["mode"] in ("initial","sheetInitial","correct"):
                if task["mode"] in ("initial","sheetInitial"):
                    extra["auditTargets"]=[
                        [no,name,c.day,c.symbol,c.target_hours()] for (no,name),days in changes.items() for c in days]
                extra["auditCells"]=[
                    [no,name,c.day,c.top,c.lower,c.label()] for (no,name),days in changes.items() for c in days]
            if preview:
                check()
                if changes:
                    _team_cache[key] = (time.monotonic(), changes, digest)
                    ready = True
                    outcome = "ready"
                elif extra.get("checkedPeople"):
                    outcome = "unchanged"
            else:
                count=len(task["review"]) if direct else sum(len(days) for days in approved.values()) if isinstance(approved,dict) else 0
                receipts=extra.get("confirmedDays",extra.get("verified",[]))
                if receipts:
                    outcome="verified" if len(receipts)==count else "partial"
    except Exception as exc:
        if not preview and (extra.get("verified") or extra.get("confirmedDays")):
            outcome = "partial"
        text = ("差勤同步需要具主管權限的幹部帳號，已停止本次作業。" if str(exc)=="permission" else
                "差勤同步未確認，已停止本次作業，請核對基準表月份及同步結果。" if str(exc)=="sync" else
                f"{stage} · 休息明細格式無法確認，本筆未執行。請回查先前項目。" if
                str(exc)=="網站休息時間清單格式無法確認，已停止變更。" and stage.endswith("日輪休明細") else
                "身分無法核對，未登打。" if str(exc)=="identity" and stage=="讀取勤務表" else
                "休息異動表已變更或讀取失敗，未登打。請更新全隊查核後重新預覽。" if stage=="重新核對休息異動表" and str(exc)!="book" else
                "GSheet 結單時間、名冊或班表已變動，請重新預覽。" if str(exc)=="sheet_changed" else
                "GSheet 月份、日期、姓名或假別無法核對，未登打。請檢查當月基準表。" if stage=="核對 GSheet" else
                "NAS 勤務表讀取失敗或已變動，請重新選檔並預覽。" if str(exc) == "book" else
                f"{stage} · {type(exc).__name__} · " + ("預覽未完成，未登打。" if preview else
                "作業中斷。請先回查已送出的資料，勿重送。"))
    send(dict(ticket, action="team_result", text=text, ready=ready, outcome=outcome, **extra))


def notice_fields(text,month):
    """Extract suggestions only. A blank field always requires manual input."""
    import unicodedata
    compact=re.sub(r"[ \t\r]+","",unicodedata.normalize("NFKC",text))
    result={}
    title=re.search(r"「([^」\n]{3,120})」(第\d+梯次)?",compact)
    if title:
        result["title"]="".join(title.groups("")).strip()
    year,mo=map(int,month.split("-"))
    dates=set()
    for y,m,d in re.findall(r"(?:辦理日期|訓練日期|活動日期|上課日期|辦理時間)[:為]?(\d{3,4})年(\d{1,2})月(\d{1,2})日",compact):
        if int(y) in (year,year+1911) and int(m)==mo and 1<=int(d)<=calendar.monthrange(year+1911,mo)[1]:
            dates.add(int(d))
    if len(dates)==1:
        result["day"]=dates.pop()
    def spans(section):
        pairs=re.findall(r"(?<![\d:])(\d{1,2})(?:時|:00)?(?:至|到|~|–|-)(\d{1,2})(?:時|:00)?(?![\d:])",section)
        return [f"{int(a):02}-{int(b):02}" for a,b in pairs if 0<=int(a)<int(b)<=24]
    leave=re.search(r"公假時段[:為]?([^。；;\n]{1,100})",compact)
    if leave:
        periods=spans(leave[1])
        if len(periods)==1:
            result["leave"]=periods[0]
    work=re.search(r"(?:核予工時(?:時段)?|核定工時|工時計算)[:為]?([^。；;\n]{1,140})",compact)
    if work:
        periods=sorted(spans(work[1]))
        total=re.search(r"合計(\d+)小時",work[1])
        if (0<len(periods)<=12 and all(x[3:]<=y[:2] for x,y in zip(periods,periods[1:]))
                and (not total or sum(int(t[3:])-int(t[:2]) for t in periods)==int(total[1]))):
            result["hours"]=periods
    return result


def local_notice_text(image):
    # Windows inbox OCR. No image, extracted text or file path in the command line.
    script = r"""
$ErrorActionPreference='Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null=[Windows.Storage.Streams.InMemoryRandomAccessStream,Windows.Storage.Streams,ContentType=WindowsRuntime]
$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Globalization.Language,Windows.Globalization,ContentType=WindowsRuntime]
$method=([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
 $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Count -eq 1 -and
 $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation' + [char]96 + '1'
})[0]
function Wait-WindowsResult($op,$kind) {
 $task=$method.MakeGenericMethod($kind).Invoke($null,@($op))
 $task.GetAwaiter().GetResult()
}
$lang=[Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | Where-Object {$_.LanguageTag -match '^zh-(Hant|TW)'} | Select-Object -First 1
if(!$lang){throw 'no traditional Chinese OCR'}
$reader=[Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
$stream=[Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
$writer=[Windows.Storage.Streams.DataWriter,Windows.Storage.Streams,ContentType=WindowsRuntime]::new($stream)
$writer.WriteBytes([Convert]::FromBase64String([Console]::In.ReadToEnd()))
$null=Wait-WindowsResult $writer.StoreAsync() ([uint32])
$null=$writer.DetachStream()
$stream.Seek(0)
$decoder=Wait-WindowsResult ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap=Wait-WindowsResult $decoder.GetSoftwareBitmapAsync() ([Windows.Graphics.Imaging.SoftwareBitmap])
$result=Wait-WindowsResult $reader.RecognizeAsync($bitmap) ([Windows.Media.Ocr.OcrResult])
[Console]::Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($result.Lines.Text -join [Environment]::NewLine))))
"""
    ps=Path(os.environ["SystemRoot"])/"System32/WindowsPowerShell/v1.0/powershell.exe"
    process=subprocess.run([str(ps),"-NoProfile","-NonInteractive","-EncodedCommand",
                            base64.b64encode(script.encode("utf-16le")).decode()],
                           input=base64.b64encode(image),capture_output=True,timeout=45,check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    return base64.b64decode(process.stdout,validate=True).decode("utf8")


def process_notice_search(send,ticket,cancelled):
    from app_core.overtime_browser import notice_rows
    import unicodedata
    def normalize(text):
        return unicodedata.normalize("NFKC",text).casefold()
    terms=normalize(ticket["keyword"]).split()
    sensitive=re.compile(r"網址|https?://|電話|名冊|聯絡|電子信箱|@|\d{8}|tyfd|密碼|帳號|身分證",re.I)
    hits,missing=[],[]
    more=False
    for ym in sorted(ticket["months"],reverse=True):
        if cancelled():
            return
        try:
            rows=notice_rows(*map(int,ym.split("-")),include_titles=True)
        except Exception:
            missing.append(ym)
            continue
        for month,tab,row,source,title,body in reversed(rows):
            if cancelled():
                return
            text=normalize(title+" "+body)
            if not all(term in text for term in terms) or sensitive.search(title) or not title.strip():
                continue
            if len(hits)>=60:
                more=True
                break
            lines=[line.strip() for line in body.splitlines() if line.strip() and not sensitive.search(line)]
            excerpt=" ".join(line for line in lines if re.search("工時|公假|辦理日期|訓練日期",line)
                             or any(t in normalize(line) for t in terms))
            fields=notice_fields(body,ticket["month"])
            hits.append(dict(source=source,month=month,tab=tab,row=row,title=title.strip()[:160],
                             excerpt=(excerpt or " ".join(lines))[:480],hours=fields.get("hours",[]),
                             day=fields.get("day"),leave=fields.get("leave","")))
    if not cancelled():
        send(dict(action="noticeSearchResult",lease=ticket["lease"],token=ticket["token"],
                  hits=hits,missing=missing,more=more))


def process_notice_ocr(send,ticket,cancelled):
    fields={}
    try:
        raw=bytearray()
        while not cancelled():
            reply=send(dict(ticket,action="ocrChunk",offset=len(raw)))
            chunk=base64.b64decode(reply["chunk"],validate=True)
            if not chunk or not len(raw)+len(chunk)<=reply["size"]<=6*1024*1024:
                break
            raw.extend(chunk)
            if len(raw)==reply["size"]:
                fields=notice_fields(local_notice_text(raw),ticket["month"])
                break
    except Exception:
        fields={}
    if not cancelled():
        send(dict(ticket,action="ocrResult",fields=fields))


def grouped_days(cells):
    groups = {}
    for day,cell in enumerate(cells,1):
        symbol = cell.strip()
        if symbol:
            groups.setdefault(symbol,[]).append(f"{day:02d}")
    return "　".join(f"{key} {'、'.join(values)}" for key,values in groups.items()) or "全月空白"


def sheet_reference(extra, year, number, rows):
    if extra is not None:
        try:
            plans,_ = sheet_initial(year,number,rows)
            extra["reference"] = [[no,name,list(symbols.values())] for no,name,symbols in plans]
        except (ValueError,RuntimeError):
            pass  # The raw view is still useful for unrecognised codes.


def duty_view(month, credentials, cancelled, extra=None):
    from app_core.overtime_browser import collect
    year, number = map(int,month.split("-"))
    windows = {}
    people = collect(year,number,credentials,None,lambda _:None,cancelled,base_only=True,leave_at_eight=windows)
    if not people:
        return "勤務基準表無法核對，未取得人員。"
    try:
        rows = current_sheet(year,number)
        columns = sheet_columns(rows)
        numbers = {name:no for _,no,name in columns}
        sheet_reference(extra,year,number,rows)
    except Exception:
        numbers = {}
    if extra is not None:
        extra["firstRows"] = [[numbers.get(p.name),p.name,list(p.top)] for p in people]
        extra["leaveAtEight"] = windows
    filled = sum(any(cell.strip() for cell in p.top) for p in people)
    lines = [f"{month} 勤務基準表第一列（唯讀）｜{len(people)} 人，{filled} 人有內容，{len(people)-filled} 人全月空白。尚未比對 Excel。"]
    for person in sorted(people,key=lambda p:numbers.get(p.name,999)):
        no = numbers.get(person.name)
        label = f"{no:02d} 番" if no is not None else "番號待核"
        lines.append(f"{label} {person.name}｜"+grouped_days(person.top))
    return "\n".join(lines)


def adjustment_plan(year,number,rule):
    """Read the designated roster and recheck the same H9 before any write."""
    import csv
    import io
    from urllib.parse import urlencode
    from urllib.request import urlopen
    import rest_time_automation as rt
    sheet=rule["sheetSource"]
    end=rule["cutoff"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}",sheet) or time.time()>end:
        raise ValueError("sheet_changed")
    def read(params):
        url=rt.MONTHLY_BASE_EXPORT_URL.format(sheet_id=sheet,query=urlencode(dict(params,tqx="out:csv")))
        with urlopen(url,timeout=10) as response:
            return list(csv.reader(io.StringIO(response.read().decode("utf-8-sig"))))
    rows=read(dict(sheet="輪休基準表"))
    if rt.monthly_base_source_month(rows)!=(year,number):
        raise ValueError("sheet_changed")
    plans=sheet_initial(year,number,rows)
    stamp=read(dict(sheet=f"{year}年{number}月",range="H9",headers=0))
    previous=datetime.fromtimestamp(end,timezone(timedelta(hours=8)))-timedelta(days=1)
    if (len(stamp)!=1 or len(stamp[0])!=1 or time.time()>end or
            not re.fullmatch(fr"0?{previous.month}/0?{previous.day}\s*24:00結單",stamp[0][0].strip())):
        raise ValueError("sheet_changed")
    return plans


def current_sheet(year,number):
    import csv
    import io
    import rest_time_automation as rt
    rows = list(csv.reader(io.StringIO(rt.download_monthly_base_csv())))
    if rt.monthly_base_source_month(rows)!=(year,number):
        raise ValueError("月份不符")
    return rows


def sheet_name(name):
    return "".join(name.replace("\u200b","").replace("\ufeff","").split())


def sheet_columns(rows):
    result = []
    names, numbers = set(), set()
    for i in range(2,len(rows[1])):
        no = rows[1][i].strip()
        if not no.isdigit():
            break
        name = sheet_name(rows[2][i]) if i<len(rows[2]) else ""
        if not name or name.isdigit():
            raise ValueError("姓名缺漏")
        no = int(no)
        if no in numbers or name in names:
            raise ValueError("人員欄位重複")
        result.append((i,no,name))
        names.add(name)
        numbers.add(no)
    return result


def sheet_initial(year, number, rows=None):
    import rest_time_automation as rt
    if rows is None:
        rows = current_sheet(year,number)
    columns = sheet_columns(rows)
    days = calendar.monthrange(year+1911,number)[1]
    dated = [row for row in rows[3:] if row and row[0].strip().isdigit()]
    if not columns or [int(row[0]) for row in dated]!=list(range(1,days+1)):
        raise ValueError("sheet")
    plans = []
    for i,no,name in columns:
        if no<=0 or any(len(row)<=i for row in dated):
            raise ValueError("sheet")
        codes = [row[i].strip() for row in dated]
        symbols = {day:rt.translate_monthly_base_code(code,day,name) for day,code in enumerate(codes,1)}
        plans.append((no,name,symbols,codes))
    digest = hashlib.sha256(json.dumps(plans,ensure_ascii=False).encode()).digest()
    return [(no,name,symbols) for no,name,symbols,_ in plans],digest


def sheet_preview(month, roster, extra=None):
    year, number = map(int,month.split("-"))
    try:
        rows = current_sheet(year,number)
        columns = sheet_columns(rows)
    except ValueError as exc:
        if str(exc) in ("月份不符","人員欄位重複","姓名缺漏"):
            return f"GSheet 輪休基準表{exc}，請核對當月工作表。"
        raise
    days = calendar.monthrange(year+1911,number)[1]
    dated = [row for row in rows[3:] if row and row[0].strip().isdigit()]
    if [int(row[0]) for row in dated]!=list(range(1,days+1)):
        return "GSheet 日期不完整或順序異常，請檢查當月基準表。"
    lines = [f"{month} GSheet 輪休基準表（唯讀）｜空白格未列出，不代表已確認上班。"]
    sheet_reference(extra,year,number,rows)
    prior = {}
    for name,no in roster:
        prior.setdefault(sheet_name(name),[]).append(str(no))
    for i,no,name in columns:
        if any(len(row)<=i for row in dated):
            return "GSheet 人員欄位不完整，請核對名冊。"
        detail = grouped_days(row[i] for row in dated)
        matches = prior.get(name,[])
        note = "（姓名待核）"
        if len(matches)==1 and matches[0].isdigit():
            old = int(matches[0])
            note = "" if old==no else f"（上月 {old:02d} 番）"
        lines.append(f"{no:02d} 番 {name}{note}｜"+detail)
    return "\n".join(lines) if columns else "GSheet 未找到番號及姓名，請核對名冊。"


def monthly_root():
    # Use the existing duty NAS, require one unambiguous monthly filing root.
    for address in ("10.18.65.30", "100.114.126.58"):
        public = Path(rf"\\{address}\nas\公務同仁用資料夾")
        try:
            matches = [p for p in public.glob("08-*/01業務/17超勤/每月超勤清冊") if p.is_dir()]
        except OSError:
            continue
        if len(matches)==1:
            return matches[0]
        if matches:
            break
    raise OSError("monthly share unavailable")


def file_month(send, task, auth, cancelled):
    from app_core.overtime import month_files, publish_month
    from app_core.overtime_browser import filing_downloads
    ticket = dict(job=task["job"],lease=task["lease"])
    stage = "download"
    try:
        leader = task["leader"]
        if (leader not in auth or not any(p["name"]==leader and p["role"] in
                ("小隊長","副小隊長","副分隊長","分隊長") for p in task["people"]) or cancelled()):
            raise ValueError("officer")
        raw = filing_downloads(task["month"],leader,auth[leader],cancelled)
        stage = "verify"
        send(dict(ticket, action="closeProgress",stage=stage))
        files = month_files(task["month"],task["people"],task["notes"],*raw)
        stage = "publish"
        root = monthly_root()
        send(dict(ticket, action="closeProgress",stage=stage))
        if cancelled():
            raise InterruptedError
        receipt = publish_month(root,task["month"],files,task["job"])
    except Exception:
        send(dict(ticket,action="closeResult",success=False,stage=stage))
        return
    # Losing the final acknowledgement must not trigger another export.
    send(dict(ticket,action="closeResult",success=True,**receipt))


def execute_one(send, auth, root, workbook, cancelled, channel="legacy", directory=None):
    read_only = channel in ("query","independent")
    claim = dict(action="claim", leaders=list(auth or {}), channel=channel,
                 daily=channel!="desk", directReview=channel=="desk", teamRefresh=read_only, personDuty=read_only,
                 manualExcel=channel=="desk", team=not read_only, cleanup=not read_only,
                 books=True, completedList=channel!="desk", attendanceSync=True)
    if channel=="independent":
        if directory is None and root:
            directory = staff_directory(root)
        claim.update(pid=os.getpid(), version=WORKER_VERSION, monthClose=True, readOnlyTeam=True, teamWriter=True, noticeOcr=True, noticeSearch=True,
                     team=True, directReview=True, cleanup=True, scheduleReview=True, excelOnly=True, sheetPreview=True, dutyView=True, sheetInitial=True, revisionSupport=True, smartSupport=True, sheetCutoff=True)
    if directory is not None:
        directory = dict(directory)
        claim["staffSupport"] = True
    reply = send(claim)
    if directory is not None and reply.get("bind"):
        request = reply["bind"]
        claim["binding"] = dict(job=request["job"],ids=[directory.get(n,"") for n in request["names"]])
        reply = send(claim)
    if channel=="independent" and reply.get("monthClose"):
        return file_month(send,reply["monthClose"],auth,cancelled)
    if channel=="independent" and reply.get("noticeSearch"):
        process_notice_search(send,reply["noticeSearch"],cancelled)
        return
    if channel=="independent" and reply.get("noticeOcr"):
        process_notice_ocr(send,reply["noticeOcr"],cancelled)
        return
    task = reply.get("task")
    if not task:
        return
    if task.get("mode") in ("sheet","dutyView"):
        if channel=="independent" and task["action"]=="preview" and task.get("leader") in auth and not cancelled():
            extra = {}
            try:
                if task["mode"]=="dutyView":
                    text = duty_view(task["month"],auth[task["leader"]],cancelled,extra)
                else:
                    text = sheet_preview(task["month"],task.get("sheetRoster",[]),extra)
            except Exception as exc:
                extra.clear()
                text = ("差勤同步需要具主管權限的幹部帳號，未讀取勤務基準表。" if str(exc)=="permission" else
                        "差勤同步未確認，未讀取勤務基準表，請核對月份及同步結果。" if str(exc)=="sync" else
                        "勤務基準表無法核對，請確認登入、月份及姓名。" if task["mode"]=="dutyView"
                        else "無法讀取 GSheet 輪休基準表，請稍後再試。")
            success=extra.get("firstRows" if task["mode"]=="dutyView" else "reference")
            send(dict(action="team_result",job=task["job"],lease=task["lease"],ready=False,
                      outcome="read" if success else "failed",text=text,**extra))
        return
    if task.get("mode") in ("sheetInitial","revision") and channel!="independent":
        return
    team = task["action"] in ("preview","confirm")
    if team and channel=="independent" and (task.get("mode") not in ("initial","sheetInitial","revision","rest","rotation","schedule")
                                            or task.get("leader") not in auth):
        return
    if (team and channel=="query") or (not team and channel=="desk"):
        return
    if directory is not None:
        try:
            bind_task(task,directory)
        except (ValueError,KeyError,IndexError):
            ticket = dict(job=task["job"],lease=task["lease"])
            send(dict(ticket,action="team_result",ready=False,outcome="failed",text="固定身分無法核對，未登打，請重查全隊。")
                 if team else dict(ticket,action="failed",code="identity"))
            return
    if team:
        if task.get("smart") and task["action"]=="confirm":
            return run_smart(send,task,auth,cancelled,workbook,directory)
        return run_web_team(send, task, auth, cancelled, workbook)
    ticket = {k:task[k] for k in ("job","lease")}
    last = ""
    lease_lost = False
    checked = time.monotonic()

    def stopped():
        nonlocal checked, lease_lost
        if lease_lost or cancelled():
            return True
        if last and time.monotonic() - checked >= 5:
            try:
                send(dict(ticket, action="progress", **last))
            except Exception:
                lease_lost = True
                return True
            checked = time.monotonic()
        return False

    def progress(text):
        nonlocal last, checked
        if cancelled():
            raise InterruptedError
        nonlocal lease_lost
        if isinstance(text,tuple):
            code,count,total,number = text
        else:
            code = {"啟動背景瀏覽器":"driver","登入勤務系統":"login","比對人員停休統計表":"statistics",
                    "同步基準表差勤":"syncBase","讀取 Excel 原排休息":"sheet","查核本人差勤":"portal"}.get(text,"base")
            if last and last["code"]==code:
                return
            count,total,number = 0,0,""
        payload = dict(code=code,count=count,total=total,
                       number=number if re.fullmatch("[1-9][0-9]{0,2}",number) else "")
        if payload != last:
            try:
                send(dict(ticket, action="progress", **payload))
            except Exception:
                lease_lost = True
                raise InterruptedError from None
            last = payload
            checked = time.monotonic()
    try:
        if cancelled():
            raise InterruptedError
        if task.get("nasBook") and task["action"] in ("query","duty","verify","missing","restSheet","excelOnly"):
            workbook = lambda year, month: receive_book(send, task)
        result = process(task, auth, root, workbook, progress, stopped)
        if directory is not None and task["action"]!="restInspect":
            previous = (task.get("previous") or {}).get("people",[])
            full = task["action"]=="query" and not task.get("teamDays")
            for i,p in enumerate(result["people"]):
                p["personId"] = directory.get(p["name"],"") if full else previous[i].get("personId","")
    except Exception as error:
        if lease_lost:
            return
        code = "closed" if cancelled() else str(error) if str(error) in ("invalid","account","book","identity","attendance","signed_unavailable","storage_check") else "unavailable"
        from app_core.overtime_browser import BaseReadError, LoginFailure
        if isinstance(error,LoginFailure) and not cancelled():
            code = error.code
        if isinstance(error,BaseReadError) and not cancelled():
            code = "base_"+str(error)
        send(dict(ticket, action="failed", code=code))
        return
    send(dict(ticket, action="done", result=result))


def local_fixed_drive(path):
    if os.name != "nt" or not path.is_absolute() or len(path.drive) != 2:
        return False
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3  # DRIVE_FIXED


def duty_worker_root(*, require_idle=True):
    """Use the duty desk Worker heartbeat from this Windows user's local profile."""
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    try:
        if not local_fixed_drive(local):
            return None
        path = local / "AmbulanceReturnBot" / "worker_heartbeat.json"
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(payload, dict) or payload.get("worker_id") != "sinposmart-duty-desk"
                or (require_idle and payload.get("state") != "idle") or type(payload.get("pid")) is not int
                or payload["pid"] <= 0):
            return None
        observed = datetime.fromisoformat(payload["observed_at"])
        if not -5 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 45:
            return None
        root = Path(payload["package_path"])
        if not root.is_absolute() or str(root).startswith(("\\\\", "//")) or not local_fixed_drive(root):
            return None
        root = root.resolve()
        if local_fixed_drive(root) and (root / "worker_gui.py").is_file():
            return root
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        pass
    return None


WORKER_VERSION = "2027.01.01.0204"
WORKER_FILES = {"qt_app/overtime_dialog.py", "app_core/overtime.py", "app_core/overtime_browser.py"}
WORKER_LIMIT = 2 * 1024 * 1024


def worker_bundle(release, cache):
    """Only the fixed public GitHub release channel may provide executable updates."""
    import io
    import urllib.request
    import zipfile
    version, digest = release["version"], release["sha256"]
    if not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",version) or not re.fullmatch("[a-f0-9]{64}",digest):
        raise ValueError
    url = "https://github.com/seaflun/sinposmart/releases/download/overtime-worker-"+version+"/overtime-worker.zip"
    def fetch(suffix, limit):
        with urllib.request.urlopen(url+suffix,timeout=20) as reply:
            if not reply.geturl().startswith("https://"):
                raise ValueError
            return reply.read(limit+1)
    target = cache / (version+"-"+digest+".zip")
    if fetch(".sha256.txt",256).decode("utf-8-sig").split()[0] != digest:
        raise ValueError
    if target.is_file() and target.stat().st_size <= WORKER_LIMIT:
        raw = target.read_bytes()
    else:
        raw = fetch("",WORKER_LIMIT)
    if len(raw)>WORKER_LIMIT or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if (len(archive.namelist())!=len(WORKER_FILES) or set(archive.namelist())!=WORKER_FILES
                or sum(item.file_size for item in archive.infolist())>WORKER_LIMIT):
            raise ValueError
        for name in WORKER_FILES:
            compile(archive.read(name),name,"exec")
    if not target.exists():
        cache.mkdir(parents=True,exist_ok=True)
        stage = target.with_suffix(".part")
        stage.write_bytes(raw)
        os.replace(stage,target)
    return target


# Use the installed interpreter and libraries, overlay only the three verified query modules.
_BOOT = """
import sys, os
sys.path.insert(0,sys.argv[1])
import app_core, qt_app
if sys.argv[2]:
    for package in (app_core,qt_app):
        package.__path__=[os.path.join(sys.argv[2],package.__name__)]+list(package.__path__)
from qt_app.overtime_dialog import query_main
query_main(sys.argv[3])
"""


EXTERNAL_TIMEOUT = 240
STAGES = {"claim","fetch","driver","login","base","syncBase","sheet","members","statistics","portal","notice","finish","startup"}


class QueryGuard:
    """Watch for real progress inside the isolated overtime process."""
    def __init__(self, transport):
        self.transport = transport
        self.done = threading.Event()
        self.last = None
        self.changed = time.monotonic()

    def send(self, payload):
        if payload["action"]=="progress" and payload!=self.last:
            self.changed = time.monotonic()
            self.last = payload
            if payload["code"] in STAGES:
                # Installed supervisors know "base". Keep the specific stage on the NAS.
                stage = "base" if payload["code"]=="syncBase" else payload["code"]
                print("OT_STEP",stage,payload.get("number") or "-",flush=True)
        if (payload["action"]=="team_progress" and payload!=self.last
                and payload.get("text")!="公務機核對中，請稍候"):
            self.changed = time.monotonic()
            self.last = payload
            print("OT_STEP members -",flush=True)
        reply = self.transport(payload)
        if payload["action"] in ("done","team_result"):
            print("OT_DONE",flush=True)
        if payload["action"]=="claim" and reply.get("task"):
            task = reply["task"]
            self.ticket = dict(job=task["job"],lease=task["lease"])
            # Private pipe only. Never include the lease in diagnostics or logs.
            if re.fullmatch("[a-f0-9]{32}",task["job"]) and re.fullmatch("[a-f0-9]{48}",task["lease"]):
                print("OT_CLAIM",task["job"],task["lease"],flush=True)
            self.changed = time.monotonic()
            threading.Thread(target=self.watch, daemon=True).start()
        return reply

    def watch(self):
        while not self.done.wait(3):
            if time.monotonic()-self.changed < 180:
                continue
            try:
                self.transport(dict(self.ticket,action="failed",code="stuck"))
            except Exception:
                pass
            if not self.done.is_set():
                # The existing desk supervisor replaces only this child. Never replay a lease.
                os._exit(72)
            break


AUTO_POLL = 15


def saved_person(saved,name):
    if not name or saved.invalid_file or not saved.can_persist:
        return None
    matches = []
    for account in saved.accounts:
        label = account.get("name") or re.sub(r"^\s*\d{1,2}\s*番\s*", "", account.get("display_name",""))
        label = re.sub(r"^(?:分隊長|副分隊長|小隊長|副小隊長|隊員)\s+", "", label.strip())
        if "".join(label.split())=="".join(name.split()):
            matches.append(account)
    if len(matches)==1 and matches[0].get("user_id") and matches[0].get("password"):
        return (matches[0]["user_id"],matches[0]["password"])
    return None


def local_leaders(package):
    """Read only the current official roster and existing protected duty accounts."""
    from app_core.credential_repository import create_default_credential_repository
    from app_core.schedule_repository import ScheduleRepository, business_roc_date
    day = ScheduleRepository(package / "runtime_outputs")._official_duty_day(business_roc_date())
    staff = (day or {}).get("staff") or {}
    if not staff:
        return {}
    saved = create_default_credential_repository().load()
    if saved.invalid_file or not saved.can_persist:
        return {}
    leaders = {}
    names = [str(person.get("name") or "").strip() for person in staff.values()]
    for number, person in staff.items():
        name = str(person.get("name") or "").strip()
        if not number or not name or names.count(name)!=1 or person.get("role") not in {
                "副分隊長","小隊長","副小隊長"}:
            continue
        credentials = saved_person(saved,name)
        if credentials:
            leaders[name] = credentials
    return leaders


def query_main(version):
    from app_core.operational_sync_service import OperationalSyncService
    from app_core import overtime_browser
    if WORKER_VERSION!=version:
        raise ValueError
    # Load native Excel extensions on the main thread before opening the command loop.
    # On Windows, first import of numpy in a job can block behind a stdin pipe read.
    import rest_time_automation
    global _worker_team
    if "_bundled_team" in globals():
        _worker_team = _bundled_team()
    service = OperationalSyncService(Path(sys.argv[1]))
    if not service.heartbeat_enabled:
        raise ValueError
    from app_core.notice_collection_service import NoticeCollectionService
    sync_key = NoticeCollectionService._default_sync_key()
    notices = NoticeCollectionService(Path(sys.argv[1]), sync_key_lookup=lambda: sync_key)
    overtime_browser.notice_link = notices.monthly_spreadsheet_url
    overtime_browser.notice_root = Path(sys.argv[1])
    os.environ.pop("SINPOSMART_NOTICE_COLLECTION_SYNC_KEY",None)
    # Keep the sync token out of descendant browser processes.
    os.environ.pop("SINPOSMART_CREDENTIAL_SYNC_TOKEN",None)
    stop = threading.Event()
    job = None
    def run(auth, saved_path, independent=False):
        def workbook(year, month):
            fixed = fixed_workbook(year, month)
            if fixed:
                return fixed
            try:
                from app_core.duty_sheet_service import DutySheetService
                resolver = DutySheetService(Path(sys.argv[1]))
                saved = saved_path or resolver.load_defaults().workbook_path
                return resolver.resolve_automatic_workbook(saved, f"{year:03}{month:02}01", record_selection=False)
            except Exception:
                return None
        try:
            root = duty_worker_root()
            if root and (auth or independent) and not stop.is_set():
                if independent:
                    try:
                        auth = local_leaders(Path(sys.argv[1]))
                    except Exception:
                        auth = {}
                    if stop.is_set() or duty_worker_root()!=root:
                        return
                guard = QueryGuard(service.overtime_request)
                try:
                    execute_one(guard.send,auth,root,workbook,stop.is_set,
                                channel="independent")
                finally:
                    guard.done.set()
        finally:
            auth.clear()
            print("OT_IDLE",flush=True)

    next_poll = time.monotonic()+AUTO_POLL
    print("OT_READY",flush=True)
    try:
        while True:
            # Keep the command pipe free during native imports while still accepting CANCEL.
            if os.name=="nt":
                import ctypes, msvcrt
                from ctypes import wintypes
                available = wintypes.DWORD()
                handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
                if not ctypes.windll.kernel32.PeekNamedPipe(handle,None,0,None,ctypes.byref(available),None):
                    break
                if not available.value:
                    if job and job.is_alive():
                        job.join(0.25)
                    elif time.monotonic()>=next_poll:
                        stop.clear()
                        next_poll = time.monotonic()+AUTO_POLL
                        job = threading.Thread(target=run,args=({},"",True),daemon=True)
                        job.start()
                    else:
                        time.sleep(0.25)
                    continue
            line = sys.stdin.buffer.readline()
            if not line or line==b"STOP\n":
                break
            if line==b"CANCEL\n":
                stop.set()
                next_poll = time.monotonic()+AUTO_POLL
                continue
            next_poll = time.monotonic()+AUTO_POLL
            if job and job.is_alive():
                # Never overlap a periodic check and a legacy GUI pulse.
                line = None
                continue
            stop.clear()
            job = threading.Thread(target=run,args=tuple(json.loads(line)),daemon=True)
            line = None
            job.start()
    finally:
        stop.set()
        if job:
            job.join(15)


class QueryProcess:
    """No account data in command lines, files or environment variables."""
    def __init__(self, version, archive=None):
        self.version = version
        root = Path(__file__).resolve().parents[1]
        python = Path(sys.executable)
        if python.name.lower()=="pythonw.exe":
            python = python.with_name("python.exe")
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith(
            ("DUTY_","WORKER_","SINPOSMART_")) or k.upper() in
            ("SINPOSMART_CREDENTIAL_SYNC_TOKEN","SINPOSMART_BACKEND_EVENT_URL","SINPOSMART_NOTICE_COLLECTION_SYNC_KEY")}
        self.proc = subprocess.Popen([str(python),"-I","-B","-u","-c",_BOOT,str(root),str(archive or ""),version],
            cwd=root,env=env,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.idle = threading.Event()
        self.cancel = None
        self.ticket = None
        self.completed = self.timed_out = False
        self.stage, self.number = "claim", ""
        self.changed = time.monotonic()
        self.lock = threading.Lock()
        threading.Thread(target=self._read,daemon=True).start()
        if not self.idle.wait(25) or self.proc.poll() is not None:
            self.close()
            raise RuntimeError("超勤程序啟動未確認")
        threading.Thread(target=self._watch,daemon=True,name="Overtime-watch").start()

    def _read(self):
        with self.proc.stdout as stream:
            for raw in stream:
                line = raw.strip()
                with self.lock:
                    if (line==b"OT_READY" and self.cancel is None) or line==b"OT_IDLE":
                        self.ticket = None
                        self.idle.set()
                    elif match := re.fullmatch(b"OT_CLAIM ([a-f0-9]{32}) ([a-f0-9]{48})",line):
                        self.ticket = dict(job=match[1].decode(),lease=match[2].decode())
                        self.changed = time.monotonic()
                    elif match := re.fullmatch(b"OT_STEP ([a-zA-Z]+) (-|[1-9][0-9]{0,2})",line):
                        stage = match[1].decode()
                        if stage in STAGES:
                            self.stage, self.number = stage, match[2].decode().strip("-")
                            self.changed = time.monotonic()
                    elif line==b"OT_DONE":
                        self.completed = True
                        self.ticket = None
        # EOF is not an idle notification. The supervisor must observe the exit.

    def _watch(self):
        # Runs in the parent, independent of Qt ticks, HTTP and the child's GIL.
        while self.proc.poll() is None:
            time.sleep(1)
            with self.lock:
                if self.proc.poll() is not None or self.idle.is_set():
                    continue
                if time.monotonic()-self.changed >= EXTERNAL_TIMEOUT:
                    self.timed_out = True
                    self.proc.terminate()
                    return

    def write(self, line):
        self.proc.stdin.write(line+b"\n")
        self.proc.stdin.flush()

    def submit(self, auth, cancel):
        self.cancel = cancel
        with self.lock:
            self.stage, self.number = "claim", ""
            self.changed = time.monotonic()
            self.idle.clear()
        self.write(json.dumps([auth, getattr(self,"saved_path","")]).encode("ascii"))

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=18)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)


class QuerySupervisor:
    def __init__(self, state_path=None):
        self.saved_path = ""
        self.child = None
        self.closed = threading.Event()
        self.thread = None
        self.seen = ""
        self.failed = ""
        self.retry = 0
        self.active = (WORKER_VERSION,None)
        self.fallback = self.active
        self.blocked = ""
        self.failures = 0
        self.diagnostic = None
        self.state_path = state_path
        if state_path:
            try:
                state = json.loads(state_path.read_text("utf-8"))
                if isinstance(state,dict) and type(state.get("failures")) is int and 0<=state["failures"]<=3:
                    self.failures = state["failures"]
                    if isinstance(state.get("blocked"),str) and re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",state["blocked"]):
                        self.blocked = state["blocked"]
            except (OSError,ValueError):
                pass

    def save_state(self):
        if self.state_path:
            try:
                self.state_path.parent.mkdir(parents=True,exist_ok=True)
                temp = self.state_path.with_suffix(".stage")
                temp.write_text(json.dumps(dict(failures=self.failures,blocked=self.blocked)),"utf-8")
                os.replace(temp,self.state_path)
            except OSError:
                pass  # Retain protection in memory even when local storage is unavailable.

    @staticmethod
    def start(version,path):
        if path is not None:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if path.name!=version+"-"+digest+".zip":
                raise ValueError("超勤套件驗證失敗")
        return QueryProcess(version,path)

    def fault(self, version, reason, child=None):
        self.failures = min(3,self.failures+1)
        rollback = self.failures>=2 and version>self.fallback[0]
        if rollback:
            self.blocked = max(self.blocked,version)
            self.active = self.fallback
        self.save_state()
        self.diagnostic = dict(version=version,stage=child.stage if child else "startup",event=os.urandom(8).hex(),
                               number=child.number if child else "",reason=reason,
                               failures=self.failures,rollback=rollback)

    def heartbeat(self,send,state):
        child = self.child
        payload = dict(action="worker",pid=child.proc.pid if child else 0,
                       version=child.version if child else self.active[0],state=state,seen=self.seen)
        if self.diagnostic:
            payload["diagnostic"] = self.diagnostic
        if self.blocked:
            payload["blocked"] = self.blocked
        return send(payload)

    def pulse(self, send, auth, cancel):
        if self.closed.is_set() or self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._step,args=(send,auth,cancel),daemon=True,
                                       name="Overtime-supervisor")
        self.thread.start()

    def _step(self, send, auth, cancel):
        try:
            self.tick(send,auth,cancel)
        except Exception:
            # A lost heartbeat must not stop an active query or enqueue it a second time.
            return
        finally:
            if self.closed.is_set() and self.child:
                self.child.close()

    def tick(self, send, auth, cancel):
        child = self.child
        if child and child.completed:
            if self.failures and not self.failed:
                self.failures = 0
                self.save_state()
            child.completed = False
        if child and child.proc.poll() is not None:
            reason = "timeout" if child.timed_out or child.proc.returncode==72 else "exit"
            self.fault(child.version,reason,child)
            self.child = None
            child.close()
            if child.ticket:
                try:
                    send(dict(child.ticket,action="failed",code="stuck" if reason=="timeout" else "crash"))
                except Exception:
                    pass  # Server rejects expired leases and already completed jobs.
        if self.failures>=3:
            restart = self.heartbeat(send,"paused").get("restart","")
            if not restart or restart==self.seen:
                return
            self.seen = restart
            self.failures = 0
            self.save_state()
            self.failed = ""
        if not self.child:
            try:
                self.child = self.start(*self.active)
            except Exception:
                self.fault(self.active[0],"startup")
                self.heartbeat(send,"paused" if self.failures>=3 else "failed")
                return
            self.failed = ""
        child = self.child
        idle = child.idle.is_set()
        if not idle and child.cancel and child.cancel.is_set():
            child.write(b"CANCEL")
        state = "busy" if not idle else "failed" if self.failed else "idle" if auth else "waiting"
        control = self.heartbeat(send,state)
        if not idle or self.closed.is_set():
            return
        release = control.get("release") or {}
        latest = release.get("version","")
        target = max(child.version,latest) if latest>self.blocked else child.version
        restart = control.get("restart","")
        if (restart and restart!=self.seen or target>child.version) and (
                self.failed!=target+restart or time.monotonic()>=self.retry):
            try:
                cache = Path(os.environ["LOCALAPPDATA"]) / "SinpoSmartOvertime" / "versions"
                path = self.active[1] if target==child.version else worker_bundle(release,cache)
            except Exception:
                # A failed download is not evidence of a defective worker.
                self.failed = target+restart
                self.retry = time.monotonic()+300
                return
            try:
                replacement = self.start(target,path)
            except Exception:
                self.failed = target+restart
                self.retry = time.monotonic()+300
                if target>child.version:
                    self.fallback = self.active
                self.fault(target,"startup")
                if self.blocked and target<=self.blocked:
                    self.failed = ""
                    self.seen = restart
                if self.failures>=3:
                    self.seen = restart
                    self.heartbeat(send,"paused")
                    return
            else:
                if target>child.version:
                    self.fallback = self.active
                self.active = (target,path)
                self.child = replacement
                self.seen = restart
                self.failed = ""
                child.close()
                self.heartbeat(send,"waiting")
                return
        if auth and not cancel.is_set() and not self.closed.is_set():
            child.saved_path = self.saved_path
            child.submit(auth,cancel)

    def close(self):
        self.closed.set()
        if self.child and not (self.thread and self.thread.is_alive()):
            threading.Thread(target=self.child.close,daemon=True).start()


class OvertimeAgent(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.timer = QTimer(self)
        self.timer.setInterval(15000)
        self.timer.timeout.connect(self.poll)
        self.stop = threading.Event()
        self.thread = None
        self.supervisor = QuerySupervisor(Path(os.environ.get("LOCALAPPDATA",Path.home())) /
                                          "SinpoSmartOvertime" / "guard.json")
        self.session_cancel = threading.Event()
        self.worker_timer = QTimer(self)
        self.worker_timer.setInterval(10000)
        self.worker_timer.timeout.connect(self.pulse_worker)
        if not host.readOnlyAcceptance:
            self.timer.start()
            self.worker_timer.start()
            QTimer.singleShot(0, self.pulse_worker)

    def pulse_worker(self):
        host = self.host
        service = host._operational_sync_service
        if (host.readOnlyAcceptance or host._worker_admissions_closed or service.heartbeat_enabled is not True
                or (not self.supervisor.child and not duty_worker_root(require_idle=False))):
            return
        auth = self.leaders() if host._daily_tools_idle() and duty_worker_root() else {}
        self.supervisor.saved_path = str(host._duty_sheet_controller.workbookPath or "")
        self.supervisor.pulse(service.overtime_request, auth, self.session_cancel)

    def invalidate(self):
        self.stop.set()
        self.session_cancel.set()
        self.session_cancel = threading.Event()

    def close(self):
        self.timer.stop()
        self.worker_timer.stop()
        self.invalidate()
        self.supervisor.close()

    def leaders(self):
        host = self.host
        identity = host._daily_identity_context(datetime.now())
        if not identity or identity != host._automatic_verified_context or host.readOnlyAcceptance:
            return {}
        today = (host._duty_controller._schedule_data or {}).get("today") or {}
        if today.get("roc_date") != identity[-1]:
            return {}
        leaders = {}
        for number, info in today.get("staff", {}).items():
            name = str(info.get("name") or "").strip()
            if name and info.get("role") in {"副分隊長","小隊長","副小隊長"}:
                auth = host.sessionController.saved_credentials_for_person(str(number), name)
                if auth:
                    leaders[name] = auth
        return leaders

    def poll(self):
        host = self.host
        service = host._operational_sync_service
        if (host.readOnlyAcceptance or service.heartbeat_enabled is not True
                or self.thread and self.thread.is_alive() or not host._daily_tools_idle()):
            return
        root = duty_worker_root()
        if root is None:
            return
        auth = self.leaders()
        if not auth:
            return
        sheet = host._duty_sheet_controller
        path, resolver = sheet.workbookPath, sheet._service
        stop = self.stop = threading.Event()

        def workbook(year, month):
            fixed = fixed_workbook(year, month)
            if fixed:
                return fixed
            try:
                saved = path or resolver.load_defaults().workbook_path
                return resolver.resolve_automatic_workbook(saved, f"{year:03}{month:02}01", record_selection=False)
            except Exception:
                return None

        def run():
            try:
                execute_one(service.overtime_request, auth, root, workbook, stop.is_set, channel="desk")
            except Exception:
                # Never enqueue personal reports into the general GUI event outbox.
                return
        self.thread = threading.Thread(target=run, name="SinpoSmart-overtime", daemon=True)
        self.thread.start()
