"""Local, interactive attendance check. Never start the NAS command loop."""
import os
from pathlib import Path
import sys
from threading import Event

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    # Use the local Worker reader and the installed GUI's own portal control.
    sys.path[:0] = [str(HERE), os.environ["SINPO_TRIAL_ROOT"]]

from PySide6.QtCore import QDate, QThread, Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDateEdit, QFormLayout, QLabel, QLineEdit, QPushButton, QWidget,
)
from app_core import overtime_browser as browser


KINDS = {"公假": "公", "補休": "補", "請休": "△", "停休": None}


class TrialStopped(InterruptedError):
    pass


def check_access(cancelled, read_state, active):
    if cancelled:
        raise TrialStopped("已取消試查。")
    if not active():
        raise TrialStopped("Windows 已切換使用者，試查停止。")
    try:
        state = read_state()
    except (OSError, ValueError):
        state = None
    if not state:
        raise TrialStopped("無法確認入口網開關，請先開啟值班台並確認連線。")
    if state["paused"]:
        raise TrialStopped("入口網作業已暫停，未繼續查詢。")


def run_trial(name, day, kind, check, progress):
    """Use only the member's interactive session and the Worker's read-only parser."""
    code = KINDS[kind]
    check()
    options = browser.webdriver.ChromeOptions()
    options.add_experimental_option("prefs", {"credentials_enable_service": False,
                                              "profile.password_manager_enabled": False})
    driver = browser.webdriver.Chrome(options=options)
    try:
        driver.set_page_load_timeout(45)
        check()
        driver.get("https://oa.tyfd.gov.tw/login.php")
        progress("請本人在 Chrome 完成登入與驗證，試查會自動開啟差勤。限時 3 分鐘。")
        periods, supplemental = {}, {}
        stops = browser.completed_records(
            driver, name, day.year - 1911, day.month, {day.day} if code is None else set(), check,
            {day.day: code} if code else None, periods, supplemental=supplemental, entry_timeout=180,
        )
        check()
        if code is None:
            return [row[2] for row in stops.get(day.day, [])] + [
                f"{span}（補登核准，用途待核）" for span in supplemental.get(day.day, [])]
        return periods.get(day.day, [])
    finally:
        driver.quit()


class Trial(QThread):
    status = Signal(str)

    def __init__(self, name, day, kind, parent):
        super().__init__(parent)
        self.selection = (name, day, kind)
        self.cancelled = Event()

    def run(self):
        try:
            from app_core.login_verifier import load_oa_access
            from qt_app.controllers.alarm_controller import is_active_windows_console

            def check():
                check_access(self.cancelled.is_set(), load_oa_access, is_active_windows_console)

            periods = run_trial(*self.selection, check, self.status.emit)
            check()
            self.status.emit("查得時段　" + "、".join(periods) if periods else
                             "已完成查詢，未核對到該日的核准時段。請確認日期、假別及原單。")
        except TrialStopped as error:
            self.status.emit(str(error))
        except browser.PortalError as error:
            self.status.emit("查詢未完成　" + str(error))
        except Exception:
            self.status.emit("試查中止。請確認值班台版本、Chrome 和差勤頁面，再重新試查。")


class TrialWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SinpoSmart｜超勤 Worker 差勤試查")
        self.setMinimumWidth(480)
        self.setStyleSheet("""
            QWidget { font: 11pt 'Microsoft JhengHei UI'; color: #18334b; background: #f6f8fb; }
            QLabel#title { font: bold 16pt 'Microsoft JhengHei UI'; }
            QLabel#help { color: #425970; }
            QLineEdit, QComboBox, QDateEdit {
                background: white; border: 1px solid #becbd7; border-radius: 5px; padding: 7px;
            }
            QLineEdit:focus, QComboBox:focus, QDateEdit:focus { border-color: #135aa4; }
            QComboBox::drop-down, QDateEdit::drop-down { border: none; width: 28px; }
            QPushButton { padding: 10px; font-weight: bold; color: white; background: #155ca1; border-radius: 6px; }
            QPushButton:hover { background: #114c84; }
            QPushButton:disabled { background: #627587; }
        """)
        layout = QFormLayout(self)
        layout.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        layout.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(13)
        layout.addRow(QLabel("本人差勤試查", objectName="title"))
        layout.addRow(QLabel("從已完成文件核對指定日期，不寫回超勤總表。", objectName="help"))
        self.name = QLineEdit()
        self.name.setPlaceholderText("請填本人在差勤系統上的姓名")
        self.name.setMaxLength(30)
        self.day = QDateEdit(QDate.currentDate())
        self.day.setCalendarPopup(True)
        self.day.setDisplayFormat("yyyy/MM/dd")
        self.kind = QComboBox()
        self.kind.addItems(list(KINDS))
        layout.addRow("本人姓名", self.name)
        layout.addRow("勤務日期", self.day)
        layout.addRow("假別", self.kind)
        self.message = QLabel("請選一筆已核准的假單。開啟後請在 Chrome 完成登入與驗證。", objectName="help")
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setMinimumHeight(60)
        layout.addRow(self.message)
        self.button = QPushButton("開啟入口網並試查")
        self.button.clicked.connect(self.start_or_cancel)
        layout.addRow(self.button)
        self.job = None
        self.closing = False
        self.name.textChanged.connect(self.reset_message)
        self.day.dateChanged.connect(self.reset_message)
        self.kind.currentIndexChanged.connect(self.reset_message)

    def reset_message(self):
        self.message.setText("請本人完成入口網驗證，試查會自動開啟「差勤管理作業」。")

    def start_or_cancel(self):
        if self.job:
            self.job.cancelled.set()
            self.button.setEnabled(False)
            self.message.setText("正在結束試查…")
            return
        name = self.name.text().strip()
        if not name:
            self.message.setText("請先輸入本人姓名。")
            return
        self.job = Trial(name, self.day.date().toPython(), self.kind.currentText(), self)
        for field in (self.name, self.day, self.kind):
            field.setEnabled(False)
        self.message.setText("正在檢查值班台狀態並啟動 Chrome…")
        self.button.setText("取消試查")
        self.job.status.connect(self.message.setText)
        self.job.finished.connect(self.finish)
        self.job.start()

    def finish(self):
        if self.job.cancelled.is_set():
            self.message.setText("已取消試查。")
        self.job.deleteLater()
        self.job = None
        if self.closing:
            self.close()
            return
        for field in (self.name, self.day, self.kind, self.button):
            field.setEnabled(True)
        self.button.setText("開啟入口網並試查")

    def closeEvent(self, event):
        if self.job:
            self.closing = True
            self.start_or_cancel()
            event.ignore()
        else:
            event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = TrialWindow()
    window.show()
    sys.exit(app.exec())
