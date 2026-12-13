param([Parameter(Mandatory)][string]$OutputDir, [Parameter(Mandatory)][string]$Version)
$ErrorActionPreference = 'Stop'
@'
import hashlib, json, re, sys, zipfile
from pathlib import Path
root = next(Path(sys.argv[1]).glob("WinPython_*"))
dest = Path(sys.argv[2])
version = sys.argv[3]
assert re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}",version)
dest.mkdir(exist_ok=True,parents=True)
target = dest / "overtime-worker.zip"
with zipfile.ZipFile(target,"w") as archive:
    for name in ("qt_app/overtime_dialog.py","app_core/overtime.py","app_core/overtime_browser.py"):
        data = (root / name).read_bytes().replace(b"\r\n",b"\n")
        compile(data,name,"exec")
        if name.startswith("qt_app"):
            assert f'WORKER_VERSION = "{version}"'.encode() in data
        archive.writestr(zipfile.ZipInfo(name),data,compress_type=zipfile.ZIP_DEFLATED)
digest = hashlib.sha256(target.read_bytes()).hexdigest()
(dest / (target.name+".sha256.txt")).write_bytes((digest+"  "+target.name+"\n").encode())
(dest / "worker_release.json").write_text(json.dumps(dict(version=version,sha256=digest)),encoding="utf-8")
print(version,digest)
'@ | py -X utf8 - (Split-Path $PSScriptRoot -Parent) $OutputDir $Version
if ($LASTEXITCODE) { throw 'Worker build failed' }
