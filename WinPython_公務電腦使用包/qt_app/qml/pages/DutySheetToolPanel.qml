pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"
import "../styles"

ToolSidePanel {
    id: dutySheetDialog
    required property var controller
    property alias workbookPath: dutyWorkbookField.text
    readonly property bool wideLayout: width >= 600
    readonly property bool compactLayout: height < 790
    readonly property int cardPadding: compactLayout ? 6 : 12
    readonly property int fieldSpacing: compactLayout ? 4 : 8
    topPadding: compactLayout ? 8 : 14
    bottomPadding: topPadding
    property string personnelDeductionEditingId: ""
    signal browseWorkbookRequested
    objectName: "dutySheetDialog"
    canClose: !dutySheetDialog.controller.isRunning

    function resetPersonnelDeductionForm() {
        personnelDeductionEditingId = "";
        dutyPersonnelDeductionPeopleField.text = "";
        dutyPersonnelDeductionStartDateField.text = dutyDateField.text;
        dutyPersonnelDeductionEndDateField.text = dutyDateField.text;
        dutyPersonnelDeductionReasonField.text = "";
    }

    function editPersonnelDeduction(record) {
        if (!controller.canEditPersonnelDeductions)
            return;
        personnelDeductionEditingId = record.id;
        dutyPersonnelDeductionPeopleField.text = record.people.join("、");
        dutyPersonnelDeductionStartDateField.text = record.start_date;
        dutyPersonnelDeductionEndDateField.text = record.end_date;
        dutyPersonnelDeductionReasonField.text = record.reason;
        dutyPersonnelDeductionDialog.errorText = "";
        dutyPersonnelDeductionDialog.open();
    }

    QtObject {
        id: window
        readonly property var backend: dutySheetDialog.controller
        readonly property color ink: dutySheetDialog.hostWindow.ink
        readonly property color muted: dutySheetDialog.hostWindow.muted
        readonly property real width: dutySheetDialog.hostWindow.width

        function shiftSlashDate(value, days) {
            return dutySheetDialog.hostWindow.shiftSlashDate(value, days);
        }
    }

    AppleDialog {
        id: brigadeFormHistoryDialog
        objectName: "brigadeFormHistoryDialog"
        parent: dutySheetDialog.hostWindow.contentItem
        anchors.centerIn: parent
        width: Math.min(window.width - 72, 520)
        title: "表單紀錄"
        standardButtons: Dialog.Close

        contentItem: ScrollView {
            id: brigadeFormHistoryScroll
            implicitHeight: Math.min(brigadeFormHistoryContent.implicitHeight,
                                     dutySheetDialog.hostWindow.height - 180)
            contentWidth: availableWidth
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                id: brigadeFormHistoryContent
                width: brigadeFormHistoryScroll.availableWidth
                spacing: 8

                Label {
                    objectName: "brigadeFormStatusText"
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: dutySheetDialog.controller.brigadeFormStatus
                    textFormat: Text.PlainText
                    color: window.ink
                    wrapMode: Text.Wrap
                }
                Label {
                    objectName: "brigadeFormDetailsText"
                    Layout.fillWidth: true
                    visible: text.length > 0
                    text: dutySheetDialog.controller.brigadeFormDetails
                    textFormat: Text.PlainText
                    color: window.muted
                    wrapMode: Text.WrapAnywhere
                }
                Repeater {
                    objectName: "brigadeFormHistoryRepeater"
                    model: dutySheetDialog.controller.brigadeFormHistory
                    ColumnLayout {
                        id: brigadeHistoryRow
                        required property var modelData
                        required property int index
                        objectName: "brigadeFormHistoryRow_" + index
                        Layout.fillWidth: true
                        spacing: 4
                        Rectangle {
                            Layout.fillWidth: true
                            implicitHeight: Design.borderWidth
                            color: Design.divider
                        }
                        Label {
                            Layout.fillWidth: true
                            text: brigadeHistoryRow.modelData.target_date + " · " + brigadeHistoryRow.modelData.status_text
                            textFormat: Text.PlainText
                            color: window.ink
                            wrapMode: Text.Wrap
                        }
                        Label {
                            Layout.fillWidth: true
                            text: brigadeHistoryRow.modelData.recorded_at.replace("T", " ").slice(0, 16)
                            textFormat: Text.PlainText
                            color: window.muted
                            wrapMode: Text.Wrap
                        }
                    }
                }
            }
        }
    }

    AppleDialog {
        id: dutyVehicleAddDialog
        parent: dutySheetDialog.hostWindow.contentItem
        objectName: "dutyVehicleAddDialog"
        anchors.centerIn: parent
        width: Math.min(window.width - 72, 440)
        modal: true
        title: "新增車輛"
        standardButtons: Dialog.Yes | Dialog.No
        acceptText: "新增車輛"
        onOpened: {
            dutyVehicleCodeField.text = "";
            dutyVehiclePlateField.text = "";
            dutyVehicleAddFunction.currentIndex = 0;
        }
        onAccepted: {
            if (!dutySheetDialog.hostWindow.backend.readOnlyAcceptance) {
                dutySheetDialog.controller.addVehicleOption(dutyVehicleAddType.currentIndex === 0 ? (dutyVehicleAddFunction.currentIndex === 0 ? "attack" : "stop") : "amb", dutyVehicleCodeField.text, dutyVehiclePlateField.text)
            }
        }

        contentItem: ColumnLayout {
            spacing: 10

            Label {
                text: "車輛類型"
                color: window.muted
            }
            AppleComboBox {
                id: dutyVehicleAddType
                objectName: "dutyVehicleAddType"
                compact: true
                Layout.fillWidth: true
                model: ["消防車", "救護車"]
                currentIndex: 1
            }
            Label {
                visible: dutyVehicleAddType.currentIndex === 0
                text: "車輛功能"
                color: window.muted
            }
            AppleComboBox {
                id: dutyVehicleAddFunction
                objectName: "dutyVehicleAddFunction"
                visible: dutyVehicleAddType.currentIndex === 0
                compact: true
                Layout.fillWidth: true
                model: ["攻擊車", "中繼車"]
            }
            Label {
                text: "車輛代號"
                color: window.muted
            }
            AppleTextField {
                id: dutyVehicleCodeField
                compact: true
                Layout.fillWidth: true
                placeholderText: "例如：新坡93"
            }
            Label {
                text: "車牌號碼"
                color: window.muted
            }
            AppleTextField {
                id: dutyVehiclePlateField
                compact: true
                Layout.fillWidth: true
                placeholderText: "例如：BSL-9230"
            }
        }
    }

    AppleDialog {
        id: dutyVehicleRemoveDialog
        parent: dutySheetDialog.hostWindow.contentItem
        objectName: "dutyVehicleRemoveDialog"
        anchors.centerIn: parent
        width: Math.min(window.width - 72, 440)
        modal: true
        title: "移除車輛"
        standardButtons: Dialog.Yes | Dialog.No
        acceptText: "移除車輛"
        acceptTone: "dangerFilled"
        onAccepted: {
            if (!dutySheetDialog.hostWindow.backend.readOnlyAcceptance) {
                dutySheetDialog.controller.removeVehicleOption(dutyVehicleRemoveType.currentIndex === 0 ? (dutyVehicleRemoveFunction.currentIndex === 0 ? "attack" : "stop") : "amb", dutyVehicleRemoveValue.currentText)
            }
        }

        contentItem: ColumnLayout {
            spacing: 10

            Label {
                text: "車輛類型"
                color: window.muted
            }
            AppleComboBox {
                id: dutyVehicleRemoveType
                objectName: "dutyVehicleRemoveType"
                compact: true
                Layout.fillWidth: true
                model: ["消防車", "救護車"]
                currentIndex: 1
            }
            Label {
                visible: dutyVehicleRemoveType.currentIndex === 0
                text: "車輛功能"
                color: window.muted
            }
            AppleComboBox {
                id: dutyVehicleRemoveFunction
                objectName: "dutyVehicleRemoveFunction"
                visible: dutyVehicleRemoveType.currentIndex === 0
                compact: true
                Layout.fillWidth: true
                model: ["攻擊車", "中繼車"]
            }
            Label {
                text: "車輛代號／車牌號碼"
                color: window.muted
            }
            AppleComboBox {
                id: dutyVehicleRemoveValue
                objectName: "dutyVehicleRemoveValue"
                compact: true
                Layout.fillWidth: true
                model: dutyVehicleRemoveType.currentIndex === 0 ? (dutyVehicleRemoveFunction.currentIndex === 0 ? dutySheetDialog.controller.attackOptions : dutySheetDialog.controller.stopOptions) : dutySheetDialog.controller.ambOptions
            }
        }
    }

    AppleCalendarButton {
        id: dutyDateCalendar
        objectName: "dutyDateCalendarButton"
        triggerOnly: true
        anchorItem: dutyDateField
        popupParent: dutySheetDialog.hostWindow.contentItem
        dateText: dutyDateField.text
        dateFormat: "slash"
        enabled: !dutySheetDialog.controller.isRunning
        onDateSelected: function (value) {
            dutyDateField.text = value;
        }
    }

    AppleDialog {
        id: dutyPersonnelDeductionDialog
        objectName: "dutyPersonnelDeductionDialog"
        parent: dutySheetDialog.hostWindow.contentItem
        anchors.centerIn: parent
        width: Math.min(window.width - 72, 440)
        modal: true
        closePolicy: Popup.CloseOnEscape
        title: dutySheetDialog.personnelDeductionEditingId ? "編輯扣除人力" : "新增扣除人力"
        property string errorText: ""
        onOpened: {
            if (!dutySheetDialog.controller.canEditPersonnelDeductions) {
                close();
                return;
            }
            dutyPersonnelDeductionPeopleField.forceActiveFocus();
        }
        onClosed: {
            personnelDeductionStartCalendar.closeCalendar();
            personnelDeductionEndCalendar.closeCalendar();
            dutySheetDialog.resetPersonnelDeductionForm();
            errorText = "";
        }

        contentItem: ColumnLayout {
            spacing: 10

            GridLayout {
                Layout.fillWidth: true
                columns: 2
                rowSpacing: 8
                columnSpacing: 10

                ToolFieldLabel {
                    text: "人員"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionPeopleField
                    objectName: "dutyPersonnelDeductionPeopleField"
                    compact: true
                    Layout.fillWidth: true
                    placeholderText: "20、22"
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                }
                ToolFieldLabel {
                    text: "開始日期"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionStartDateField
                    objectName: "dutyPersonnelDeductionStartDateField"
                    compact: true
                    Layout.fillWidth: true
                    text: dutyDateField.text
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    clickAction: function () {
                        personnelDeductionStartCalendar.openForCurrentDate();
                    }
                }
                ToolFieldLabel {
                    text: "結束日期"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionEndDateField
                    objectName: "dutyPersonnelDeductionEndDateField"
                    compact: true
                    Layout.fillWidth: true
                    text: dutyDateField.text
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    clickAction: function () {
                        personnelDeductionEndCalendar.openForCurrentDate();
                    }
                }
                ToolFieldLabel {
                    text: "原因"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionReasonField
                    objectName: "dutyPersonnelDeductionReasonField"
                    compact: true
                    Layout.fillWidth: true
                    placeholderText: "例如：TP訓"
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                }
            }
            Label {
                objectName: "dutyPersonnelDeductionErrorText"
                Layout.fillWidth: true
                visible: dutyPersonnelDeductionDialog.errorText.length > 0
                text: dutyPersonnelDeductionDialog.errorText
                textFormat: Text.PlainText
                color: Design.dangerStrong
                font.pixelSize: Design.bodySize
                wrapMode: Text.WrapAnywhere
            }
        }
        footer: Item {
            implicitHeight: 52

            Rectangle {
                anchors.top: parent.top
                anchors.left: parent.left
                anchors.right: parent.right
                height: Design.borderWidth
                color: Design.divider
            }
            RowLayout {
                anchors.right: parent.right
                anchors.rightMargin: 12
                anchors.verticalCenter: parent.verticalCenter
                spacing: 8

                AppleButton {
                    objectName: "dutyPersonnelDeductionCancelButton"
                    implicitHeight: Design.toolSmallButtonHeight
                    text: "取消"
                    onClicked: dutyPersonnelDeductionDialog.close()
                }
                ToolAddButton {
                    objectName: "dutyPersonnelDeductionSaveButton"
                    text: dutySheetDialog.personnelDeductionEditingId ? "儲存" : "新增"
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    onClicked: {
                        if (!dutySheetDialog.controller.canEditPersonnelDeductions)
                            return;
                        if (dutySheetDialog.controller.savePersonnelDeduction(
                                dutyPersonnelDeductionPeopleField.text,
                                dutyPersonnelDeductionStartDateField.text,
                                dutyPersonnelDeductionEndDateField.text,
                                dutyPersonnelDeductionReasonField.text,
                                dutySheetDialog.personnelDeductionEditingId)) {
                            dutyPersonnelDeductionDialog.close();
                        } else {
                            dutyPersonnelDeductionDialog.errorText = dutySheetDialog.controller.statusText;
                        }
                    }
                }
            }
        }
    }

    AppleCalendarButton {
        id: personnelDeductionStartCalendar
        objectName: "dutyPersonnelDeductionStartCalendarButton"
        triggerOnly: true
        anchorItem: dutyPersonnelDeductionStartDateField
        popupParent: dutyPersonnelDeductionDialog.contentItem
        dateText: dutyPersonnelDeductionStartDateField.text
        dateFormat: "slash"
        enabled: dutySheetDialog.controller.canEditPersonnelDeductions
        onDateSelected: function (value) {
            dutyPersonnelDeductionStartDateField.text = value;
        }
    }

    AppleCalendarButton {
        id: personnelDeductionEndCalendar
        objectName: "dutyPersonnelDeductionEndCalendarButton"
        triggerOnly: true
        anchorItem: dutyPersonnelDeductionEndDateField
        popupParent: dutyPersonnelDeductionDialog.contentItem
        dateText: dutyPersonnelDeductionEndDateField.text
        dateFormat: "slash"
        enabled: dutySheetDialog.controller.canEditPersonnelDeductions
        onDateSelected: function (value) {
            dutyPersonnelDeductionEndDateField.text = value;
        }
    }

    contentItem: ToolPanelContent {
        spacing: dutySheetDialog.compactLayout ? 6 : 10

        ToolPanelHeader {
            text: "勤務表登打"
            canClose: dutySheetDialog.canClose
            closeAction: function () {
                dutySheetDialog.close();
            }
        }
        ToolUsageHistory {
            backend: dutySheetDialog.hostWindow.backend
            toolId: "duty_sheet"
        }
        ScrollView {
            id: dutySheetSettingsScroll
            objectName: "dutySheetSettingsScroll"
            Layout.fillWidth: true
            Layout.fillHeight: true
            clip: true
            contentWidth: availableWidth
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            ColumnLayout {
                width: dutySheetSettingsScroll.availableWidth
                spacing: dutySheetDialog.compactLayout ? 6 : 10

                ToolFormCard {
                    verticalPadding: dutySheetDialog.cardPadding
                    contentItem: ColumnLayout {
                        spacing: dutySheetDialog.fieldSpacing

                        RowLayout {
                            ToolSectionTitle {
                                text: "來源檔案及日期設定"
                            }
                            AppleCheckBox {
                                id: dutyNotificationCheck
                                objectName: "dutyNotificationCheck"
                                text: "發送截圖"
                                checked: dutySheetDialog.controller.notificationEnabled
                                enabled: !dutySheetDialog.controller.isRunning
                                onToggled: dutySheetDialog.controller.setNotificationEnabled(checked)
                            }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: dutySheetDialog.wideLayout ? 6 : 3
                            rowSpacing: dutySheetDialog.fieldSpacing
                            columnSpacing: 8

                            ToolFieldLabel {
                                Layout.preferredWidth: 38
                                text: "Excel"
                            }
                            AppleTextField {
                                id: dutyWorkbookField
                                objectName: "dutyWorkbookField"
                                compact: true
                                Layout.fillWidth: true
                                text: dutySheetDialog.controller.workbookPath
                                enabled: !dutySheetDialog.controller.isRunning
                            }
                            ToolBrowseButton {
                                objectName: "dutyWorkbookBrowseButton"
                                enabled: !dutySheetDialog.controller.isRunning
                                         && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                onClicked: dutySheetDialog.browseWorkbookRequested()
                            }

                            ToolFieldLabel {
                                Layout.preferredWidth: 34
                                text: "日期"
                            }
                            RowLayout {
                                Layout.fillWidth: !dutySheetDialog.wideLayout
                                Layout.columnSpan: 2
                                spacing: 4

                                ToolDateStepButton {
                                    objectName: "dutyPreviousDateButton"
                                    text: "<"
                                    enabled: !dutySheetDialog.controller.isRunning
                                             && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                    onClicked: dutyDateField.text = window.shiftSlashDate(dutyDateField.text, -1)
                                }
                                AppleTextField {
                                    id: dutyDateField
                                    objectName: "dutyDateField"
                                    compact: true
                                    Layout.preferredWidth: Design.toolDateFieldWidth
                                    horizontalAlignment: Text.AlignHCenter
                                    text: dutySheetDialog.controller.targetDate
                                    onTextChanged: {
                                        if (!dutySheetDialog.personnelDeductionEditingId) {
                                            dutyPersonnelDeductionStartDateField.text = text;
                                            dutyPersonnelDeductionEndDateField.text = text;
                                        }
                                    }
                                    enabled: !dutySheetDialog.controller.isRunning
                                             && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                    clickAction: function () {
                                        dutyDateCalendar.openForCurrentDate();
                                    }
                                }
                                ToolDateStepButton {
                                    objectName: "dutyNextDateButton"
                                    text: ">"
                                    enabled: !dutySheetDialog.controller.isRunning
                                             && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                    onClicked: dutyDateField.text = window.shiftSlashDate(dutyDateField.text, 1)
                                }
                            }
                        }
                    }
                }

                ToolFormCard {
                    verticalPadding: dutySheetDialog.cardPadding
                    contentItem: ColumnLayout {
                        spacing: dutySheetDialog.fieldSpacing

                        RowLayout {
                            id: dutyVehicleButtons
                            Layout.fillWidth: true
                            spacing: 8

                            ToolSectionTitle {
                                text: "主力車設定"
                            }
                            ToolAddButton {
                                objectName: "dutyVehicleAddButton"
                                text: "新增車輛"
                                enabled: !dutySheetDialog.controller.isRunning
                                         && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                onClicked: dutyVehicleAddDialog.open()
                            }
                            ToolRemoveButton {
                                objectName: "dutyVehicleRemoveButton"
                                text: "移除車輛"
                                enabled: !dutySheetDialog.controller.isRunning
                                         && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                                onClicked: dutyVehicleRemoveDialog.open()
                            }
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: dutySheetDialog.wideLayout ? 4 : 2
                            rowSpacing: dutySheetDialog.fieldSpacing
                            columnSpacing: 10

                            ToolFieldLabel {
                                Layout.preferredWidth: 60
                                text: "攻擊車"
                            }
                            AppleComboBox {
                                id: dutyAttackCombo
                                objectName: "dutyAttackCombo"
                                compact: true
                                Layout.fillWidth: true
                                Layout.preferredWidth: 0
                                editable: true
                                enabled: !dutySheetDialog.controller.isRunning
                                model: dutySheetDialog.controller.attackOptions
                                currentIndex: Math.max(0, model.indexOf(dutySheetDialog.controller.attack))
                            }
                            ToolFieldLabel {
                                Layout.preferredWidth: 60
                                text: "中繼車"
                            }
                            AppleComboBox {
                                id: dutyStopCombo
                                objectName: "dutyStopCombo"
                                compact: true
                                Layout.fillWidth: true
                                Layout.preferredWidth: 0
                                editable: true
                                enabled: !dutySheetDialog.controller.isRunning
                                model: dutySheetDialog.controller.stopOptions
                                currentIndex: Math.max(0, model.indexOf(dutySheetDialog.controller.stop))
                            }
                            ToolFieldLabel {
                                Layout.preferredWidth: 60
                                text: "救護 1 車"
                            }
                            AppleComboBox {
                                id: dutyAmb1Combo
                                objectName: "dutyAmb1Combo"
                                compact: true
                                Layout.fillWidth: true
                                Layout.preferredWidth: 0
                                editable: true
                                enabled: !dutySheetDialog.controller.isRunning
                                model: dutySheetDialog.controller.ambOptions
                                currentIndex: Math.max(0, model.indexOf(dutySheetDialog.controller.amb1))
                            }
                            ToolFieldLabel {
                                Layout.preferredWidth: 60
                                text: "救護 2 車"
                            }
                            AppleComboBox {
                                id: dutyAmb2Combo
                                objectName: "dutyAmb2Combo"
                                compact: true
                                Layout.fillWidth: true
                                Layout.preferredWidth: 0
                                editable: true
                                enabled: !dutySheetDialog.controller.isRunning
                                model: dutySheetDialog.controller.ambOptions
                                currentIndex: Math.max(0, model.indexOf(dutySheetDialog.controller.amb2))
                            }
                        }
                    }
                }

                ToolFormCard {
                    id: dutyPersonnelDeductionCard
                    objectName: "dutyPersonnelDeductionCard"
                    verticalPadding: dutySheetDialog.cardPadding
                    contentItem: ColumnLayout {
                        spacing: dutySheetDialog.fieldSpacing

                        RowLayout {
                            Layout.fillWidth: true
                            spacing: 8

                            ToolSectionTitle {
                                text: "扣除人力情形"
                            }
                            ToolAddButton {
                                objectName: "dutyPersonnelDeductionAddButton"
                                text: "新增"
                                enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                onClicked: {
                                    if (!dutySheetDialog.controller.canEditPersonnelDeductions)
                                        return;
                                    dutySheetDialog.resetPersonnelDeductionForm();
                                    dutyPersonnelDeductionDialog.errorText = "";
                                    dutyPersonnelDeductionDialog.open();
                                }
                            }
                        }
                        Repeater {
                            objectName: "dutyPersonnelDeductionRepeater"
                            model: dutySheetDialog.controller.personnelDeductions

                            ColumnLayout {
                                id: personnelDeductionRow
                                required property var modelData
                                required property int index
                                objectName: "dutyPersonnelDeductionRow_" + index
                                Layout.fillWidth: true
                                spacing: dutySheetDialog.fieldSpacing

                                Rectangle {
                                    Layout.fillWidth: true
                                    implicitHeight: Design.borderWidth
                                    color: Design.divider
                                }
                                RowLayout {
                                    Layout.fillWidth: true
                                    spacing: 8

                                    GridLayout {
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        columns: dutySheetDialog.wideLayout ? 2 : 1
                                        columnSpacing: 12
                                        rowSpacing: 4

                                        Label {
                                            Layout.fillWidth: true
                                            Layout.minimumWidth: 0
                                            text: personnelDeductionRow.modelData.people.join("、")
                                                  + " · " + personnelDeductionRow.modelData.reason
                                            textFormat: Text.PlainText
                                            font.pixelSize: Design.bodySize
                                            color: window.ink
                                            wrapMode: Text.WrapAnywhere
                                        }
                                        Label {
                                            Layout.fillWidth: !dutySheetDialog.wideLayout
                                            text: personnelDeductionRow.modelData.start_date
                                                  + " – " + personnelDeductionRow.modelData.end_date
                                            textFormat: Text.PlainText
                                            font.pixelSize: Design.captionSize
                                            color: window.muted
                                            wrapMode: Text.WrapAnywhere
                                        }
                                    }
                                    AppleButton {
                                        objectName: "dutyPersonnelDeductionEditButton_" + personnelDeductionRow.index
                                        implicitHeight: Design.toolSmallButtonHeight
                                        text: "編輯"
                                        enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                        onClicked: dutySheetDialog.editPersonnelDeduction(personnelDeductionRow.modelData)
                                    }
                                    ToolRemoveButton {
                                        objectName: "dutyPersonnelDeductionRemoveButton_" + personnelDeductionRow.index
                                        text: "移除"
                                        enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                        onClicked: {
                                            var panel = dutySheetDialog;
                                            var recordId = personnelDeductionRow.modelData.id;
                                            var wasEditing = panel.personnelDeductionEditingId === recordId;
                                            if (panel.controller.removePersonnelDeduction(recordId) && wasEditing) {
                                                panel.resetPersonnelDeductionForm();
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        ToolFormCard {
            objectName: "dutySheetCompletionCard"
            verticalPadding: dutySheetDialog.cardPadding
            visible: dutySheetDialog.controller.completionReport.length > 0
                     || dutySheetDialog.controller.completionReportPending

            contentItem: ColumnLayout {
                spacing: dutySheetDialog.compactLayout ? 4 : 6

                RowLayout {
                    Layout.fillWidth: true
                    ToolSectionTitle {
                        text: "群組回報"
                        Layout.fillWidth: false
                    }
                    Label {
                        Layout.fillWidth: true
                        text: dutySheetDialog.controller.completionReportPending
                              ? "無法確認前一日符合條件的幹部，請人工核對前一日勤務資料。"
                              : "請幹部核對後再貼到值班台群組。"
                        color: window.muted
                        font.pixelSize: Design.captionSize
                        horizontalAlignment: Text.AlignRight
                        wrapMode: Text.Wrap
                    }
                    AppleButton {
                        objectName: "copyDutySheetCompletionReport"
                        text: "複製回報"
                        implicitHeight: Design.toolSmallButtonHeight
                        visible: dutySheetDialog.controller.completionReport.length > 0
                        onClicked: dutySheetDialog.controller.copyCompletionReport()
                    }
                }

                Label {
                    objectName: "dutySheetCompletionReportText"
                    Layout.fillWidth: true
                    text: dutySheetDialog.controller.completionReport
                    textFormat: Text.PlainText
                    color: window.ink
                    font.pixelSize: Design.bodySize
                    wrapMode: Text.Wrap
                    visible: text.length > 0
                }

            }
        }
        GridLayout {
            Layout.fillWidth: true
            columns: dutySheetDialog.wideLayout ? 3 : 2
            columnSpacing: 8
            rowSpacing: 8

            ToolStatusBar {
                objectName: "dutySheetStatusBar"
                Layout.columnSpan: dutySheetDialog.wideLayout ? 1 : 2
                Layout.minimumWidth: 0
                Layout.preferredHeight: dutySheetDialog.wideLayout ? Design.toolRunButtonHeight : implicitHeight
                text: dutySheetDialog.controller.statusText
                onDetailsRequested: function(message) {
                    dutySheetDialog.hostWindow.showErrorDetails("勤務表登打錯誤", message)
                }
            }
            AppleButton {
                objectName: "brigadeFormHistoryButton"
                text: "表單紀錄"
                implicitHeight: Design.toolRunButtonHeight
                onClicked: brigadeFormHistoryDialog.open()
            }
            ToolRunButton {
                objectName: "dutySheetRunButton"
                Layout.fillWidth: !dutySheetDialog.wideLayout
                Layout.preferredWidth: 170
                text: dutySheetDialog.controller.isRunning ? "啟動中..." : "啟動登打"
                enabled: !dutySheetDialog.controller.isRunning
                         && dutySheetDialog.hostWindow.backend.sessionController.actorNo.trim().length > 0
                         && !dutySheetDialog.hostWindow.backend.readOnlyAcceptance
                onClicked: {
                    if (!dutySheetDialog.hostWindow.backend.readOnlyAcceptance) {
                        dutySheetDialog.controller.prepareRun(dutyWorkbookField.text, dutyDateField.text, dutyAttackCombo.currentText, dutyStopCombo.currentText, dutyAmb1Combo.currentText, dutyAmb2Combo.currentText, dutySheetDialog.controller.notificationEnabled)
                    }
                }
            }
        }
    }

    AppleDialog {
        id: dutySheetConfirmation
        parent: dutySheetDialog.hostWindow.contentItem
        objectName: "dutySheetConfirmation"
        anchors.centerIn: parent
        width: Math.min(window.width - 72, 460)
        modal: true
        title: "確認正式登打"
        standardButtons: Dialog.Yes | Dialog.No
        acceptText: "開始登打"
        onAccepted: {
            if (!dutySheetDialog.hostWindow.backend.readOnlyAcceptance) {
                dutySheetDialog.controller.confirmRun()
            }
        }
        onRejected: dutySheetDialog.controller.cancelPendingRun()

        contentItem: ScrollView {
            id: dutySheetConfirmationScroll
            objectName: "dutySheetConfirmationScroll"
            implicitHeight: Math.min(dutySheetConfirmationText.implicitHeight,
                                     dutySheetDialog.hostWindow.height - 180)
            contentWidth: availableWidth
            clip: true
            ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            Label {
                id: dutySheetConfirmationText
                objectName: "dutySheetConfirmationText"
                width: dutySheetConfirmationScroll.availableWidth
                text: dutySheetDialog.controller.confirmationSummary
                textFormat: Text.PlainText
                color: window.ink
                wrapMode: Text.Wrap
            }
        }
    }

    Connections {
        target: dutySheetDialog.controller

        function onConfirmationRequested() {
            dutySheetConfirmation.open();
        }
    }
}
