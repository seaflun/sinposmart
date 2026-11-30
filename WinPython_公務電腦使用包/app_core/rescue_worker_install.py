# -*- coding: utf-8 -*-
"""Prepare and locate the published rescue Worker bundled with the duty GUI."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import socket
import tempfile
from pathlib import Path


LAUNCHER_NAME = "RUN_WORKER_GUI_WINPYTHON.vbs"
LEGACY_WORKER_DIR = Path("D:/WinPython_\u516c\u52d9\u96fb\u8166\u4f7f\u7528\u5305")
BUNDLE_DIRECTORY = "rescue_worker_bundle"
BUNDLED_MARKER = ".sinposmart-bundled-worker"
WORKER_DIR_SETTING = "SINPOSMART_AMBULANCE_WORKER_DIR"
LOCAL_WORKER_FILES = {".env", BUNDLED_MARKER, "artifacts", "local_data", "logs",
                      "runtime_outputs", "snapshots", "tmp", "__pycache__"}


def missing_worker_modules() -> list[str]:
    modules = ("flask", "customtkinter", "dotenv", "waitress", "PIL", "pystray", "tkinter")
    return [name for name in modules if importlib.util.find_spec(name) is None]


def worker_package_installed(directory: Path) -> bool:
    return (directory / LAUNCHER_NAME).is_file() and (directory / "worker_gui.py").is_file()


def _setting(path: Path, key: str) -> str:
    try:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                name, _, value = line.partition("=")
                if name.strip() == key:
                    return value.strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def worker_directory(package_root: Path, configured: str | None = None) -> Path:
    if configured is None:
        configured = (os.environ.get(WORKER_DIR_SETTING, "").strip()
                      or _setting(package_root / ".env", WORKER_DIR_SETTING))
    if configured:
        return Path(configured)
    managed = package_root.parent / "\u6551\u8b77Worker" / package_root.name
    if managed.exists() or not worker_package_installed(LEGACY_WORKER_DIR):
        return managed
    return LEGACY_WORKER_DIR


def worker_has_token(directory: Path) -> bool:
    return bool(_setting(directory / ".env", "WORKER_TOKEN"))


def _new_worker_environment(example: Path) -> str:
    hostname = os.environ.get("COMPUTERNAME") or socket.gethostname()
    worker_id = "sinposmart-" + re.sub(r"[^a-z0-9-]", "-", hostname.lower())[:40]
    overrides = {
        "WORKER_TOKEN": "",
        "WORKER_ID": worker_id,
        "WORKER_STARTUP_LAUNCHER_ENABLED": "false",
    }
    lines = [
        line for line in example.read_text(encoding="utf-8-sig").splitlines()
        if line.partition("=")[0].strip() not in overrides
    ]
    return "\n".join(lines + [f"{key}={value}" for key, value in overrides.items()]) + "\n"


def install_bundled_worker(package_root: Path, configured: str | None = None) -> Path | None:
    bundle = package_root / BUNDLE_DIRECTORY
    if not bundle.is_dir():
        return None
    target = worker_directory(package_root, configured)
    if worker_package_installed(target):
        return target
    if target.exists() or target.is_symlink():
        raise FileExistsError("The existing Worker directory is incomplete.")
    if (not target.is_absolute() or str(target).startswith(("\\\\", "//"))
            or target.resolve().is_relative_to(package_root.resolve())):
        raise ValueError("The Worker directory must be local and outside the duty GUI package.")
    if not worker_package_installed(bundle) or not (bundle / "requirements.txt").is_file():
        raise ValueError("The published Worker bundle is incomplete.")
    version = (bundle / "VERSION.txt").read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]{4}", version):
        raise ValueError("The published Worker bundle has an invalid version.")
    environment = _new_worker_environment(bundle / ".env.example")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".worker-install-", dir=target.parent) as temp:
        staged = Path(temp) / "package"
        shutil.copytree(bundle, staged, ignore=lambda _directory, names: set(names) & LOCAL_WORKER_FILES)
        (staged / ".env").write_text(environment, encoding="utf-8")
        (staged / BUNDLED_MARKER).write_text(version + "\n", encoding="utf-8")
        if target.exists():
            raise FileExistsError("The Worker directory was created during preparation.")
        staged.rename(target)
    return target
