# -*- coding: utf-8 -*-
"""Open and monitor the existing public-duty rescue Worker."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, Property, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkReply, QNetworkRequest


LAUNCHER_NAME = "RUN_WORKER_GUI_WINPYTHON.vbs"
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
    ) -> None:
        super().__init__(parent)
        self._package_dir = package_dir.resolve()
        self._heartbeat_path = heartbeat_path
        self._authorized = authorized
        self._web_port = web_port
        self._base_url = f"http://127.0.0.1:{web_port}"
        self._active = False
        self._launch_deadline = 0.0
        self._worker_state = ""
        self._web_state = "unconfirmed"
        self._problem = ""
        self._probe: QNetworkReply | None = None
        self._network = QNetworkAccessManager(self)
        self._network.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self._timer = QTimer(self)
        self._timer.setInterval(2500)
        self._timer.timeout.connect(self._refresh)

    @classmethod
    def for_public_pc(cls, authorized: Callable[[], bool], parent: QObject) -> RescueDeskController:
        configured = os.environ.get("SINPOSMART_AMBULANCE_WORKER_DIR", "").strip()
        package = Path(configured or "D:/WinPython_公務電腦使用包")
        local_data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        heartbeat = local_data / "AmbulanceReturnBot" / "worker_heartbeat.json"
        return cls(package, heartbeat, authorized, parent)

    def _installed(self) -> bool:
        return (self._package_dir / LAUNCHER_NAME).is_file() and (self._package_dir / "worker_gui.py").is_file()

    @Property(str, notify=changed)
    def statusText(self) -> str:
        if self._problem:
            return self._problem
        if not self._installed():
            return "找不到救護 Worker 套件。"
        if self._web_state == "foreign":
            return "本機登打連接埠由其他程式使用。"
        if self._worker_state:
            entry = "登打頁可用" if self._web_state == "ready" else "等待本機登打頁"
            return f"{WORKER_STATES[self._worker_state]}，{entry}。"
        if self._launch_deadline > monotonic():
            return "Worker 啟動中，等待回報。"
        if self._web_state == "ready":
            return "登打頁已啟動，等待目前 Windows 帳號的 Worker 回報。"
        if self._web_state == "absent":
            return "Worker 尚未啟動。"
        if self._web_state == "unreachable":
            return "無法確認本機登打頁。"
        return "正在確認本機登打頁。"

    @Property(bool, notify=changed)
    def canStart(self) -> bool:
        return (
            self._active and self._installed() and self._web_state == "absent"
            and not self._worker_state and self._launch_deadline <= monotonic()
        )

    @Property(bool, notify=changed)
    def canOpen(self) -> bool:
        return (
            self._active and self._installed() and self._web_state == "ready"
            and self._worker_state in {"idle", "busy"}
        )

    @Slot(bool)
    def setActive(self, active: bool) -> None:
        if active == self._active:
            return
        self._active = active
        if active:
            self._timer.start()
            self._refresh()
        else:
            self._timer.stop()
            self._web_state = "unconfirmed"
            if self._probe is not None:
                self._probe.abort()
            self.changed.emit()

    @Slot()
    def startWorker(self) -> None:
        if not self._authorized() or not self.canStart:
            return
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
        env.update(
            WORKER_GUI_START_MINIMIZED="true",
            WORKER_STARTUP_LAUNCHER_ENABLED="false",
            DESKTOP_WEB_OPEN_BROWSER="false",
        )
        wscript = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "wscript.exe"
        try:
            subprocess.Popen(
                [str(wscript), str(self._package_dir / LAUNCHER_NAME)],
                cwd=self._package_dir,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            self._problem = "無法啟動救護 Worker，請確認公務電腦使用包可執行。"
        else:
            self._launch_deadline = monotonic() + 45
        self.changed.emit()

    @Slot()
    def openEntry(self) -> None:
        if not self._authorized() or not self.canOpen:
            return
        if not QDesktopServices.openUrl(QUrl(f"{self._base_url}/task-entry")):
            self._problem = "無法開啟登打網頁。"
            self.changed.emit()

    def _read_worker_state(self) -> None:
        self._worker_state = ""
        try:
            heartbeat = json.loads(self._heartbeat_path.read_text(encoding="utf-8"))
            observed = datetime.fromisoformat(heartbeat["observed_at"])
            age = (datetime.now(timezone.utc) - observed).total_seconds()
            if -5 <= age <= 45 and Path(heartbeat["package_path"]) == self._package_dir:
                state = heartbeat["state"]
                if state in WORKER_STATES:
                    self._worker_state = state
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _refresh(self) -> None:
        self._read_worker_state()
        if self._worker_state:
            self._launch_deadline = 0.0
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
        self.changed.emit()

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
