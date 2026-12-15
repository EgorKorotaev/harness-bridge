"""A manual launch always detaches from the caller's terminal."""

import os
from pathlib import Path
import subprocess
import sys
import time

import psutil
from harness_bridge.system_paths import WINDOWS, DATA

HERE = Path(__file__).resolve().parents[1]


def identity():
    return {"pid": os.getpid(), "born": psutil.Process().create_time()}


def alive(record):
    if not record:
        return False
    try:
        proc = psutil.Process(record["pid"])
        return proc.create_time() == record["born"] and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, KeyError, ValueError):
        return False


def spawn(script, *args, folder=DATA):
    options = dict(start_new_session=True)
    if WINDOWS:
        # DETACHED_PROCESS detaches console descendants as well as the receiver.
        options = dict(creationflags=0x8 | subprocess.CREATE_NEW_PROCESS_GROUP)
    env = dict(os.environ, HARNESS_BRIDGE_HOME=str(folder), PYTHONUTF8="1")
    target = ["-m", script] if script.startswith("harness_bridge.") else [str(HERE / script)]
    return subprocess.Popen(
        [sys.executable, "-E", "-s", "-B", "-X", "utf8", *target, *args],
        cwd=HERE,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=True,
        **options,
    )


def wait_for(predicate, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return bool(predicate())
