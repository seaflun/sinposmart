param(
    [Parameter(Mandatory)][string]$Package,
    [string]$TargetCommitish = "HEAD"
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$commit = git -C $root rev-parse --verify --end-of-options "$TargetCommitish^{commit}"
if ($LASTEXITCODE -ne 0) { throw "Release requires a local Git commit." }
$zip = (Resolve-Path -LiteralPath $Package).Path
@'
from pathlib import Path
import ast, hashlib, json, re, subprocess, sys, zipfile

def check_python_member(name, raw):
    """Reject syntax failures and accidental shadowing of undecorated definitions."""
    tree = compile(raw, name, "exec", flags=ast.PyCF_ONLY_AST)
    compile(tree, name, "exec")
    scopes = [tree] + [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    for scope in scopes:
        seen = {}
        for node in scope.body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.decorator_list:
                continue
            if node.name in seen:
                raise ValueError(f"{name}: duplicate {node.name} at {seen[node.name]} and {node.lineno}")
            seen[node.name] = node.lineno


def verify_git_package(root, archive, ref):
    """Compare ZIP members to a fixed Git object without checking out its files."""
    prefix = "WinPython_公務電腦使用包/"
    if not re.fullmatch("[0-9a-fA-F]{40}", ref):
        raise ValueError("Expected a full Git object ID")
    listing = subprocess.check_output(
        ["git", "-C", str(root), "ls-tree", "-rz", ref, "--", prefix]
    ).decode("utf-8")
    blobs = {}
    for line in listing.rstrip("\0").split("\0"):
        meta, name = line.split("\t", 1)
        mode, kind, digest = meta.split()
        if mode not in ("100644", "100755") or kind != "blob":
            raise ValueError("Unexpected Git file type")
        blobs[name] = digest
    names = archive.namelist()
    if len(names) != len(set(names)):
        raise ValueError("Duplicate ZIP entry")
    for local in ("duty_sheet_legacy/config.json", "rest_time_automation_config.json"):
        blobs.pop(prefix + local, None)
    if set(names) != set(blobs):
        raise ValueError("ZIP inventory differs from Git")
    mismatches = []
    for name, digest in blobs.items():
        raw = archive.read(name)
        if name.endswith((".py", ".pyw")):
            check_python_member(name, raw)
        if Path(name).name == "qmldir" or Path(name).suffix.lower() in (".py", ".pyw", ".qml", ".js", ".css", ".html", ".bat", ".vbs", ".ps1", ".json", ".md", ".txt", ".example"):
            raw = raw.replace(b"\r\n", b"\n")
        if name == prefix + "VERSION.txt":
            raw = raw.removeprefix(b"\xef\xbb\xbf")
        header = b"blob %d\0" % len(raw)
        if hashlib.sha1(header + raw).hexdigest() != digest:
            mismatches.append(name)
    if mismatches:
        raise ValueError("ZIP differs from Git: " + ", ".join(mismatches[:12]))

root, path, commit = sys.argv[1:]
with zipfile.ZipFile(path) as archive:
    verify_git_package(root, archive, commit)
    prefix = "WinPython_公務電腦使用包/"
    version = archive.read(prefix+"VERSION.txt").decode("utf-8-sig").strip()
    history = json.loads(archive.read(prefix+"update_history.json").decode("utf-8-sig"))
    if not re.fullmatch(r"20\d\d\.\d\d\.\d\d\.\d{4}", version) or history["releases"][0]["version"] != version:
        raise ValueError("Newest update notes must match the packaged version")
print("Verified desktop release", version, commit, hashlib.sha256(Path(path).read_bytes()).hexdigest())
'@ | py -B -X utf8 - $root $zip $commit
if ($LASTEXITCODE -ne 0) { throw "Desktop ZIP and release commit do not match." }
