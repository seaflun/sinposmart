"""Automatic duty desk discovery and background processing for NAS overtime requests."""
from dataclasses import asdict, fields
from datetime import datetime, timezone
from pathlib import Path
import base64
import hashlib
import json
import os
import threading
import time

from PySide6.QtCore import QObject, QTimer

from app_core.overtime import Person, audit, defaults, pending_days, reports, rest_days


def collect(*args):
    from app_core.overtime_browser import collect as query
    return query(*args)


def personal(*args):
    from app_core.overtime_browser import personal as verify
    return verify(*args)


def restore_person(raw):
    values = {f.name: raw[f.name] for f in fields(Person) if f.name != "public_leave"}
    values["public_leave"] = raw.get("public_leave", {})
    for k in ("plan","stats","details","approvals","public_leave"):
        values[k] = {int(d): v for d, v in values[k].items()}
    return Person(**values)


def snapshot(p, month, rule):
    summary, _ = audit(p, rule)
    gaps, capacity, notes = rest_days(p, rule)
    return dict(asdict(p), pending=sorted(pending_days(p)), summary=summary,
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


def process(task, auth, root, workbook, progress, cancelled):
    year, month = map(int, task["month"].split("-"))
    old = task.get("previous") or {}
    rule = defaults(year)
    saved = task.get("rule") or old.get("rule") or {}
    rule.update({key: saved[key] for key in rule if key in saved})
    action = task["action"]
    queried = old.get("queried")
    if action == "query":
        path = workbook(year, month)
        if task.get("leader") not in auth:
            raise ValueError("account")
        people = collect(year, month, auth[task["leader"]], path, progress, cancelled)
        if not people or cancelled():
            raise InterruptedError
        queried = datetime.now().isoformat(timespec="seconds")
        prior = {raw["name"]: restore_person(raw) for raw in old.get("people", [])}
        for p in people:
            previous = prior.get(p.name)
            if previous and previous.number == p.number and previous.role == p.role:
                if (previous.top, previous.lower, previous.plan) == (p.top, p.lower, p.plan):
                    p.moves = previous.moves
                    p.approvals = previous.approvals
                    p.public_leave = previous.public_leave
                    if p.approvals:
                        p.warnings.append("沿用上次本人單，必要時重新補查")
                elif previous.moves or previous.approvals:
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
            targets = [p for p in people if [str(p.number),p.name] in task["targets"]]
            if not targets or len(targets) != len(task["targets"]) or len({p.name for p in targets}) != len(targets):
                raise ValueError("invalid")
        for p in targets:
            if cancelled():
                raise InterruptedError
            days = pending_days(p) if action == "missing" and "targets" not in task else {
                d for d, row in enumerate(p.lower, 1) if "停" in row+p.top[d-1] or d in p.stats}
            leave = {d: row for d, row in enumerate(p.lower, 1)
                     if "公" in row and (action == "verify" or d not in p.public_leave)}
            if days and task["action"] == "query" and any(w.startswith("統計查詢未確認") for w in p.warnings):
                p.warnings.append("統計來源未確認，暫停自動補查，請重查全隊或手動補查")
                days = set()
            if not days and not leave:
                continue
            p.warnings = [s for s in p.warnings if not s.startswith(("本人補查","沿用上次本人單","公假時段待核"))]
            for d in leave:
                p.public_leave.pop(d,None)
            try:
                extra = (leave,p.public_leave) if leave else ()
                results = personal(root, p.name, year, month, days, progress, cancelled, *extra)
                p.approvals.update(results)
                absent = sorted(leave.keys() - p.public_leave.keys())
                if absent:
                    p.warnings.append("公假時段待核：" + "、".join(map(str,absent)) + " 日")
                missing = days.difference(results)
                if missing:
                    p.warnings.append("本人補查未見核准列 " + "、".join(map(str,sorted(missing))) + " 日")
            except InterruptedError:
                raise
            except Exception as exc:
                from app_core.overtime_browser import PortalError
                p.warnings.append("本人補查：" + (str(exc) if isinstance(exc, PortalError) else "背景查詢未完成"))
    if cancelled():
        raise InterruptedError
    return dict(month=task["month"], queried=queried, rule=rule,
                people=[snapshot(p, month, rule) for p in people])


# Keep the reviewed changes on this duty PC only. A restart invalidates confirmation.
_team_cache = {}


def run_web_team(send, task, auth, cancelled, workbook=None):
    from app_core.team_monthly import run_team, run_cleanup
    ticket = {k:task[k] for k in ("job","lease")}
    key = tuple(task[k] for k in ("job","month","leader","mode"))
    preview = task["action"] == "preview"
    prior = _team_cache.pop(key, None)
    _team_cache.clear()
    checked = time.monotonic()

    def progress(text):
        nonlocal checked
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
    try:
        if not preview and (not prior or time.monotonic()-prior[0] > 1200):
            raise ValueError
        year, month = map(int, task["month"].split("-"))
        path = receive_book(send, task) if task.get("nasBook") else (workbook or fixed_workbook)(year, month)
        digest = hashlib.sha256(path).digest() if isinstance(path, bytes) else None
        if not preview and digest != prior[2]:
            raise ValueError("book")
        if not path:
            text = "找不到當月 Excel 名冊，未執行。"
        else:
            check()
            if task["mode"] == "cleanup":
                approved = None
                if not preview:
                    ids = task["selected"]
                    if not ids or len(ids) != len(set(ids)):
                        raise ValueError
                    approved = [prior[1][token] for token in ids]
                changes, text = run_cleanup(auth[task["leader"]], path, year, month, approved, progress, check)
                if preview:
                    extra["choices"] = {token:item.label() for token,item in changes.items()}
            else:
                ledger = Path(__file__).resolve().parents[2] / "local_data/DutyAutomation/team_provisional.sqlite"
                changes, text = run_team(auth[task["leader"]], path, year, month, task["mode"] == "correct",
                                         None if preview else prior[1], progress, check, ledger)
            if preview and changes and not cancelled():
                _team_cache[key] = (time.monotonic(), changes, digest)
                ready = True
    except Exception as exc:
        text = ("NAS 勤務表讀取失敗或已變動，請重新選檔並預覽。" if str(exc) == "book" else
                "預覽未完成，請確認幹部、勤務表及 Google 來源月份。" if preview else
                "預覽失效或作業中斷。請先回查已送出的資料，勿重送。")
    send(dict(ticket, action="team_result", text=text, ready=ready, **extra))


def execute_one(send, auth, root, workbook, cancelled):
    task = send({"action":"claim", "leaders":list(auth or {}), "daily":True, "team":True, "cleanup":True, "books":True, "completedList":True}).get("task")
    if not task:
        return
    if task["action"] in ("preview","confirm"):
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
                send(dict(ticket, action="progress", code=last))
            except Exception:
                lease_lost = True
                return True
            checked = time.monotonic()
        return False

    def progress(text):
        nonlocal last, checked
        if cancelled():
            raise InterruptedError
        code = ("portal" if "本人差勤" in text else "sheet" if "Excel" in text else
                "statistics" if "統計" in text else "base")
        if code != last:
            send(dict(ticket, action="progress", code=code))
            last = code
            checked = time.monotonic()
    try:
        if cancelled():
            raise InterruptedError
        if task.get("nasBook") and task["action"] == "query":
            workbook = lambda year, month: receive_book(send, task)
        result = process(task, auth, root, workbook, progress, stopped)
    except Exception as error:
        if lease_lost:
            return
        code = "closed" if cancelled() else str(error) if str(error) in ("invalid","account","book") else "unavailable"
        send(dict(ticket, action="failed", code=code))
        return
    send(dict(ticket, action="done", result=result))


def local_fixed_drive(path):
    if os.name != "nt" or not path.is_absolute() or len(path.drive) != 2:
        return False
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3  # DRIVE_FIXED


def duty_worker_root():
    """Use the duty desk Worker heartbeat from this Windows user's local profile."""
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    try:
        if not local_fixed_drive(local):
            return None
        path = local / "AmbulanceReturnBot" / "worker_heartbeat.json"
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(payload, dict) or payload.get("worker_id") != "sinposmart-duty-desk"
                or payload.get("state") != "idle" or type(payload.get("pid")) is not int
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


class OvertimeAgent(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.timer = QTimer(self)
        self.timer.setInterval(15000)
        self.timer.timeout.connect(self.poll)
        self.stop = threading.Event()
        self.thread = None
        if not host.readOnlyAcceptance:
            self.timer.start()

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
            if name and info.get("role") in {"分隊長","副分隊長","小隊長","副小隊長"}:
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
                execute_one(service.overtime_request, auth, root, workbook, stop.is_set)
            except Exception:
                # Never enqueue personal reports into the general GUI event outbox.
                return
        self.thread = threading.Thread(target=run, name="SinpoSmart-overtime", daemon=True)
        self.thread.start()
