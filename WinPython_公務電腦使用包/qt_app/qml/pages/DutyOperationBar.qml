import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

RowLayout {
    id: dutyOperationBar
    required property var backend
    required property var hostWindow
    property int modeIndex: 0
    signal modeChangeRequested(int index)
    signal updateHistoryRequested()
    signal alarmSettingsRequested()
    signal personalAccountRequested()

    Layout.preferredWidth: implicitWidth
    Layout.preferredHeight: Design.appTitleMenuButtonHeight
    implicitWidth: modeMenuButton.implicitWidth + systemMenuButton.implicitWidth
                   + windowMenuButton.implicitWidth + accountButton.implicitWidth
                   + smallToolsButton.implicitWidth + (spacing * 4)
    visible: dutyOperationBar.backend.sessionController.isLoggedIn
    spacing: Design.appTitleMenuSpacing
    readonly property bool hasOpenMenu: modeMenu.visible || systemMenu.visible
                                        || windowMenu.visible || smallToolsMenu.visible

    function closeOpenMenus() {
        const wasOpen = hasOpenMenu
        modeMenu.close()
        systemMenu.close()
        windowMenu.close()
        smallToolsMenu.close()
        return wasOpen
    }

    function openModeMenu() {
        if (systemMenu.visible)
            systemMenu.close()
        if (windowMenu.visible)
            windowMenu.close()
        smallToolsMenu.close()
        modeMenu.popup(modeMenuButton, 0, modeMenuButton.height + 2)
    }

    function toggleModeMenu() {
        if (modeMenu.visible) {
            modeMenu.close()
            return
        }
        dutyOperationBar.openModeMenu()
    }

    function openSystemMenu() {
        if (modeMenu.visible)
            modeMenu.close()
        if (windowMenu.visible)
            windowMenu.close()
        smallToolsMenu.close()
        systemMenu.popup(systemMenuButton, 0, systemMenuButton.height + 2)
    }

    function toggleSystemMenu() {
        if (systemMenu.visible) {
            systemMenu.close()
            return
        }
        dutyOperationBar.openSystemMenu()
    }

    function openWindowMenu() {
        if (modeMenu.visible)
            modeMenu.close()
        if (systemMenu.visible)
            systemMenu.close()
        smallToolsMenu.close()
        windowMenu.popup(windowMenuButton, 0, windowMenuButton.height + 2)
    }

    function toggleWindowMenu() {
        if (windowMenu.visible) {
            windowMenu.close()
            return
        }
        dutyOperationBar.openWindowMenu()
    }

    component CommandMenuItem: MenuItem {
        id: commandMenuItem
        property bool currentMode: false
        implicitWidth: 168
        implicitHeight: 34
        leftPadding: 12
        rightPadding: 12
        hoverEnabled: !currentMode

        contentItem: Text {
            text: commandMenuItem.text
            color: commandMenuItem.currentMode ? Design.titleMenuCurrentText
                   : commandMenuItem.enabled ? Design.text
                   : Design.muted
            font.pixelSize: Design.bodySize
            font.weight: commandMenuItem.currentMode ? Font.DemiBold : Font.Normal
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
        }
        background: Rectangle {
            radius: Design.radiusSmall
            color: commandMenuItem.currentMode ? Design.titleMenuCurrentSurface
                   : commandMenuItem.highlighted ? Design.comboHover
                   : Design.transparent
            border.width: Design.noBorderWidth
        }
    }

    AppleButton {
        id: modeMenuButton
        objectName: "modeMenuButton"
        property bool closesOpenMenu: false
        implicitWidth: Design.appTitleMenuButtonWidth
        implicitHeight: Design.appTitleMenuButtonHeight
        leftPadding: 8
        rightPadding: 8
        text: "模式"
        tone: "menu"
        instantFeedback: true
        showFocusRing: true
        focusPolicy: Qt.TabFocus
        scale: 1
        onPressed: closesOpenMenu = modeMenu.visible
        onClicked: {
            if (closesOpenMenu) {
                closesOpenMenu = false
                modeMenu.close()
                return
            }
            dutyOperationBar.toggleModeMenu()
        }
        onHoveredChanged: {
            if (hovered && (systemMenu.visible || windowMenu.visible || smallToolsMenu.visible))
                dutyOperationBar.openModeMenu()
        }
    }

    AppleButton {
        id: systemMenuButton
        objectName: "systemMenuButton"
        property bool closesOpenMenu: false
        implicitWidth: Design.appTitleMenuButtonWidth
        implicitHeight: Design.appTitleMenuButtonHeight
        leftPadding: 8
        rightPadding: 8
        text: "系統"
        tone: "menu"
        instantFeedback: true
        showFocusRing: true
        focusPolicy: Qt.TabFocus
        scale: 1
        onPressed: closesOpenMenu = systemMenu.visible
        onClicked: {
            if (closesOpenMenu) {
                closesOpenMenu = false
                systemMenu.close()
                return
            }
            dutyOperationBar.toggleSystemMenu()
        }
        onHoveredChanged: {
            if (hovered && (modeMenu.visible || windowMenu.visible || smallToolsMenu.visible))
                dutyOperationBar.openSystemMenu()
        }
    }

    AppleButton {
        id: windowMenuButton
        objectName: "windowMenuButton"
        property bool closesOpenMenu: false
        implicitWidth: Design.appTitleMenuButtonWidth
        implicitHeight: Design.appTitleMenuButtonHeight
        leftPadding: 8
        rightPadding: 8
        text: "視窗"
        tone: "menu"
        instantFeedback: true
        showFocusRing: true
        focusPolicy: Qt.TabFocus
        scale: 1
        onPressed: closesOpenMenu = windowMenu.visible
        onClicked: {
            if (closesOpenMenu) {
                closesOpenMenu = false
                windowMenu.close()
                return
            }
            dutyOperationBar.toggleWindowMenu()
        }
        onHoveredChanged: {
            if (hovered && (modeMenu.visible || systemMenu.visible || smallToolsMenu.visible))
                dutyOperationBar.openWindowMenu()
        }
    }

    AppleButton {
        id: accountButton
        objectName: "personalAccountButton"
        implicitWidth: Design.appTitleMenuButtonWidth
        implicitHeight: Design.appTitleMenuButtonHeight
        leftPadding: 8
        rightPadding: 8
        text: "帳號"
        tone: "menu"
        instantFeedback: true
        showFocusRing: true
        focusPolicy: Qt.TabFocus
        scale: 1
        enabled: dutyOperationBar.backend.sessionController.personalAccountAllowed
        onClicked: {
            dutyOperationBar.closeOpenMenus()
            dutyOperationBar.personalAccountRequested()
        }
    }

    AppleButton {
        id: smallToolsButton
        objectName: "smallToolsButton"
        property bool closesOpenMenu: false
        implicitWidth: implicitContentWidth + leftPadding + rightPadding
        implicitHeight: Design.appTitleMenuButtonHeight
        leftPadding: 8
        rightPadding: 8
        text: "小工具"
        tone: "menu"
        enabled: dutyOperationBar.backend.alarmController.canManage
        instantFeedback: true
        showFocusRing: true
        focusPolicy: Qt.TabFocus
        scale: 1
        onPressed: closesOpenMenu = smallToolsMenu.visible
        onClicked: {
            if (closesOpenMenu || smallToolsMenu.visible) {
                closesOpenMenu = false
                smallToolsMenu.close()
                return
            }
            dutyOperationBar.closeOpenMenus()
            smallToolsMenu.popup(smallToolsButton, 0, smallToolsButton.height + 2)
        }
    }

    Menu {
        id: smallToolsMenu
        objectName: "smallToolsMenu"
        parent: dutyOperationBar.hostWindow.contentItem
        modal: false
        closePolicy: Popup.CloseOnReleaseOutside | Popup.CloseOnEscape
        implicitWidth: 180
        padding: 6

        background: Rectangle {
            radius: Design.radiusMedium
            color: Design.panel
            border.width: Design.borderWidth
            border.color: Design.border
        }

        CommandMenuItem {
            objectName: "alarmSettingsMenuItem"
            text: "鬧鐘提醒"
            onTriggered: dutyOperationBar.alarmSettingsRequested()
        }
    }

    Menu {
        id: modeMenu
        objectName: "modeCommandMenu"
        parent: dutyOperationBar.hostWindow.contentItem
        modal: false
        closePolicy: Popup.CloseOnReleaseOutside | Popup.CloseOnEscape
        implicitWidth: 180
        padding: 6

        background: Rectangle {
            radius: Design.radiusMedium
            color: Design.panel
            border.width: Design.borderWidth
            border.color: Design.border
        }

        CommandMenuItem {
            objectName: "dutyModeTab"
            text: "值班模式"
            currentMode: dutyOperationBar.modeIndex === 0
            enabled: !currentMode
            onTriggered: dutyOperationBar.modeChangeRequested(0)
        }
        CommandMenuItem {
            objectName: "auditModeTab"
            text: "審核模式"
            currentMode: dutyOperationBar.modeIndex === 1
            enabled: !currentMode
            onTriggered: dutyOperationBar.modeChangeRequested(1)
        }
        CommandMenuItem {
            objectName: "rescueDeskModeTab"
            text: "登打模式"
            currentMode: dutyOperationBar.modeIndex === 2
            enabled: !currentMode
            onTriggered: dutyOperationBar.modeChangeRequested(2)
        }
    }

    Menu {
        id: systemMenu
        objectName: "systemCommandMenu"
        parent: dutyOperationBar.hostWindow.contentItem
        modal: false
        closePolicy: Popup.CloseOnReleaseOutside | Popup.CloseOnEscape
        implicitWidth: 180
        padding: 6

        background: Rectangle {
            radius: Design.radiusMedium
            color: Design.panel
            border.width: Design.borderWidth
            border.color: Design.border
        }

        CommandMenuItem {
            objectName: "updateHistoryMenuItem"
            text: "更新日誌"
            onTriggered: dutyOperationBar.updateHistoryRequested()
        }
        CommandMenuItem {
            objectName: "checkForUpdatesMenuItem"
            text: dutyOperationBar.backend.updateController.updateDeferred
                  ? "更新已延後"
                  : dutyOperationBar.backend.updateController.isChecking ? "檢查中…" : "檢查更新"
            enabled: !dutyOperationBar.backend.readOnlyAcceptance
                     && !dutyOperationBar.backend.updateController.isChecking
                     && !dutyOperationBar.backend.updateController.updateDeferred
            onTriggered: {
                if (!dutyOperationBar.backend.readOnlyAcceptance) {
                    dutyOperationBar.backend.updateController.check()
                }
            }
        }
        CommandMenuItem {
            objectName: "exportIssuePackageMenuItem"
            text: "匯出問題包"
            enabled: !dutyOperationBar.backend.readOnlyAcceptance
            onTriggered: {
                if (!dutyOperationBar.backend.readOnlyAcceptance) {
                    dutyOperationBar.backend.exportIssuePackage()
                }
            }
        }
    }

    Menu {
        id: windowMenu
        objectName: "windowCommandMenu"
        parent: dutyOperationBar.hostWindow.contentItem
        modal: false
        closePolicy: Popup.CloseOnReleaseOutside | Popup.CloseOnEscape
        implicitWidth: 180
        padding: 6

        background: Rectangle {
            radius: Design.radiusMedium
            color: Design.panel
            border.width: Design.borderWidth
            border.color: Design.border
        }

        CommandMenuItem {
            objectName: "hideToBackgroundMenuItem"
            text: "縮小到背景"
            onTriggered: dutyOperationBar.backend.trayController.hideWindow()
        }
        CommandMenuItem {
            objectName: "logoutMenuItem"
            text: dutyOperationBar.backend.updateController.logoutActionText
            visible: !dutyOperationBar.backend.offlineFixtureAcceptance
            enabled: !dutyOperationBar.backend.offlineFixtureAcceptance
            onTriggered: dutyOperationBar.backend.requestLogout()
        }
        MenuSeparator {}
        CommandMenuItem {
            objectName: "quitApplicationMenuItem"
            text: "結束程式"
            onTriggered: dutyOperationBar.backend.trayController.requestQuit()
        }
    }
}
