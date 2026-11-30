# 公務電腦 WinPython 使用方式

這份包裝方式是給已安裝 WinPython 的公務電腦使用，不需要安裝系統版 Python，也不需要系統管理員權限。

## 第一次使用

1. 確認公務電腦可以看到本專案資料夾。
2. 確認電腦有 Google Chrome。
3. 確認 WinPython 資料夾存在。
4. 雙擊 `SETUP_WINPYTHON.bat`。
5. 看到 `[OK] Setup completed` 代表安裝完成。

## 平常啟動

雙擊：

```text
RUN_DUTY_GUI_WINPYTHON.vbs
```

這個啟動方式會由隱藏執行的 VBS／批次檔使用 WinPython `python.exe` 開啟 PySide6 + QML 正式介面，不會出現小黑窗，也不會啟動隱藏的 Tk 主視窗。

## WinPython 放哪裡

程式會自動尋找以下位置：

- 本專案資料夾內的 `WinPython*`
- 本專案上一層資料夾內的 `WinPython*`
- 桌面或下載資料夾內的 `WinPython*`
- `C:\WinPython*`
- `D:\WinPython*`
- `G:\WinPython*`

如果找不到，可以手動設定環境變數 `WINPYTHON_DIR` 指到 WinPython 資料夾。

範例：

```bat
set WINPYTHON_DIR=D:\WinPython-3.11.9
SETUP_WINPYTHON.bat
```

## 檔案用途

- `find_winpython.ps1`：尋找 WinPython 的 `python.exe` 或 `pythonw.exe`。
- `SETUP_WINPYTHON.bat`：用 WinPython 安裝 `requirements.txt` 內所有套件並檢查環境。
- `RUN_DUTY_GUI_WINPYTHON.bat`：用 WinPython 啟動 GUI，除錯時可直接執行。
- `RUN_DUTY_GUI_WINPYTHON.vbs`：正式啟動，隱藏小黑窗。

## 公務機共用帳密

這台公務機的共用資料夾使用 `E:\SINPOSMART\local_data\DutyAutomation`。資料夾與 WinPython 安裝包並列，值班帳密存於 `saved_login.json`，通報帳密存於 `notice_login.json`。密碼使用這台電腦的加密範圍，此電腦所有可互動登入 Windows 的使用者均可使用這兩份檔案。

公務機安裝或更新時會在本機 NTFS 磁碟建立共用資料夾，並保留已有的共用帳密。執行安裝的 Windows 帳號需要能在安裝包旁建立資料夾。若初始化失敗，可開啟一般 Windows PowerShell 5.1，從公務機安裝包目錄執行下列命令查明原因。

```powershell
.\setup_shared_credentials.ps1
```

安裝或腳本完成後，重開 SinpoSmart 會自動使用共用資料夾。首次啟用時，透過值班登入和通報設定保存帳密，再使用另一個 Windows 帳號驗證兩份帳密均可使用。

若通報密碼曾存在個人 Windows 資料夾，請先用原 Windows 帳號開啟一站通。共用通報檔尚未建立且原帳號仍能解密時，一站通會把通報密碼重新加密存入共用檔。共用通報檔已有設定時會沿用該設定。

## 內建救護 Worker

更新會安裝救護 Worker 需要的 Python 套件。首次安裝時，Worker 會放在值班套件旁的 `救護Worker\WinPython_公務電腦使用包`，其本機設定與資料存放於該目錄。已有可用套件時會沿用原目錄。

第一次使用時，請由授權人員在 Worker 的 `.env` 設定 NAS 使用的 `WORKER_TOKEN`。值班 GUI 的帳密同步設定繼續使用值班套件原有的 `.env`。確認舊電腦上的備援 Worker 已停止後，開啟一站通即可啟用本機 Worker。值班帳號登出後，Worker 會繼續執行；救災救護頁面的操作須先登入值班帳號。

一站通會以自己的 WinPython 啟動內建 Worker 並等待心跳。可在「模式 → 救災救護台」查看是否待命或啟動程序的退出代碼。

已確認本機 Worker 待命後，救災救護台會優先開啟通過就緒檢查的 NAS 專用入口，否則使用本機 `127.0.0.1:8090` 的登打入口。

## 注意事項

- 帳號清單存在各電腦本機，不會跟著 Google Drive 共用。
- 需要啟用帳密同步時，請在該電腦設定 `SINPOSMART_CREDENTIAL_SYNC_TOKEN` 與 `SINPOSMART_CREDENTIAL_SYNC_URL`；登入成功後會自動同步當次值班台帳密。
- 公務電腦的 NAS 區網位址為 `http://10.18.65.30:8080`。新安裝依 `.env.example` 設定。既有 `.env` 的 `SINPOSMART_CREDENTIAL_SYNC_URL`、`SINPOSMART_BACKEND_EVENT_URL` 與 `SINPOSMART_REMOTE_UPDATE_URL` 若仍使用原區網位址 `http://10.30.65.30:8080`，正式 Qt 介面啟動後會把支援的請求直接送往新位址，本機設定檔會保留原值。
- 公務電腦已連上新坡 Tailscale 時，可將對應網址的 NAS 主機與連接埠改為 `http://100.114.126.58:8080` 並保留 API 路徑。程式會在送出前確認 Tailscale 的 NAS 節點在線。
- 勤務表與比對資料仍會留在專案資料夾內，兩台電腦可透過 Google Drive 同步。
- 每日 10:45 會開啟 `每日勤務表`，21:55 會開啟 `夜間勤務`；同一分鐘只執行一次。
- 如果公務電腦不能連外網，`SETUP_WINPYTHON.bat` 可能無法下載 `requirements.txt` 內的套件；這時需要先在可連網電腦準備離線 wheel。
