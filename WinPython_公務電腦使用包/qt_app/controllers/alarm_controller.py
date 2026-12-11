from __future__ import annotations

import ctypes
import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from itertools import chain
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QIODevice, QLockFile, QObject, Property, QSaveFile, QTimer, QUrl, Signal, Slot
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer


RINGTONE_SUFFIXES = {".wav", ".mp3", ".m4a"}


def _save_file(path: Path, chunks: Iterable[bytes]) -> None:
    target = QSaveFile(str(path))
    if not target.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(target.errorString())
    try:
        for chunk in chunks:
            if target.write(chunk) != len(chunk):
                raise OSError(target.errorString())
    except BaseException:
        target.cancelWriting()
        raise
    if not target.commit():
        raise OSError(target.errorString())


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
    ringtonesChanged = Signal()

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
        self._notice_reminder_active = False
        self._storage_message = ""
        self._sound_message = ""
        self._ringtone_dir = path.parent / "alarm_ringtones"
        self._ringtone_setting = path.parent / "alarm_ringtone.txt"
        self._ringtone_names: list[str] = []
        self._ringtone_id = ""
        self._player: QMediaPlayer | None = None
        self._audio_mode = ""
        self._playing_path: Path | None = None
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

    @Property("QVariantList", notify=ringtonesChanged)
    def ringtoneChoices(self) -> list[dict]:
        return [{"id": "", "name": "卡農（預設）"}] + [
            {"id": name, "name": Path(name).stem} for name in self._ringtone_names
        ]

    @Property(str, notify=ringtonesChanged)
    def ringtoneId(self) -> str:
        return self._ringtone_id

    @Property(bool, notify=ringtonesChanged)
    def previewingRingtone(self) -> bool:
        return self._audio_mode == "preview"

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
        became_active = active and not self._active
        self._active = active
        self._view = views
        self._pending = [alarm for alarm in views if alarm["pending"]]
        if became_active:
            self._reload_ringtones()
        self._sync_audio()
        self.changed.emit()

    def _reload_ringtones(self) -> None:
        try:
            names = sorted(
                (path.name for path in self._ringtone_dir.iterdir()
                 if path.suffix.lower() in RINGTONE_SUFFIXES and path.is_file()),
                key=str.casefold,
            )
        except OSError:
            names = []
        try:
            selected = self._ringtone_setting.read_text(encoding="utf-8")
        except (OSError, ValueError):
            selected = ""
        self._ringtone_names = names
        self._ringtone_id = selected if selected in names else ""
        self.ringtonesChanged.emit()

    def _selected_ringtone(self) -> Path:
        return self._ringtone_dir / self._ringtone_id if self._ringtone_id else self._sound_path

    @Slot(str, result=bool)
    def selectRingtone(self, ringtone_id: str) -> bool:
        if not self._enabled or not self._active_console():
            return False
        if ringtone_id and (ringtone_id not in self._ringtone_names
                            or not (self._ringtone_dir / ringtone_id).is_file()):
            self._reload_ringtones()
            self._set_storage_message("找不到這個鈴聲，請重新選擇。")
            return False
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            _save_file(self._ringtone_setting, [ringtone_id.encode("utf-8")])
        except OSError:
            self.ringtonesChanged.emit()
            self._set_storage_message("無法儲存共用鈴聲，請檢查共用資料夾的寫入權限。")
            return False
        self.stopRingtonePreview()
        self._set_storage_message("")
        self._reload_ringtones()
        return True

    @Slot(QUrl, result=bool)
    def importRingtone(self, url: QUrl) -> bool:
        if not self._enabled or not self._active_console():
            return False
        source = Path(url.toLocalFile())
        suffix = source.suffix.lower()
        if not url.isLocalFile() or suffix not in RINGTONE_SUFFIXES:
            self._set_storage_message("請選擇 WAV、MP3 或 M4A 音檔。")
            return False
        lock = QLockFile(str(self._ringtone_dir.with_suffix(".lock")))
        lock.setStaleLockTime(0)
        try:
            self._ringtone_dir.mkdir(parents=True, exist_ok=True)
            if not lock.tryLock(0):
                if lock.error() == QLockFile.LockError.PermissionError:
                    raise PermissionError
                self._set_storage_message("共用鈴聲正在儲存，請稍後再試。")
                return False
            stem = source.stem[:80].rstrip(" .") or "鈴聲"
            destination = self._ringtone_dir / f"{stem}{suffix}"
            number = 2
            while destination.exists():
                destination = self._ringtone_dir / f"{stem} ({number}){suffix}"
                number += 1
            with source.open("rb") as recording:
                first = recording.read(128 * 1024)
                if not first:
                    self._set_storage_message("這個音檔沒有內容，請選擇其他檔案。")
                    return False
                _save_file(destination, chain((first,), iter(lambda: recording.read(128 * 1024), b"")))
        except OSError:
            self._set_storage_message("無法匯入鈴聲，請確認音檔可以讀取，且共用資料夾可以寫入。")
            return False
        finally:
            lock.unlock()
        self._reload_ringtones()
        return self.selectRingtone(destination.name)

    def _set_sound_message(self, message: str) -> None:
        if message != self._sound_message:
            self._sound_message = message
            self.soundMessageChanged.emit()

    @Slot()
    def previewRingtone(self) -> None:
        if self._active and not self._pending and not self._notice_reminder_active and self._active_console():
            self._set_sound_message("")
            self._play_ringtone("preview", self._selected_ringtone())

    @Slot()
    def stopRingtonePreview(self) -> None:
        if self._audio_mode == "preview":
            self._stop_ringtone()

    def _play_ringtone(self, mode: str, path: Path) -> None:
        if self._player is None:
            self._player = QMediaPlayer(self)
            output = QAudioOutput(self._player)
            output.setVolume(1.0)
            self._player.setAudioOutput(output)
            self._player.errorOccurred.connect(self._playback_error)
            self._player.mediaStatusChanged.connect(self._media_status_changed)
        self._audio_mode = mode
        self._playing_path = path
        loops = QMediaPlayer.Loops.Infinite if mode == "alarm" else QMediaPlayer.Loops.Once
        self._player.setLoops(loops.value)
        self._player.setSource(QUrl.fromLocalFile(str(path)))
        if self._audio_mode == mode and self._playing_path == path:
            self._player.setPosition(0)
            self._player.play()
        self.ringtonesChanged.emit()

    def _stop_ringtone(self) -> None:
        if self._audio_mode:
            self._audio_mode = ""
            self._playing_path = None
            self._player.stop()
            self._player.setSource(QUrl())
            self.ringtonesChanged.emit()

    def _playback_error(self, _error, _message: str) -> None:
        if self._audio_mode == "alarm" and self._playing_path != self._sound_path:
            self._set_sound_message("自訂鈴聲無法播放，已切換為卡農。")
            self._play_ringtone("alarm", self._sound_path)
        elif self._audio_mode == "alarm":
            self._set_sound_message("鈴聲無法播放，請確認音訊輸出和鬧鐘音檔。")
        elif self._audio_mode == "preview":
            self._stop_ringtone()
            self._set_sound_message("這個鈴聲無法播放，請選擇可播放的音檔。")

    def _media_status_changed(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self.stopRingtonePreview()

    @Slot(bool)
    def setNoticeReminderActive(self, active: bool) -> None:
        self._notice_reminder_active = bool(active)
        self._sync_audio()

    def _sync_audio(self) -> None:
        if self._active and (self._pending or self._notice_reminder_active):
            if self._audio_mode != "alarm":
                self._set_sound_message("")
                self._play_ringtone("alarm", self._selected_ringtone())
        elif self._audio_mode == "alarm" or not self._active:
            self._stop_ringtone()
            self._set_sound_message("")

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
        _save_file(self._path, [payload])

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
