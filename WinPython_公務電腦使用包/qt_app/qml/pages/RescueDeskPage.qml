import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

ColumnLayout {
    id: rescueDeskPage
    objectName: "rescueDeskPage"
    required property var controller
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
                text: "本機救護 Worker"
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

    Item {
        Layout.fillHeight: true
    }
}
