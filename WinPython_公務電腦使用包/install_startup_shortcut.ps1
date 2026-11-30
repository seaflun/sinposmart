param([switch]$CheckOnly)

$ErrorActionPreference = "Stop"

$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$launcherCandidates = @(
    (Join-Path $projectDir "RUN_DUTY_GUI_WINPYTHON.vbs")
)
$launcher = $launcherCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $launcher) {
    throw "Cannot find a no-console launcher in $projectDir"
}

$startupDir = [Environment]::GetFolderPath("Startup")
if (-not $startupDir) {
    throw "Cannot locate the startup folder for the current Windows user."
}
$shortcutPath = Join-Path $startupDir "SinpoSmart.lnk"
$exists = Test-Path -LiteralPath $shortcutPath -PathType Leaf
if ($CheckOnly -and -not $exists) {
    exit 3
}

$iconPath = Join-Path $projectDir "duty_tray_icon.ico"

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$targetPath = Join-Path $env:WINDIR "System32\wscript.exe"
$arguments = '"' + $launcher + '"'
if ($exists -and
    $shortcut.TargetPath -eq $targetPath -and $shortcut.Arguments -eq $arguments -and
    $shortcut.WorkingDirectory -eq $projectDir) {
    return
}
if ($CheckOnly) {
    exit 4
}

$shortcut.TargetPath = $targetPath
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $projectDir
$shortcut.Description = "Start SinpoSmart duty automation after Windows login"
if (Test-Path -LiteralPath $iconPath) {
    $shortcut.IconLocation = $iconPath
}
$shortcut.Save()

Write-Host "Installed startup shortcut:"
Write-Host $shortcutPath
