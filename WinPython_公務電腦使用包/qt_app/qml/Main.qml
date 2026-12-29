pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "components"
import "dialogs"
import "pages"
import "styles"

ApplicationWindow {
    id: window
    visible: true
    flags: Qt.Window | Qt.FramelessWindowHint
           | (window.backend.loginFailureMessage.length > 0 ? Qt.WindowStaysOnTopHint : 0)
    width: 550
    height: 320 + Design.appTitleBarHeight
    minimumWidth: 550
    maximumWidth: 550
    minimumHeight: 320 + Design.appTitleBarHeight
    maximumHeight: 320 + Design.appTitleBarHeight
    title: !window.backend.sessionController.isLoggedIn
           ? "登入頁面"
           : modeTabs.currentIndex === 1
             ? "審核模式"
             : modeTabs.currentIndex === 2 ? "登打模式" : "值班模式"
    color: Design.transparent
    palette.window: Design.background
    palette.windowText: Design.text
    palette.base: Design.panel
    palette.alternateBase: Design.softAction
    palette.text: Design.text
    palette.button: Design.panel
    palette.buttonText: Design.text
    palette.highlight: Design.blue
    palette.highlightedText: Design.panel
    palette.placeholderText: Design.muted
    font.pixelSize: Design.bodySize

    onClosing: function(close) {
        if (window.backend.loginFailureMessage.length > 0 || window.backend.trayController.interceptClose())
            close.accepted = false
    }

    readonly property color ink: Design.text
    readonly property color muted: Design.muted
    readonly property color border: Design.border
    readonly property color accent: Design.blue
    readonly property int dutyMainWidth: 550
    readonly property int auditMainWidth: 780
    readonly property int toolSideWidth: 400
    readonly property int dutyExpandedWidth: 964
    readonly property int dutySheetSideWidth: 720
    readonly property bool sheetOnly: activeToolSidePanel === dutySheetDialog && width < dutyExpandedWidth
    readonly property bool usesCustomTitleBar: true
    readonly property bool canResizeWindow: modeTabs.currentIndex !== 0
    property var activeToolSidePanel: null
    property string auditDetailText: ""
    property string errorMessage: ""
    property string globalDutyErrorActionKey: ""
    property string warningMessage: ""
    property bool lastHandledLoginState: false
    // qmllint disable unqualified
    readonly property var backend: appController
    // qmllint enable unqualified

    // 無框視窗以透明底承接圓角實體外框，保留原本淺色內容面。
    Rectangle {
        id: appSurface
        anchors.fill: parent
        radius: Design.radiusSheet
        color: Design.background
        border.width: Design.borderWidth
        border.color: Design.border
        z: -1
    }

    Timer {
        id: toolSidePanelCloseTimer
        property var closingPanel: null
        interval: Design.sidePanelTransitionDuration
        repeat: false
        onTriggered: {
            if (window.activeToolSidePanel === closingPanel && !closingPanel.opened) {
                window.activeToolSidePanel = null
                window.syncLegacyWindowGeometry()
            }
        }
    }

    function showAppError(message) {
        const normalized = String(message || "").trim()
        window.globalDutyErrorActionKey = ""
        if (!window.backend.sessionController.isLoggedIn) {
            window.errorMessage = ""
            return
        }
        if (normalized.length > 0)
            window.errorMessage = normalized
    }

    function showErrorDetails(title, message) {
        const normalized = String(message || "").trim()
        if (normalized.length === 0)
            return
        errorDetailDialog.openDetails(title, normalized)
    }

    function showDutyStatusError(message) {
        const normalized = String(message || "").trim()
        if (!window.backend.sessionController.isLoggedIn || normalized.length === 0)
            return
        window.globalDutyErrorActionKey = ""
        window.errorMessage = normalized
    }

    function showDutyActionError(actionKey, message) {
        const normalized = String(message || "").trim()
        if (!window.backend.sessionController.isLoggedIn || normalized.length === 0)
            return
        window.globalDutyErrorActionKey = String(actionKey || "").trim()
        window.errorMessage = normalized
    }

    function clearDutyActionError(actionKey) {
        const normalizedKey = String(actionKey || "").trim()
        if (normalizedKey.length === 0 || window.globalDutyErrorActionKey !== normalizedKey)
            return
        window.errorMessage = ""
        window.globalDutyErrorActionKey = ""
    }

    function showDutyWarning(message) {
        const normalized = String(message || "").trim()
        if (!window.backend.sessionController.isLoggedIn || normalized.length === 0)
            return
        window.warningMessage = normalized
    }

    function shiftSlashDate(value, days) {
        const match = String(value || "").trim().match(/^(\d{4})\/(\d{2})\/(\d{2})$/)
        if (!match)
            return value
        const date = new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
        if (Number.isNaN(date.getTime()))
            return value
        date.setDate(date.getDate() + days)
        const month = String(date.getMonth() + 1).padStart(2, "0")
        const day = String(date.getDate()).padStart(2, "0")
        return date.getFullYear() + "/" + month + "/" + day
    }

    function fitDutySheetWindow(left, top, workWidth, workHeight) {
        // 主畫面和最窄的工具欄仍放不下時，暫時只顯示勤務表，用返回鍵回到值班畫面。
        const sideBySide = workWidth >= window.dutyExpandedWidth
        const preferredWidth = (sideBySide ? window.dutyMainWidth : 14) + window.dutySheetSideWidth + 14
        window.minimumWidth = window.dutyMainWidth
        window.minimumHeight = Math.min(760 + Design.appTitleBarHeight, workHeight)
        window.width = Math.min(preferredWidth, workWidth)
        window.height = Math.min(840 + Design.appTitleBarHeight, workHeight)
        window.x = Math.max(left, Math.min(window.x, left + workWidth - window.width))
        window.y = Math.max(top, Math.min(window.y, top + workHeight - window.height))
    }

    function syncLegacyWindowGeometry() {
        if (modeTabs.currentIndex === 2) {
            if (window.activeToolSidePanel)
                window.activeToolSidePanel.opened = false
            window.activeToolSidePanel = null
            const workHeight = window.screen ? window.screen.desktopAvailableHeight : 600
            const workTop = window.screen ? window.screen.virtualY : 0
            window.minimumWidth = window.dutyMainWidth
            window.maximumWidth = Design.maximumWindowExtent
            window.maximumHeight = Math.max(240, workHeight - 24)
            window.minimumHeight = Math.min(280 + Design.appTitleBarHeight, window.maximumHeight)
            window.width = window.dutyMainWidth
            window.height = Math.min(520 + Design.appTitleBarHeight, window.maximumHeight)
            window.y = Math.max(workTop, Math.min(window.y, workTop + workHeight - window.height))
            return
        }
        if (modeTabs.currentIndex === 1) {
            if (window.activeToolSidePanel)
                window.activeToolSidePanel.opened = false
            window.activeToolSidePanel = null
            window.minimumWidth = 720
            window.minimumHeight = 560 + Design.appTitleBarHeight
            window.maximumWidth = Design.maximumWindowExtent
            window.maximumHeight = Design.maximumWindowExtent
            window.width = window.auditMainWidth
            window.height = 650 + Design.appTitleBarHeight
            return
        }

        if (!window.backend.sessionController.isLoggedIn && window.activeToolSidePanel) {
            window.activeToolSidePanel.opened = false
            window.activeToolSidePanel = null
        }
        const isLoggedIn = window.backend.sessionController.isLoggedIn
        window.maximumWidth = isLoggedIn ? Design.maximumWindowExtent : window.dutyMainWidth
        window.maximumHeight = isLoggedIn ? Design.maximumWindowExtent : 320 + Design.appTitleBarHeight
        if (isLoggedIn && window.activeToolSidePanel === dutySheetDialog && window.screen) {
            const screenInfo = window.screen
            window.fitDutySheetWindow(screenInfo.virtualX, screenInfo.virtualY,
                                      screenInfo.desktopAvailableWidth, screenInfo.desktopAvailableHeight)
            return
        }
        window.minimumWidth = isLoggedIn ? (window.activeToolSidePanel ? 944 : 530) : window.dutyMainWidth
        window.minimumHeight = (isLoggedIn ? 760 : 320) + Design.appTitleBarHeight
        window.width = window.activeToolSidePanel ? window.dutyExpandedWidth : window.dutyMainWidth
        window.height = (isLoggedIn ? 840 : 320) + Design.appTitleBarHeight
    }

    function toggleWindowMaximize() {
        if (!window.canResizeWindow)
            return
        if (window.visibility === Window.Maximized)
            window.showNormal()
        else
            window.showMaximized()
    }

    function positionInAvailableWorkArea() {
        if (!window.screen)
            return
        const screenInfo = window.screen
        const availableX = screenInfo.virtualX
        const availableY = screenInfo.virtualY
        const availableWidth = screenInfo.desktopAvailableWidth
        const availableHeight = screenInfo.desktopAvailableHeight
        window.x = availableX + Math.max(20, Math.round((availableWidth - window.width) / 2))
        window.y = availableY + Math.max(20, Math.round((availableHeight - window.height) / 2))
    }

    function positionDutyWindowAtTopLeft() {
        if (!window.screen)
            return
        const screenInfo = window.screen
        window.x = screenInfo.virtualX + 20
        window.y = screenInfo.virtualY + 20
    }

    function showToolSidePanel(panel) {
        if (!window.backend.sessionController.isLoggedIn || modeTabs.currentIndex !== 0)
            return
        if (window.activeToolSidePanel === panel && panel.opened) {
            window.hideToolSidePanel(panel)
            return
        }
        if (window.activeToolSidePanel)
            window.activeToolSidePanel.opened = false
        toolSidePanelCloseTimer.stop()
        window.activeToolSidePanel = panel
        panel.opened = true
        window.syncLegacyWindowGeometry()
    }

    function hideToolSidePanel(panel) {
        if (panel)
            panel.opened = false
        if (window.activeToolSidePanel === panel) {
            toolSidePanelCloseTimer.closingPanel = panel
            toolSidePanelCloseTimer.restart()
            return
        }
        window.syncLegacyWindowGeometry()
    }

    Connections {
        target: window.backend.sessionController

        function onSavedAccountSelected(_actorNo, userId, password) {
            sessionHeader.userIdText = userId
            sessionHeader.passwordText = password
        }

        function onSessionChanged() {
            const isLoggedIn = window.backend.sessionController.isLoggedIn
            const loginStateChanged = isLoggedIn !== window.lastHandledLoginState
            if (!loginStateChanged)
                return

            window.lastHandledLoginState = isLoggedIn
            window.errorMessage = ""
            window.globalDutyErrorActionKey = ""
            window.warningMessage = ""
            if (isLoggedIn)
                sessionHeader.passwordText = ""
            else {
                rescueVideoDialog.close()
                if (modeTabs.currentIndex !== 0)
                    modeTabs.currentIndex = 0
            }
            window.syncLegacyWindowGeometry()
            if (isLoggedIn) {
                Qt.callLater(window.positionDutyWindowAtTopLeft)
                Qt.callLater(function() {
                    if (window.backend.sessionController.isLoggedIn
                            && !window.updateHistoryDialog.openPendingUpdateNotice())
                        operatorWindow.offer()
                })
            }
        }

        function onCredentialSyncConfirmationRequested() {
            actionConfirmations.openCredentialSyncConfirmation()
        }

        function onErrorOccurred(message) {
            window.showAppError(message)
        }
    }


    Connections {
        target: window.backend.restMonthlyController

        function onConfirmationRequested(toolId) {
            actionConfirmations.openRestMonthlyConfirmation()
        }
    }

    Connections {
        target: window.backend.dailyVehicleController

        function onConfirmationRequested() {
            actionConfirmations.openDailyVehicleConfirmation()
        }
    }

    Connections {
        target: window.backend.dutyController

        function onManualSubmissionConfirmationRequested() {
            actionConfirmations.openManualSubmissionConfirmation()
        }

        function onExternalReturnManualSubmissionConfirmationRequested() {
            actionConfirmations.openExternalReturnManualSubmissionConfirmation()
        }

        function onErrorOccurred(message) {
            window.showDutyStatusError(message)
        }

        function onComparisonWarningOccurred(message) {
            window.showDutyWarning(message)
        }

        function onComparisonWarningCleared() {
            window.warningMessage = ""
        }
    }

    UpdateProgressWindow {
        controller: window.backend.updateController
        transientParent: window
    }

    AlarmWindows {
        id: alarmWindows
        controller: window.backend.alarmController
        hostWindow: window
        noticeController: window.backend.noticeCollectionController
    }

    NoticeHandoffWindow {
        controller: window.backend.noticeCollectionController
        hostWindow: window
        soundController: window.backend.alarmController
    }

    Connections {
        target: window.backend

        function onLoginFailureChanged() {
            if (window.backend.loginFailureMessage.length === 0)
                return
            window.showNormal()
            window.raise()
            window.requestActivate()
            loginFailureDialog.open()
        }

        function onDiagnosticsStatusRequested(message) {
            actionConfirmations.openDiagnosticsStatus(message)
        }

        function onDutyActionFailed(actionKey, message) {
            window.showDutyActionError(actionKey, message)
        }

        function onDutyActionRecovered(actionKey) {
            window.clearDutyActionError(actionKey)
        }
    }

    ActionConfirmations {
        id: actionConfirmations
        hostWindow: window
        backend: window.backend
    }

    ErrorDetailDialog {
        id: errorDetailDialog
        anchors.centerIn: parent
        width: Math.min(window.width - 48, 620)
        height: Math.min(window.height - 96, 560)
    }

    AppleDialog {
        id: loginFailureDialog
        objectName: "loginFailureDialog"
        anchors.centerIn: parent
        width: Math.min(window.width - 40, 520)
        height: Math.min(window.height - 32, 310)
        z: 10000
        modal: true
        closePolicy: Popup.NoAutoClose
        title: "勤務網站登入失敗"
        standardButtons: Dialog.Yes
        acceptText: "確認"
        onAccepted: {
            window.hide()
            window.backend.confirmLoginFailureExit()
        }

        ScrollView {
            anchors.fill: parent
            clip: true
            contentWidth: availableWidth

            Label {
                objectName: "loginFailureMessageText"
                width: parent.width
                text: window.backend.loginFailureMessage
                      + "\n\n後續登打已停止。若已更換密碼，重新開啟值班台後請輸入新密碼。\n\n按「確認」關閉值班台。"
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                color: Design.text
                font.pixelSize: Design.bodySize
            }
        }
    }

    UpdateHistoryDialog {
        id: updateHistoryDialog
        updateController: window.backend.updateController
        onClosed: Qt.callLater(operatorWindow.offer)
    }

    PersonalOperatorWindow {
        id: operatorWindow
        hostWindow: window
        sessionController: window.backend.sessionController

        function offer() {
            if (!sessionController.personalOperatorConfirmed && sessionController.takePersonalPrompt())
                ask(false)
        }

        onConfirmed: function(fromAccount) {
            if (fromAccount)
                personalAccountDialog.showSettings()
            else
                personalAccountDialog.showFirstPrompt()
        }
    }

    ApplicationWindow {
        id: personalSettingsWindow
        objectName: "personalSettingsWindow"
        title: "個人帳號設定"
        transientParent: operatorWindow.hostWindow
        flags: Qt.Tool | Qt.FramelessWindowHint
        modality: Qt.NonModal
        color: Design.transparent
        readonly property int rightSpace: operatorWindow.rightEdge - transientParent.x - transientParent.width - 12
        readonly property int leftSpace: transientParent.x - operatorWindow.edge - 12
        width: Math.max(336, Math.min(426, Math.max(rightSpace, leftSpace)))
        height: Math.ceil(personalAccountDialog.implicitHeight)
        x: rightSpace >= width ? transientParent.x + transientParent.width + 12
           : leftSpace >= width ? transientParent.x - width - 12 : operatorWindow.rightEdge - width - 8
        y: Math.max(operatorWindow.topEdge, Math.min(operatorWindow.y, operatorWindow.bottomEdge - height - 8))
        visible: personalAccountDialog.visible && transientParent.visible && transientParent.visibility !== Window.Minimized
        onClosing: personalAccountDialog.close()

        PersonalAccountDialog {
            id: personalAccountDialog
            sessionController: operatorWindow.sessionController
        }
    }

    AppleDialog {
        id: auditDetailDialog
        objectName: "auditDetailDialog"
        anchors.centerIn: parent
        width: Math.min(window.width - 48, 560)
        height: Math.min(window.height - 96, 640)
        modal: true
        title: "審核項目明細"
        standardButtons: Dialog.Close

        ScrollView {
            anchors.fill: parent
            clip: true

            AppleTextArea {
                objectName: "auditDetailTextArea"
                text: window.auditDetailText
                readOnly: true
                selectByMouse: true
                wrapMode: TextEdit.Wrap
                color: window.ink
                font.pixelSize: Design.labelSize
                background: Rectangle {
                    radius: Design.radiusMedium
                    color: Design.background
                    border.color: window.border
                }
            }
        }
    }

    AccountManagerWindow {
        id: accountManagerWindow
        hostWindow: window
        sessionController: window.backend.sessionController
    }

    FileDialog {
        id: dutyWorkbookDialog
        title: "選擇勤務表 Excel"
        nameFilters: ["Excel files (*.xlsx *.xlsm)"]
        onAccepted: dutySheetDialog.workbookPath = window.backend.dutySheetController.localPath(selectedFile)
    }

    FileDialog {
        id: restWorkbookDialog
        title: "選擇勤務表 Excel"
        nameFilters: ["Excel files (*.xlsx *.xlsm)"]
        onAccepted: {
            if (!window.backend.readOnlyAcceptance) {
                window.backend.restMonthlyController.selectRestWorkbook(selectedFile)
            }
        }
    }

    RescueVideoWindow {
        id: rescueVideoDialog
        hostWindow: window
        controller: window.backend.rescueVideoController
        nativeTitleBarConfigurator: function () {
            window.backend.configureNativeTitleBar(rescueVideoDialog)
        }
    }

    DutySheetToolPanel {
        id: dutySheetDialog
        objectName: "dutySheetDialog"
        hostWindow: window
        x: window.sheetOnly ? 14 : window.dutyMainWidth
        width: Math.max(window.toolSideWidth, window.width - x - 14)
        controller: window.backend.dutySheetController
        onBrowseWorkbookRequested: dutyWorkbookDialog.open()
    }
    CivilpowerToolPanel {
        id: civilpowerDialog
        hostWindow: window
        controller: window.backend.civilpowerController
    }
    RestTimeToolPanel {
        id: restTimeDialog
        objectName: "restTimeDialog"
        hostWindow: window
        controller: window.backend.restMonthlyController
        onBrowseWorkbookRequested: restWorkbookDialog.open()
    }
    MonthlyBaseToolPanel {
        id: monthlyBaseDialog
        objectName: "monthlyBaseDialog"
        hostWindow: window
        controller: window.backend.restMonthlyController
        sessionController: window.backend.sessionController
    }
    DailyVehicleToolPanel {
        id: dailyVehicleDialog
        objectName: "dailyVehicleDialog"
        hostWindow: window
        controller: window.backend.dailyVehicleController
    }

    Item {
        id: modeTabs
        objectName: "modeTabs"
        property int currentIndex: 0
        visible: false
        onCurrentIndexChanged: {
            if (currentIndex !== 0 && !window.backend.sessionController.isLoggedIn) {
                currentIndex = 0
                return
            }
            window.backend.setDutyModeActive(currentIndex !== 1)
            if (currentIndex === 0)
                window.backend.returnToDutySchedule()
            else if (currentIndex === 1)
                window.backend.openAuditMode()
            window.syncLegacyWindowGeometry()
        }
    }

    Rectangle {
        id: appTitleBar
        objectName: "appTitleBar"
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        height: Design.appTitleBarHeight
        color: Design.transparent
        radius: Design.noRadius
        border.width: Design.noBorderWidth
        z: 2

        RowLayout {
            id: titleMenuGroup
            anchors.left: parent.left
            anchors.leftMargin: 10
            anchors.verticalCenter: parent.verticalCenter
            height: parent.height
            spacing: 4
            z: 1

            Label {
                objectName: "appTitleLabel"
                text: "SinpoSmart"
                color: Design.infoText
                font.pixelSize: Design.controlSize
                font.bold: true
                verticalAlignment: Text.AlignVCenter
                elide: Text.ElideRight
            }

            DutyOperationBar {
                id: dutyOperationBar
                backend: window.backend
                hostWindow: window
                modeIndex: modeTabs.currentIndex
                onModeChangeRequested: function(index) {
                    modeTabs.currentIndex = index
                }
                onUpdateHistoryRequested: updateHistoryDialog.openHistory()
                onAlarmSettingsRequested: alarmWindows.openSettings()
                onPersonalAccountRequested: {
                    if (personalAccountDialog.visible)
                        personalAccountDialog.close()
                    else if (window.backend.sessionController.personalOperatorConfirmed)
                        personalAccountDialog.showSettings()
                    else
                        operatorWindow.ask(true)
                }
            }
        }

        Item {
            id: titleWindowControls
            objectName: "titleWindowControls"
            anchors.right: parent.right
            anchors.rightMargin: 2
            anchors.verticalCenter: parent.verticalCenter
            width: Design.appWindowControlWidth * (window.canResizeWindow ? 3 : 2)
            height: parent.height
            z: 1

            AppleButton {
                objectName: "titleMinimizeButton"
                x: 0
                width: Design.appWindowControlWidth
                height: parent.height
                implicitWidth: Design.appWindowControlWidth
                implicitHeight: Design.appTitleBarHeight
                leftPadding: 0
                rightPadding: 0
                text: ""
                iconKind: "minimize"
                tone: "windowControl"
                font.pixelSize: Design.appWindowControlIconSize
                font.weight: Font.Normal
                instantFeedback: true
                showFocusRing: true
                focusPolicy: Qt.TabFocus
                scale: 1
                Accessible.name: "縮小視窗"
                onClicked: window.showMinimized()
            }

            Loader {
                id: titleMaximizeButtonLoader
                objectName: "titleMaximizeButtonLoader"
                active: window.canResizeWindow
                x: Design.appWindowControlWidth
                width: active ? Design.appWindowControlWidth : 0
                height: parent.height

                sourceComponent: AppleButton {
                    objectName: "titleMaximizeButton"
                    anchors.fill: parent
                    leftPadding: 0
                    rightPadding: 0
                    text: ""
                    iconKind: "maximize"
                    iconToggled: window.visibility === Window.Maximized
                    tone: "windowControl"
                    instantFeedback: true
                    showFocusRing: true
                    focusPolicy: Qt.TabFocus
                    scale: 1
                    Accessible.name: window.visibility === Window.Maximized ? "還原視窗" : "最大化視窗"
                    onClicked: window.toggleWindowMaximize()

                }
            }

            AppleButton {
                objectName: "titleCloseButton"
                x: parent.width - Design.appWindowControlWidth
                width: Design.appWindowControlWidth
                height: parent.height
                implicitWidth: Design.appWindowControlWidth
                implicitHeight: Design.appTitleBarHeight
                leftPadding: 0
                rightPadding: 0
                text: ""
                iconKind: "close"
                tone: "windowClose"
                font.pixelSize: Design.appWindowControlIconSize
                font.weight: Font.Normal
                instantFeedback: true
                showFocusRing: true
                focusPolicy: Qt.TabFocus
                scale: 1
                Accessible.name: "關閉視窗"
                onClicked: window.close()
            }
        }

        Item {
            id: titleDragRegion
            objectName: "titleDragRegion"
            anchors.left: titleMenuGroup.right
            anchors.right: titleWindowControls.left
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            z: 0

            TapHandler {
                acceptedButtons: Qt.LeftButton
                onTapped: dutyOperationBar.closeOpenMenus()
            }

            DragHandler {
                target: null
                enabled: !dutyOperationBar.hasOpenMenu && window.visibility !== Window.Maximized
                onActiveChanged: {
                    if (active)
                        window.startSystemMove()
                }
            }
        }
    }

    MouseArea {
        anchors.left: parent.left
        anchors.top: appTitleBar.bottom
        anchors.bottom: parent.bottom
        width: Design.appResizeHandleWidth
        enabled: window.canResizeWindow && window.visibility !== Window.Maximized
        cursorShape: Qt.SizeHorCursor
        z: 3
        onPressed: window.startSystemResize(Qt.LeftEdge)
    }
    MouseArea {
        anchors.right: parent.right
        anchors.top: appTitleBar.bottom
        anchors.bottom: parent.bottom
        width: Design.appResizeHandleWidth
        enabled: window.canResizeWindow && window.visibility !== Window.Maximized
        cursorShape: Qt.SizeHorCursor
        z: 3
        onPressed: window.startSystemResize(Qt.RightEdge)
    }
    MouseArea {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: Design.appResizeHandleWidth
        enabled: window.canResizeWindow && window.visibility !== Window.Maximized
        cursorShape: Qt.SizeVerCursor
        z: 3
        onPressed: window.startSystemResize(Qt.BottomEdge)
    }

    ColumnLayout {
        objectName: "mainContentHost"
        visible: !window.sheetOnly
        x: 14
        y: Design.appTitleBarHeight + Design.appContentTopSpacing
        width: (modeTabs.currentIndex === 2 ? window.width
              : modeTabs.currentIndex === 1 ? window.auditMainWidth : window.dutyMainWidth) - 28
        height: window.height - Design.appTitleBarHeight
                - Design.appContentTopSpacing - Design.appContentBottomSpacing
        spacing: 10

        SessionHeader {
            id: sessionHeader
            backend: window.backend
            hostWindow: window
            visible: modeTabs.currentIndex === 0
            onLogoutRequested: actionConfirmations.openLogoutConfirmation()
            onAccountManagerRequested: {
                if (!window.backend.readOnlyAcceptance) {
                    accountManagerWindow.open()
                }
            }
            onWorkLogSettingsRequested: {
                window.backend.workLogSettingsController.load()
                workLogSettingsDialog.open()
            }
        }

        AuditFilterPanel {
            id: auditFilterPanel
            hostWindow: window
            backend: window.backend
            auditModeActive: modeTabs.currentIndex === 1
        }

        DutyQuickToolsPanel {
            id: dutyQuickToolsPanel
            backend: window.backend
            hostWindow: window
            dutyModeActive: modeTabs.currentIndex === 0
            dutySheetPanel: dutySheetDialog
            dailyVehiclePanel: dailyVehicleDialog
            rescueVideoWindow: rescueVideoDialog
            restTimePanel: restTimeDialog
            monthlyBasePanel: monthlyBaseDialog
            civilpowerPanel: civilpowerDialog
        }

        Rectangle {
            id: noticeCollectionCard
            objectName: "noticeCollectionCard"
            Layout.fillWidth: true
            implicitHeight: Math.max(24, noticeCardContent.implicitHeight) + 20
            visible: window.backend.sessionController.isLoggedIn && modeTabs.currentIndex === 0
            radius: Design.radius
            color: Design.panel
            border.width: Design.borderWidth
            border.color: window.border

            RowLayout {
                id: noticeCardContent
                anchors.fill: parent
                anchors.margins: 10
                spacing: 8

                Label {
                    id: noticeCollectionTitle
                    Layout.preferredWidth: 58
                    Layout.minimumWidth: 58
                    Layout.alignment: Qt.AlignVCenter
                    text: "通報收取"
                    color: Design.blueHover
                    font.bold: true
                    ToolTip.visible: noticeStatusHover.hovered
                    ToolTip.text: noticeCollectionIndicator.statusDescription
                    ToolTip.delay: 350

                    HoverHandler {
                        id: noticeStatusHover
                    }

                    Rectangle {
                        id: noticeCollectionIndicator
                        objectName: "noticeCollectionStatusDot"
                        property string statusDescription: (window.backend.noticeCollectionController.hasShiftNotices
                                                            ? "本班已收到通報；" : "")
                                                           + window.backend.noticeCollectionController.activityLabel
                                                           + (window.backend.noticeCollectionController.loginProtectionText.length > 0
                                                              ? "；" + window.backend.noticeCollectionController.loginProtectionText : "")
                        x: noticeCollectionTitle.implicitWidth + 1
                        y: -1
                        width: Design.statusDotSize
                        height: width
                        radius: width / 2
                        color: window.backend.noticeCollectionController.hasShiftNotices ? Design.dangerFill
                             : window.backend.noticeCollectionController.activityTone === "running" ? Design.successText
                             : Design.blue
                        Accessible.role: Accessible.StaticText
                        Accessible.name: statusDescription
                    }
                }

                Label {
                    id: noticeCollectionStatus
                    objectName: "noticeCollectionStatus"
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.alignment: Qt.AlignVCenter
                    text: window.backend.noticeCollectionController.statusText
                    wrapMode: Text.WordWrap
                    font.pixelSize: Design.bodySize
                    color: window.backend.noticeCollectionController.statusTone === "error"
                           ? Design.dangerStrong
                           : window.backend.noticeCollectionController.statusTone === "warning"
                             ? Design.warningText : Design.text
                }
            }
        }

        ScrollView {
            id: entryModeScroll
            objectName: "entryModeScroll"
            visible: entryModePage.modeActive
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 0
            contentWidth: availableWidth
            contentHeight: entryModePage.implicitHeight
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            RescueDeskPage {
                id: entryModePage
                width: entryModeScroll.availableWidth
                height: implicitHeight
                controller: window.backend.rescueDeskController
                modeActive: modeTabs.currentIndex === 2 && window.backend.sessionController.isLoggedIn
                canOperate: !window.backend.readOnlyAcceptance && window.backend.sessionController.actorNo.length > 0
            }
        }

        DutyTaskArea {
            id: dutyTaskArea
            backend: window.backend
            hostWindow: window
            modeIndex: modeTabs.currentIndex
            onAuditDetailRequested: function(fullDetailText) {
                window.auditDetailText = fullDetailText
                auditDetailDialog.open()
            }
            onErrorDetailRequested: function(title, message) {
                window.showErrorDetails(title, message)
            }
        }

        WorkLogSettingsPanel {
            id: workLogSettingsDialog
            hostWindow: window
            controller: window.backend.workLogSettingsController
        }
        Item {
            visible: modeTabs.currentIndex === 0 && !window.backend.sessionController.isLoggedIn
            Layout.fillHeight: visible
        }

        Rectangle {
            id: globalDutyErrorBar
            objectName: "globalDutyErrorBar"
            visible: modeTabs.currentIndex === 0
                     && window.backend.sessionController.isLoggedIn
                     && window.errorMessage.length > 0
            Layout.fillWidth: true
            Layout.preferredHeight: visible ? 44 : 0
            Layout.minimumHeight: Layout.preferredHeight
            Layout.maximumHeight: Layout.preferredHeight
            radius: Design.radiusSmall
            color: Design.dangerSurface
            border.width: Design.borderWidth
            border.color: Design.dangerBorder
            Accessible.role: Accessible.AlertMessage
            Accessible.name: window.errorMessage

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 8
                spacing: 8

                Label {
                    id: globalDutyErrorText
                    objectName: "globalDutyErrorText"
                    Layout.fillWidth: true
                    text: window.errorMessage
                    color: Design.dangerStrong
                    font.pixelSize: Design.controlSize
                    font.bold: true
                    elide: Text.ElideRight
                    wrapMode: Text.NoWrap
                    verticalAlignment: Text.AlignVCenter
                    activeFocusOnTab: truncated
                    Accessible.name: text

                    HoverHandler {
                        id: globalDutyErrorHover
                    }

                    ToolTip.visible: globalDutyErrorText.truncated
                                         && (globalDutyErrorHover.hovered || globalDutyErrorText.activeFocus)
                    ToolTip.text: globalDutyErrorText.text
                    ToolTip.delay: 400
                    ToolTip.timeout: 10000
                }

                AppleButton {
                    objectName: "globalDutyErrorDetailsButton"
                    implicitWidth: 76
                    implicitHeight: 30
                    text: "查看明細"
                    tone: "danger"
                    showFocusRing: true
                    focusPolicy: Qt.TabFocus
                    Accessible.name: "查看錯誤明細"
                    onClicked: window.showErrorDetails("值班模式錯誤", window.errorMessage)
                }

                AppleButton {
                    objectName: "dismissGlobalDutyErrorButton"
                    implicitWidth: 58
                    implicitHeight: 30
                    text: "關閉"
                    tone: "danger"
                    showFocusRing: true
                    focusPolicy: Qt.TabFocus
                    Accessible.name: "關閉錯誤訊息"
                    onClicked: {
                        window.errorMessage = ""
                        window.globalDutyErrorActionKey = ""
                    }
                }
            }
        }

        Rectangle {
            id: globalDutyWarningBar
            objectName: "globalDutyWarningBar"
            visible: modeTabs.currentIndex === 0
                     && window.backend.sessionController.isLoggedIn
                     && window.warningMessage.length > 0
            Layout.fillWidth: true
            Layout.preferredHeight: visible ? 44 : 0
            Layout.minimumHeight: Layout.preferredHeight
            Layout.maximumHeight: Layout.preferredHeight
            radius: Design.radiusSmall
            color: Design.warningSurface
            border.width: Design.borderWidth
            border.color: Design.warningBorder
            Accessible.role: Accessible.AlertMessage
            Accessible.name: window.warningMessage

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 8
                spacing: 8

                Label {
                    id: globalDutyWarningText
                    objectName: "globalDutyWarningText"
                    Layout.fillWidth: true
                    text: window.warningMessage
                    color: Design.warningStrong
                    font.pixelSize: Design.controlSize
                    font.bold: true
                    elide: Text.ElideRight
                    wrapMode: Text.NoWrap
                    verticalAlignment: Text.AlignVCenter
                    activeFocusOnTab: truncated
                    Accessible.name: text

                    HoverHandler {
                        id: globalDutyWarningHover
                    }

                    ToolTip.visible: globalDutyWarningText.truncated
                                         && (globalDutyWarningHover.hovered || globalDutyWarningText.activeFocus)
                    ToolTip.text: globalDutyWarningText.text
                    ToolTip.delay: 400
                    ToolTip.timeout: 10000
                }

                AppleButton {
                    objectName: "dismissGlobalDutyWarningButton"
                    implicitWidth: 58
                    implicitHeight: 30
                    text: "關閉"
                    tone: "warning"
                    showFocusRing: true
                    focusPolicy: Qt.TabFocus
                    Accessible.name: "關閉勤務資料警示"
                    onClicked: window.warningMessage = ""
                }
            }
        }
    }

    Component.onCompleted: {
        Qt.callLater(function() {
            window.backend.sessionController.restoreSavedAccountSelection()
            if (window.backend.sessionController.isLoggedIn)
                window.updateHistoryDialog.openPendingUpdateNotice()
        })
        window.syncLegacyWindowGeometry()
        window.positionInAvailableWorkArea()
        window.lastHandledLoginState = window.backend.sessionController.isLoggedIn
    }
}
