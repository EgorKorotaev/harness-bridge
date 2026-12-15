"""Detect an explicitly installed Voice interpreter without importing its dependencies here."""

import json
import os
from pathlib import Path
import shutil
import subprocess

from harness_bridge.system_paths import HIDDEN, WINDOWS

PYTHON = Path("Scripts/python.exe" if WINDOWS else "bin/python")
ENCODER = Path(__file__).with_name("encode.py")


def home():
    if custom := os.environ.get("AGENT_VOICE_HOME"):
        return Path(custom).expanduser().absolute()
    if WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "AgentVoice"
    path = Path(os.environ.get("XDG_DATA_HOME", ""))
    return (path if path.is_absolute() else Path.home() / ".local/share") / "agent-voice"


def find(value=None):
    value = value or os.environ.get("HARNESS_BRIDGE_VOICE")
    if value == "off":
        return None
    if value:
        target = Path(value).expanduser().absolute()
        if target.is_dir():
            target = (target / ".venv" if (target / ".venv").is_dir() else target) / PYTHON
        return target if target.is_file() else None
    marker = home() / "python-path"
    if marker.is_file() and not marker.is_symlink():
        target = Path(os.fsdecode(marker.read_bytes()))
        if target.is_absolute() and target.is_file():
            return target
    command = shutil.which("agent-voice")
    if command:
        path = Path(command).parent / PYTHON.name
        if path.is_file():
            return path
    return None


def inspect(path):
    if not path:
        return False
    try:
        proc = subprocess.run(
            [str(path), "-I", "-X", "utf8", str(ENCODER), "--check"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            creationflags=HIDDEN,
        )
        return proc.returncode == 0 and proc.stdout.strip() == b"agent-voice 1"
    except (OSError, subprocess.TimeoutExpired):
        return False


def synth(text, speaker, path):
    py = find()
    if not py:
        raise RuntimeError("Agent Voice unavailable")
    try:
        subprocess.run(
            [str(py), "-I", "-X", "utf8", str(ENCODER)],
            input=json.dumps(dict(text=text, speaker=speaker, path=str(path))).encode(),
            creationflags=HIDDEN,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=True,
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
