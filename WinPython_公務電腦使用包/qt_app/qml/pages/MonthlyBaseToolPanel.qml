import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

ToolSidePanel {
    id: monthlyBaseDialog
    required property var controller
    required property var sessionController
    objectName: "monthlyBaseDialog"
    canClose: !monthlyBaseDialog.controller.isRunning

    Dialog {
        id: team
        objectName: "monthlyTeamDialog"
        parent: Overlay.overlay
        anchors.centerIn: parent
        width: Math.min(660, parent.width - 32)
        height: Math.min(620, parent.height - 32)
        modal: true
        closePolicy: Popup.NoAutoClose
        padding: 20
        background: Rectangle {
            radius: Design.radiusPanel
            color: Design.panel
            border.color: Design.sidePanelBorder
        }
        header: Label {
            text: "全隊勤務基準表"
            font.pixelSize: 21
            font.bold: true
            color: Design.text
            leftPadding: 20
            topPadding: 18
        }
        property var backend: monthlyBaseDialog.controller
        onClosed: backend.clearTeam()
        onOpened: {
            backend.clearTeam()
            officers.model = backend.teamLeaders()
            year.value = backend.rocYear || (new Date().getFullYear() - 1911)
            month.value = Number(backend.monthlyMonth) || (new Date().getMonth() + 1)
        }
        contentItem: ColumnLayout {
            spacing: 10
            RowLayout {
                Layout.fillWidth: true
                enabled: !team.backend.isRunning
                Label { text: "幹部" }
                ComboBox {
                    id: officers
                    objectName: "monthlyTeamLeader"
                    Layout.fillWidth: true
                    onActivated: team.backend.clearTeam()
                }
                SpinBox {
                    id: year
                    from: 100
                    to: 199
                    onValueModified: team.backend.clearTeam()
                }
                Label { text: "年" }
                SpinBox {
                    id: month
                    from: 1
                    to: 12
                    onValueModified: team.backend.clearTeam()
                }
                Label { text: "月" }
            }
            ComboBox {
                id: mode
                objectName: "monthlyTeamMode"
                Layout.fillWidth: true
                enabled: !team.backend.isRunning
                model: ["月初預排 · Google 假別與上班日休息", "依 Excel 校正 · 只改本機已驗證的暫排"]
                onActivated: team.backend.clearTeam()
            }
            Label {
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                text: !officers.count ? "目前無可用幹部。請確認值班身分與已儲存帳號。" :
                      mode.currentIndex === 0 ? "只補空白。08:00 起暫排 2 小時，116 年起幹部 4 小時。每月加休依 Excel 校正。" :
                      "按日核對已排出的時段。保留休 0、人工更正與未排日期，不改假別。"
            }
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                TextArea {
                    objectName: "monthlyTeamPreview"
                    readOnly: true
                    color: Design.text
                    padding: 12
                    background: Rectangle {
                        radius: Design.radius
                        color: Design.sidePanel
                        border.color: Design.sidePanelBorder
                    }
                    wrapMode: TextEdit.Wrap
                    text: team.backend.teamText
                    placeholderText: "預覽後會列出每人的異動日期、時段及跳過項目。"
                }
            }
            Label {
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                text: team.backend.statusText
            }
            RowLayout {
                Layout.fillWidth: true
                enabled: !team.backend.isRunning
                AppleButton { text: "關閉"; onClicked: team.close() }
                Item { Layout.fillWidth: true }
                AppleButton {
                    text: "預覽全隊差異"
                    enabled: officers.count > 0
                    onClicked: team.backend.runTeam(officers.currentText, year.value, month.value, mode.currentIndex === 1, false)
                }
                AppleButton {
                    text: "確認逐人登打"
                    tone: "primary"
                    enabled: team.backend.teamReady
                    onClicked: team.backend.runTeam(officers.currentText, year.value, month.value, mode.currentIndex === 1, true)
                }
            }
        }
    }

    contentItem: ToolPanelContent {
        ToolPanelHeader {
            text: "勤務基準表登打"
            canClose: monthlyBaseDialog.canClose
            closeAction: function () {
                monthlyBaseDialog.close();
            }
        }
        ToolUsageHistory {
            backend: monthlyBaseDialog.hostWindow.backend
            toolId: "monthly_base"
            currentOperatorOnly: true
        }
        ToolFormCard {
            contentItem: ColumnLayout {
                spacing: 8

                ToolSectionTitle {
                    objectName: "monthlySourceTitle"
                    text: "來源及月份設定"
                }
                Label {
                    Layout.fillWidth: true
                    text: "登打以 Google 試算表為主；若後續有更改假別，請自行修正。"
                    color: Design.muted
                    font.pixelSize: Design.captionSize
                    wrapMode: Text.Wrap
                }
                ColumnLayout {
                    Layout.fillWidth: true
                    spacing: 6

                    RowLayout {
                        Layout.fillWidth: true

                        ToolFieldLabel {
                            text: "來源"
                        }
                        Label {
                            objectName: "monthlySourceLabel"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: "Google 試算表 / 輪休基準表"
                            wrapMode: Text.Wrap
                        }
                        ToolBrowseButton {
                            objectName: "monthlySourceOpenButton"
                            Layout.minimumWidth: Design.monthlySourceOpenButtonWidth
                            Layout.preferredWidth: Design.monthlySourceOpenButtonWidth
                            Layout.maximumWidth: Design.monthlySourceOpenButtonWidth
                            implicitHeight: Design.toolBrowseButtonHeight
                            leftPadding: 10
                            rightPadding: 10
                            enabled: !monthlyBaseDialog.controller.isRunning
                                     && !monthlyBaseDialog.hostWindow.backend.readOnlyAcceptance
                            text: "開啟試算表"
                            onClicked: {
                                if (!monthlyBaseDialog.hostWindow.backend.readOnlyAcceptance) {
                                    Qt.openUrlExternally("https://docs.google.com/spreadsheets/d/1m-zy4KNR8_GMO94dYtFotyWPIvuT_tt32J9l7hhGZt0/edit#gid=1587057625")
                                }
                            }
                        }
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        ToolFieldLabel {
                            text: "年月"
                        }
                        Label {
                            objectName: "monthlySourceMonthLabel"
                            Layout.fillWidth: true
                            Layout.minimumWidth: 0
                            text: monthlyBaseDialog.controller.monthlySourcePeriod
                            elide: Text.ElideRight
                        }
                    }
                }
            }
        }
        Item {
            Layout.fillHeight: true
        }
        ToolStatusBar {
            objectName: "monthlyBaseStatusBar"
            text: monthlyBaseDialog.controller.statusText
            onDetailsRequested: function(message) {
                monthlyBaseDialog.hostWindow.showErrorDetails("勤務基準表登打錯誤", message)
            }
        }
        ToolRunButton {
            objectName: "monthlyTeamOpen"
            Layout.fillWidth: true
            text: "全隊預排與校正"
            enabled: !monthlyBaseDialog.controller.isRunning && !monthlyBaseDialog.hostWindow.backend.readOnlyAcceptance
            onClicked: team.open()
        }
        ToolRunButton {
            objectName: "monthlyBaseRunButton"
            Layout.fillWidth: true
            text: monthlyBaseDialog.controller.isRunning ? "啟動中..." : "啟動登打"
            enabled: !monthlyBaseDialog.controller.isRunning
                      && monthlyBaseDialog.controller.monthlySourceReady
                      && monthlyBaseDialog.hostWindow.backend.sessionController.actorNo.trim().length > 0
                      && !monthlyBaseDialog.hostWindow.backend.readOnlyAcceptance
            onClicked: {
                if (!monthlyBaseDialog.hostWindow.backend.readOnlyAcceptance) {
                    monthlyBaseDialog.controller.prepareMonthlyRun()
                }
            }
        }
    }
}
