param(
    [switch]$AssumeYes,
    [switch]$PrepareOnly,
    [switch]$ApplyStaged,
    [string]$RequestId = "",
    [switch]$RestartAfterUpdate,
    [string]$ProgressPath = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Import-Module Microsoft.PowerShell.Utility -ErrorAction Stop
$script:restartedProcessId = 0
$script:lastProgressPercent = -1
$script:lastProgressPhase = ""

trap {
    [Console]::Error.WriteLine($_.ToString())
    [Console]::Error.WriteLine($_.ScriptStackTrace)
    exit 1
}

$releaseBaseUrl = "https://github.com/seaflun/sinposmart/releases/latest/download"
$remoteVersionUrl = "$releaseBaseUrl/sinposmart-version.txt"
$remoteZipUrl = "$releaseBaseUrl/sinposmart-public-package.zip"
$remoteSha256Url = "$releaseBaseUrl/sinposmart-public-package.zip.sha256.txt"

$packageDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$localVersionPath = Join-Path $packageDir "VERSION.txt"
$backupRoot = Join-Path $env:LOCALAPPDATA "SinpoSmart"
$backupDir = Join-Path $backupRoot "update_backups"
$stagingRoot = Join-Path $backupRoot "update_staging"
$safeRequestId = [regex]::Replace($RequestId, "[^A-Za-z0-9._-]", "_")
$stagingDir = if ($safeRequestId) { Join-Path $stagingRoot $safeRequestId } else { "" }
$stagingPackageDir = if ($stagingDir) { Join-Path $stagingDir "package" } else { "" }
$stagingManifestPath = if ($stagingDir) { Join-Path $stagingDir "manifest.json" } else { "" }
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$tempDir = Join-Path $env:TEMP "SinpoSmartUpdate-$stamp"
$zipPath = Join-Path $tempDir "package.zip"
$extractDir = Join-Path $tempDir "extract"

function Write-UpdateProgress {
    param([string]$Phase, [int]$Percent, [int]$ElapsedSeconds = 0)

    if (-not $ProgressPath) { return }
    $Percent = [Math]::Max($script:lastProgressPercent, [Math]::Min(98, $Percent))
    if ($Phase -eq $script:lastProgressPhase -and $Percent -eq $script:lastProgressPercent -and $ElapsedSeconds -eq 0) { return }
    $record = @{ phase = $Phase; percent = $Percent; pid = $script:restartedProcessId }
    if ($ElapsedSeconds -gt 0) { $record.elapsed_seconds = $ElapsedSeconds }
    $temporaryPath = $ProgressPath + ".partial"
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($temporaryPath, ($record | ConvertTo-Json -Compress), $utf8)
    if (Test-Path -LiteralPath $ProgressPath) {
        [System.IO.File]::Replace($temporaryPath, $ProgressPath, [NullString]::Value)
    } else {
        [System.IO.File]::Move($temporaryPath, $ProgressPath)
    }
    $script:lastProgressPercent = $Percent
    $script:lastProgressPhase = $Phase
}

function Receive-UpdatePackage {
    param([string]$Uri, [string]$Destination)

    $request = [System.Net.HttpWebRequest]::Create($Uri)
    $request.Timeout = 30000
    $request.ReadWriteTimeout = 30000
    $response = $null
    $source = $null
    $destinationStream = $null
    try {
        $response = $request.GetResponse()
        $source = $response.GetResponseStream()
        $destinationStream = [System.IO.File]::Create($Destination)
        $buffer = New-Object byte[] 262144
        $received = [long]0
        Write-UpdateProgress -Phase "downloading" -Percent 10
        while (($count = $source.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $destinationStream.Write($buffer, 0, $count)
            $received += $count
            if ($response.ContentLength -gt 0) {
                $percent = 10 + [int][Math]::Floor(35 * $received / $response.ContentLength)
                Write-UpdateProgress -Phase "downloading" -Percent ([Math]::Min(45, $percent))
            }
        }
        if ($response.ContentLength -ge 0 -and $received -ne $response.ContentLength) {
            throw "Downloaded package was truncated."
        }
    } finally {
        if ($destinationStream) { $destinationStream.Dispose() }
        if ($source) { $source.Dispose() }
        if ($response) { $response.Dispose() }
    }
}

function Get-TextFromUrl {
    param([string]$Url)
    $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -MaximumRedirection 5 -TimeoutSec 30
    if ($response.Content -is [byte[]]) {
        $text = [System.Text.Encoding]::UTF8.GetString($response.Content)
    } else {
        $text = [string]$response.Content
    }
    return $text.Trim().TrimStart([char]0xFEFF)
}

function Test-VersionText {
    param(
        [string]$Version,
        [switch]$AllowZero
    )

    if ($AllowZero -and $Version -eq "0") {
        return $true
    }
    return $Version -match "^\d{4}\.\d{2}\.\d{2}\.\d{4}$"
}

function Get-Sha256FromText {
    param([string]$Text)
    $firstToken = ($Text.Trim().TrimStart([char]0xFEFF) -split "\s+")[0]
    if ($firstToken -notmatch "^[0-9a-fA-F]{64}$") {
        throw "Remote SHA256 file has an invalid hash: $firstToken"
    }
    return $firstToken.ToLowerInvariant()
}

$skipDirs = @("logs", "runtime_outputs", "tmp", "snapshots", "__pycache__", "artifacts", "local_data")
$alwaysSkipFiles = @(
    "duty_sheet_legacy\config.json",
    "duty_sheet_legacy/effortless-leaf-353501-63492cc3ece4.json",
    "duty_sheet_legacy\effortless-leaf-353501-63492cc3ece4.json",
    "daily_vehicle_legacy\.env",
    "daily_vehicle_legacy/.env"
)
$preserveIfExistsFiles = @(
    "rest_time_automation_config.json",
    "work_log_defaults.json"
)
$skipExtensions = @(".xls", ".xlsx", ".xlsm", ".xlsb", ".zip", ".pyc", ".pyo", ".key", ".pem", ".token", ".jsonl")

if ($PrepareOnly -and $ApplyStaged) {
    throw "PrepareOnly and ApplyStaged cannot be used together."
}
if (($PrepareOnly -or $ApplyStaged) -and -not $safeRequestId) {
    throw "Remote update phases require a non-empty request ID."
}

function Test-SkipPackagePath {
    param([string]$RelativePath)

    $relativeSlash = $RelativePath -replace "\\", "/"
    $parts = $relativeSlash -split "/"
    if ($parts | Where-Object { $skipDirs -contains $_ }) {
        return $true
    }
    if (($alwaysSkipFiles -contains $RelativePath) -or ($alwaysSkipFiles -contains $relativeSlash)) {
        return $true
    }

    $fileName = [System.IO.Path]::GetFileName($RelativePath)
    if ($fileName -in @("desktop.ini", "saved_login.json", "notice_login.json")) {
        return $true
    }
    if ($fileName -eq ".env" -or ($fileName.StartsWith(".env.") -and $fileName -ne ".env.example")) {
        return $true
    }

    $extension = [System.IO.Path]::GetExtension($RelativePath).ToLowerInvariant()
    return $skipExtensions -contains $extension
}

function Get-DutyGuiEntrypointToken {
    param([object]$Process)

    if (-not $Process -or -not $Process.CommandLine) {
        return ""
    }
    $match = [regex]::Match(
        [string]$Process.CommandLine,
        '(?i)(?:^|\s)(?:"(?<quoted>(?:[^"]*[\\/]|[a-z]:)?duty_gui\.pyw?)"|(?<bare>(?:[^\s"]*[\\/]|[a-z]:)?duty_gui\.pyw?))(?=$|\s)'
    )
    if (-not $match.Success) {
        return ""
    }
    if ($match.Groups["quoted"].Success) {
        return $match.Groups["quoted"].Value
    }
    return $match.Groups["bare"].Value
}

function Test-IsPossiblePackageDutyGuiProcess {
    param([object]$Process)

    $entrypoint = Get-DutyGuiEntrypointToken -Process $Process
    if (-not $entrypoint) {
        return $false
    }
    if ($entrypoint -match '^[a-z]:(?![\\/])' -or -not [System.IO.Path]::IsPathRooted($entrypoint)) {
        # A bare or relative entrypoint may have been launched with packageDir as
        # its working directory. Treat it as ours so updating fails closed.
        return $true
    }
    try {
        $entrypointDirectory = [System.IO.Path]::GetDirectoryName(
            [System.IO.Path]::GetFullPath($entrypoint)
        )
        $normalizedPackageDir = [System.IO.Path]::GetFullPath($packageDir).TrimEnd([char]92, [char]47)
        $normalizedEntrypointDir = $entrypointDirectory.TrimEnd([char]92, [char]47)
        return [string]::Equals(
            $normalizedEntrypointDir,
            $normalizedPackageDir,
            [System.StringComparison]::OrdinalIgnoreCase
        )
    } catch {
        # If an apparent absolute path cannot be normalized, do not risk
        # overwriting files while it might still belong to this package.
        return $true
    }
}

function Get-RunningDutyGuiProcesses {
    Get-CimInstance Win32_Process -ErrorAction Stop |
        Where-Object { Test-IsPossiblePackageDutyGuiProcess -Process $_ }
}

function Test-IsQtDutyGuiProcess {
    param([object]$Process)

    $entrypoint = Get-DutyGuiEntrypointToken -Process $Process
    if (-not $entrypoint -or -not (Test-IsPossiblePackageDutyGuiProcess -Process $Process)) {
        return $false
    }
    return [string]::Equals(
        [System.IO.Path]::GetFileName($entrypoint),
        "duty_gui.pyw",
        [System.StringComparison]::OrdinalIgnoreCase
    )
}

function Send-UpdateLogoutEvent {
    $pipe = $null
    $readResult = $null
    try {
        $pipe = [System.IO.Pipes.NamedPipeClientStream]::new(
            ".",
            "TYFD.SinpoSmart.DutyAutomation.Qt",
            [System.IO.Pipes.PipeDirection]::InOut,
            [System.IO.Pipes.PipeOptions]::Asynchronous
        )
        $pipe.Connect(1500)
        $bytes = [System.Text.Encoding]::UTF8.GetBytes("update_prepare`n")
        $pipe.Write($bytes, 0, $bytes.Length)
        $pipe.Flush()

        $buffer = New-Object byte[] 64
        $readResult = $pipe.BeginRead($buffer, 0, $buffer.Length, $null, $null)
        if (-not $readResult.AsyncWaitHandle.WaitOne(1500)) {
            Write-Warning "Could not prepare the running app for update: command server timeout."
            return "timeout"
        }
        $count = $pipe.EndRead($readResult)
        if ($count -le 0) {
            Write-Warning "Could not prepare the running app for update: empty response."
            return "failed"
        }
        $response = [System.Text.Encoding]::UTF8.GetString($buffer, 0, $count).Trim().ToLowerInvariant()
        if ($response -notin @("ready", "busy", "failed")) {
            Write-Warning "Could not prepare the running app for update: invalid response '$response'."
            return "failed"
        }
        Write-Host "Update preparation: $response"
        return $response
    } catch {
        Write-Warning "Could not prepare the running app for update: $_"
        return "failed"
    } finally {
        if ($readResult -and $readResult.AsyncWaitHandle) {
            $readResult.AsyncWaitHandle.Dispose()
        }
        if ($pipe) {
            $pipe.Dispose()
        }
    }
}

function Wait-UpdateLogoutEvent {
    param([int]$ExpectedProcessId, [int]$TimeoutSeconds = 300)

    $waitClock = [System.Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        # Recheck identity before every handshake; never prepare a replacement GUI.
        $currentGui = @(Get-RunningDutyGuiProcesses)
        if ($currentGui.Count -ne 1 -or $ExpectedProcessId -le 0 -or
            [int]$currentGui[0].ProcessId -ne $ExpectedProcessId -or
            -not (Test-IsQtDutyGuiProcess -Process $currentGui[0])) {
            Set-GuiCloseFailure -Code "gui_process_changed" -Reason "等待交握時 GUI 程序已改變" -ExpectedProcessId $ExpectedProcessId -ObservedCount $currentGui.Count -ObservedProcesses $currentGui -WaitedMs $waitClock.ElapsedMilliseconds
            return "failed"
        }
        $result = Send-UpdateLogoutEvent
        if ($result -ne "busy") {
            return $result
        }
        if ($waitClock.Elapsed.TotalSeconds -ge $TimeoutSeconds) {
            return "busy_timeout"
        }
        Write-UpdateProgress -Phase "waiting_idle" -Percent 58
        Start-Sleep -Seconds 2
    }
}

function Stop-RunningDutyGui {
    param(
        [object[]]$Processes = @(),
        [int]$ExpectedProcessId = 0,
        [switch]$Ready,
        [ValidateRange(0, 300)][int]$ExitTimeoutSeconds = 60
    )

    $script:guiCloseFailure = $null
    $clock = [System.Diagnostics.Stopwatch]::StartNew()
    if (-not $Ready) {
        Set-GuiCloseFailure -Code "handshake_not_ready" -Reason "尚未取得 GUI 可更新回覆" -ExpectedProcessId $ExpectedProcessId
        return $false
    }
    $processes = @($Processes)
    if ($processes.Count -ne 1 -or $ExpectedProcessId -le 0 -or
        -not (Test-IsQtDutyGuiProcess -Process $processes[0]) -or
        [int]$processes[0].ProcessId -ne $ExpectedProcessId) {
        Set-GuiCloseFailure -Code "gui_identity_invalid" -Reason "原 GUI 身分或數量不符合更新條件" -ExpectedProcessId $ExpectedProcessId -ObservedCount $processes.Count -ObservedProcesses $processes
        return $false
    }

    $original = $null
    $observedCount = -1
    try {
        try {
            # Retain the process handle while waiting; never stop a replacement PID.
            $original = [System.Diagnostics.Process]::GetProcessById($ExpectedProcessId)
            if (-not $original.HasExited) { [void]$original.Handle }
        } catch [System.ArgumentException] {
            # It may have exited between its ready response and this check.
        } catch [System.InvalidOperationException] {
            if (-not $original -or -not $original.HasExited) { throw }
        }
        while ($true) {
            try {
                $current = @(Get-RunningDutyGuiProcesses)
            } catch {
                Set-GuiCloseFailure -Code "gui_query_failed" -Reason "無法查詢 GUI 程序" -ExpectedProcessId $ExpectedProcessId -WaitedMs $clock.ElapsedMilliseconds -ExceptionType $_.Exception.GetType().FullName
                return $false
            }
            $observedCount = $current.Count
            if ($current.Count -gt 1 -or ($current.Count -eq 1 -and
                ([int]$current[0].ProcessId -ne $ExpectedProcessId -or
                 -not (Test-IsQtDutyGuiProcess -Process $current[0])))) {
                Set-GuiCloseFailure -Code "gui_process_changed" -Reason "等待退出時出現其他或無法確認身分的 GUI" -ExpectedProcessId $ExpectedProcessId -ObservedCount $observedCount -ObservedProcesses $current -WaitedMs $clock.ElapsedMilliseconds
                return $false
            }
            $exited = $null -eq $original -or $original.HasExited
            if ($exited -and $current.Count -eq 0) {
                Write-Host "The handshaken SinpoSmart process $ExpectedProcessId exited cleanly."
                return $true
            }
            if ($clock.Elapsed.TotalSeconds -ge $ExitTimeoutSeconds) {
                Set-GuiCloseFailure -Code "gui_exit_timeout" -Reason "等待舊 GUI 自然退出逾時，未套用更新檔案" -ExpectedProcessId $ExpectedProcessId -ObservedCount $observedCount -ObservedProcesses $current -WaitedMs $clock.ElapsedMilliseconds
                return $false
            }
            # CIM may temporarily lose the command line during shutdown. Wait for
            # the same process to finish instead of interpreting that gap as failure.
            if ($original -and -not $exited) {
                [void]$original.WaitForExit(250)
            } else {
                Start-Sleep -Milliseconds 250
            }
        }
    } catch {
        Set-GuiCloseFailure -Code "gui_exit_check_failed" -Reason "無法確認舊 GUI 是否已退出" -ExpectedProcessId $ExpectedProcessId -ObservedCount $observedCount -WaitedMs $clock.ElapsedMilliseconds -ExceptionType $_.Exception.GetType().FullName
        return $false
    } finally {
        if ($original) { $original.Dispose() }
    }
}

function Set-GuiCloseFailure {
    param(
        [string]$Code, [string]$Reason, [int]$ExpectedProcessId = 0,
        [int]$ObservedCount = -1, [long]$WaitedMs = 0, [string]$ExceptionType = "",
        [object[]]$ObservedProcesses = @()
    )

    # Numeric IDs and fixed labels only. Do not serialize command lines or paths.
    $observed = @(foreach ($process in ($ObservedProcesses | Select-Object -First 4)) {
        $token = Get-DutyGuiEntrypointToken -Process $process
        if (-not $token) { continue }
        $image = ([string]$process.Name).ToLowerInvariant()
        if ($image -notin @("pythonw.exe", "python.exe", "pyw.exe", "py.exe", "cmd.exe", "powershell.exe", "pwsh.exe")) {
            $image = "other"
        }
        [ordered]@{
            pid = [long]$process.ProcessId; parent_pid = [long]$process.ParentProcessId
            image = $image; entrypoint = if ($token -match '\.pyw$') { "duty_gui.pyw" } else { "duty_gui.py" }
        }
    })
    $detail = "關閉舊值班台失敗：$Reason [$Code]；原 PID=$ExpectedProcessId；GUI 數=$ObservedCount；等待=$WaitedMs 毫秒"
    if ($ExceptionType) { $detail += "；例外類別=$ExceptionType" }
    if ($observed.Count) {
        $candidates = $observed | ForEach-Object { "$($_.pid)/$($_.parent_pid) $($_.image) $($_.entrypoint)" }
        $detail += "；候選 PID/父 PID=$($candidates -join ', ')"
    }
    $script:guiCloseFailure = [ordered]@{
        code = $Code; expected_pid = $ExpectedProcessId; observed_count = $ObservedCount
        waited_ms = $WaitedMs; exception_type = $ExceptionType; detail = $detail
        observed_processes = $observed
    }
    Write-Warning $detail
}

function Invoke-HiddenProcess {
    param([string]$FileName, [string]$Arguments, [int]$TimeoutSeconds = 180, [string]$ProgressPhase = "", [int]$ProgressPercent = 85)

    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FileName
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $packageDir
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $info.EnvironmentVariables["PYTHONUTF8"] = "1"
    $process = [System.Diagnostics.Process]::Start($info)
    try {
        $buffers = @((New-Object System.Text.StringBuilder), (New-Object System.Text.StringBuilder))
        $readers = @($process.StandardOutput, $process.StandardError)
        $pending = @($readers[0].ReadLineAsync(), $readers[1].ReadLineAsync())
        $clock = [System.Diagnostics.Stopwatch]::StartNew()
        $lastHeartbeat = -1
        while ($null -ne $pending[0] -or $null -ne $pending[1] -or -not $process.HasExited) {
            for ($i = 0; $i -lt 2; $i++) {
                if ($null -ne $pending[$i] -and $pending[$i].IsCompleted) {
                    $line = $pending[$i].GetAwaiter().GetResult()
                    if ($null -eq $line) {
                        $pending[$i] = $null
                    } else {
                        [void]$buffers[$i].AppendLine($line)
                        if ($ProgressPhase) { [Console]::Out.WriteLine($line) }
                        $pending[$i] = $readers[$i].ReadLineAsync()
                    }
                }
            }
            $elapsed = [int]$clock.Elapsed.TotalSeconds
            if ($ProgressPhase -and $elapsed -gt $lastHeartbeat) {
                Write-UpdateProgress -Phase $ProgressPhase -Percent $ProgressPercent -ElapsedSeconds $elapsed
                $lastHeartbeat = $elapsed
            }
            if ($clock.Elapsed.TotalSeconds -ge $TimeoutSeconds) {
                $killInfo = New-Object System.Diagnostics.ProcessStartInfo
                $killInfo.FileName = "taskkill.exe"
                $killInfo.Arguments = "/PID $($process.Id) /T /F"
                $killInfo.UseShellExecute = $false
                $killInfo.CreateNoWindow = $true
                $killer = [System.Diagnostics.Process]::Start($killInfo)
                try { [void]$killer.WaitForExit(5000) } finally { $killer.Dispose() }
                throw "Environment preparation timed out after $TimeoutSeconds seconds. See installer.log for the last installation output."
            }
            Start-Sleep -Milliseconds 20
        }
        $process.WaitForExit()
        return [pscustomobject]@{ ExitCode = $process.ExitCode; Output = $buffers[0].ToString(); Error = $buffers[1].ToString() }
    } finally {
        $process.Dispose()
    }
}

function Start-DutyGui {
    try {
        $entrypoint = Join-Path $packageDir "duty_gui.pyw"
        if (-not (Test-Path -LiteralPath $entrypoint -PathType Leaf)) {
            Write-Warning "Could not restart app because the PySide6/QML entrypoint duty_gui.pyw was not found."
            return $false
        }

        $python = Get-WinPythonExe

        $startInfo = New-Object System.Diagnostics.ProcessStartInfo
        $startInfo.FileName = $python
        $startInfo.Arguments = [char]34 + $entrypoint + [char]34
        $startInfo.WorkingDirectory = $packageDir
        $startInfo.UseShellExecute = $false
        $startInfo.CreateNoWindow = $true
        $startedProcess = [System.Diagnostics.Process]::Start($startInfo)
        $script:restartedProcessId = $startedProcess.Id
        $startedProcess.Dispose()
        Write-Host "Restarted SinpoSmart app."
        return $true
    } catch {
        Write-Warning "Could not restart SinpoSmart app: $_"
        return $false
    }
}

function Restart-DutyGuiIfRunning {
    param(
        [object[]]$Processes = @(),
        [int]$ExpectedProcessId = 0,
        [switch]$Ready
    )

    if (Stop-RunningDutyGui -Processes $Processes -ExpectedProcessId $ExpectedProcessId -Ready:$Ready) {
        return [bool](Start-DutyGui)
    }
    return $false
}

function Get-WinPythonExe {
    $finder = Join-Path $packageDir "find_winpython.ps1"
    $python = ""
    if (Test-Path -LiteralPath $finder -PathType Leaf) {
        $finderCommand = '[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); & ''' + $finder.Replace("'", "''") + "'"
        $encodedFinder = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes($finderCommand))
        $found = Invoke-HiddenProcess -FileName "powershell" -Arguments ("-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand " + $encodedFinder)
        if ($found.ExitCode -eq 0) { $python = ($found.Output -split "`r?`n")[0].Trim() }
    }
    if (-not $python) {
        throw "WinPython python.exe was not found. Set WINPYTHON_DIR or place WinPython beside the package."
    }
    return [string]$python
}

function Invoke-SetupAfterUpdate {
    $requirementsPath = Join-Path $packageDir "requirements.txt"
    if (-not (Test-Path -LiteralPath $requirementsPath -PathType Leaf)) {
        Write-Warning "Skipped setup because requirements.txt was not found."
        return
    }

    $python = Get-WinPythonExe
    Push-Location $packageDir
    try {
        Write-UpdateProgress -Phase "setup" -Percent 85
        Write-Host "Installing or refreshing Python requirements..."
        $setup = Invoke-HiddenProcess -FileName $python -Arguments ('-u -m pip install --disable-pip-version-check --no-input --progress-bar off --timeout 30 --retries 2 -r "{0}"' -f $requirementsPath) -TimeoutSeconds 1200 -ProgressPhase "setup"
        if ($setup.ExitCode -ne 0) {
            throw "pip install failed with exit code $($setup.ExitCode)."
        }

        $environmentCheck = Join-Path $packageDir "check_environment.py"
        if (Test-Path -LiteralPath $environmentCheck -PathType Leaf) {
            Write-UpdateProgress -Phase "environment" -Percent 92
            Write-Host "Running environment check..."
            $checked = Invoke-HiddenProcess -FileName $python -Arguments ('-u "{0}"' -f $environmentCheck) -TimeoutSeconds 180 -ProgressPhase "environment" -ProgressPercent 92
            if ($checked.ExitCode -ne 0) {
                throw "Environment check failed with exit code $($checked.ExitCode)."
            }
        }
    } finally {
        Pop-Location
    }
}

function Copy-UpdateTree {
    param(
        [string]$SourceDir,
        [string]$DestDir
    )

    $slash = [string][char]92
    $sourceRoot = $SourceDir.TrimEnd([char]92) + $slash
    $updateFiles = @(Get-ChildItem -LiteralPath $SourceDir -Recurse -File -Force)
    $copiedFiles = 0
    $updateFiles | ForEach-Object {
        $relative = $_.FullName.Substring($sourceRoot.Length)
        $target = Join-Path $DestDir $relative
        if (Test-SkipPackagePath -RelativePath $relative) {
            Write-Host "Skipped local-only file: $relative"
            return
        }
        if (($preserveIfExistsFiles -contains $relative) -and (Test-Path -LiteralPath $target)) {
            Write-Host "Preserved local file: $relative"
            return
        }

        $targetDir = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $targetDir)) {
            New-Item -ItemType Directory -Path $targetDir | Out-Null
        }
        Copy-Item -LiteralPath $_.FullName -Destination $target -Force
        $copiedFiles += 1
        Write-UpdateProgress -Phase "installing" -Percent (60 + [int][Math]::Floor(20 * $copiedFiles / [Math]::Max(1, $updateFiles.Count)))
        Write-Host "Updated: $relative"
    }
}

function Test-LegacyTkScript {
    param([string]$Path)

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $false
    }
    try {
        $source = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
        return $source -match "(?im)^\s*(import\s+tkinter|from\s+tkinter\s+import|import\s+customtkinter)"
    } catch {
        Write-Warning "Could not inspect retired Tk fallback: $Path"
        return $false
    }
}

function Move-LegacyTkFallbacks {
    param([string]$PackageDir)

    $legacyDir = Join-Path $PackageDir "legacy_tk"
    $moves = @(
        @{ Source = "duty_gui.py"; Destination = "duty_gui.py" },
        @{ Source = "duty_sheet_automation.py"; Destination = "duty_sheet_automation.py" },
        @{ Source = "daily_vehicle_automation.py"; Destination = "daily_vehicle_automation.py" },
        @{ Source = "rescue_video\救護影片分類GUI.py"; Destination = "rescue_video_gui.py" }
    )

    foreach ($move in $moves) {
        $source = Join-Path $PackageDir $move.Source
        if (-not (Test-LegacyTkScript -Path $source)) {
            continue
        }

        $target = Join-Path $legacyDir $move.Destination
        if (Test-Path -LiteralPath $target) {
            $target = Join-Path $legacyDir (Join-Path (Join-Path "migration_backup" $stamp) $move.Destination)
        }
        $targetDir = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $targetDir)) {
            New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
        }
        Move-Item -LiteralPath $source -Destination $target
        Write-Host "Moved retired Tk fallback: $($move.Source) -> $target"
    }
}

function New-PackageBackup {
    param(
        [string]$SourceDir,
        [string]$BackupZip,
        [string]$StageDir
    )

    if (Test-Path -LiteralPath $StageDir) {
        Remove-Item -LiteralPath $StageDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $StageDir -Force | Out-Null

    $backupFiles = @(
        "VERSION.txt",
        "update_package.ps1",
        "setup_shared_credentials.ps1",
        "UPDATE_PACKAGE.bat",
        "RUN_DUTY_GUI_WINPYTHON.bat",
        "RUN_DUTY_GUI_WINPYTHON.vbs",
        "duty_gui.py",
        "duty_gui.pyw",
        "duty_sheet_automation.py",
        "daily_vehicle_automation.py",
        "rest_time_automation.py",
        "duty_sheet_legacy\sinposmart_1.py",
        "rescue_video\救護影片分類GUI.py",
        "rescue_video\classify_rescue_video.py",
        "rescue_video\rescue_video_core.py",
        "duty_rehearsal.py",
        "compare_rehearsal_records.py",
        "check_environment.py",
        "requirements.txt",
        "work_log_defaults.json"
    )
    $backupDirectories = @(
        "app_core",
        "qt_app",
        "legacy_tk"
    )

    $copied = 0
    foreach ($relative in $backupFiles) {
        if (Test-SkipPackagePath -RelativePath $relative) {
            continue
        }
        $source = Join-Path $SourceDir $relative
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
            continue
        }

        $target = Join-Path $StageDir $relative
        $targetDir = Split-Path -Parent $target
        if (-not (Test-Path -LiteralPath $targetDir)) {
            New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
        }
        Copy-Item -LiteralPath $source -Destination $target -Force
        $copied += 1
    }

    foreach ($relativeDirectory in $backupDirectories) {
        $sourceDirectory = Join-Path $SourceDir $relativeDirectory
        if (-not (Test-Path -LiteralPath $sourceDirectory -PathType Container)) {
            continue
        }
        $sourceRoot = $SourceDir.TrimEnd([char]92) + [string][char]92
        foreach ($sourceFile in @(Get-ChildItem -LiteralPath $sourceDirectory -Recurse -File -Force)) {
            $relative = $sourceFile.FullName.Substring($sourceRoot.Length)
            if (Test-SkipPackagePath -RelativePath $relative) {
                continue
            }
            $target = Join-Path $StageDir $relative
            $targetDir = Split-Path -Parent $target
            if (-not (Test-Path -LiteralPath $targetDir)) {
                New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
            }
            Copy-Item -LiteralPath $sourceFile.FullName -Destination $target -Force
            $copied += 1
        }
    }

    $manifestPath = Join-Path $StageDir "backup-manifest.txt"
    @(
        "Created: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')",
        "Source: $SourceDir",
        "Files: $copied",
        "Directories: $($backupDirectories -join ', ')",
        "",
        ($backupFiles -join [Environment]::NewLine)
    ) | Set-Content -LiteralPath $manifestPath -Encoding UTF8

    Compress-Archive -LiteralPath (Join-Path $StageDir "*") -DestinationPath $BackupZip -Force
    Write-Host "Backup completed: $copied files"
}

function Write-RemoteStageManifest {
    param(
        [string]$Status,
        [string]$RemoteVersion,
        [string]$RemoteSha256,
        [string]$InstalledVersion = "",
        [string]$Detail = ""
    )

    if (-not $stagingDir) {
        throw "Remote update staging path is unavailable."
    }
    New-Item -ItemType Directory -Path $stagingDir -Force | Out-Null
    $manifest = [ordered]@{
        schema_version = 1
        request_id = $RequestId
        package_dir = $packageDir
        status = $Status
        remote_version = $RemoteVersion
        remote_sha256 = $RemoteSha256
        installed_version = $InstalledVersion
        detail = $Detail
        updated_at = (Get-Date).ToString("o")
    }
    if ($Status -eq "failed" -and $script:guiCloseFailure) {
        $manifest.close_failure = $script:guiCloseFailure
    }
    $tempManifestPath = Join-Path $stagingDir ".manifest.$([guid]::NewGuid().ToString('N')).tmp"
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $tempManifestPath -Encoding UTF8
    Move-Item -LiteralPath $tempManifestPath -Destination $stagingManifestPath -Force
}

function Add-PendingUpdateNotice {
    param([string]$Version)

    try {
        if (-not $Version) {
            return
        }
        $noticeRoot = Join-Path $env:LOCALAPPDATA "SinpoSmart"
        New-Item -ItemType Directory -Path $noticeRoot -Force | Out-Null
        $noticePath = Join-Path $noticeRoot "pending_update_notice.json"
        $pendingVersions = @()
        $pendingReleases = @()
        $lastSeenVersion = ""
        if (Test-Path -LiteralPath $noticePath -PathType Leaf) {
            try {
                $existingNotice = Get-Content -LiteralPath $noticePath -Raw -Encoding UTF8 | ConvertFrom-Json
                $lastSeenVersion = [string]$existingNotice.last_seen_version
                if ($existingNotice.pending_versions) {
                    $pendingVersions = @($existingNotice.pending_versions | ForEach-Object { [string]$_ })
                }
                if ($existingNotice.pending_releases) {
                    $pendingReleases = @($existingNotice.pending_releases)
                }
            } catch {
                Write-Warning "Could not read the previous pending update notice."
            }
        }
        if ($pendingVersions -notcontains $Version) {
            $pendingVersions += $Version
        }
        $historyPath = Join-Path $packageDir "update_history.json"
        if (Test-Path -LiteralPath $historyPath -PathType Leaf) {
            try {
                $history = Get-Content -LiteralPath $historyPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $releaseNote = @($history.releases | Where-Object { [string]$_.version -eq $Version } | Select-Object -First 1)
                if ($releaseNote.Count -gt 0 -and -not ($pendingReleases | Where-Object { [string]$_.version -eq $Version })) {
                    $pendingReleases += $releaseNote[0]
                }
            } catch {
                Write-Warning "Could not read this release's update summary."
            }
        }
        $notice = [ordered]@{
            schema_version = 1
            last_seen_version = $lastSeenVersion
            pending_versions = @($pendingVersions)
            pending_releases = @($pendingReleases)
            updated_at = (Get-Date).ToString("o")
        }
        $tempNoticePath = Join-Path $noticeRoot ".pending_update_notice.$([guid]::NewGuid().ToString('N')).tmp"
        $notice | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $tempNoticePath -Encoding UTF8
        Move-Item -LiteralPath $tempNoticePath -Destination $noticePath -Force
    } catch {
        Write-Warning "The update was installed, but the login notice could not be recorded: $($_.Exception.Message)"
    }
}

function Copy-RemoteStagePackage {
    param([string]$SourceDir)

    if (Test-Path -LiteralPath $stagingPackageDir) {
        Remove-Item -LiteralPath $stagingPackageDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $stagingPackageDir -Force | Out-Null
    Get-ChildItem -LiteralPath $SourceDir -Force | Copy-Item -Destination $stagingPackageDir -Recurse -Force
}

Write-UpdateProgress -Phase "checking" -Percent 2
if (-not (Test-Path -LiteralPath $localVersionPath)) {
    "0" | Set-Content -LiteralPath $localVersionPath -Encoding UTF8
}

$localVersion = (Get-Content -LiteralPath $localVersionPath -Raw -Encoding UTF8).Trim().TrimStart([char]0xFEFF)
$remoteVersion = ""
$remoteSha256 = ""
$sourceDir = ""
$stagedManifest = $null
if ($ApplyStaged) {
    if (-not (Test-Path -LiteralPath $stagingManifestPath -PathType Leaf)) {
        throw "Staged remote update manifest was not found."
    }
    try {
        $stagedManifest = Get-Content -LiteralPath $stagingManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        throw "Staged remote update manifest could not be read."
    }
    if ([string]$stagedManifest.request_id -ne $RequestId -or [string]$stagedManifest.package_dir -ne $packageDir) {
        throw "Staged remote update manifest does not belong to this package."
    }
    $remoteVersion = [string]$stagedManifest.remote_version
    $remoteSha256 = [string]$stagedManifest.remote_sha256
    $sourceDir = $stagingPackageDir
} else {
    $remoteVersion = Get-TextFromUrl -Url $remoteVersionUrl
    $remoteSha256 = Get-Sha256FromText -Text (Get-TextFromUrl -Url $remoteSha256Url)
}

if (-not (Test-VersionText -Version $localVersion -AllowZero)) {
    throw "Local VERSION.txt has an invalid version: $localVersion"
}
if (-not (Test-VersionText -Version $remoteVersion)) {
    throw "Remote VERSION.txt has an invalid version: $remoteVersion"
}

Write-Host "Local version : $localVersion"
Write-Host "Remote version: $remoteVersion"

if ([string]::CompareOrdinal($remoteVersion, $localVersion) -le 0) {
    Write-Host "Already up to date."
    if ($PrepareOnly -or $ApplyStaged) {
        Write-RemoteStageManifest -Status "up_to_date" -RemoteVersion $remoteVersion -RemoteSha256 $remoteSha256 -InstalledVersion $localVersion -Detail "值班台目前已是最新版本。"
        if ($stagingPackageDir -and (Test-Path -LiteralPath $stagingPackageDir)) {
            Remove-Item -LiteralPath $stagingPackageDir -Recurse -Force
        }
    }
    Write-UpdateProgress -Phase "current" -Percent 2
    exit 0
}

Write-Host "Update available: $localVersion -> $remoteVersion"
if (-not $AssumeYes) {
    $answer = Read-Host "Close running app, update, and restart now? (Y/N)"
    if ($answer -notmatch "^[Yy]") {
        Write-Host "Update cancelled."
        exit 0
    }
}

$wasRunning = $false
$guiStoppedForUpdate = $false
$guiRestarted = $false
try {
    if (-not $ApplyStaged) {
        New-Item -ItemType Directory -Path $tempDir | Out-Null
    }
    New-Item -ItemType Directory -Path $backupDir -Force | Out-Null

    if (-not $ApplyStaged) {
        Write-Host "Downloading update package..."
        Receive-UpdatePackage -Uri $remoteZipUrl -Destination $zipPath
        Write-UpdateProgress -Phase "verifying" -Percent 46

        if (-not (Test-Path -LiteralPath $zipPath) -or (Get-Item -LiteralPath $zipPath).Length -lt 1024) {
            throw "Downloaded package is missing or too small."
        }
        $downloadedSha256 = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($downloadedSha256 -ne $remoteSha256) {
            throw "Downloaded package SHA256 mismatch. Expected $remoteSha256 but got $downloadedSha256."
        }

        New-Item -ItemType Directory -Path $extractDir | Out-Null
        Write-UpdateProgress -Phase "extracting" -Percent 54
        Expand-Archive -LiteralPath $zipPath -DestinationPath $extractDir -Force

        $sourceDir = Get-ChildItem -LiteralPath $extractDir -Directory |
            Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName "duty_gui.pyw") } |
            Select-Object -First 1 -ExpandProperty FullName
        if (-not $sourceDir -and (Test-Path -LiteralPath (Join-Path $extractDir "duty_gui.pyw"))) {
            $sourceDir = $extractDir
        }
    }
    if (-not $sourceDir -or -not (Test-Path -LiteralPath $sourceDir -PathType Container)) {
        throw "Update zip does not contain a valid package folder."
    }

    $requiredQtPackageFiles = @(
        "duty_gui.py",
        "duty_gui.pyw",
        "update_history.json",
        "rest_time_automation.py",
        "duty_sheet_legacy\sinposmart_1.py",
        "rescue_video\classify_rescue_video.py",
        "rescue_video\rescue_video_core.py",
        "legacy_tk\duty_gui.py",
        "legacy_tk\duty_sheet_automation.py",
        "legacy_tk\daily_vehicle_automation.py",
        "legacy_tk\rest_time_dialogs.py",
        "legacy_tk\duty_sheet_window.py",
        "legacy_tk\rescue_video_gui.py",
        "legacy_tk\requirements.txt",
        "qt_app\main.py",
        "qt_app\qml\Main.qml",
        "qt_app\qml\components\AppleButton.qml",
        "qt_app\qml\components\AppleCheckBox.qml",
        "qt_app\qml\components\AppleComboBox.qml",
        "qt_app\qml\components\AppleDialog.qml",
        "qt_app\qml\components\AppleTabButton.qml",
        "qt_app\qml\components\AppleTextArea.qml",
        "qt_app\qml\components\AppleTextField.qml",
        "qt_app\qml\components\AuditSummaryCard.qml",
        "qt_app\qml\components\DataSectionTitle.qml",
        "qt_app\qml\components\DataTableCell.qml",
        "qt_app\qml\components\DangerButton.qml",
        "qt_app\qml\components\DutyActionButton.qml",
        "qt_app\qml\components\DutyTaskCard.qml",
        "qt_app\qml\components\DutyTaskStatusPill.qml",
        "qt_app\qml\components\FormFieldTitle.qml",
        "qt_app\qml\components\PrimaryButton.qml",
        "qt_app\qml\components\SettingsButton.qml",
        "qt_app\qml\components\StrongHeaderTitle.qml",
        "qt_app\qml\components\ToolAddButton.qml",
        "qt_app\qml\components\ToolBrowseButton.qml",
        "qt_app\qml\components\ToolCloseButton.qml",
        "qt_app\qml\components\ToolDateStepButton.qml",
        "qt_app\qml\components\ToolFieldLabel.qml",
        "qt_app\qml\components\ToolFormCard.qml",
        "qt_app\qml\components\ToolMonthCombo.qml",
        "qt_app\qml\components\ToolPanelContent.qml",
        "qt_app\qml\components\ToolPanelHeader.qml",
        "qt_app\qml\components\ToolPanelTitle.qml",
        "qt_app\qml\components\ToolRemoveButton.qml",
        "qt_app\qml\components\ToolRunButton.qml",
        "qt_app\qml\components\ToolSectionTitle.qml",
        "qt_app\qml\components\ToolSidePanel.qml",
        "qt_app\qml\components\ToolStatusBar.qml",
        "qt_app\qml\components\WorkLogValueControl.qml",
        "qt_app\qml\components\qmldir",
        "qt_app\qml\dialogs\AccountManagerWindow.qml",
        "qt_app\qml\dialogs\RescueVideoWindow.qml",
        "qt_app\qml\dialogs\ActionConfirmations.qml",
        "qt_app\qml\dialogs\ErrorDetailDialog.qml",
        "qt_app\qml\dialogs\UpdateProgressWindow.qml",
        "qt_app\qml\dialogs\UpdateHistoryDialog.qml",
        "qt_app\qml\dialogs\qmldir",
        "qt_app\qml\pages\DutySheetToolPanel.qml",
        "qt_app\qml\pages\RestTimeToolPanel.qml",
        "qt_app\qml\pages\MonthlyBaseToolPanel.qml",
        "qt_app\qml\pages\DailyVehicleToolPanel.qml",
        "qt_app\qml\pages\CivilpowerToolPanel.qml",
        "qt_app\qml\pages\AuditFilterPanel.qml",
        "qt_app\qml\pages\WorkLogSettingsPanel.qml",
        "qt_app\qml\pages\DutyQuickToolsPanel.qml",
        "qt_app\qml\pages\DutyOperationBar.qml",
        "qt_app\qml\pages\DutyTaskArea.qml",
        "qt_app\qml\pages\SessionHeader.qml",
        "qt_app\qml\pages\qmldir",
        "qt_app\qml\styles\Design.qml",
        "qt_app\qml\styles\qmldir",
        "qt_app\controllers\civilpower_controller.py",
        "qt_app\controllers\notice_collection_controller.py",
        "qt_app\workers\operational_sync_worker.py",
        "app_core\civilpower_service.py",
        "app_core\civilpower_automation.py",
        "app_core\notice_collection_service.py",
        "app_core\notice_collection_browser.py",
        "app_core\notice_collection_dom.js",
        "app_core\operational_sync_service.py",
        "app_core\rescue_worker_install.py",
        "app_core\credential_repository.py",
        "app_core\duty_sheet_service.py",
        "app_core\daily_vehicle_service.py",
        "app_core\rest_monthly_service.py",
        "app_core\rescue_video_service.py"
    )
    foreach ($relative in $requiredQtPackageFiles) {
        $requiredPath = Join-Path $sourceDir $relative
        if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
            throw "Update zip is missing required PySide6/QML file: $relative"
        }
    }

    $packageVersionPath = Join-Path $sourceDir "VERSION.txt"
    if (-not (Test-Path -LiteralPath $packageVersionPath -PathType Leaf)) {
        throw "Update zip does not contain VERSION.txt."
    }
    $packageVersion = (Get-Content -LiteralPath $packageVersionPath -Raw -Encoding UTF8).Trim().TrimStart([char]0xFEFF)
    if (-not (Test-VersionText -Version $packageVersion)) {
        throw "Update zip VERSION.txt has an invalid version: $packageVersion"
    }
    if ($packageVersion -ne $remoteVersion) {
        throw "Update version mismatch. Remote VERSION.txt is $remoteVersion but package VERSION.txt is $packageVersion."
    }

    if ($PrepareOnly) {
        Copy-RemoteStagePackage -SourceDir $sourceDir
        Write-RemoteStageManifest -Status "staged" -RemoteVersion $remoteVersion -RemoteSha256 $remoteSha256 -InstalledVersion $localVersion -Detail "更新套件已完成下載與驗證，等待交接登出套用。"
        Write-Host "Remote update package staged for request $RequestId."
        exit 0
    }

    $backupZip = Join-Path $backupDir "SinpoSmart-package-backup-$stamp.zip"
    Write-UpdateProgress -Phase "backup" -Percent 55
    Write-Host "Creating backup: $backupZip"
    $backupStageRoot = if ($ApplyStaged) { Join-Path $env:TEMP "SinpoSmartUpdate-$stamp-backup-stage" } else { Join-Path $tempDir "backup-stage" }
    New-PackageBackup -SourceDir $packageDir -BackupZip $backupZip -StageDir $backupStageRoot

    Write-UpdateProgress -Phase "closing" -Percent 58
    try {
        $runningDutyGuiProcesses = @(Get-RunningDutyGuiProcesses)
        if ($runningDutyGuiProcesses.Count -gt 1) {
            # A second launch may still be exiting after activating the running GUI.
            Start-Sleep -Seconds 2
            $runningDutyGuiProcesses = @(Get-RunningDutyGuiProcesses)
        }
    } catch {
        Set-GuiCloseFailure -Code "gui_query_failed" -Reason "無法查詢 GUI 程序" -ExceptionType $_.Exception.GetType().FullName
        throw $script:guiCloseFailure.detail
    }
    $wasRunning = $runningDutyGuiProcesses.Count -gt 0
    if ($wasRunning) {
        if ($runningDutyGuiProcesses.Count -ne 1) {
            Set-GuiCloseFailure -Code "gui_identity_invalid" -Reason "有多個 GUI，無法確認更新對象" -ObservedCount $runningDutyGuiProcesses.Count -ObservedProcesses $runningDutyGuiProcesses
            throw $script:guiCloseFailure.detail
        }
        $runningQtProcess = $runningDutyGuiProcesses[0]
        if (-not (Test-IsQtDutyGuiProcess -Process $runningQtProcess)) {
            Set-GuiCloseFailure -Code "gui_identity_invalid" -Reason "執行中的 GUI 不是可確認的 Qt 值班台" -ExpectedProcessId ([int]$runningQtProcess.ProcessId) -ObservedCount 1 -ObservedProcesses $runningDutyGuiProcesses
            throw $script:guiCloseFailure.detail
        }
        $handshakenProcessId = [int]$runningQtProcess.ProcessId
        try {
            $prepareResult = Wait-UpdateLogoutEvent -ExpectedProcessId $handshakenProcessId
        } catch {
            Set-GuiCloseFailure -Code "gui_query_failed" -Reason "等待可更新回覆時程序查詢失敗" -ExpectedProcessId $handshakenProcessId -ExceptionType $_.Exception.GetType().FullName
            throw $script:guiCloseFailure.detail
        }
        if ($prepareResult -eq "busy_timeout") {
            Set-GuiCloseFailure -Code "gui_busy_timeout" -Reason "更新等待超過 5 分鐘，工作仍未結束；已停止本次更新，原程式保持開啟。" -ExpectedProcessId $handshakenProcessId -ObservedCount 1 -WaitedMs 300000
            throw $script:guiCloseFailure.detail
        }
        if ($prepareResult -ne "ready") {
            if (-not $script:guiCloseFailure) {
                Set-GuiCloseFailure -Code "handshake_not_ready" -Reason "GUI 未回覆可更新（$prepareResult），保留原程式" -ExpectedProcessId $handshakenProcessId
            }
            throw $script:guiCloseFailure.detail
        }
        if (-not (Stop-RunningDutyGui -Processes $runningDutyGuiProcesses -Ready -ExpectedProcessId $handshakenProcessId)) {
            throw $script:guiCloseFailure.detail
        }
        $guiStoppedForUpdate = $true
    }
    Move-LegacyTkFallbacks -PackageDir $packageDir
    Write-UpdateProgress -Phase "installing" -Percent 60
    Copy-UpdateTree -SourceDir $sourceDir -DestDir $packageDir
    Write-UpdateProgress -Phase "setup" -Percent 82
    Invoke-SetupAfterUpdate
    $packageVersion | Set-Content -LiteralPath $localVersionPath -Encoding UTF8
    if ($wasRunning -or $RestartAfterUpdate) {
        Write-UpdateProgress -Phase "restarting" -Percent 95
        $guiRestarted = [bool](Start-DutyGui)
        if (-not $guiRestarted) {
            throw "Updated files were installed, but SinpoSmart could not restart."
        }
    }
    Add-PendingUpdateNotice -Version $packageVersion

    if ($ApplyStaged) {
        Write-RemoteStageManifest -Status "completed" -RemoteVersion $remoteVersion -RemoteSha256 $remoteSha256 -InstalledVersion $packageVersion -Detail "遠端更新已完成，值班台已重新啟動。"
        if ($stagingPackageDir -and (Test-Path -LiteralPath $stagingPackageDir)) {
            Remove-Item -LiteralPath $stagingPackageDir -Recurse -Force
        }
    }

    Write-UpdateProgress -Phase "installed" -Percent 98
    Write-Host "Update completed."
} catch {
    if ($RequestId) {
        try {
            Write-RemoteStageManifest -Status "failed" -RemoteVersion $remoteVersion -RemoteSha256 $remoteSha256 -InstalledVersion $localVersion -Detail ("遠端更新失敗：{0}" -f $_.Exception.Message)
        } catch {
            Write-Warning "Could not write remote update failure manifest: $($_.Exception.Message)"
        }
    }
    throw
} finally {
    if ($guiStoppedForUpdate -and -not $guiRestarted) {
        Write-Warning "Update did not complete after closing SinpoSmart; attempting to restart it."
        $guiRestarted = [bool](Start-DutyGui)
        if (-not $guiRestarted) {
            Write-Warning "SinpoSmart could not be restarted automatically."
        }
    }
    try {
        if (Test-Path -LiteralPath $tempDir) {
            Remove-Item -LiteralPath $tempDir -Recurse -Force
        }
    } catch {
        Write-Warning "Could not remove temporary update folder: $tempDir"
    }
}
