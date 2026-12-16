pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "../components"
import "../styles"

Item {
    id: alarmWindows
    required property var controller
    required property Window hostWindow
    property var noticeController: null

    function openSettings() {
        if (!controller.canManage)
            return
        settings.show()
        settings.raise()
        settings.requestActivate()
    }

    Connections {
        target: alarmWindows.controller
        function onChanged() {
            if (!alarmWindows.controller.canManage) {
                settings.hide()
                settings.resetForm()
            }
        }
    }

    Window {
        id: settings
        objectName: "alarmSettingsWindow"
        title: "鬧鐘提醒"
        transientParent: alarmWindows.hostWindow
        width: 478
        height: 508
        minimumWidth: 440
        minimumHeight: 458
        color: Design.background
        property string editingId: ""
        property var selectedDays: []

        onVisibleChanged: if (!visible) alarmWindows.controller.stopRingtonePreview()

        FileDialog {
            id: ringtoneFile
            title: "選擇鬧鐘鈴聲"
            fileMode: FileDialog.OpenFile
            nameFilters: ["音檔 (*.wav *.mp3 *.m4a)"]
            onAccepted: alarmWindows.controller.importRingtone(selectedFile)
        }

        function resetForm() {
            editingId = ""
            timeField.clear()
            reminderField.clear()
            selectedDays = []
        }

        function editAlarm(alarm) {
            editingId = alarm.id
            timeField.text = alarm.time
            reminderField.text = alarm.text
            selectedDays = alarm.days
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 10

            Label {
                text: "值班台共用鬧鐘"
                font.pixelSize: Design.panelTitleSize
                font.bold: true
                color: Design.text
            }

            RowLayout {
                Layout.fillWidth: true
                Label {
                    text: "共用鈴聲"
                    color: Design.text
                    font.pixelSize: Design.bodySize
                }
                AppleComboBox {
                    objectName: "alarmRingtoneCombo"
                    Layout.fillWidth: true
                    Accessible.name: "共用鈴聲"
                    model: alarmWindows.controller.ringtoneChoices
                    textRole: "name"
                    valueRole: "id"
                    currentIndex: alarmWindows.controller.ringtoneChoices.findIndex(
                                      choice => choice.id === alarmWindows.controller.ringtoneId)
                    onActivated: index => alarmWindows.controller.selectRingtone(valueAt(index))
                }
                AppleButton {
                    objectName: "alarmPreviewRingtoneButton"
                    text: alarmWindows.controller.previewingRingtone ? "停止試播" : "試播"
                    enabled: alarmWindows.controller.pendingCount === 0
                    onClicked: {
                        if (alarmWindows.controller.previewingRingtone)
                            alarmWindows.controller.stopRingtonePreview()
                        else
                            alarmWindows.controller.previewRingtone()
                    }
                }
                AppleButton {
                    objectName: "alarmImportRingtoneButton"
                    text: "新增鈴聲"
                    onClicked: ringtoneFile.open()
                }
            }

            Label {
                Layout.fillWidth: true
                visible: text.length > 0 && alarmWindows.controller.pendingCount === 0
                text: alarmWindows.controller.soundMessage
                wrapMode: Text.Wrap
                color: Design.dangerStrong
            }

            ListView {
                id: alarmList
                objectName: "sharedAlarmList"
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 64
                model: alarmWindows.controller.alarms
                spacing: 4
                clip: true
                ScrollBar.vertical: ScrollBar {}

                Label {
                    anchors.centerIn: parent
                    visible: alarmList.count === 0
                    text: "尚無鬧鐘"
                    color: Design.muted
                }

                delegate: ItemDelegate {
                    id: alarmRow
                    required property var modelData
                    width: ListView.view.width - 10
                    enabled: !modelData.pending
                    highlighted: settings.editingId === modelData.id
                    Accessible.name: modelData.time + " " + modelData.text
                    onClicked: settings.editAlarm(modelData)

                    background: Rectangle {
                        radius: Design.radiusSmall
                        color: alarmRow.highlighted || alarmRow.hovered ? Design.softAction : Design.panel
                        border.color: alarmRow.highlighted ? Design.blue : Design.border
                        border.width: Design.borderWidth
                    }

                    contentItem: ColumnLayout {
                        spacing: 4
                        Label {
                            Layout.fillWidth: true
                            text: alarmRow.modelData.time + "　" + alarmRow.modelData.text
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            font.pixelSize: Design.bodySize
                            color: Design.text
                        }
                        Label {
                            Layout.fillWidth: true
                            text: alarmRow.modelData.pending ? "等待確認"
                                  : alarmRow.modelData.repeat + "　下次 " + alarmRow.modelData.nextDue
                            elide: Text.ElideRight
                            font.pixelSize: Design.captionSize
                            color: Design.muted
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                AppleTextField {
                    id: timeField
                    objectName: "alarmTimeField"
                    Layout.preferredWidth: 96
                    placeholderText: "HH:mm"
                    Accessible.name: "鬧鐘時間"
                    maximumLength: 5
                }
                AppleTextField {
                    id: reminderField
                    objectName: "alarmReminderField"
                    Layout.fillWidth: true
                    placeholderText: "提醒事項"
                    Accessible.name: "提醒事項"
                    maximumLength: 160
                }
            }

            RowLayout {
                Layout.fillWidth: true

                Label {
                    Layout.fillWidth: true
                    text: "每週重複（未選星期時只提醒一次）"
                    color: Design.muted
                    font.pixelSize: Design.captionSize
                }

                AppleCheckBox {
                    objectName: "alarmEveryDayCheckBox"
                    text: "每日"
                    checked: settings.selectedDays.length === 7
                    onToggled: settings.selectedDays = checked ? [0, 1, 2, 3, 4, 5, 6] : []
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 3
                Repeater {
                    model: ["一", "二", "三", "四", "五", "六", "日"]
                    delegate: AppleCheckBox {
                        id: weekdayBox
                        objectName: "alarmWeekday" + index
                        required property int index
                        required property string modelData
                        Layout.fillWidth: true
                        padding: 0
                        text: modelData
                        Accessible.name: "週" + modelData
                        checked: settings.selectedDays.includes(index)
                        onToggled: {
                            const remaining = settings.selectedDays.filter(day => day !== weekdayBox.index)
                            settings.selectedDays = checked ? remaining.concat([weekdayBox.index]) : remaining
                        }
                    }
                }
            }

            Label {
                Layout.fillWidth: true
                visible: text.length > 0
                text: alarmWindows.controller.storageMessage
                wrapMode: Text.Wrap
                color: Design.dangerStrong
                font.pixelSize: Design.bodySize
            }

            RowLayout {
                Layout.fillWidth: true
                AppleButton {
                    objectName: "removeAlarmButton"
                    visible: settings.editingId.length > 0
                    text: "刪除"
                    tone: "danger"
                    onClicked: {
                        if (alarmWindows.controller.removeAlarm(settings.editingId))
                            settings.resetForm()
                    }
                }
                Item { Layout.fillWidth: true }
                AppleButton {
                    text: "取消編輯"
                    visible: settings.editingId.length > 0
                    onClicked: settings.resetForm()
                }
                PrimaryButton {
                    objectName: "saveAlarmButton"
                    text: settings.editingId.length > 0 ? "儲存修改" : "新增鬧鐘"
                    onClicked: {
                        if (alarmWindows.controller.saveAlarm(settings.editingId, timeField.text,
                                                             reminderField.text, settings.selectedDays))
                            settings.resetForm()
                    }
                }
            }
        }
    }

    Window {
        id: reminder
        objectName: "alarmReminderWindow"
        readonly property var alarm: alarmWindows.controller.pendingAlarm
        property string acknowledgementError: ""
        title: "鬧鐘提醒"
        flags: Qt.Window | Qt.CustomizeWindowHint | Qt.WindowTitleHint | Qt.WindowStaysOnTopHint
        transientParent: null
        color: Design.background
        width: 500
        minimumWidth: 360
        height: Math.max(190, reminderBody.implicitHeight + 40)
        visible: alarmWindows.controller.pendingCount > 0
                 && !(alarmWindows.noticeController && alarmWindows.noticeController.handoffReminder.visible)

        onVisibleChanged: if (visible) {
            acknowledgementError = ""
            const target = alarmWindows.hostWindow.screen
            if (target) {
                screen = target
                x = target.virtualX + Math.max(0, Math.round((target.desktopAvailableWidth - width) / 2))
                y = target.virtualY + Math.max(0, Math.round((target.desktopAvailableHeight - height) / 2))
            }
            raise()
        }
        onClosing: function(event) { event.accepted = !visible }

        ColumnLayout {
            id: reminderBody
            anchors.fill: parent
            anchors.margins: 20
            spacing: 12

            Label {
                Layout.fillWidth: true
                text: (reminder.alarm.nextDue || "")
                      + (alarmWindows.controller.pendingCount > 1
                         ? "　（另有 " + (alarmWindows.controller.pendingCount - 1) + " 則提醒）" : "")
                color: Design.muted
            }
            Label {
                objectName: "firingAlarmText"
                Layout.fillWidth: true
                text: reminder.alarm.text || ""
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                font.pixelSize: Design.alarmReminderSize
                font.weight: Font.ExtraBold
                color: Design.text
            }
            Label {
                Layout.fillWidth: true
                text: reminder.acknowledgementError || alarmWindows.controller.soundMessage
                visible: text.length > 0
                wrapMode: Text.Wrap
                color: Design.dangerStrong
            }
            PrimaryButton {
                objectName: "acknowledgeAlarmButton"
                Layout.alignment: Qt.AlignRight
                text: "我知道了"
                onClicked: {
                    reminder.acknowledgementError = alarmWindows.controller.acknowledgeAlarm(reminder.alarm.id || "")
                                                    ? "" : alarmWindows.controller.storageMessage
                }
            }
        }
    }
}
