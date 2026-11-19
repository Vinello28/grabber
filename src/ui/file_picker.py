"""
Cross-platform native system file and folder picker.
Runs OS-native dialogs safely out-of-process so Streamlit's ScriptRunner worker
threads never instantiate GUI toolkits (tkinter/AppKit) off the main thread.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

_PICKER_TIMEOUT_SEC = 120

_TK_FOLDER_HELPER = (
    "import sys, tkinter as tk; from tkinter import filedialog; "
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
    "sel = filedialog.askdirectory(title=sys.argv[1]); r.destroy(); "
    "print(sel or '', end='')"
)

_TK_FILE_HELPER = (
    "import sys, tkinter as tk; from tkinter import filedialog; "
    "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
    "sel = filedialog.askopenfilename(title=sys.argv[1], "
    "filetypes=[('Dataset Files (*.csv, *.parquet, *.xml)', '*.csv *.tsv *.txt *.parquet *.pq *.xml'), "
    "('Tutti i file', '*.*')]); r.destroy(); "
    "print(sel or '', end='')"
)


def _strip_trailing_newline(raw: str) -> str:
    """Remove trailing line endings without mangling root '/' or spaces in filenames."""
    return raw.rstrip("\r\n")


def _run_tk_subprocess(mode: str, title: str) -> str | None:
    """Run tkinter file/folder dialog on a dedicated helper process main thread."""
    try:
        if getattr(sys, "frozen", False):
            flag = "--pick-folder" if mode == "folder" else "--pick-file"
            cmd = [sys.executable, flag, title]
        else:
            code = _TK_FOLDER_HELPER if mode == "folder" else _TK_FILE_HELPER
            cmd = [sys.executable, "-c", code, title]

        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=_PICKER_TIMEOUT_SEC,
        )
        selected = _strip_trailing_newline(res.stdout)
        if res.returncode == 0 and selected:
            return str(Path(selected).resolve())
    except Exception as e:
        logger.warning("Errore apertura finestra selezione %s: %s", mode, e)
    return None


def pick_system_folder(title: str = "Seleziona Cartella Dataset") -> str | None:
    """Open native system folder selection dialog."""
    # 1. macOS Native AppleScript dialog (never invoke Tk in a non-main worker thread on macOS)
    if sys.platform == "darwin":
        try:
            script = (
                "on run argv\n"
                "  tell application \"System Events\" to activate\n"
                "  return POSIX path of (choose folder with prompt (item 1 of argv))\n"
                "end run"
            )
            res = subprocess.run(
                ["osascript", "-e", script, title],
                capture_output=True,
                text=True,
                check=False,
                timeout=_PICKER_TIMEOUT_SEC,
            )
            out = _strip_trailing_newline(res.stdout)
            if res.returncode == 0 and out:
                return "/" if out == "/" else out.rstrip("/")
            if "canceled" in res.stderr.lower() or "cancelled" in res.stderr.lower() or "-128" in res.stderr:
                return None
            logger.warning("AppleScript folder picker fallito: %s", res.stderr.strip())
        except Exception as e:
            logger.warning("Errore esecuzione osascript folder picker: %s", e)
        return None

    # 2. Linux Zenity / KDialog before Tkinter subprocess fallback
    if sys.platform.startswith("linux"):
        zenity = shutil.which("zenity")
        if zenity:
            try:
                res = subprocess.run(
                    [zenity, "--file-selection", "--directory", f"--title={title}"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_PICKER_TIMEOUT_SEC,
                )
                out = _strip_trailing_newline(res.stdout)
                if res.returncode == 0 and out:
                    return str(Path(out).resolve())
                if res.returncode == 1:
                    return None
            except Exception as e:
                logger.warning("Zenity folder picker fallito: %s", e)
        kdialog = shutil.which("kdialog")
        if kdialog:
            try:
                res = subprocess.run(
                    [kdialog, "--getexistingdirectory", str(Path.home()), "--title", title],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_PICKER_TIMEOUT_SEC,
                )
                out = _strip_trailing_newline(res.stdout)
                if res.returncode == 0 and out:
                    return str(Path(out).resolve())
                if res.returncode == 1:
                    return None
            except Exception as e:
                logger.warning("KDialog folder picker fallito: %s", e)

    # 3. Windows / Linux fallback: isolated Tkinter subprocess on main thread
    return _run_tk_subprocess("folder", title)


def pick_system_file(title: str = "Seleziona File Dataset") -> str | None:
    """Open native system file selection dialog."""
    # 1. macOS Native AppleScript dialog
    if sys.platform == "darwin":
        try:
            script = (
                "on run argv\n"
                "  tell application \"System Events\" to activate\n"
                "  return POSIX path of (choose file with prompt (item 1 of argv))\n"
                "end run"
            )
            res = subprocess.run(
                ["osascript", "-e", script, title],
                capture_output=True,
                text=True,
                check=False,
                timeout=_PICKER_TIMEOUT_SEC,
            )
            out = _strip_trailing_newline(res.stdout)
            if res.returncode == 0 and out:
                return out
            if "canceled" in res.stderr.lower() or "cancelled" in res.stderr.lower() or "-128" in res.stderr:
                return None
            logger.warning("AppleScript file picker fallito: %s", res.stderr.strip())
        except Exception as e:
            logger.warning("Errore esecuzione osascript file picker: %s", e)
        return None

    # 2. Linux Zenity / KDialog before Tkinter subprocess fallback
    if sys.platform.startswith("linux"):
        zenity = shutil.which("zenity")
        if zenity:
            try:
                res = subprocess.run(
                    [
                        zenity,
                        "--file-selection",
                        f"--title={title}",
                        "--file-filter=Dataset Files (*.csv *.tsv *.txt *.parquet *.pq *.xml) | *.csv *.tsv *.txt *.parquet *.pq *.xml",
                        "--file-filter=Tutti i file | *",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_PICKER_TIMEOUT_SEC,
                )
                out = _strip_trailing_newline(res.stdout)
                if res.returncode == 0 and out:
                    return str(Path(out).resolve())
                if res.returncode == 1:
                    return None
            except Exception as e:
                logger.warning("Zenity file picker fallito: %s", e)
        kdialog = shutil.which("kdialog")
        if kdialog:
            try:
                res = subprocess.run(
                    [
                        kdialog,
                        "--getopenfilename",
                        str(Path.home()),
                        "*.csv *.tsv *.txt *.parquet *.pq *.xml|Dataset Files",
                        "--title",
                        title,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=_PICKER_TIMEOUT_SEC,
                )
                out = _strip_trailing_newline(res.stdout)
                if res.returncode == 0 and out:
                    return str(Path(out).resolve())
                if res.returncode == 1:
                    return None
            except Exception as e:
                logger.warning("KDialog file picker fallito: %s", e)

    # 3. Windows / Linux fallback: isolated Tkinter subprocess on main thread
    return _run_tk_subprocess("file", title)
