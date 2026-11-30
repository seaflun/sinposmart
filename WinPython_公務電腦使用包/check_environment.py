# -*- coding: utf-8 -*-
"""Quick environment check for SinpoSmart."""

from __future__ import annotations

import importlib.util
import os
import platform
import subprocess
import sys
from pathlib import Path

from app_core.rescue_worker_install import BUNDLE_DIRECTORY, install_bundled_worker, missing_worker_modules


REQUIRED_MODULES = [
    "selenium",
    "win32crypt",
    "win32com",
    "win11toast",
    "openpyxl",
    "requests",
    "google.cloud.storage",
    "PySide6",
    "ddddocr",
]


def ok(message: str) -> None:
    print(f"[OK] {message}")


def fail(message: str) -> None:
    print(f"[FAIL] {message}")
    raise SystemExit(1)


def prepare_shared_credentials(package: Path) -> None:
    powershell = (
        Path(os.environ.get("SystemRoot", "C:/Windows"))
        / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    try:
        subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", str(package / "setup_shared_credentials.ps1")],
            check=True,
            timeout=30,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        print("[WARN] Shared credential directory setup failed. Check the local folder permissions.")
    else:
        ok("Local shared credential directory is available.")


def main() -> int:
    if sys.version_info < (3, 11):
        fail(f"Python version is {platform.python_version()}; Python 3.11+ is required.")
    ok(f"Python {platform.python_version()}")

    missing = [name for name in REQUIRED_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        fail(f"Missing Python packages: {', '.join(missing)}. Run SETUP_WINPYTHON.bat.")
    ok("Required Python packages are installed.")

    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
    except Exception as exc:
        fail(f"Selenium import failed: {exc}")

    try:
        from PySide6.QtQml import QQmlApplicationEngine
        from PySide6.QtWidgets import QApplication
    except Exception as exc:
        fail(f"PySide6/QML runtime import failed: {exc}")
    _ = QApplication, QQmlApplicationEngine
    ok("PySide6/QML runtime imports succeeded.")

    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--disable-popup-blocking")
    options.add_argument("--window-size=1280,900")
    try:
        driver = webdriver.Chrome(options=options)
        driver.get("about:blank")
        driver.quit()
    except Exception as exc:
        fail(f"Chrome / ChromeDriver test failed: {exc}")
    ok("Chrome / ChromeDriver can start.")

    package = Path(__file__).resolve().parent
    if (package / BUNDLE_DIRECTORY).is_dir():
        worker_missing = missing_worker_modules()
        if worker_missing:
            print(f"[WARN] Rescue Worker is missing runtime modules: {', '.join(worker_missing)}.")
        else:
            try:
                install_bundled_worker(package)
            except (OSError, ValueError):
                print("[WARN] Bundled rescue Worker preparation failed. Check the configured installation directory.")
            else:
                ok("Local rescue Worker package is available.")
        if sys.platform == "win32":
            prepare_shared_credentials(package)

    ok("Environment check passed. Start the PySide6/QML SinpoSmart with duty_gui.pyw.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
