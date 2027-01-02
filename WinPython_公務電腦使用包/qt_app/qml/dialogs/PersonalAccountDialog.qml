pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs as NativeDialogs
import "../components"
import "../styles"

AppleDialog {
    id: root
    objectName: "personalAccountDialog"
    required property var sessionController
    property int generation: -1
    property bool emsApproved: false
    property string status: ""
    property string errorText: ""
    property bool firstPrompt: false
    property bool revoking: false
    readonly property bool current: generation === sessionController.personalAccountGeneration
                                    && sessionController.personalAccountAllowed
    readonly property bool saved: status === "saved"
    readonly property bool unavailable: status === "locked" || status === "unknown"
    anchors.centerIn: parent
    modal: false
    width: Math.min(480, parent.width)
    padding: 20
    title: revoking ? "撤銷個人授權" : firstPrompt ? "入口網雙重驗證" : "個人帳號設定"
    closePolicy: Popup.NoAutoClose
    standardButtons: Dialog.NoButton
    footer: null

    function showFirstPrompt() {
        if (!visible && sessionController.personalOperatorConfirmed
                && sessionController.personalVerificationState() === "new")
            present(true)
    }

    function showSettings() {
        present(false)
    }

    function present(initial) {
        if (!sessionController.personalOperatorConfirmed)
            return
        generation = sessionController.personalAccountGeneration
        status = sessionController.personalVerificationState()
        emsApproved = saved && sessionController.emsConsent(generation)
        firstPrompt = initial === true && status === "new"
        errorText = ""
        revoking = false
        open()
    }

    onCurrentChanged: if (!current && visible) close()
    onClosed: {
        picker.active = false
        generation = -1
        errorText = ""
        revoking = false
    }

    Loader {
        id: picker
        active: false
        sourceComponent: NativeDialogs.FileDialog {
            title: "選取本人入口網的 Google Authenticator 移轉圖片"
            fileMode: NativeDialogs.FileDialog.OpenFile
            nameFilters: ["QR 圖片 (*.png *.jpg *.jpeg)"]
            onAccepted: {
                if (root.visible && root.current) {
                    if (root.sessionController.importPersonalTotpQr(root.generation, selectedFile)) {
                        root.status = root.sessionController.personalVerificationState()
                        root.emsApproved = false
                        root.firstPrompt = false
                    } else {
                        root.errorText = root.sessionController.takePersonalImportError() || "匯入失敗，請確認目前登入身分。"
                    }
                }
                picker.active = false
            }
            onRejected: picker.active = false
        }
    }

    contentItem: ColumnLayout {
        spacing: 13
        Label {
            Layout.fillWidth: true
            text: root.sessionController.displayName || "本人帳號"
            textFormat: Text.PlainText
            font.pixelSize: Design.sectionTitleSize
            font.bold: true
            color: Design.infoText
            wrapMode: Text.Wrap
        }
        Label {
            Layout.fillWidth: true
            visible: root.saved && !root.revoking
            text: "僅限本人列名出勤的救護案件。授權後，Worker 可使用本人入口網驗證自動登打義消協勤，無需逐案確認。可隨時撤銷，重新匯入後需再授權。"
            wrapMode: Text.Wrap
            color: Design.text
        }
        AppleButton {
            visible: root.saved && !root.revoking
            enabled: root.current
            text: root.emsApproved ? "撤銷救護民力授權" : "同意授權救護民力自動登打"
            onClicked: {
                const ok = root.sessionController.setEmsConsent(root.generation, !root.emsApproved)
                root.emsApproved = root.sessionController.emsConsent(root.generation)
                root.errorText = ok ? "" : "授權設定失敗，請確認目前登入身分。"
            }
        }
        Label {
            Layout.fillWidth: true
            text: root.revoking ? "確定撤銷授權並移除本人的驗證設定？"
                  : root.firstPrompt ? "是否同意匯入本人的 Google Authenticator QR Code？"
                  : root.saved ? "已儲存個人驗證"
                  : root.status === "locked" ? "已儲存，請使用原本匯入的 Windows 帳號管理。"
                  : root.status === "unknown" ? "暫時無法讀取驗證設定，請確認本機共用資料夾權限。"
                  : "尚未授權"
            color: root.revoking ? Design.dangerStrong : root.saved ? Design.successText : Design.text
            font.pixelSize: Design.controlSize
            font.bold: true
            wrapMode: Text.Wrap
        }
        Label {
            objectName: "personalScope"
            Layout.fillWidth: true
            text: root.revoking ? "撤銷後將停止使用個人驗證。分隊通報不受影響。"
                  : "僅供民力系統及超勤系統使用。一般民力由本人主動確認，超勤 Worker 可在背景補查本人差勤。"
            color: Design.text
            font.pixelSize: Design.labelSize
            wrapMode: Text.Wrap
        }
        Label {
            Layout.fillWidth: true
            visible: !root.revoking
            text: "請只匯出本人入口網帳號。驗證資料由目前 Windows 使用者加密，後台只收到儲存狀態。不同意不影響值班，日後可從「帳號」設定或撤銷。"
            color: Design.secondaryText
            font.pixelSize: Design.bodySize
            wrapMode: Text.Wrap
        }
        Label {
            Layout.fillWidth: true
            visible: root.errorText.length > 0
            text: root.errorText
            color: Design.dangerStrong
            font.pixelSize: Design.bodySize
            wrapMode: Text.Wrap
        }
        RowLayout {
            Layout.fillWidth: true
            spacing: 8
            AppleButton {
                objectName: "personalDecline"
                visible: root.firstPrompt || root.saved
                text: root.firstPrompt ? "不同意" : root.revoking ? "確認撤銷" : "撤銷授權"
                enabled: root.current && !picker.active
                tone: root.firstPrompt ? "neutralStrong" : "danger"
                onClicked: {
                    if (root.saved && !root.revoking) {
                        root.revoking = true
                        root.errorText = ""
                    } else if (root.sessionController.declinePersonalTotp(root.generation)) {
                        root.close()
                    } else {
                        root.errorText = "設定未儲存，請檢查本機權限。"
                        root.firstPrompt = false
                    }
                }
            }
            Item { Layout.fillWidth: true }
            AppleButton {
                objectName: "personalClose"
                tone: "neutralStrong"
                text: root.firstPrompt ? "稍後" : root.revoking ? "取消" : "關閉"
                onClicked: if (root.revoking) root.revoking = false; else root.close()
            }
            PrimaryButton {
                objectName: "personalImport"
                visible: !root.revoking && !root.unavailable
                enabled: root.current && !picker.active
                text: root.saved ? "重新匯入" : "同意並匯入"
                onClicked: {
                    root.errorText = ""
                    picker.active = true
                    picker.item.open()
                }
            }
        }
    }
}
