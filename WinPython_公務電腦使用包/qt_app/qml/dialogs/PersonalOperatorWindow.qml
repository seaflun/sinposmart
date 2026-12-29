pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../styles"
import "../components"

Window {
    id: prompt
    objectName: "personalOperatorWindow"
    required property Window hostWindow
    required property var sessionController
    signal confirmed(bool fromAccount)
    property int generation: -1
    property bool fromAccount: false
    property bool pending: false
    readonly property int edge: hostWindow.screen ? hostWindow.screen.virtualX : 0
    readonly property int rightEdge: edge + (hostWindow.screen ? hostWindow.screen.desktopAvailableWidth : 0)
    readonly property int topEdge: hostWindow.screen ? hostWindow.screen.virtualY : 0
    readonly property int bottomEdge: topEdge + (hostWindow.screen ? hostWindow.screen.desktopAvailableHeight : 0)
    readonly property bool fitsRight: hostWindow.x + hostWindow.width + 12 + width <= rightEdge
    readonly property bool fitsLeft: hostWindow.x - 12 - width >= edge
    readonly property bool current: sessionController.personalAccountAllowed
                                    && generation === sessionController.personalAccountGeneration
    transientParent: hostWindow
    title: "本人操作確認"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
    modality: Qt.NonModal
    color: Design.transparent
    width: 336
    height: content.implicitHeight + 36
    x: fitsRight ? hostWindow.x + hostWindow.width + 12 : fitsLeft ? hostWindow.x - width - 12
       : Math.max(edge, rightEdge - width - 8)
    y: Math.max(topEdge, Math.min(hostWindow.y + Design.appTitleBarHeight + 8, bottomEdge - height - 8))
    visible: pending && current && hostWindow.visible && hostWindow.visibility !== Window.Minimized
             && (fitsRight || fitsLeft || fromAccount)
    onCurrentChanged: if (!current) pending = false
    onClosing: pending = false

    function ask(explicit) {
        generation = sessionController.personalAccountGeneration
        fromAccount = explicit
        pending = current
    }

    Rectangle {
        anchors.fill: parent
        color: Design.panel
        radius: Design.radiusSheet
        border.color: Design.comboBorder
        ColumnLayout {
            id: content
            anchors { left: parent.left; right: parent.right; top: parent.top; margins: 18 }
            spacing: 12
            RowLayout {
                spacing: 12
                Rectangle {
                    implicitWidth: 42
                    implicitHeight: 42
                    radius: width / 2
                    color: Design.comboHover
                    Canvas {
                        anchors.fill: parent
                        onPaint: {
                            let ctx = getContext("2d")
                            ctx.strokeStyle = Design.blue.toString()
                            ctx.lineWidth = 2
                            ctx.lineCap = "round"
                            ctx.beginPath()
                            ctx.arc(18, 15, 4.75, 0, 2 * Math.PI)
                            ctx.moveTo(9, 30)
                            ctx.bezierCurveTo(9, 23, 16, 21, 21, 23)
                            ctx.moveTo(23, 27)
                            ctx.lineTo(26, 30)
                            ctx.lineTo(33, 22)
                            ctx.stroke()
                        }
                    }
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 2
                    Label {
                        text: "現在是本人操作嗎？"
                        font.pixelSize: Design.subtitleSize
                        font.bold: true
                        color: Design.text
                    }
                    Label {
                        Layout.fillWidth: true
                        text: prompt.sessionController.displayName
                        textFormat: Text.PlainText
                        font.pixelSize: Design.controlSize
                        color: Design.infoText
                        wrapMode: Text.WrapAnywhere
                    }
                }
            }
            Label {
                Layout.fillWidth: true
                text: "確認後可設定個人驗證。若由別人代班，請選「稍後」，值班和通報都照常運作。"
                wrapMode: Text.Wrap
                font.pixelSize: Design.labelSize
                color: Design.text
                lineHeight: 1.25
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 10
                AppleButton {
                    objectName: "operatorLater"
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    text: "稍後"
                    tone: "neutralStrong"
                    onClicked: prompt.pending = false
                }
                AppleButton {
                    objectName: "operatorYes"
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    text: "是本人"
                    tone: "primary"
                    onClicked: {
                        if (prompt.current && prompt.sessionController.confirmPersonalOperator(prompt.generation)) {
                            prompt.pending = false
                            prompt.confirmed(prompt.fromAccount)
                        }
                    }
                }
            }
            Label {
                text: "稍後可從上方「帳號」重新確認"
                Layout.alignment: Qt.AlignHCenter
                font.pixelSize: Design.bodySize
                color: Design.secondaryText
            }
        }
    }
}
