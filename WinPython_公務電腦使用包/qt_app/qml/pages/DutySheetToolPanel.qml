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

    function personnelLabel(numbers) {
        const labels = hostWindow.backend.dutyController.personnelLabels
        return numbers.map(number => labels[number] || number).join("、")
    }

    function resetPersonnelDeductionForm() {
        personnelDeductionEditingId = "";
        dutyPersonnelDeductionPeopleField.text = "";
        dutyPersonnelDeductionStartDateField.text = dutyDateField.text;
        dutyPersonnelDeductionEndDateField.text = dutyDateField.text;
        dutyPersonnelDeductionCategory.currentIndex = 5;
        trainingEnabled.checked = true;
        deductionEnabled.checked = false;
        deductionMode.currentIndex = 0;
        deductionDetail.text = "";
        deductionStart.text = "";
        deductionEnd.text = "";
        dutyPersonnelDeductionReasonField.text = "";
    }

    function editPersonnelDeduction(record) {
        if (!controller.canEditPersonnelDeductions)
            return;
        personnelDeductionEditingId = record.id;
        dutyPersonnelDeductionPeopleField.text = record.people.join("、");
        dutyPersonnelDeductionStartDateField.text = record.start_date;
        dutyPersonnelDeductionEndDateField.text = record.end_date;
        const parts = /^(公假|輪休公假|搶演停休|停休)(?:[\s：:]+(.*))?$/.exec(record.reason);
        dutyPersonnelDeductionCategory.currentIndex = parts ? dutyPersonnelDeductionCategory.find(parts[1]) : 0;
        dutyPersonnelDeductionReasonField.text = parts ? (parts[2] || "") : record.reason;
        if (record.plan) {
            const data = record.plan.input;
            dutyPersonnelDeductionCategory.currentIndex = 5;
            trainingEnabled.checked = !!data.training;
            dutyPersonnelDeductionReasonField.text = data.training;
            dutyPersonnelDeductionStartDateField.text = data.start;
            dutyPersonnelDeductionEndDateField.text = data.end;
            deductionEnabled.checked = data.deduct;
            deductionStart.text = data.ds;
            deductionEnd.text = data.de;
            deductionMode.currentIndex = deductionMode.find(data.mode);
            deductionDetail.text = data.detail;
        }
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
        width: Math.min(window.width - 40, 620)
        modal: true
        closePolicy: Popup.CloseOnEscape
        title: dutySheetDialog.personnelDeductionEditingId ? "編輯人力及假別" : "新增人力及假別"
        property string errorText: ""
        readonly property bool combined: dutyPersonnelDeductionCategory.currentIndex === 5
        property string preview: ""
        property bool loading: false
        readonly property string inputKey: JSON.stringify({
            path: dutyWorkbookField.text, people: dutyPersonnelDeductionPeopleField.text,
            start: dutyPersonnelDeductionStartDateField.text, end: dutyPersonnelDeductionEndDateField.text,
            training: trainingEnabled.checked ? dutyPersonnelDeductionReasonField.text.trim() : "",
            deduct: deductionEnabled.checked, ds: deductionStart.text, de: deductionEnd.text,
            mode: deductionMode.currentText, detail: deductionDetail.text
        })
        onInputKeyChanged: { preview = ""; errorText = ""; }
        Connections {
            target: dutySheetDialog.controller
            function onTrainingReady(key, error) {
                const dialog = dutyPersonnelDeductionDialog;
                dialog.loading = false;
                if (dialog.visible && dialog.inputKey === key) {
                    dialog.errorText = error;
                    dialog.preview = dutySheetDialog.controller.trainingPreviewText(key);
                }
            }
        }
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
            deductionCalendar.closeCalendar();
            preview = "";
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
                    text: "設定方式"
                }
                AppleComboBox {
                    id: dutyPersonnelDeductionCategory
                    objectName: "dutyPersonnelDeductionCategory"
                    compact: true
                    Layout.fillWidth: true
                    model: ["扣除人力", "公假", "輪休公假", "搶演停休", "停休", "訓練及人力設定"]
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                }
                RowLayout {
                    visible: dutyPersonnelDeductionDialog.combined
                    Layout.columnSpan: 2
                    AppleCheckBox {
                        id: trainingEnabled
                        text: "訓練公假（依 Google 輪休基準表）"
                        checked: true
                    }
                    AppleCheckBox {
                        id: deductionEnabled
                        objectName: "trainingDeductionCheck"
                        text: "扣除人力"
                        onToggled: {
                            if (checked && !deductionStart.text) {
                                deductionStart.text = dutyPersonnelDeductionStartDateField.text;
                                deductionEnd.text = dutyPersonnelDeductionEndDateField.text;
                            }
                        }
                    }
                }
                ToolFieldLabel {
                    visible: dutyPersonnelDeductionReasonField.visible
                    text: dutyPersonnelDeductionDialog.combined ? "訓練名稱" : "事由"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionReasonField
                    objectName: "dutyPersonnelDeductionReasonField"
                    visible: !dutyPersonnelDeductionDialog.combined || trainingEnabled.checked
                    compact: true
                    Layout.fillWidth: true
                    placeholderText: dutyPersonnelDeductionCategory.currentIndex === 0
                                     ? "例如：TP訓" : "例如：事故安全官複訓"
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                }
                ToolFieldLabel {
                    visible: dutyPersonnelDeductionStartDateField.visible
                    text: dutyPersonnelDeductionDialog.combined ? "訓練開始" : "開始日期"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionStartDateField
                    objectName: "dutyPersonnelDeductionStartDateField"
                    visible: !dutyPersonnelDeductionDialog.combined || trainingEnabled.checked
                    compact: true
                    Layout.fillWidth: true
                    text: dutyDateField.text
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    clickAction: function () {
                        personnelDeductionStartCalendar.openForCurrentDate();
                    }
                }
                ToolFieldLabel {
                    visible: dutyPersonnelDeductionEndDateField.visible
                    text: dutyPersonnelDeductionDialog.combined ? "訓練結束" : "結束日期"
                }
                AppleTextField {
                    id: dutyPersonnelDeductionEndDateField
                    objectName: "dutyPersonnelDeductionEndDateField"
                    visible: !dutyPersonnelDeductionDialog.combined || trainingEnabled.checked
                    compact: true
                    Layout.fillWidth: true
                    text: dutyDateField.text
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    clickAction: function () {
                        personnelDeductionEndCalendar.openForCurrentDate();
                    }
                }
                ToolFieldLabel { visible: deductionDates.visible; text: "扣除期間" }
                RowLayout {
                    id: deductionDates
                    visible: dutyPersonnelDeductionDialog.combined && deductionEnabled.checked
                    Layout.fillWidth: true
                    AppleTextField {
                        id: deductionStart
                        objectName: "trainingDeductionStart"
                        compact: true
                        Layout.fillWidth: true
                        clickAction: function () { deductionCalendar.field = deductionStart; deductionCalendar.openForCurrentDate(); }
                    }
                    Label { text: "～" }
                    AppleTextField {
                        id: deductionEnd
                        objectName: "trainingDeductionEnd"
                        compact: true
                        Layout.fillWidth: true
                        clickAction: function () { deductionCalendar.field = deductionEnd; deductionCalendar.openForCurrentDate(); }
                    }
                }
                ToolFieldLabel { visible: deductionDates.visible; text: "扣除類型" }
                AppleComboBox {
                    id: deductionMode
                    visible: deductionDates.visible
                    compact: true
                    Layout.fillWidth: true
                    model: ["自動", "單純訓練", "訓練加請假", "連續請假", "特殊假別", "內勤專責勤務", "其他自訂"]
                }
                ToolFieldLabel { visible: deductionDates.visible; text: "扣除事由" }
                AppleTextField {
                    id: deductionDetail
                    visible: deductionDates.visible
                    compact: true
                    Layout.fillWidth: true
                    placeholderText: "留白自動組合，特殊假別或其他請填寫"
                }
            }
            ScrollView {
                visible: dutyPersonnelDeductionDialog.preview.length > 0
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(112, previewLabel.implicitHeight + 8)
                clip: true
                Label {
                    id: previewLabel
                    width: parent.width
                    text: dutyPersonnelDeductionDialog.preview
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    color: window.ink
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
                    text: dutyPersonnelDeductionDialog.loading ? "讀取中…" :
                          dutyPersonnelDeductionDialog.combined && !dutyPersonnelDeductionDialog.preview ? "登打預覽" :
                          dutySheetDialog.personnelDeductionEditingId ? "儲存" : "新增"
                    enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                    onClicked: {
                        if (!dutySheetDialog.controller.canEditPersonnelDeductions)
                            return;
                        const detail = dutyPersonnelDeductionReasonField.text.trim();
                        const dialog = dutyPersonnelDeductionDialog;
                        if (dialog.combined) {
                            if (dialog.loading) return;
                            if (trainingEnabled.checked && !detail) {
                                dialog.errorText = "請輸入訓練名稱。";
                            } else if (!dialog.preview) {
                                dialog.loading = true;
                                dialog.errorText = "";
                                dutySheetDialog.controller.previewTraining(dialog.inputKey);
                            } else if (dutySheetDialog.controller.saveTraining(dialog.inputKey, dutySheetDialog.personnelDeductionEditingId)) {
                                dialog.close();
                            } else {
                                dialog.errorText = dutySheetDialog.controller.statusText;
                            }
                            return;
                        }
                        const reason = dutyPersonnelDeductionCategory.currentIndex === 0
                                ? detail : dutyPersonnelDeductionCategory.currentText + (detail ? "：" + detail : "");
                        if (dutySheetDialog.controller.savePersonnelDeduction(
                                dutyPersonnelDeductionPeopleField.text,
                                dutyPersonnelDeductionStartDateField.text,
                                dutyPersonnelDeductionEndDateField.text,
                                reason,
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
        id: deductionCalendar
        property var field: deductionStart
        triggerOnly: true
        anchorItem: field
        popupParent: dutyPersonnelDeductionDialog.contentItem
        dateText: field.text
        dateFormat: "slash"
        onDateSelected: function (value) { field.text = value; }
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
                spacing: dutySheetDialog.compactLayout ? 4 : 8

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
                                text: "人力及假別設定"
                            }
                            ToolAddButton {
                                objectName: "dutyPersonnelDeductionAddButton"
                                text: "新增"
                                enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                onClicked: {
                                    if (!dutySheetDialog.controller.canEditPersonnelDeductions)
                                        return;
                                    outputPreview.close()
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
                                GridLayout {
                                    Layout.fillWidth: true
                                    columns: width >= 480 ? 2 : 1
                                    columnSpacing: 10
                                    rowSpacing: 5

                                    ColumnLayout {
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        spacing: 5
                                        Repeater {
                                            model: dutySheetDialog.controller.personnelDisplayLines(personnelDeductionRow.modelData)
                                            delegate: ColumnLayout {
                                                id: leaveLine
                                                required property int index
                                                required property var modelData
                                                readonly property string suffix: personnelDeductionRow.index + "_" + index
                                                objectName: "personnelDisplayLine_" + suffix
                                                Layout.fillWidth: true
                                                Layout.minimumWidth: 0
                                                spacing: 0
                                                RowLayout {
                                                    Layout.fillWidth: true
                                                    spacing: 6
                                                    Label {
                                                        objectName: "personnelPeople_" + leaveLine.suffix
                                                        Layout.maximumWidth: dutySheetDialog.wideLayout ? 185 : 138
                                                        text: dutySheetDialog.personnelLabel(leaveLine.modelData.people)
                                                        textFormat: Text.PlainText
                                                        color: window.ink
                                                        font.pixelSize: Design.bodySize
                                                        font.bold: true
                                                        wrapMode: Text.WrapAnywhere
                                                    }
                                                    Label {
                                                        objectName: "personnelKind_" + leaveLine.suffix
                                                        text: leaveLine.modelData.kind
                                                        leftPadding: 5
                                                        rightPadding: 5
                                                        font.pixelSize: Design.captionSize
                                                        font.bold: true
                                                        color: text === "扣除人力" ? Design.deductionText
                                                             : text === "請假" ? Design.successText : Design.infoText
                                                        Rectangle {
                                                            anchors.fill: parent
                                                            z: -1
                                                            radius: Design.radiusSmall
                                                            color: Qt.alpha(parent.color, 0.12)
                                                        }
                                                    }
                                                    Label {
                                                        objectName: "personnelReason_" + leaveLine.suffix
                                                        Layout.fillWidth: true
                                                        Layout.minimumWidth: 0
                                                        text: leaveLine.modelData.reason === leaveLine.modelData.kind ? "" : leaveLine.modelData.reason
                                                        textFormat: Text.PlainText
                                                        color: window.ink
                                                        font.pixelSize: Design.bodySize
                                                        wrapMode: Text.WrapAnywhere
                                                    }
                                                }
                                                Label {
                                                    objectName: "personnelPeriod_" + leaveLine.suffix
                                                    Layout.fillWidth: true
                                                    text: leaveLine.modelData.period + "　" + leaveLine.modelData.count
                                                    color: window.muted
                                                    font.pixelSize: Design.captionSize
                                                    wrapMode: Text.WrapAnywhere
                                                }
                                            }
                                        }
                                    }
                                    RowLayout {
                                        Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
                                        spacing: 6
                                        AppleButton {
                                            objectName: "dutyPersonnelDeductionPreviewButton_" + personnelDeductionRow.index
                                            implicitHeight: Design.toolSmallButtonHeight
                                            implicitWidth: 60
                                            text: "預覽"
                                            enabled: dutySheetDialog.controller.canEditPersonnelDeductions && !outputPreview.loading
                                            selectedState: outputPreview.recordId === personnelDeductionRow.modelData.id
                                            onClicked: outputPreview.showRecord(personnelDeductionRow.modelData)
                                        }
                                        AppleButton {
                                            objectName: "dutyPersonnelDeductionEditButton_" + personnelDeductionRow.index
                                            implicitHeight: Design.toolSmallButtonHeight
                                            implicitWidth: 60
                                            text: "編輯"
                                            enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                            onClicked: {
                                                outputPreview.close()
                                                dutySheetDialog.editPersonnelDeduction(personnelDeductionRow.modelData)
                                            }
                                        }
                                        ToolRemoveButton {
                                            objectName: "dutyPersonnelDeductionRemoveButton_" + personnelDeductionRow.index
                                            text: "移除"
                                            implicitWidth: 48
                                            leftPadding: 6
                                            rightPadding: 6
                                            enabled: dutySheetDialog.controller.canEditPersonnelDeductions
                                            onClicked: {
                                                outputPreview.close()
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

                        Rectangle {
                            id: outputPreview
                            objectName: "dutyOutputPreview"
                            Layout.fillWidth: true
                            implicitHeight: previewBody.implicitHeight + 20
                            visible: recordId.length > 0
                            radius: Design.radius
                            color: Qt.alpha(Design.blue, 0.04)
                            border.color: Design.blue
                            property string recordId: ""
                            property var numbers: []
                            readonly property string people: dutySheetDialog.personnelLabel(numbers)
                            property string previewDate: ""
                            property string firstDay: ""
                            property string lastDay: ""
                            property string dutyText: ""
                            property string formText: ""
                            property bool loading: false

                            function close() {
                                recordId = ""
                                numbers = []
                                dutyText = ""
                                formText = ""
                            }
                            function showRecord(row) {
                                firstDay = row.start_date
                                lastDay = row.end_date
                                numbers = row.people
                                recordId = row.id
                                const day = dutyDateField.text
                                showDay(day >= firstDay && day <= lastDay ? day : firstDay)
                            }
                            function showDay(day) {
                                if (loading || !visible)
                                    return
                                previewDate = day
                                formText = ""
                                if (day < firstDay || day > lastDay) {
                                    dutyText = "請選擇 " + firstDay + " 至 " + lastDay + " 之間的日期。"
                                    return
                                }
                                loading = true
                                dutyText = "正在讀取本筆設定…"
                                dutySheetDialog.controller.previewOutputs(dutyWorkbookField.text, day, recordId)
                            }
                            onHeightChanged: if (visible) revealTimer.restart()
                            Timer {
                                id: revealTimer
                                interval: 50
                                onTriggered: outputPreview.reveal()
                            }
                            function reveal() {
                                if (!visible)
                                    return
                                const area = dutySheetSettingsScroll.contentItem
                                const top = mapToItem(area.contentItem, 0, 0).y
                                area.contentY = Math.max(0, Math.min(top, area.contentHeight - area.height))
                            }
                            Connections {
                                target: dutySheetDialog.hostWindow.backend.sessionController
                                function onSessionChanged() { outputPreview.close() }
                            }
                            Connections {
                                target: dutySheetDialog
                                function onVisibleChanged() { if (!dutySheetDialog.visible) outputPreview.close() }
                                function onWorkbookPathChanged() { outputPreview.close() }
                            }
                            ColumnLayout {
                                id: previewBody
                                anchors.left: parent.left
                                anchors.right: parent.right
                                anchors.margins: 10
                                y: 10
                                spacing: 6
                                RowLayout {
                                    Layout.fillWidth: true
                                    Label {
                                        Layout.fillWidth: true
                                        Layout.minimumWidth: 0
                                        font.bold: true
                                        color: window.ink
                                        text: outputPreview.people + "　登打預覽"
                                        textFormat: Text.PlainText
                                        wrapMode: Text.WrapAnywhere
                                    }
                                    AppleButton {
                                        objectName: "personnelPreviewDate"
                                        text: outputPreview.previewDate + "  ▼"
                                        implicitHeight: Design.toolSmallButtonHeight
                                        enabled: !outputPreview.loading
                                        onClicked: previewCalendar.openForCurrentDate()
                                        AppleCalendarButton {
                                            id: previewCalendar
                                            objectName: "personnelPreviewCalendar"
                                            triggerOnly: true
                                            anchorItem: parent
                                            popupParent: dutySheetDialog.hostWindow.contentItem
                                            dateText: outputPreview.previewDate
                                            onDateSelected: function(value) { outputPreview.showDay(value) }
                                        }
                                    }
                                    AppleButton {
                                        text: "×"
                                        Accessible.name: "關閉預覽"
                                        implicitWidth: 32
                                        implicitHeight: 32
                                        onClicked: outputPreview.close()
                                    }
                                }
                                ToolSectionTitle { text: "勤務附記" }
                                Label {
                                    Layout.fillWidth: true
                                    color: Design.infoText
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WrapAnywhere
                                    text: outputPreview.dutyText
                                }
                                ToolSectionTitle {
                                    visible: outputPreview.formText.length > 0
                                    text: "大隊表單備註"
                                }
                                Label {
                                    Layout.fillWidth: true
                                    color: Design.infoText
                                    textFormat: Text.PlainText
                                    wrapMode: Text.WrapAnywhere
                                    text: outputPreview.formText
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

        function onPreviewReady(duty, form) {
            outputPreview.loading = false
            if (outputPreview.visible) {
                outputPreview.dutyText = duty
                outputPreview.formText = form
                revealTimer.restart()
            }
        }
        function onConfirmationRequested() {
            dutySheetConfirmation.open();
        }
    }
}
