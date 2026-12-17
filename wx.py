"""UI Automation adapter for visible windows only."""
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("MOECT_LIVE_DIR", Path(os.environ["LOCALAPPDATA"]) / "MoectMCP" / "data"))


def run_script(name, timeout):
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         (ROOT / name).read_text("utf-8-sig")],
        capture_output=True, timeout=timeout, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def capture():
    result = run_script("read.ps1", 40)
    result.check_returncode()
    return json.loads(result.stdout.decode("utf-8-sig"))
