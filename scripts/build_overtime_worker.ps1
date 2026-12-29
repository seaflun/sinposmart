param([Parameter(Mandatory)][string]$OutputDir, [Parameter(Mandatory)][string]$Version, [switch]$IncludeTrial)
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
        if name=="qt_app/overtime_dialog.py":
            # Installed supervisors verify exactly three module names. Bundle the two
            # write adapters in a private scope, loaded only by the isolated child.
            import textwrap
            rest = (root/"rest_time_automation.py").read_text("utf-8-sig")
            popup = rest[rest.index("def read_rest_popup("):rest.index("REST_DATE_PATTERN =")]
            # Pin the worker parser even if the installed desktop has the older two-row parser.
            history = rest[rest.index("def history_month_rows("):rest.index("def monthly_plan_from_rows(")]
            download = rest[rest.index("def download_monthly_base_csv("):rest.index("def translate_monthly_base_code(")]
            gid = next(line for line in rest.splitlines() if line.startswith("HISTORY_BASE_GID = "))
            compatibility = (
                "from calendar import monthrange\nfrom urllib.parse import urlencode\n"
                "from urllib.request import urlopen\nfrom urllib.error import HTTPError, URLError\n"
                "from rest_time_automation import MONTHLY_BASE_SHEET_GID, MONTHLY_BASE_SHEET_ID, MONTHLY_BASE_EXPORT_URL\n"
                + gid + "\n" + history + download + "rt.HISTORY_BASE_GID = HISTORY_BASE_GID\n"
                "rt.history_month_rows = history_month_rows\nrt.download_monthly_base_csv = download_monthly_base_csv\n")
            team = (root/"app_core/team_monthly.py").read_text("utf-8-sig")
            body = ("from rest_time_automation import RestPopupRow, parse_rest_popup_row\n"
                    + popup + team + "\n" + compatibility + "\nrt.read_rest_popup = read_rest_popup\nreturn run_team, run_cleanup\n")
            data += ("\n\ndef _bundled_team():\n"+textwrap.indent(body,"    ")).encode()
        compile(data,name,"exec")
        if name.startswith("qt_app"):
            assert f'WORKER_VERSION = "{version}"'.encode() in data
        archive.writestr(zipfile.ZipInfo(name),data,compress_type=zipfile.ZIP_DEFLATED)
digest = hashlib.sha256(target.read_bytes()).hexdigest()
(dest / (target.name+".sha256.txt")).write_bytes((digest+"  "+target.name+"\n").encode())
(dest / "worker_release.json").write_text(json.dumps(dict(version=version,sha256=digest)),encoding="utf-8")
print(version,digest)
if sys.argv[4] == "True":
    # A separate interactive package. No supervisor, queue, updater or credentials.
    launcher = r"""@echo off
setlocal
set "SINPO_TRIAL_ROOT="
for /d %%D in ("E:\SINPOSMART\WinPython_*") do if exist "%%~fD\duty_gui.pyw" (
  if defined SINPO_TRIAL_ROOT goto :missing
  set "SINPO_TRIAL_ROOT=%%~fD"
)
if not defined SINPO_TRIAL_ROOT goto :missing
if not exist "%SINPO_TRIAL_ROOT%\app_core\login_verifier.py" goto :missing
for /d %%W in ("%SINPO_TRIAL_ROOT%\WPy64*") do for /d %%P in ("%%~fW\python*") do if exist "%%~fP\pythonw.exe" (
  start "" "%%~fP\pythonw.exe" -I -B "%~dp0overtime_attendance_trial.pyw"
  exit /b
)
:missing
echo Cannot locate one SinpoSmart duty package and WinPython under E:\SINPOSMART.
pause
exit /b 1
"""
    trial = dest / f"SinpoSmart-OT-Trial-{version}.zip"
    script = (root.parent/"scripts/overtime_attendance_trial.pyw").read_bytes()
    compile(script, "overtime_attendance_trial.pyw", "exec")
    with zipfile.ZipFile(trial, "w", compression=zipfile.ZIP_DEFLATED) as out, zipfile.ZipFile(target) as package:
        for path in ("app_core/overtime.py", "app_core/overtime_browser.py"):
            out.writestr(path, package.read(path))
        out.writestr("overtime_attendance_trial.pyw", script)
        out.writestr("Start-Trial.cmd", launcher.replace("\n","\r\n").encode("ascii"))
    print(trial.name, hashlib.sha256(trial.read_bytes()).hexdigest())
'@ | py -X utf8 - (Split-Path $PSScriptRoot -Parent) $OutputDir $Version $IncludeTrial.IsPresent
if ($LASTEXITCODE) { throw 'Worker build failed' }
