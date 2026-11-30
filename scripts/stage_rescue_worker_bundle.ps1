[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PackageDirectory,

    [Parameter(Mandatory)]
    [string]$WorkerArchive
)

$ErrorActionPreference = "Stop"
$manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot "rescue_worker_bundle.json") -Raw | ConvertFrom-Json
$source = (Resolve-Path -LiteralPath $WorkerArchive).Path
$sha256 = (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
if ($sha256 -ne $manifest.sha256) {
    throw "Rescue Worker archive SHA-256 does not match the pinned release."
}

$package = (Resolve-Path -LiteralPath $PackageDirectory).Path
if (-not (Test-Path -LiteralPath (Join-Path $package "duty_gui.pyw") -PathType Leaf)) {
    throw "PackageDirectory must be the prepared duty GUI package."
}
$target = Join-Path $package "rescue_worker_bundle"
if (Test-Path -LiteralPath $target) { throw "The staging package already contains a rescue Worker bundle." }

Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($source)
try {
    $files = [Collections.Generic.Dictionary[string,IO.Compression.ZipArchiveEntry]]::new(
        [StringComparer]::OrdinalIgnoreCase
    )
    $blocked = @(".env", "saved_login.json", "notice_login.json", "local_data", "artifacts",
                 "runtime_outputs", "logs", "snapshots", "tmp", "__pycache__")
    $rootName = ""
    foreach ($entry in $archive.Entries) {
        $name = $entry.FullName.Replace("\", "/")
        if ($name.EndsWith("/")) { continue }
        $parts = $name.Split("/")
        if ($parts.Count -lt 2 -or $parts[0] -notlike "WinPython_*" -or
            ($parts | Where-Object { $_ -in @("", ".", "..") -or $_ -match '[:*?"<>|]|[. ]$' }) -or
            ($parts | Where-Object { $_ -in $blocked -or ($_ -like ".env.*" -and $_ -ne ".env.example") })) {
            throw "Unexpected path in the Worker archive."
        }
        if ($rootName -and $parts[0] -ne $rootName) { throw "The Worker archive has multiple roots." }
        $rootName = $parts[0]
        $relative = ($parts | Select-Object -Skip 1) -join "/"
        $files.Add($relative, $entry)
    }
    foreach ($required in @("VERSION.txt", ".env.example", "requirements.txt", "worker_gui.py",
                             "RUN_WORKER_GUI_WINPYTHON.vbs")) {
        if (-not $files.ContainsKey($required)) { throw "Missing Worker archive file: $required" }
    }
    $reader = [IO.StreamReader]::new($files["VERSION.txt"].Open())
    try { $version = $reader.ReadToEnd().Trim() } finally { $reader.Dispose() }
    if ($version -ne $manifest.version) { throw "The Worker archive version does not match the manifest." }

    New-Item -ItemType Directory -Path $target | Out-Null
    foreach ($file in $files.GetEnumerator()) {
        $destination = Join-Path $target $file.Key
        [IO.Directory]::CreateDirectory((Split-Path -Parent $destination)) | Out-Null
        [IO.Compression.ZipFileExtensions]::ExtractToFile($file.Value, $destination)
    }
    Write-Output "Bundled rescue Worker $version ($($files.Count) files)."
}
finally {
    $archive.Dispose()
}
