import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

ColumnLayout {
    id: rescueDeskPage
    objectName: "rescueDeskPage"
    required property var controller
    required property var updateController
    required property bool modeActive
    required property bool canOperate
    visible: modeActive
    Layout.fillWidth: true
    Layout.fillHeight: visible
    spacing: 10

    onModeActiveChanged: controller.setActive(modeActive)

    Rectangle {
        Layout.fillWidth: true
        implicitHeight: workerContent.implicitHeight + 32
        radius: Design.radius
        color: Design.panel
        border.width: Design.borderWidth
        border.color: Design.border

        ColumnLayout {
            id: workerContent
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: 16
            spacing: 12

            Label {
                text: "救災救護登打"
                font.pixelSize: Design.controlSize
                font.bold: true
                color: Design.text
            }

            Label {
                objectName: "rescueDeskWorkerStatus"
                Layout.fillWidth: true
                text: rescueDeskPage.controller.statusText
                font.pixelSize: Design.bodySize
                color: Design.muted
                wrapMode: Text.WordWrap
            }

            RowLayout {
                spacing: 8

                AppleButton {
                    objectName: "rescueDeskOpenEntryButton"
                    text: "開啟救護登打"
                    tone: "primary"
                    enabled: rescueDeskPage.canOperate && rescueDeskPage.controller.canOpen
                    onClicked: rescueDeskPage.controller.openEntry()
                }

                AppleButton {
                    objectName: "rescueDeskStartWorkerButton"
                    text: "啟動 Worker"
                    enabled: rescueDeskPage.canOperate && rescueDeskPage.controller.canStart
                    onClicked: rescueDeskPage.controller.startWorker()
                }
            }
        }
    }

    GridLayout {
        Layout.fillWidth: true
        columns: 2
        columnSpacing: 8
        rowSpacing: 8

        Repeater {
            model: [
                {label: "NAS 連線", value: rescueDeskPage.controller.nasConnectionText},
                {label: "同步帳號", value: rescueDeskPage.controller.syncedAccountText},
                {label: "救護 Worker 版本", value: rescueDeskPage.controller.workerVersionText},
                {label: "Windows 登入啟動", value: rescueDeskPage.controller.windowsStartupText}
            ]
            delegate: Rectangle {
                required property var modelData
                Layout.fillWidth: true
                Layout.preferredWidth: 0
                implicitHeight: details.implicitHeight + 20
                radius: Design.radius
                color: Design.panel
                border.width: Design.borderWidth
                border.color: Design.border

                ColumnLayout {
                    id: details
                    anchors.fill: parent
                    anchors.margins: 10
                    spacing: 3
                    Label {
                        text: modelData.label
                        font.pixelSize: Design.captionSize
                        color: Design.muted
                    }
                    Label {
                        Layout.fillWidth: true
                        text: modelData.value
                        textFormat: Text.PlainText
                        wrapMode: Text.WordWrap
                        font.pixelSize: Design.bodySize
                        color: Design.text
                    }
                }
            }
        }

        AppleButton {
            objectName: "rescueDeskCheckUpdatesButton"
            Layout.columnSpan: 2
            Layout.alignment: Qt.AlignRight
            text: rescueDeskPage.updateController.isChecking ? "檢查中…" : "檢查一站通更新"
            enabled: rescueDeskPage.canOperate && !rescueDeskPage.updateController.isChecking
                     && !rescueDeskPage.updateController.updateDeferred
            onClicked: rescueDeskPage.updateController.check()
        }
    }

    Rectangle {
        Layout.fillWidth: true
        Layout.fillHeight: true
        Layout.minimumHeight: 100
        radius: Design.radius
        color: Design.panel
        border.width: Design.borderWidth
        border.color: Design.border

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 12
            spacing: 6
            Label {
                text: "執行紀錄"
                font.pixelSize: Design.controlSize
                font.bold: true
                color: Design.text
            }
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentWidth: availableWidth
                Label {
                    objectName: "rescueDeskActivityLog"
                    width: parent ? parent.width : 0
                    text: rescueDeskPage.controller.workerActivityText || "尚無執行紀錄"
                    textFormat: Text.PlainText
                    wrapMode: Text.WordWrap
                    font.pixelSize: Design.bodySize
                    color: Design.muted
                }
            }
        }
    }
}
