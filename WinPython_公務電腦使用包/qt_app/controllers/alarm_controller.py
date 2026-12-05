from __future__ import annotations

import ctypes
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QIODevice, QLockFile, QObject, Property, QSaveFile, QTimer, QUrl, Signal, Slot
from PySide6.QtMultimedia import QSoundEffect


def is_active_windows_console() -> bool:
    if sys.platform != "win32":
        return True
    kernel = ctypes.windll.kernel32
    current_session = ctypes.c_ulong()
    return bool(kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ctypes.byref(current_session))) and (
        current_session.value == kernel.WTSGetActiveConsoleSessionId()
    )


def next_alarm_time(clock_time: time, days: tuple[int, ...], after: datetime) -> datetime:
    for offset in range(8):
        day = after.date() + timedelta(days=offset)
        due = datetime.combine(day, clock_time)
        if due > after and (not days or day.weekday() in days):
            return due
    raise ValueError("找不到下一次鬧鐘時間。")


@dataclass(frozen=True)
class Alarm:
    id: str
    clock_time: time
    text: str
    days: tuple[int, ...]
    due: datetime

    @staticmethod
    def fields(clock_text: str, reminder: str, weekdays: list) -> tuple[time, str, tuple[int, ...]]:
        try:
            clock_time = time.fromisoformat(clock_text)
            if clock_time.strftime("%H:%M") != clock_text:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("請輸入 24 小時制的時間，例如 07:30。") from None
        if not isinstance(reminder, str) or not 1 <= len(reminder.strip()) <= 160:
            raise ValueError("請輸入 1 至 160 字的提醒事項。")
        if not isinstance(weekdays, list) or any(type(day) is not int or not 0 <= day <= 6 for day in weekdays):
            raise ValueError("重複日期必須是週一到週日。")
        return clock_time, reminder.strip(), tuple(sorted(set(weekdays)))

    @classmethod
    def from_record(cls, row: dict) -> Alarm:
        alarm_id = row["id"]
        clock_time, text, days = cls.fields(row["time"], row["text"], row["days"])
        due = datetime.fromisoformat(row["due"])
        if not isinstance(alarm_id, str) or not alarm_id or due.time() != clock_time or due.tzinfo is not None:
            raise ValueError("無效的鬧鐘資料。")
        if days and due.weekday() not in days:
            raise ValueError("無效的鬧鐘日期。")
        return cls(alarm_id, clock_time, text, days, due)

    def record(self) -> dict:
        return {"id": self.id, "time": self.clock_time.strftime("%H:%M"), "text": self.text,
                "days": list(self.days), "due": self.due.isoformat(timespec="minutes")}

    def view(self, now: datetime) -> dict:
        repeat = "、".join("週" + "一二三四五六日"[day] for day in self.days)
        return {**self.record(), "nextDue": self.due.strftime("%Y/%m/%d %H:%M"),
                "repeat": repeat or "單次", "pending": self.due <= now}


class AlarmController(QObject):
    changed = Signal()
    storageMessageChanged = Signal()
    soundMessageChanged = Signal()

    def __init__(
        self,
        path: Path,
        sound_path: Path,
        *,
        enabled: bool = True,
        clock: Callable[[], datetime] = datetime.now,
        active_console: Callable[[], bool] = is_active_windows_console,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._path = path
        self._sound_path = sound_path
        self._enabled = enabled
        self._clock = clock
        self._active_console = active_console
        self._active = False
        self._view: list[dict] = []
        self._pending: list[dict] = []
        self._storage_message = ""
        self._sound_message = ""
        self._sound: QSoundEffect | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.poll)

    @Property(bool, notify=changed)
    def canManage(self) -> bool:
        return self._active

    @Property("QVariantList", notify=changed)
    def alarms(self) -> list[dict]:
        return self._view

    @Property("QVariantMap", notify=changed)
    def pendingAlarm(self) -> dict:
        return self._pending[0] if self._pending else {}

    @Property(int, notify=changed)
    def pendingCount(self) -> int:
        return len(self._pending)

    @Property(str, notify=storageMessageChanged)
    def storageMessage(self) -> str:
        return self._storage_message

    @Property(str, notify=soundMessageChanged)
    def soundMessage(self) -> str:
        return self._sound_message

    def _set_storage_message(self, message: str) -> None:
        if message != self._storage_message:
            self._storage_message = message
            self.storageMessageChanged.emit()

    def start(self) -> None:
        if self._enabled:
            self.poll()
            self._timer.start()

    def shutdown(self) -> None:
        self._timer.stop()
        self._publish(False, [])

    def poll(self) -> None:
        if not self._enabled or not self._active_console():
            self._publish(False, [])
            return
        try:
            alarms = self._read()
        except (OSError, KeyError, TypeError, ValueError):
            self._set_storage_message("無法讀取共用鬧鐘，請檢查共用資料夾的存取權限或檔案內容。")
            self._publish(True, self._view)
            return
        if self._storage_message.startswith("無法讀取共用鬧鐘"):
            self._set_storage_message("")
        self._publish(True, self._views(alarms))

    def _views(self, alarms: list[Alarm]) -> list[dict]:
        now = self._clock()
        return [alarm.view(now) for alarm in sorted(alarms, key=lambda alarm: alarm.due)]

    def _publish(self, active: bool, views: list[dict]) -> None:
        if active == self._active and views == self._view:
            return
        self._active = active
        self._view = views
        self._pending = [alarm for alarm in views if alarm["pending"]]
        self._sync_audio()
        self.changed.emit()

    def _sync_audio(self) -> None:
        if self._pending and self._sound is None:
            self._sound = QSoundEffect(self)
            self._sound.setLoopCount(QSoundEffect.Infinite.value)
            self._sound.setVolume(1.0)
            self._sound.statusChanged.connect(self._sync_audio)
            self._sound.setSource(QUrl.fromLocalFile(str(self._sound_path)))
        message = ""
        if self._sound is not None:
            if not self._pending:
                self._sound.stop()
            elif self._sound.status() == QSoundEffect.Status.Error:
                message = "鈴聲無法播放，請確認音訊輸出和鬧鐘音檔。"
            elif self._sound.status() == QSoundEffect.Status.Ready and not self._sound.isPlaying():
                self._sound.play()
        if message != self._sound_message:
            self._sound_message = message
            self.soundMessageChanged.emit()

    def _read(self) -> list[Alarm]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(data, list):
            raise ValueError("無效的共用鬧鐘檔案。")
        alarms = [Alarm.from_record(row) for row in data]
        if len({alarm.id for alarm in alarms}) != len(alarms):
            raise ValueError("鬧鐘識別碼重複。")
        return alarms

    def _write(self, alarms: list[Alarm]) -> None:
        payload = json.dumps([alarm.record() for alarm in alarms], ensure_ascii=False, indent=2).encode("utf-8")
        target = QSaveFile(str(self._path))
        if not target.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(target.errorString())
        if target.write(payload) != len(payload):
            target.cancelWriting()
            raise OSError(target.errorString())
        if not target.commit():
            raise OSError(target.errorString())

    def _change(self, update: Callable[[list[Alarm], datetime], None]) -> bool:
        if not self._enabled or not self._active_console():
            self.poll()
            return False
        lock = QLockFile(str(self._path.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            if not lock.tryLock(0):
                if lock.error() == QLockFile.LockError.PermissionError:
                    raise PermissionError
                self._set_storage_message("共用鬧鐘正在儲存，請稍後再試。")
                return False
            try:
                alarms = self._read()
            except (OSError, KeyError, TypeError, ValueError):
                self._set_storage_message("無法讀取共用鬧鐘，請檢查共用資料夾的存取權限或檔案內容。")
                return False
            update(alarms, self._clock())
            self._write(alarms)
        except OSError:
            self._set_storage_message("無法儲存共用鬧鐘，請檢查共用資料夾的寫入權限。")
            return False
        except ValueError as error:
            self._set_storage_message(str(error))
            return False
        finally:
            lock.unlock()
        self._set_storage_message("")
        self.poll()
        return True

    @staticmethod
    def _find(alarms: list[Alarm], alarm_id: str) -> int:
        for index, alarm in enumerate(alarms):
            if alarm.id == alarm_id:
                return index
        raise ValueError("這筆鬧鐘已更動，請重新選擇。")

    @Slot(str, str, str, "QVariantList", result=bool)
    def saveAlarm(self, alarm_id: str, clock_text: str, reminder: str, weekdays: list) -> bool:
        def save(alarms: list[Alarm], now: datetime) -> None:
            clock_time, text, days = Alarm.fields(clock_text, reminder, weekdays)
            alarm = Alarm(alarm_id or uuid4().hex, clock_time, text, days, next_alarm_time(clock_time, days, now))
            if not alarm_id:
                alarms.append(alarm)
                return
            index = self._find(alarms, alarm_id)
            if alarms[index].due <= now:
                raise ValueError("請先確認正在提醒的鬧鐘。")
            alarms[index] = alarm

        return self._change(save)

    @Slot(str, result=bool)
    def removeAlarm(self, alarm_id: str) -> bool:
        def remove(alarms: list[Alarm], now: datetime) -> None:
            index = self._find(alarms, alarm_id)
            if alarms[index].due <= now:
                raise ValueError("請先確認正在提醒的鬧鐘。")
            del alarms[index]

        return self._change(remove)

    @Slot(str, result=bool)
    def acknowledgeAlarm(self, alarm_id: str) -> bool:
        def acknowledge(alarms: list[Alarm], now: datetime) -> None:
            index = self._find(alarms, alarm_id)
            alarm = alarms[index]
            if alarm.due > now:
                raise ValueError("這筆鬧鐘已確認或已更動。")
            if alarm.days:
                alarms[index] = replace(alarm, due=next_alarm_time(alarm.clock_time, alarm.days, now))
            else:
                del alarms[index]

        return self._change(acknowledge)
