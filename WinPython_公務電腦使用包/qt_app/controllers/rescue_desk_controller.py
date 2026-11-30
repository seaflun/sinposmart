# -*- coding: utf-8 -*-
"""Open and monitor the existing public-duty rescue Worker."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, Property, QProcess, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest

from app_core.rescue_worker_install import (
    BUNDLED_MARKER,
    LAUNCHER_NAME,
    worker_directory,
    worker_has_token,
    worker_package_installed,
)


NAS_TASK_ENTRY_URL = "http://10.18.65.30:8091/"
NAS_TASK_ENTRY_HEALTH_URL = f"{NAS_TASK_ENTRY_URL}task-entry/health"
MAX_BACKGROUND_START_ATTEMPTS = 2
WORKER_DASHBOARD_EVENTS = {
    "帳密同步完成", "帳密同步失敗", "救護 Worker 啟動", "開始背景更新",
    "耗材身分證字號已補齊", "案件查詢未找到耗材身分證字號",
    "耗材登打完成", "耗材登打失敗", "勤務工作紀錄登打失敗",
}
WORKER_STATES = {
    "starting": "Worker 啟動中",
    "idle": "Worker 待命中",
    "busy": "Worker 處理中",
    "update_handoff": "Worker 更新交接中",
    "recovering": "Worker 恢復中",
    "stopping": "Worker 關閉中",
}


class RescueDeskController(QObject):
    changed = Signal()

    def __init__(
        self,
        package_dir: Path,
        heartbeat_path: Path,
        authorized: Callable[[], bool],
        parent: QObject | None = None,
        *,
        web_port: int = 8090,
        background_allowed: Callable[[], bool] | None = None,
        startup_script: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._package_dir = package_dir.resolve()
        self._heartbeat_path = heartbeat_path
        self._authorized = authorized
        self._background_allowed = background_allowed or (lambda: False)
        self._startup_script = startup_script
        self._startup_status = "尚未確認"
        self._startup_action = ""
        self._startup_install_attempted = False
        self._startup_process = QProcess(self)
        self._startup_process.setStandardOutputFile(QProcess.nullDevice())
        self._startup_process.setStandardErrorFile(QProcess.nullDevice())
        self._startup_process.finished.connect(self._startup_shortcut_finished)
        self._startup_process.errorOccurred.connect(self._startup_shortcut_error)
        self._web_port = web_port
        self._base_url = f"http://127.0.0.1:{web_port}"
        self._active = False
        self._closing = False
        self._background_enabled = False
        self._background_started = False
        self._background_launch_attempts = 0
        self._launch_deadline = 0.0
        self._launch_process: subprocess.Popen[bytes] | None = None
        self._worker_state = ""
        self._worker_pid = 0
        self._dashboard: dict = {}
        self._web_state = "unconfirmed"
        self._problem = ""
        self._probe: QNetworkReply | None = None
        self._nas_probe: QNetworkReply | None = None
        self._nas_entry_ready = False
        self._network = QNetworkAccessManager(self)
        self._network.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self._timer = QTimer(self)
        self._timer.setInterval(2500)
        self._timer.timeout.connect(self._refresh)

    @classmethod
    def for_public_pc(
        cls, authorized: Callable[[], bool], parent: QObject, *, background_allowed: Callable[[], bool],
    ) -> RescueDeskController:
        package_root = Path(__file__).resolve().parents[2]
        package = worker_directory(package_root)
        local_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        heartbeat = local_data / "AmbulanceReturnBot" / "worker_heartbeat.json"
        return cls(
            package, heartbeat, authorized, parent, background_allowed=background_allowed,
            startup_script=package_root / "install_startup_shortcut.ps1",
        )

    def _installed(self) -> bool:
        return worker_package_installed(self._package_dir)

    def _bundled(self) -> bool:
        return (self._package_dir / BUNDLED_MARKER).is_file()

    def _needs_worker_token(self) -> bool:
        return self._bundled() and not worker_has_token(self._package_dir)

    @Property(str, notify=changed)
    def nasConnectionText(self) -> str:
        route = {"lan": "區網", "tailscale": "Tailscale"}.get(self._dashboard.get("route"), "")
        if not route:
            return "等待 Worker 回報連線"
        verified = "已驗證" if self._dashboard.get("verified") is True else "尚未驗證"
        return f"{route}・{verified}"

    @Property(str, notify=changed)
    def syncedAccountText(self) -> str:
        actor = self._dashboard.get("actor_no")
        recent = self._dashboard.get("synced_actor_no")
        if recent and recent != actor:
            return f"{recent} 番已同步"
        if actor == "8":
            return "8 番（主用）"
        if actor == "19":
            return "19 番（備援）"
        if actor:
            return f"{actor} 番已同步"
        return "Worker 未回報同步番號" if self._dashboard else "等待 Worker 回報帳號"

    @Property(str, notify=changed)
    def workerVersionText(self) -> str:
        try:
            version = (self._package_dir / "VERSION.txt").read_text(encoding="utf-8-sig").strip()
        except (OSError, ValueError):
            return "—"
        return version if re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{4}", version) else "—"

    @Property(str, notify=changed)
    def windowsStartupText(self) -> str:
        return self._startup_status

    @Property(str, notify=changed)
    def workerActivityText(self) -> str:
        return "\n".join(self._dashboard.get("events", ()))

    @Property(str, notify=changed)
    def statusText(self) -> str:
        if self._problem:
            return self._problem
        if not self._installed():
            return "找不到救護 Worker 套件。"
        if self._worker_state and self._nas_entry_ready:
            return f"{WORKER_STATES[self._worker_state]}，NAS 登打入口可用。"
        if self._needs_worker_token():
            return "救護 Worker 已安裝，請先於 Worker 的 .env 設定 WORKER_TOKEN。"
        if self._web_state == "foreign":
            return "本機登打連接埠由其他程式使用。"
        if self._worker_state:
            entry = "登打頁可用" if self._web_state == "ready" else "等待本機登打頁"
            return f"{WORKER_STATES[self._worker_state]}，{entry}。"
        if self._launch_deadline > monotonic():
            return "Worker 啟動中，等待回報。"
        if self._launch_process is not None:
            return "Worker 背景程序已啟動，尚未回報。"
        if self._web_state == "ready":
            return "登打頁已啟動，等待目前 Windows 帳號的 Worker 回報。"
        if self._web_state == "absent":
            return "Worker 尚未啟動。"
        if self._web_state == "unreachable":
            return "無法確認本機登打頁。"
        return "正在確認本機登打頁。"

    def _can_launch(self) -> bool:
        return (
            self._installed() and self._web_state == "absent"
            and not self._needs_worker_token() and not self._worker_state
            and self._launch_process is None and self._launch_deadline <= monotonic()
        )

    @Property(bool, notify=changed)
    def canStart(self) -> bool:
        return self._active and self._can_launch()

    @Property(bool, notify=changed)
    def canOpen(self) -> bool:
        return (
            self._active and self._installed() and (self._nas_entry_ready or self._web_state == "ready")
            and self._worker_state in {"idle", "busy"}
        )

    @Slot(bool)
    def setActive(self, active: bool) -> None:
        if self._closing or active == self._active:
            return
        self._active = active
        if not active:
            self._nas_entry_ready = False
            if self._nas_probe is not None:
                self._nas_probe.abort()
        if active or (self._background_enabled and not self._background_started):
            self._timer.start()
            self._refresh()
            if active:
                self._check_windows_startup()
        else:
            self._timer.stop()
            self._web_state = "unconfirmed"
            if self._probe is not None:
                self._probe.abort()
            self.changed.emit()

    @Slot()
    def enableBackground(self) -> None:
        if self._closing or self._background_enabled:
            return
        self._background_enabled = True
        self._register_windows_startup()
        self._timer.start()
        self._refresh()

    def prepare_shutdown_admission(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._active = False
        self._nas_entry_ready = False
        self._timer.stop()
        if (self._startup_action == "check"
                and self._startup_process.state() != QProcess.ProcessState.NotRunning):
            # CheckOnly reads the shortcut. Let an in-progress shortcut install finish.
            self._startup_process.kill()
        for reply in (self._probe, self._nas_probe):
            if reply is not None and reply.isRunning():
                reply.abort()

    def _register_windows_startup(self) -> None:
        if self._startup_install_attempted or not self._background_allowed() or not self._bundled():
            return
        if self._start_windows_startup_process("install"):
            self._startup_install_attempted = True

    def _check_windows_startup(self) -> None:
        self._start_windows_startup_process("check")

    def _start_windows_startup_process(self, action: str) -> bool:
        if (self._closing or self._startup_action or sys.platform != "win32" or self._startup_script is None
                or not self._startup_script.is_file()):
            return False
        self._startup_action = action
        check_only = action == "check"
        self._startup_status = "正在檢查此 Windows 帳號" if check_only else "正在設定此 Windows 帳號"
        arguments = ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                     "-WindowStyle", "Hidden", "-File", str(self._startup_script)]
        if check_only:
            arguments.append("-CheckOnly")
        self._startup_process.start("powershell.exe", arguments)
        self.changed.emit()
        return True

    def _startup_shortcut_finished(self, exit_code: int, status: QProcess.ExitStatus) -> None:
        if not self._startup_action:
            return
        if status != QProcess.ExitStatus.NormalExit:
            self._startup_shortcut_error()
            return
        if self._startup_action == "check":
            self._startup_status = {
                0: "已確認此帳號的啟動捷徑",
                3: "此帳號未設定啟動捷徑",
                4: "啟動捷徑指向其他位置",
            }.get(exit_code, "無法確認此帳號的啟動捷徑")
        elif exit_code == 0:
            self._startup_status = "此帳號下次登入時啟動"
        else:
            self._startup_shortcut_error()
            return
        self._startup_action = ""
        self.changed.emit()

    def _startup_shortcut_error(self, *_args: object) -> None:
        if self._startup_action:
            self._startup_status = (
                "無法確認此帳號的啟動捷徑" if self._startup_action == "check"
                else "此帳號的登入啟動設定失敗"
            )
            self._startup_action = ""
            self.changed.emit()

    @Slot()
    def startWorker(self) -> None:
        if self._authorized() and self.canStart:
            self._launch_worker()

    def _launch_worker(self) -> None:
        self._read_worker_state()
        if self._worker_state or not self._web_port_available():
            self._refresh()
            return
        self._problem = ""
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("SINPOSMART_") and key.upper() not in {"DUTY_ACCOUNT", "DUTY_PASSWORD"}
        }
        bundled = self._bundled()
        if bundled:
            env = {key: value for key, value in env.items() if not key.upper().startswith("WORKER_")}
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            env["WINPYTHON_DIR"] = str(pythonw.parent)
            env["WORKER_RUN_ONCE"] = "false"
            env["WORKER_GUI_EMBEDDED"] = "true"
            command = [str(pythonw), str(self._package_dir / "worker_gui.py")]
        else:
            wscript = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "wscript.exe"
            command = [str(wscript), str(self._package_dir / LAUNCHER_NAME)]
        env.update(
            WORKER_GUI_START_MINIMIZED="true",
            WORKER_STARTUP_LAUNCHER_ENABLED="false",
            DESKTOP_WEB_OPEN_BROWSER="false",
        )
        self._launch_deadline = monotonic() + 45
        try:
            process = subprocess.Popen(
                command,
                cwd=self._package_dir,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            self._problem = "無法啟動救護 Worker，請確認公務電腦使用包可執行。"
        else:
            if bundled:
                self._launch_process = process
        self.changed.emit()

    @Slot()
    def openEntry(self) -> None:
        if not self._authorized() or not self.canOpen:
            return
        url = NAS_TASK_ENTRY_URL if self._nas_entry_ready else f"{self._base_url}/task-entry"
        if not QDesktopServices.openUrl(QUrl(url)):
            self._problem = "無法開啟登打網頁。"
            self.changed.emit()

    def _read_worker_state(self) -> None:
        self._worker_state = ""
        self._worker_pid = 0
        try:
            heartbeat = json.loads(self._heartbeat_path.read_text(encoding="utf-8"))
            observed = datetime.fromisoformat(heartbeat["observed_at"])
            age = (datetime.now(timezone.utc) - observed).total_seconds()
            if -5 <= age <= 45 and Path(heartbeat["package_path"]) == self._package_dir:
                state = heartbeat["state"]
                if state in WORKER_STATES:
                    self._worker_state = state
                    pid = heartbeat.get("pid")
                    if type(pid) is int and pid > 0:
                        self._worker_pid = pid
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _read_dashboard(self) -> None:
        self._dashboard = {}
        if not self._worker_pid:
            return
        path = self._heartbeat_path.with_name("worker_dashboard.json")
        try:
            with path.open("rb") as handle:
                raw = handle.read(8193)
            if len(raw) > 8192:
                return
            payload = json.loads(raw)
            if (not isinstance(payload, dict) or type(payload.get("pid")) is not int
                    or payload["pid"] != self._worker_pid
                    or Path(payload["package_path"]) != self._package_dir):
                return
        except (OSError, ValueError, TypeError, KeyError):
            return
        route = payload.get("route")
        events = payload.get("events")
        self._dashboard = {
            "route": route if route in ("lan", "tailscale") else "",
            "verified": payload.get("verified") is True,
            "actor_no": self._dashboard_actor_no(payload.get("actor_no")),
            "synced_actor_no": self._dashboard_actor_no(payload.get("synced_actor_no")),
            "events": [
                line for line in events[-12:] if isinstance(line, str)
                and re.match(r"^\d{2}:\d{2}:\d{2} ", line) and line[9:] in WORKER_DASHBOARD_EVENTS
            ] if isinstance(events, list) else [],
        }

    @staticmethod
    def _dashboard_actor_no(value: object) -> str:
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,3}", value):
            return value.lstrip("0")
        return ""

    def _refresh(self) -> None:
        if self._closing:
            return
        if self._background_enabled:
            self._register_windows_startup()
        self._read_worker_state()
        if self._worker_state:
            self._launch_deadline = 0.0
        if self._worker_state in {"idle", "busy"}:
            self._problem = ""
        if self._launch_process is not None:
            exit_code = self._launch_process.poll()
            if exit_code is not None:
                self._launch_process = None
                if not self._worker_state:
                    self._problem = f"救護 Worker 尚未回報，啟動程序已結束（代碼 {exit_code}）。"
        if self._installed() and self._probe is None:
            if self._web_port_available():
                self._web_state = "absent"
            else:
                request = QNetworkRequest(QUrl(f"{self._base_url}/status"))
                request.setTransferTimeout(4000)
                request.setAttribute(
                    QNetworkRequest.Attribute.RedirectPolicyAttribute,
                    QNetworkRequest.RedirectPolicy.ManualRedirectPolicy,
                )
                self._probe = self._network.get(request)
                self._probe.finished.connect(self._probe_finished)
        if self._active:
            self._read_dashboard()
            self._refresh_nas_entry()
        self._start_background_if_ready()
        self.changed.emit()

    def _start_background_if_ready(self) -> None:
        if not self._background_enabled or self._background_started or not self._background_allowed():
            return
        if self._worker_state in {"idle", "busy"}:
            self._background_started = True
        elif self._can_launch() and worker_has_token(self._package_dir):
            if self._background_launch_attempts < MAX_BACKGROUND_START_ATTEMPTS:
                self._background_launch_attempts += 1
                self._launch_worker()
            else:
                self._problem = self._problem or "救護 Worker 啟動後尚未回報，請在此頁手動啟動。"
                self._background_started = True
        if self._background_started and not self._active:
            self._timer.stop()

    def _refresh_nas_entry(self) -> None:
        if not self._installed() or self._worker_state not in {"idle", "busy"}:
            self._nas_entry_ready = False
            return
        if self._nas_probe is not None:
            return
        request = QNetworkRequest(QUrl(NAS_TASK_ENTRY_HEALTH_URL))
        request.setTransferTimeout(1500)
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        self._nas_probe = self._network.get(request)
        self._nas_probe.finished.connect(self._nas_probe_finished)

    def _nas_probe_finished(self) -> None:
        reply, self._nas_probe = self._nas_probe, None
        if reply is None:
            return
        try:
            self._nas_entry_ready = False
            if (self._active and self._worker_state in {"idle", "busy"}
                    and reply.error() == QNetworkReply.NetworkError.NoError
                    and reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) == 200):
                try:
                    payload = json.loads(bytes(reply.read(1025)))
                    self._nas_entry_ready = isinstance(payload, dict) and (
                        payload.get("ok") is True and payload.get("mode") == "task_entry"
                    )
                except (ValueError, TypeError):
                    pass
            self.changed.emit()
        finally:
            reply.deleteLater()

    def _web_port_available(self) -> bool:
        try:
            with socket.socket() as listener:
                if os.name == "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind(("127.0.0.1", self._web_port))
        except OSError:
            return False
        return True

    def _probe_finished(self) -> None:
        reply, self._probe = self._probe, None
        if reply is None:
            return
        try:
            if not self._active:
                return
            self._web_state = "unreachable"
            if reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) is not None:
                self._web_state = "foreign"
                if reply.error() == QNetworkReply.NetworkError.NoError:
                    try:
                        payload = json.loads(bytes(reply.readAll()))
                        if payload["ok"] is True and Path(payload["app_dir"]) == self._package_dir:
                            self._web_state = "ready"
                    except (ValueError, KeyError, TypeError):
                        pass
            self.changed.emit()
        finally:
            reply.deleteLater()
