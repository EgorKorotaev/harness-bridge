"""OS boundaries for provider processes, application data and path checks."""

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

WINDOWS = os.name == "nt"
HOME = Path.home()
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def data_home():
    if path := os.environ.get("HARNESS_BRIDGE_HOME"):
        return Path(path).expanduser().absolute()
    base = os.environ.get("LOCALAPPDATA" if WINDOWS else "XDG_DATA_HOME")
    if not base or not Path(base).is_absolute():
        base = HOME / ("AppData/Local" if WINDOWS else ".local/share")
    return Path(base) / "harness-bridge"


DATA = data_home()


def executable(name):
    custom = os.environ.get("HARNESS_BRIDGE_" + name.upper())
    if custom:
        path = Path(custom).expanduser()
        if not path.is_absolute() or (WINDOWS and path.suffix.lower() != ".exe"):
            return None
        return shutil.which(str(path))
    actual = shutil.which(name + (".exe" if WINDOWS else ""))
    if actual or not WINDOWS:
        return actual
    # Inspect literal forwarding shims. Never execute a shell with message text.
    shim = shutil.which(name + ".cmd")
    if not shim:
        return None
    try:
        path = Path(shim)
        if path.stat().st_size > 8192:
            return None
        line = re.fullmatch(
            r'(?is)(?:@echo off\s+)?"([^"\r\n]+)"\s+%\*(?:\s+exit /b %errorlevel%)?',
            path.read_text("utf-8-sig").strip(),
        )
        if line:
            target = Path(os.path.expandvars(line[1].replace("%~dp0", str(path.parent) + "\\")))
            if target.is_absolute() and target.name.lower() == name.lower() + ".exe":
                return shutil.which(str(target))
    except (OSError, UnicodeError):
        pass
    return None


def lock_instance(handle):
    if WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def codex_available(thread):
    if not thread.get("path") or thread["status"]["type"] == "active":
        return False
    try:
        if WINDOWS:
            import win32file

            handle = win32file.CreateFile(
                thread["path"],
                win32file.GENERIC_READ,
                win32file.FILE_SHARE_READ,
                None,
                win32file.OPEN_EXISTING,
                0,
                None,
            )
            handle.Close()
        else:
            import fcntl

            with open(thread["path"], "rb") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Some clients keep the transcript open without taking flock.
                proc = Path("/proc")
                if proc.exists():
                    target = os.fstat(f.fileno())
                    for task in proc.iterdir():
                        if not task.name.isdecimal() or task.name == str(os.getpid()):
                            continue
                        try:
                            if task.stat().st_uid != os.getuid():
                                continue
                            for fd in (task / "fd").iterdir():
                                try:
                                    if os.path.samestat(target, fd.stat()):
                                        details = (task / "fdinfo" / fd.name).read_text()
                                        flags = re.search(r"^flags:\s*([0-7]+)", details, re.M)
                                        if flags and int(flags[1], 8) & os.O_ACCMODE:
                                            return False
                                except (FileNotFoundError, PermissionError, ProcessLookupError):
                                    continue
                        except (FileNotFoundError, ProcessLookupError, PermissionError):
                            continue
        return True
    except OSError:
        return False
    except Exception as exc:
        if WINDOWS and type(exc).__module__ == "pywintypes":
            return False
        raise


def unsafe_entry(p):
    info = p.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x406)


def path_key(path):
    return os.path.normcase(os.fspath(path))


def documents():
    if WINDOWS:
        from win32com.shell import shell, shellcon

        try:
            return Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PERSONAL, 0, 0))
        except Exception:
            return HOME / "Documents"
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "user-dirs.dirs"
    try:
        for line in cfg.read_text(encoding="utf-8").splitlines():
            match = re.fullmatch(r'\s*XDG_DOCUMENTS_DIR="([^"]*)"\s*', line)
            if match:
                value = match[1]
                if value in ("$HOME", "$HOME/"):
                    return HOME
                if value.startswith("$HOME/"):
                    return HOME / value[6:]
                if Path(value).is_absolute():
                    return Path(value)
    except (OSError, UnicodeError):
        pass
    return HOME


class PairingError(Exception):
    """Public error code. Do not retain bot responses in diagnostics."""


def private_directory(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if unsafe_entry(folder) or not folder.is_dir():
        raise PairingError("unsafe_data_folder")
    if not WINDOWS:
        info = folder.stat()
        if info.st_uid != os.getuid():
            raise PairingError("wrong_data_owner")
        if info.st_mode & 0o077:
            raise PairingError("private_folder_required")
