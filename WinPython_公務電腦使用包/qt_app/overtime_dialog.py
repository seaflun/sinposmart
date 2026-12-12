"""Local duty GUI opt-in and background processing for NAS overtime requests."""
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
import platform
import threading
import time

from PySide6.QtCore import QObject, QSettings, QTimer
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QLabel, QLineEdit, QPushButton)

from app_core.overtime import Person, audit, defaults, pending_days, reports, rest_days


def collect(*args):
    from app_core.overtime_browser import collect as query
    return query(*args)


def personal(*args):
    from app_core.overtime_browser import personal as verify
    return verify(*args)


def restore_person(raw):
    values = {f.name: raw[f.name] for f in fields(Person)}
    for k in ("plan","stats","details","approvals"):
        values[k] = {int(d): v for d, v in values[k].items()}
    return Person(**values)


def snapshot(p, month, rule):
    summary, _ = audit(p, rule)
    gaps, capacity, notes = rest_days(p, rule)
    return dict(asdict(p), pending=sorted(pending_days(p)), summary=summary,
                reports=list(reports(p, month, rule)), gaps=gaps, capacity=capacity, notes=notes)


def process(task, auth, root, workbook, progress, cancelled):
    year, month = map(int, task["month"].split("-"))
    old = task.get("previous") or {}
    rule = old.get("rule") or defaults(year)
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
                p.active = previous.active
                if (previous.top, previous.lower, previous.plan) == (p.top, p.lower, p.plan):
                    p.moves = previous.moves
                    p.approvals = previous.approvals
                    if p.approvals:
                        p.warnings.append("沿用上次本人單，必要時重新補查")
                elif previous.moves or previous.approvals:
                    p.warnings.append("原始資料變更，請重核遞補與本人單")
        action = "missing"
    else:
        people = [restore_person(raw) for raw in old["people"]]
    if action not in ("review", "verify", "missing"):
        raise ValueError("invalid")
    if action == "review":
        rule = task["rule"]
        p = people[task["index"]]
        p.active, p.moves = task["active"], task["moves"]
        if any("無效" in audit(person, rule)[0] for person in people):
            raise ValueError("invalid")
    elif action in ("verify","missing"):
        for p in people if action == "missing" else [people[task["index"]]]:
            if cancelled():
                raise InterruptedError
            days = pending_days(p) if action == "missing" else {
                d for d, row in enumerate(p.lower, 1) if "停" in row+p.top[d-1] or d in p.stats}
            if not days:
                continue
            if task["action"] == "query" and any(w.startswith("統計查詢未確認") for w in p.warnings):
                p.warnings.append("統計來源未確認，暫停自動補查，請重查全隊或手動補查")
                continue
            p.warnings = [s for s in p.warnings if not s.startswith("本人補查")]
            try:
                results = personal(root, p.name, year, month, days, progress, cancelled)
                p.approvals.update(results)
                missing = days.difference(results)
                if missing:
                    p.warnings.append("本人補查未見核准列 " + "、".join(map(str,sorted(missing))) + " 日")
            except InterruptedError:
                raise
            except Exception:
                p.warnings.append("本人補查未完成，請確認 Worker 本人帳號與差勤查詢月份")
    if cancelled():
        raise InterruptedError
    return dict(month=task["month"], queried=queried, rule=rule,
                people=[snapshot(p, month, rule) for p in people])


def execute_one(send, auth, root, workbook, cancelled):
    task = send({"action":"claim", "leaders":list(auth or {}), "daily":True}).get("task")
    if not task:
        return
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
        result = process(task, auth, root, workbook, progress, stopped)
    except Exception as error:
        if lease_lost:
            return
        code = "closed" if cancelled() else str(error) if str(error) in ("invalid","account") else "unavailable"
        send(dict(ticket, action="failed", code=code))
        return
    send(dict(ticket, action="done", result=result))


class OvertimeAgent(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.settings = QSettings("SinpoSmart", "Overtime")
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

    def enabled(self):
        return self.settings.value("publicPC", "") == platform.node() and bool(platform.node())

    def configure(self):
        if self.host.readOnlyAcceptance or not self.host.sessionController.isLoggedIn:
            return
        dialog = QDialog()
        dialog.setWindowTitle("超勤業務 · 公務機接單設定")
        dialog.setMinimumWidth(480)
        layout = QFormLayout(dialog)
        layout.setSpacing(14)
        enable = QCheckBox("指定這台公務機接收網站查詢")
        enable.setChecked(self.enabled())
        layout.addRow(enable)
        layout.addRow("已儲存幹部", QLabel("、".join(self.leaders()) or "請更新今日名冊"))
        folder = QLineEdit(self.settings.value("worker", ""))
        browse = QPushButton("選擇 Worker 安裝資料夾")
        browse.clicked.connect(lambda: folder.setText(
            QFileDialog.getExistingDirectory(dialog, "選取含 worker_gui.py 的本機資料夾") or folder.text()))
        layout.addRow(browse, folder)
        hint = QLabel("使用值班台勤務表路徑。重新整理今日名冊後，請在網站選擇幹部。")
        hint.setWordWrap(True)
        layout.addRow(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("儲存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        layout.addRow(buttons)
        buttons.rejected.connect(dialog.reject)

        def save():
            path = folder.text().strip()
            if enable.isChecked() and (not path or path.startswith(("//","\\\\"))
                                       or not (Path(path)/"worker_gui.py").is_file()):
                hint.setText("請確認幹部與公務機本機 Worker 安裝資料夾。")
                return
            self.stop.set()
            self.settings.setValue("publicPC", platform.node() if enable.isChecked() else "")
            self.settings.setValue("worker", path)
            dialog.accept()
        buttons.accepted.connect(save)
        self.host.sessionController.sessionChanged.connect(dialog.reject)
        dialog.exec()

    def poll(self):
        host = self.host
        service = host._operational_sync_service
        if (not self.enabled() or host.readOnlyAcceptance or service.heartbeat_enabled is not True
                or self.thread and self.thread.is_alive() or not host._daily_tools_idle()):
            return
        auth = self.leaders()
        if not auth:
            return
        sheet = host._duty_sheet_controller
        path, resolver = sheet.workbookPath, sheet._service
        root = self.settings.value("worker", "")
        stop = self.stop = threading.Event()

        def workbook(year, month):
            try:
                saved = path or resolver.load_defaults().workbook_path
                return resolver.resolve_automatic_workbook(saved, f"{year:03}{month:02}01")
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
