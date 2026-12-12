import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

ColumnLayout {
    id: sessionHeader
    required property var backend
    property var hostWindow: null
    property alias userIdText: userIdField.text
    property alias passwordText: passwordField.text
    property var passwordKeyboardState: ({available: false})
    signal accountManagerRequested
    signal workLogSettingsRequested
    signal logoutRequested
    Layout.fillWidth: true
    spacing: 10

    Timer {
        interval: 150
        repeat: true
        triggeredOnStart: true
        running: sessionHeader.visible && passwordField.enabled
                 && !sessionHeader.backend.sessionController.isLoggedIn
                 && (!sessionHeader.hostWindow || sessionHeader.hostWindow.active)
        onTriggered: sessionHeader.passwordKeyboardState = sessionHeader.backend.sessionController.passwordKeyboardState()
    }

    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 54
        radius: Design.radius
        color: Design.strongText
        border.color: Design.comboBorder

        Label {
            anchors.fill: parent
            text: sessionHeader.backend.dutyController.currentDateText + " " + sessionHeader.backend.dutyController.currentTimeText
            color: Design.panel
            font.pixelSize: Design.panelTitleSize
            font.bold: true
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    Rectangle {
        Layout.fillWidth: true
        visible: sessionHeader.backend.sessionController.isLoggedIn
        Layout.preferredHeight: visible
                                ? Math.max(86, loggedInBody.implicitHeight + loggedInBody.anchors.topMargin
                                               + loggedInBody.anchors.bottomMargin)
                                : 0
        Layout.minimumHeight: Layout.preferredHeight
        Layout.maximumHeight: Layout.preferredHeight
        radius: Design.radius
        color: Design.panel
        border.color: Design.border

        ColumnLayout {
            id: loggedInBody
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            anchors.topMargin: 8
            anchors.bottomMargin: 6
            spacing: 6

            RowLayout {
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    text: "消防勤務管理系統"
                    color: Design.infoText
                    font.pixelSize: Design.windowTitleSize
                    font.bold: true
                }
                AppleButton {
                    objectName: "overtimeReceiverSettings"
                    text: "超勤接單設定"
                    tone: "review"
                    font.pixelSize: Design.captionSize
                    visible: !sessionHeader.backend.readOnlyAcceptance && sessionHeader.backend.sessionController.isLoggedIn
                    onClicked: sessionHeader.backend.configureOvertime()
                }
                SettingsButton {
                    objectName: "settingsTab"
                    visible: !sessionHeader.backend.readOnlyAcceptance
                    enabled: !sessionHeader.backend.readOnlyAcceptance
                    Accessible.name: "工作紀錄預設內容"
                    onClicked: {
                        if (!sessionHeader.backend.readOnlyAcceptance) {
                            sessionHeader.workLogSettingsRequested()
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                Label {
                    objectName: "loggedInStatusLabel"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.preferredHeight: Math.max(24, implicitHeight)
                    visible: !loggedInErrorStatusBar.visible
                    text: sessionHeader.backend.sessionController.loginStatus.replace(
                                  /\b(\d{2}) - (\d{2})\b/g, "$1\u00a0-\u00a0$2")
                    color: sessionHeader.backend.sessionController.loginStatusTone === "error" ? Design.dangerStrong : sessionHeader.backend.sessionController.loginStatusTone === "warning" ? Design.warningStrong : sessionHeader.backend.sessionController.loginStatusTone === "info" ? Design.infoText : sessionHeader.backend.sessionController.loginStatusTone === "neutral" ? Design.muted : Design.successText
                    font.pixelSize: Design.controlSize
                    font.bold: true
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    verticalAlignment: Text.AlignVCenter
                    Accessible.name: text
                }
                ToolStatusBar {
                    id: loggedInErrorStatusBar
                    objectName: "loggedInErrorStatusBar"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    compact: true
                    wrapText: true
                    onlyShowErrors: true
                    text: sessionHeader.backend.sessionController.loginStatus
                    onDetailsRequested: function(message) {
                        sessionHeader.hostWindow.showErrorDetails("登入錯誤", message)
                    }
                }
                DangerButton {
                    objectName: "logoutButton"
                    Layout.alignment: Qt.AlignTop
                    implicitHeight: 30
                    implicitWidth: 104
                    visible: !sessionHeader.backend.offlineFixtureAcceptance
                    enabled: !sessionHeader.backend.offlineFixtureAcceptance
                    text: sessionHeader.backend.updateController.logoutActionText
                    onClicked: sessionHeader.logoutRequested()
                }
            }
        }
    }

    Rectangle {
        Layout.fillWidth: true
        visible: !sessionHeader.backend.sessionController.isLoggedIn
        Layout.preferredHeight: visible ? 224 : 0
        Layout.minimumHeight: Layout.preferredHeight
        Layout.maximumHeight: Layout.preferredHeight
        radius: Design.radius
        color: Design.panel
        border.color: Design.border

        ColumnLayout {
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 14
            anchors.topMargin: 8
            anchors.bottomMargin: 6
            spacing: 6

            Label {
                text: "消防勤務管理系統"
                color: Design.infoText
                font.pixelSize: Design.windowTitleSize
                font.bold: true
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                Label {
                    Layout.preferredWidth: 34
                    text: "帳號"
                    color: Design.muted
                    font.pixelSize: Design.captionSize
                }
                AppleTextField {
                    id: userIdField
                    objectName: "loginUserIdField"
                    Layout.fillWidth: true
                    Layout.preferredHeight: 38
                    enabled: !sessionHeader.backend.sessionController.isBusy
                }

                AppleButton {
                    objectName: "savedAccountManagerButton"
                    Layout.preferredWidth: 136
                    implicitHeight: 38
                    visible: !sessionHeader.backend.readOnlyAcceptance
                    enabled: !sessionHeader.backend.readOnlyAcceptance
                             && !sessionHeader.backend.sessionController.isBusy
                    text: "帳號選擇"
                    tone: "infoStrong"
                    onClicked: {
                        if (!sessionHeader.backend.readOnlyAcceptance) {
                            sessionHeader.accountManagerRequested()
                        }
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                Label {
                    Layout.preferredWidth: 34
                    text: "密碼"
                    color: Design.muted
                    font.pixelSize: Design.captionSize
                }

                AppleTextField {
                    id: passwordField
                    objectName: "loginPasswordField"
                    Layout.fillWidth: true
                    Layout.preferredHeight: 36
                    enabled: !sessionHeader.backend.sessionController.isBusy
                    echoMode: TextInput.Password
                    passwordCharacter: "*"
                    rightPadding: passwordCaseHint.width + 8
                    onAccepted: loginButton.clicked()

                    Label {
                        id: passwordCaseHint
                        objectName: "passwordCaseHint"
                        anchors.right: parent.right
                        anchors.verticalCenter: parent.verticalCenter
                        leftPadding: 8
                        rightPadding: 8
                        text: !sessionHeader.passwordKeyboardState.available ? "無法偵測"
                              : sessionHeader.passwordKeyboardState.uppercase ? "英文大寫" : "英文小寫"
                        color: sessionHeader.passwordKeyboardState.capsLock ? Design.warningStrong : Design.muted
                        font.pixelSize: Design.captionSize
                        font.bold: true
                        Accessible.name: text
                        ToolTip.visible: passwordCaseHover.hovered
                        ToolTip.text: !sessionHeader.passwordKeyboardState.available ? "無法取得鍵盤大小寫狀態"
                                      : "Caps Lock：" + (sessionHeader.passwordKeyboardState.capsLock ? "開啟" : "關閉")
                                        + "；Shift：" + (sessionHeader.passwordKeyboardState.shift ? "按住" : "未按住")
                        HoverHandler { id: passwordCaseHover }
                    }
                }

                AppleCheckBox {
                    id: rememberLoginCheck
                    Layout.preferredWidth: 136
                    enabled: !sessionHeader.backend.sessionController.isBusy && !sessionHeader.backend.readOnlyAcceptance
                    text: sessionHeader.backend.readOnlyAcceptance ? "只讀驗收不保存帳密" : "記住帳號密碼"
                    font.pixelSize: Design.captionSize
                }
            }

            PrimaryButton {
                id: loginButton
                objectName: "loginSubmitButton"
                Layout.fillWidth: true
                implicitHeight: 38
                enabled: !sessionHeader.backend.sessionController.isBusy
                text: sessionHeader.backend.sessionController.isBusy ? "登入中…" : "登入"
                onClicked: sessionHeader.backend.sessionController.login(userIdField.text, passwordField.text, rememberLoginCheck.checked)
            }

            RowLayout {
                Layout.fillWidth: true
                Layout.preferredHeight: 24
                spacing: 8

                Label {
                    id: loginStatusLabel
                    objectName: "loginStatusLabel"
                    Layout.fillWidth: true
                    visible: !loginErrorStatusBar.visible
                    text: sessionHeader.backend.sessionController.loginStatus
                    color: sessionHeader.backend.sessionController.loginStatusTone === "error" ? Design.dangerStrong : sessionHeader.backend.sessionController.loginStatusTone === "warning" ? Design.warningStrong : sessionHeader.backend.sessionController.loginStatusTone === "info" ? Design.infoText : sessionHeader.backend.sessionController.loginStatusTone === "neutral" ? Design.muted : Design.successText
                    font.pixelSize: Design.controlSize
                    elide: Text.ElideRight
                    verticalAlignment: Text.AlignVCenter
                    activeFocusOnTab: truncated
                    Accessible.name: text

                    HoverHandler {
                        id: loginStatusHover
                    }

                    ToolTip.visible: loginStatusLabel.truncated
                                         && (loginStatusHover.hovered || loginStatusLabel.activeFocus)
                    ToolTip.text: loginStatusLabel.text
                    ToolTip.delay: 400
                    ToolTip.timeout: 10000
                }
                ToolStatusBar {
                    id: loginErrorStatusBar
                    objectName: "loginErrorStatusBar"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    compact: true
                    onlyShowErrors: true
                    text: sessionHeader.backend.sessionController.loginStatus
                    onDetailsRequested: function(message) {
                        sessionHeader.hostWindow.showErrorDetails("登入錯誤", message)
                    }
                }
            }
        }
    }
}
