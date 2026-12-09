pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import "../components"
import "../styles"

Window {
    id: rescueVideoWindow
    required property var hostWindow
    required property var controller
    property var nativeTitleBarConfigurator: null
    objectName: "rescueVideoDialog"
    visible: false
    width: Design.rescueWindowWidth
    height: Design.rescueWindowHeight + Design.appTitleBarHeight
    minimumWidth: Design.rescueWindowMinimumWidth
    minimumHeight: Design.rescueWindowMinimumHeight + Design.appTitleBarHeight
    title: "SinpoSmart - 救護行車紀錄器"
    color: Design.transparent
    flags: Qt.Window | Qt.FramelessWindowHint
    modality: Qt.NonModal
    readonly property bool usesCustomTitleBar: true
    readonly property bool readOnlyAcceptance: Boolean(hostWindow.backend
                                                       && hostWindow.backend.readOnlyAcceptance)
    readonly property bool interactionsLocked: rescueVideoWindow.controller.isRunning
                                               || rescueVideoWindow.controller.isAwaitingConfirmation
    property var resultColumnWidths: ({
        source: Design.dataSourceWidth,
        time: Design.dataTimeWidth,
        case: Design.dataCaseWidth,
        status: 160,
        transfer: Design.dataTransferWidth,
        destination: Design.dataDestinationWidth,
        note: Design.dataNoteWidth
    })

    function resultColumnWidth(column) {
        return resultColumnWidths[column]
    }

    function resultColumnMinimumWidth(column) {
        return column === "source" ? 70
             : column === "time" ? 95
             : column === "case" ? 80
             : column === "status" ? 90
             : column === "transfer" ? 70
             : column === "destination" ? 120
             : 120
    }

    function resizeResultColumns(leftColumn, rightColumn, preferredLeftWidth) {
        const leftWidth = resultColumnWidth(leftColumn)
        const rightWidth = resultColumnWidth(rightColumn)
        const pairWidth = leftWidth + rightWidth
        const minimumLeft = resultColumnMinimumWidth(leftColumn)
        const minimumRight = resultColumnMinimumWidth(rightColumn)
        const nextLeft = Math.max(minimumLeft, Math.min(preferredLeftWidth, pairWidth - minimumRight))
        const widths = Object.assign({}, resultColumnWidths)
        widths[leftColumn] = Math.round(nextLeft)
        widths[rightColumn] = Math.round(pairWidth - nextLeft)
        resultColumnWidths = widths
    }

    component ResultColumnResizeHandle: MouseArea {
        required property string leftColumn
        required property string rightColumn
        property real pressHeaderX: 0
        property real initialLeftWidth: 0

        objectName: "rescueVideoResultResize_" + leftColumn
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        width: 12
        height: parent.height
        z: 1
        hoverEnabled: true
        preventStealing: true
        cursorShape: Qt.SizeHorCursor
        onPressed: function(mouse) {
            initialLeftWidth = rescueVideoWindow.resultColumnWidth(leftColumn)
            pressHeaderX = mapToItem(rescueVideoResultHeader, mouse.x, mouse.y).x
        }
        onPositionChanged: function(mouse) {
            if (!pressed)
                return
            const currentHeaderX = mapToItem(rescueVideoResultHeader, mouse.x, mouse.y).x
            rescueVideoWindow.resizeResultColumns(
                leftColumn,
                rightColumn,
                initialLeftWidth + currentHeaderX - pressHeaderX
            )
        }
        Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            anchors.horizontalCenter: parent.horizontalCenter
            width: 2
            height: parent.height - 8
            color: parent.containsMouse || parent.pressed ? Design.blue : Design.border
        }
    }

    function positionBesideHost() {
        if (!rescueVideoWindow.screen)
            return
        const screenInfo = rescueVideoWindow.screen
        const availableX = screenInfo.virtualX
        const availableY = screenInfo.virtualY
        const availableWidth = screenInfo.desktopAvailableWidth
        const availableHeight = screenInfo.desktopAvailableHeight
        const margin = 16
        const rightX = hostWindow.x + hostWindow.width + margin
        const rightEdge = availableX + availableWidth
        const bottomEdge = availableY + availableHeight
        const maximumWidth = Math.max(1, availableWidth - margin * 2)
        rescueVideoWindow.width = Math.min(Design.rescueWindowWidth, maximumWidth)
        const centeredX = availableX + Math.round((availableWidth - rescueVideoWindow.width) / 2)
        rescueVideoWindow.x = rightX + rescueVideoWindow.width <= rightEdge - margin
                ? rightX
                : Math.max(availableX + margin, Math.min(centeredX, rightEdge - rescueVideoWindow.width - margin))
        rescueVideoWindow.y = Math.max(
                    availableY + margin,
                    Math.min(hostWindow.y, bottomEdge - rescueVideoWindow.height - margin))
    }

    function open() {
        const needsPositioning = !visible
        show()
        if (needsPositioning)
            positionBesideHost()
        raise()
        requestActivate()
    }

    onVisibleChanged: {
        if (visible && nativeTitleBarConfigurator && !usesCustomTitleBar)
            nativeTitleBarConfigurator()
    }

    onClosing: function(closeEvent) {
        if (rescueVideoWindow.interactionsLocked) {
            closeEvent.accepted = false
            return
        }
        rescueVideoWindow.controller.resetForNextSession()
    }

    Connections {
        target: rescueVideoWindow.controller

        function onCopyConfirmationRequested() {
            rescueVideoCopyConfirmation.open()
        }

        function onDeleteConfirmationRequested() {
            rescueVideoDeleteConfirmation.open()
        }
    }

    FolderDialog {
        id: rescueVideoSourceDialog
        title: "選擇記憶卡或 DCIM 資料夾"
        onAccepted: {
            if (!rescueVideoWindow.readOnlyAcceptance) {
                rescueVideoWindow.controller.updateInputs(
                    rescueVideoWindow.controller.localPath(selectedFolder),
                    rescueVideoDateField.text,
                    rescueVideoVehicleCombo.currentText
                )
            }
        }
    }

    AppleCalendarButton {
        id: rescueVideoDateCalendar
        objectName: "rescueVideoDateCalendarButton"
        triggerOnly: true
        anchorItem: rescueVideoDateField
        popupParent: rescueVideoWindow.contentItem
        dateText: rescueVideoDateField.text
        dateFormat: "iso"
        enabled: !rescueVideoWindow.controller.isRunning
                 && !rescueVideoWindow.controller.isAwaitingConfirmation
                 && !rescueVideoWindow.readOnlyAcceptance
        onDateSelected: function(value) {
            if (rescueVideoWindow.readOnlyAcceptance || value === rescueVideoWindow.controller.targetDate)
                return
            rescueVideoWindow.controller.refreshVehicleOptions(
                rescueVideoWindow.controller.sourcePath,
                value
            )
        }
    }

    Rectangle {
        anchors.fill: parent
        radius: Design.radiusSheet
        color: Design.background
        border.width: Design.borderWidth
        border.color: Design.border
        z: -1
    }

    Rectangle {
        id: rescueVideoTitleBar
        objectName: "rescueVideoTitleBar"
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        height: Design.appTitleBarHeight
        color: Design.transparent
        z: 2

        Label {
            id: rescueVideoWindowTitleLabel
            objectName: "rescueVideoWindowTitleLabel"
            anchors.left: parent.left
            anchors.leftMargin: 12
            anchors.verticalCenter: parent.verticalCenter
            text: "SinpoSmart - 救護行車紀錄器"
            color: Design.infoText
            font.pixelSize: Design.controlSize
            font.bold: true
        }

        Item {
            anchors.right: parent.right
            anchors.rightMargin: 2
            anchors.verticalCenter: parent.verticalCenter
            width: Design.appWindowControlWidth * 3
            height: parent.height

            AppleButton {
                objectName: "rescueVideoTitleMinimizeButton"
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
                showFocusRing: false
                focusPolicy: Qt.NoFocus
                scale: 1
                enabled: true
                Accessible.name: "縮小救護行車紀錄器"
                onClicked: rescueVideoWindow.showMinimized()
            }

            AppleButton {
                objectName: "rescueVideoTitleMaximizeButton"
                x: Design.appWindowControlWidth
                width: Design.appWindowControlWidth
                height: parent.height
                implicitWidth: Design.appWindowControlWidth
                implicitHeight: Design.appTitleBarHeight
                leftPadding: 0
                rightPadding: 0
                text: ""
                iconKind: "maximize"
                iconToggled: rescueVideoWindow.visibility === Window.Maximized
                tone: "windowControl"
                font.pixelSize: Design.appWindowControlIconSize
                font.weight: Font.Normal
                instantFeedback: true
                showFocusRing: false
                focusPolicy: Qt.NoFocus
                scale: 1
                enabled: true
                Accessible.name: rescueVideoWindow.visibility === Window.Maximized ? "還原救護行車紀錄器" : "最大化救護行車紀錄器"
                onClicked: {
                    if (rescueVideoWindow.visibility === Window.Maximized)
                        rescueVideoWindow.showNormal()
                    else
                        rescueVideoWindow.showMaximized()
                }
            }

            AppleButton {
                objectName: "rescueVideoTitleCloseButton"
                x: Design.appWindowControlWidth * 2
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
                showFocusRing: false
                focusPolicy: Qt.NoFocus
                scale: 1
                enabled: !rescueVideoWindow.interactionsLocked
                Accessible.name: "關閉救護行車紀錄器"
                onClicked: rescueVideoWindow.close()
            }
        }

        DragHandler {
            target: null
            enabled: rescueVideoWindow.visibility !== Window.Maximized
                     && !rescueVideoWindow.interactionsLocked
            onActiveChanged: {
                if (active)
                    rescueVideoWindow.startSystemMove()
            }
        }
    }

    MouseArea {
        anchors.left: parent.left
        anchors.top: rescueVideoTitleBar.bottom
        anchors.bottom: parent.bottom
        width: Design.appResizeHandleWidth
        enabled: rescueVideoWindow.visibility !== Window.Maximized
                 && !rescueVideoWindow.interactionsLocked
        cursorShape: Qt.SizeHorCursor
        z: 3
        onPressed: rescueVideoWindow.startSystemResize(Qt.LeftEdge)
    }

    MouseArea {
        anchors.right: parent.right
        anchors.top: rescueVideoTitleBar.bottom
        anchors.bottom: parent.bottom
        width: Design.appResizeHandleWidth
        enabled: rescueVideoWindow.visibility !== Window.Maximized
                 && !rescueVideoWindow.interactionsLocked
        cursorShape: Qt.SizeHorCursor
        z: 3
        onPressed: rescueVideoWindow.startSystemResize(Qt.RightEdge)
    }

    MouseArea {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: Design.appResizeHandleWidth
        enabled: rescueVideoWindow.visibility !== Window.Maximized
                 && !rescueVideoWindow.interactionsLocked
        cursorShape: Qt.SizeVerCursor
        z: 3
        onPressed: rescueVideoWindow.startSystemResize(Qt.BottomEdge)
    }

    ColumnLayout {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: rescueVideoTitleBar.bottom
        anchors.bottom: parent.bottom
        spacing: 0

        Rectangle {
            Layout.fillWidth: true
            implicitHeight: Design.rescueHeaderHeight + 36
            color: Design.strongHeader

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 24
                anchors.rightMargin: 24
                ColumnLayout {
                    Layout.fillWidth: true
                    Layout.alignment: Qt.AlignVCenter
                    spacing: 0

                    StrongHeaderTitle {
                        objectName: "rescueVideoTitleLabel"
                        text: "救護行車紀錄器"
                    }
                    Label {
                        objectName: "rescueVideoFlowGuideText"
                        Layout.fillWidth: true
                        text: "讀取記憶卡 → 確認日期與車號 → 預覽 → 備份。作業時請勿拔卡。"
                        color: Design.strongHeaderStatus
                        font.pixelSize: Design.captionSize
                        wrapMode: Text.Wrap
                        maximumLineCount: 2
                        elide: Text.ElideRight
                    }
                }
                Label {
                    objectName: "rescueVideoStatusBadge"
                    text: "● " + rescueVideoWindow.controller.statusText
                    color: Design.strongHeaderStatus
                    font.pixelSize: Design.bodySize
                    font.bold: true
                }
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.leftMargin: 24
            Layout.rightMargin: 24
            Layout.topMargin: 16
            Layout.bottomMargin: 14
            spacing: 8

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                AppleButton {
                    objectName: "rescueVideoReadCardButton"
                    text: "讀取記憶卡"
                    tone: "neutralStrong"
                    enabled: !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: rescueVideoWindow.controller.loadDefaults()
                }
                AppleButton {
                    objectName: "rescueVideoChooseCardButton"
                    text: "選擇記憶卡"
                    tone: "neutralStrong"
                    enabled: !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: rescueVideoSourceDialog.open()
                }
                Label {
                    Layout.fillWidth: true
                    text: rescueVideoWindow.controller.sourcePath || "請插入一張記憶卡。"
                    color: Design.secondaryText
                    elide: Text.ElideMiddle
                }
                Label {
                    text: rescueVideoWindow.controller.sourceHint
                    color: Design.secondaryText
                }
                AppleButton {
                    objectName: "rescueVideoOpenSourceFolderButton"
                    text: "開啟記憶卡資料夾"
                    tone: "neutralStrong"
                    enabled: rescueVideoWindow.controller.sourcePath.length > 0
                             && !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: rescueVideoWindow.controller.openSourceFolder()
                }
                AppleButton {
                    objectName: "rescueVideoOpenDestinationFolderButton"
                    text: "開啟 NAS 資料夾"
                    tone: "neutralStrong"
                    enabled: rescueVideoWindow.controller.destinationPath.length > 0
                             && !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: rescueVideoWindow.controller.openDestinationFolder()
                }
            }

            ToolFormCard {
                Layout.fillWidth: true
                contentItem: RowLayout {
                    spacing: 8
                    FormFieldTitle { text: "日期" }
                    AppleTextField {
                        id: rescueVideoDateField
                        objectName: "rescueVideoDateField"
                        Layout.preferredWidth: Design.rescueDateWidth
                        text: rescueVideoWindow.controller.targetDate
                        enabled: !rescueVideoWindow.controller.isRunning
                                 && !rescueVideoWindow.controller.isAwaitingConfirmation
                                 && !rescueVideoWindow.readOnlyAcceptance
                        onEditingFinished: {
                            if (!rescueVideoWindow.readOnlyAcceptance && text !== rescueVideoWindow.controller.targetDate) {
                                rescueVideoWindow.controller.refreshVehicleOptions(
                                    rescueVideoWindow.controller.sourcePath,
                                    text
                                )
                            }
                        }
                        clickAction: function() {
                            rescueVideoDateCalendar.openForCurrentDate()
                        }
                    }
                    AppleButton {
                        objectName: "rescueVideoYesterdayButton"
                        text: "昨天"
                        tone: "neutralStrong"
                        enabled: !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                        onClicked: rescueVideoWindow.controller.refreshVehicleOptions(
                            rescueVideoWindow.controller.sourcePath, rescueVideoWindow.controller.yesterdayDate)
                    }
                    AppleButton {
                        objectName: "rescueVideoTodayButton"
                        text: "今天"
                        tone: "neutralStrong"
                        enabled: !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                        onClicked: rescueVideoWindow.controller.refreshVehicleOptions(
                            rescueVideoWindow.controller.sourcePath, rescueVideoWindow.controller.todayDate)
                    }
                    FormFieldTitle { text: "車號" }
                    AppleComboBox {
                        id: rescueVideoVehicleCombo
                        objectName: "rescueVideoVehicleCombo"
                        Layout.preferredWidth: Design.rescueVehicleWidth
                        model: rescueVideoWindow.controller.vehicleOptions
                        currentIndex: model.indexOf(rescueVideoWindow.controller.selectedVehicle)
                        displayText: currentIndex < 0 ? "選車號" : currentText
                        enabled: model.length > 0
                                 && !rescueVideoWindow.controller.isRunning
                                 && !rescueVideoWindow.controller.isAwaitingConfirmation
                                 && !rescueVideoWindow.readOnlyAcceptance
                        onActivated: {
                            if (!rescueVideoWindow.readOnlyAcceptance) {
                                rescueVideoWindow.controller.updateInputs(
                                    rescueVideoWindow.controller.sourcePath,
                                    rescueVideoDateField.text,
                                    currentText
                                )
                            }
                        }
                    }
                    AppleButton {
                        objectName: "rescueVideoCheckButton"
                        text: "預覽"
                        tone: "neutralStrong"
                        enabled: rescueVideoWindow.controller.canPreview
                                 && !rescueVideoWindow.controller.isRunning
                                 && !rescueVideoWindow.controller.isAwaitingConfirmation
                                 && !rescueVideoWindow.readOnlyAcceptance
                        onClicked: {
                            if (!rescueVideoWindow.readOnlyAcceptance) {
                                rescueVideoWindow.controller.checkAndPreview(
                                    rescueVideoWindow.controller.sourcePath,
                                    rescueVideoDateField.text,
                                    rescueVideoVehicleCombo.currentText
                                )
                            }
                        }
                    }
                    Label {
                        objectName: "rescueVideoSummaryText"
                        Layout.fillWidth: true
                        text: rescueVideoWindow.controller.summaryText
                        color: Design.secondaryText
                        wrapMode: Text.Wrap
                        maximumLineCount: 2
                        elide: Text.ElideRight
                    }
                }
            }

            RowLayout {
                Layout.fillWidth: true
                visible: rescueVideoWindow.controller.availableDates.length > 0
                Label { text: "卡內日期"; color: Design.secondaryText }
                Repeater {
                    model: rescueVideoWindow.controller.availableDates.slice(0, 3)
                    AppleButton {
                        required property string modelData
                        text: modelData.slice(5)
                        tone: "neutralStrong"
                        enabled: !rescueVideoWindow.interactionsLocked && !rescueVideoWindow.readOnlyAcceptance
                        onClicked: rescueVideoWindow.controller.refreshVehicleOptions(
                            rescueVideoWindow.controller.sourcePath, modelData)
                    }
                }
                Item { Layout.fillWidth: true }
            }

            ToolFormCard {
                objectName: "rescueVideoErrorCard"
                visible: rescueVideoWindow.controller.errorText.length > 0
                Layout.fillWidth: true
                contentItem: ColumnLayout {
                    spacing: 8
                    RowLayout {
                        Layout.fillWidth: true
                        Label {
                            text: "需要處理"
                            color: Design.dangerStrong
                            font.pixelSize: Design.bodySize
                            font.bold: true
                        }
                        Item {
                            Layout.fillWidth: true
                        }
                    }
                    ToolStatusBar {
                        objectName: "rescueVideoErrorText"
                        errorState: true
                        text: rescueVideoWindow.controller.errorText
                        onDetailsRequested: function(message) {
                            rescueVideoWindow.hostWindow.showErrorDetails("救護行車紀錄器錯誤", message)
                        }
                    }
                }
            }

            ToolFormCard {
                Layout.fillWidth: true
                contentItem: ColumnLayout {
                    spacing: 8

                    DataSectionTitle {
                        text: "檢查結果"
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8

                        Repeater {
                            model: rescueVideoWindow.controller.checkCards

                            delegate: Frame {
                                id: rescueVideoCheckCard
                                required property var modelData
                                objectName: "rescueVideoCheckCard_" + rescueVideoCheckCard.modelData.key
                                Layout.fillWidth: true
                                Layout.preferredWidth: 1
                                Layout.minimumWidth: 0
                                implicitHeight: 138
                                padding: 10

                                background: Rectangle {
                                    radius: Design.radiusMedium
                                    color: Design.panel
                                    border.width: Design.borderWidth
                                    border.color: rescueVideoCheckCard.modelData.level === "ok"
                                                  ? Design.successBorder
                                                  : rescueVideoCheckCard.modelData.level === "pending"
                                                    ? (rescueVideoCheckCard.modelData.nextStep
                                                       ? Design.warningBorder
                                                       : Design.border)
                                                    : Design.dangerBorder
                                }

                                contentItem: ColumnLayout {
                                    spacing: 6

                                    RowLayout {
                                        Layout.fillWidth: true
                                        spacing: 6

                                        Rectangle {
                                            Layout.preferredWidth: 3
                                            Layout.preferredHeight: 18
                                            radius: Design.rescueCheckMarkerRadius
                                            color: rescueVideoCheckCard.modelData.level === "ok"
                                                   ? Design.successAction
                                                   : rescueVideoCheckCard.modelData.level === "pending"
                                                     ? (rescueVideoCheckCard.modelData.nextStep
                                                        ? Design.warningStrong
                                                        : Design.border)
                                                   : Design.dangerFill
                                        }

                                        Label {
                                            Layout.fillWidth: true
                                            text: rescueVideoCheckCard.modelData.title
                                            color: Design.text
                                            font.pixelSize: Design.bodySize
                                            font.bold: true
                                            elide: Text.ElideRight
                                        }
                                    }

                                    Label {
                                        text: rescueVideoCheckCard.modelData.level === "ok" ? "可用"
                                              : rescueVideoCheckCard.modelData.level === "pending" ? (rescueVideoCheckCard.modelData.stateText || "待重新檢查")
                                              : "待處理"
                                        color: rescueVideoCheckCard.modelData.level === "ok"
                                               ? Design.successText
                                               : rescueVideoCheckCard.modelData.level === "pending"
                                                 ? Design.warningText
                                                : Design.warningText
                                        font.pixelSize: Design.captionSize
                                        font.bold: true
                                    }

                                    Label {
                                        Layout.fillWidth: true
                                        Layout.fillHeight: true
                                        text: rescueVideoCheckCard.modelData.detail
                                        color: Design.secondaryText
                                        font.pixelSize: Design.captionSize
                                        wrapMode: Text.Wrap
                                        maximumLineCount: 3
                                        elide: Text.ElideRight
                                        verticalAlignment: Text.AlignTop
                                    }

                                }
                            }
                        }
                    }
                }
            }

            ToolFormCard {
                Layout.fillWidth: true
                Layout.fillHeight: true
                contentItem: ColumnLayout {
                    spacing: 0
                    DataSectionTitle {
                        objectName: "rescueVideoResultTitle"
                        text: "分類結果"
                        Layout.bottomMargin: 6
                    }
                    Rectangle {
                        Layout.fillWidth: true
                        implicitHeight: Design.toolSmallButtonHeight
                        color: Design.softAction
                        RowLayout {
                            id: rescueVideoResultHeader
                            anchors.fill: parent
                            anchors.leftMargin: 8
                            anchors.rightMargin: 8
                            spacing: 8
                            DataTableCell {
                                column: "source"; heading: true; text: "來源檔案"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("source")
                                ResultColumnResizeHandle { leftColumn: "source"; rightColumn: "time" }
                            }
                            DataTableCell {
                                column: "time"; heading: true; text: "矯正影片時間"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("time")
                                ResultColumnResizeHandle { leftColumn: "time"; rightColumn: "case" }
                            }
                            DataTableCell {
                                column: "case"; heading: true; text: "案件資料夾"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("case")
                                ResultColumnResizeHandle { leftColumn: "case"; rightColumn: "status" }
                            }
                            DataTableCell {
                                column: "status"; heading: true; text: "狀態"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("status")
                                ResultColumnResizeHandle { leftColumn: "status"; rightColumn: "transfer" }
                            }
                            DataTableCell {
                                column: "transfer"; heading: true; text: "傳輸進度"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("transfer")
                                ResultColumnResizeHandle { leftColumn: "transfer"; rightColumn: "destination" }
                            }
                            DataTableCell {
                                column: "destination"; heading: true; text: "目的地"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("destination")
                                ResultColumnResizeHandle { leftColumn: "destination"; rightColumn: "note" }
                            }
                            DataTableCell {
                                column: "note"; heading: true; text: "備註"
                                columnWidthOverride: rescueVideoWindow.resultColumnWidth("note")
                            }
                        }
                    }
                    Item {
                        Layout.fillWidth: true
                        Layout.fillHeight: true

                        ListView {
                            id: rescueVideoResultList
                            objectName: "rescueVideoResultList"
                            anchors.fill: parent
                            clip: true
                            model: rescueVideoWindow.controller.resultModel

                        delegate: Rectangle {
                            id: rescueVideoResultRow
                            required property string sourceText
                            required property string timeText
                            required property string caseText
                            required property string statusText
                            required property string destinationText
                            required property string noteText
                            required property string tone
                            required property int transferPercent
                            required property string transferText
                            width: rescueVideoResultList.width
                            height: Design.rescueResultRowHeight
                            color: Design.panel
                            border.width: Design.borderWidth
                            border.color: Design.divider
                            RowLayout {
                                anchors.fill: parent
                                anchors.leftMargin: 8
                                anchors.rightMargin: 8
                                spacing: 8
                                DataTableCell {
                                    column: "source"; text: rescueVideoResultRow.sourceText
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("source")
                                }
                                DataTableCell {
                                    column: "time"; text: rescueVideoResultRow.timeText
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("time")
                                }
                                DataTableCell {
                                    column: "case"; text: rescueVideoResultRow.caseText
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("case")
                                }
                                DataTableCell {
                                    column: "status"
                                    text: rescueVideoResultRow.statusText
                                    tone: rescueVideoResultRow.tone
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("status")
                                }
                                Item {
                                    Layout.preferredWidth: rescueVideoWindow.resultColumnWidth("transfer")
                                    Layout.preferredHeight: 22

                                    Rectangle {
                                        anchors.fill: parent
                                        radius: height / 2
                                        color: Design.softAction
                                        border.width: Design.borderWidth
                                        border.color: Design.divider
                                    }
                                    Rectangle {
                                        width: parent.width * rescueVideoResultRow.transferPercent / 100
                                        height: parent.height
                                        radius: height / 2
                                        color: rescueVideoResultRow.transferText === "傳輸失敗"
                                               ? Design.dangerFill
                                               : rescueVideoResultRow.transferPercent === 100
                                                 ? Design.successAction
                                                 : Design.blue
                                    }
                                    Label {
                                        anchors.fill: parent
                                        horizontalAlignment: Text.AlignHCenter
                                        verticalAlignment: Text.AlignVCenter
                                        text: rescueVideoResultRow.transferPercent + "%"
                                        color: Design.text
                                        font.pixelSize: Design.captionSize
                                        font.bold: true
                                        elide: Text.ElideRight
                                    }
                                }
                                DataTableCell {
                                    column: "destination"
                                    text: rescueVideoResultRow.destinationText
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("destination")
                                }
                                DataTableCell {
                                    column: "note"
                                    text: rescueVideoResultRow.noteText
                                    columnWidthOverride: rescueVideoWindow.resultColumnWidth("note")
                                }
                            }
                            }
                        }
                        Label {
                            objectName: "rescueVideoResultEmptyText"
                            anchors.centerIn: parent
                            width: Math.min(parent.width - 48, 520)
                            text: rescueVideoWindow.controller.hasPreview
                                  ? "沒有可備份的影片，請確認日期與案件。"
                                  : "請先選車號並預覽。"
                            color: Design.secondaryText
                            horizontalAlignment: Text.AlignHCenter
                            wrapMode: Text.Wrap
                            visible: rescueVideoResultList.count === 0 && !rescueVideoWindow.controller.isRunning
                        }
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                AppleButton {
                    objectName: "rescueVideoCopyOnlyButton"
                    text: "備份"
                    tone: "primary"
                    emphasizedBorder: true
                    enabled: rescueVideoWindow.controller.isReady
                             && rescueVideoWindow.controller.hasPreview
                             && !rescueVideoWindow.controller.isRunning
                             && !rescueVideoWindow.controller.isAwaitingConfirmation
                             && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: {
                        if (!rescueVideoWindow.readOnlyAcceptance) {
                            rescueVideoWindow.controller.prepareCopy(
                                rescueVideoWindow.controller.sourcePath,
                                rescueVideoWindow.controller.destinationPath,
                                rescueVideoDateField.text,
                                rescueVideoVehicleCombo.currentText,
                                rescueVideoWindow.controller.offsetText,
                                false
                            )
                        }
                    }
                }
                AppleButton {
                    objectName: "rescueVideoCopyStartButton"
                    text: "備份後清理記憶卡"
                    tone: "dangerFilled"
                    emphasizedBorder: true
                    enabled: rescueVideoWindow.controller.isReady
                             && rescueVideoWindow.controller.hasPreview
                             && !rescueVideoWindow.controller.isRunning
                             && !rescueVideoWindow.controller.isAwaitingConfirmation
                             && !rescueVideoWindow.readOnlyAcceptance
                    onClicked: {
                        if (!rescueVideoWindow.readOnlyAcceptance) {
                            rescueVideoWindow.controller.prepareDelete(
                                rescueVideoWindow.controller.sourcePath,
                                rescueVideoWindow.controller.destinationPath,
                                rescueVideoDateField.text,
                                rescueVideoVehicleCombo.currentText,
                                rescueVideoWindow.controller.offsetText,
                                false
                            )
                        }
                    }
                }
                BusyIndicator {
                    running: rescueVideoWindow.controller.isRunning
                    visible: running
                }
                Item { Layout.fillWidth: true }
                AppleButton {
                    objectName: "rescueVideoCloseButton"
                    text: "關閉"
                    tone: "neutralStrong"
                    enabled: !rescueVideoWindow.interactionsLocked
                    onClicked: rescueVideoWindow.close()
                }
            }
        }
    }

    AppleDialog {
        id: rescueVideoCopyConfirmation
        objectName: "rescueVideoCopyConfirmation"
        anchors.centerIn: parent
        width: Math.min(rescueVideoWindow.width - 72, 500)
        modal: true
        title: "確認備份"
        standardButtons: Dialog.Yes | Dialog.No
        acceptText: "開始備份"
        rejectText: "取消"
        acceptTone: "primary"
        onAccepted: {
            if (!rescueVideoWindow.readOnlyAcceptance) {
                rescueVideoWindow.controller.confirmCopy()
            }
        }
        onRejected: rescueVideoWindow.controller.cancelCopy()

        Label {
            width: parent.width
            text: rescueVideoWindow.controller.confirmationSummary
            color: Design.text
            wrapMode: Text.Wrap
        }
    }

    AppleDialog {
        id: rescueVideoDeleteConfirmation
        objectName: "rescueVideoDeleteConfirmation"
        anchors.centerIn: parent
        width: Math.min(rescueVideoWindow.width - 72, 500)
        modal: true
        title: "確認備份後清理"
        standardButtons: Dialog.Yes | Dialog.No
        acceptText: "備份並清理"
        rejectText: "取消"
        acceptTone: "dangerFilled"
        onAccepted: {
            if (!rescueVideoWindow.readOnlyAcceptance) {
                rescueVideoWindow.controller.confirmDelete()
            }
        }
        onRejected: rescueVideoWindow.controller.cancelDelete()

        Label {
            width: parent.width
            text: rescueVideoWindow.controller.confirmationSummary
            color: Design.text
            wrapMode: Text.Wrap
        }
    }
}
