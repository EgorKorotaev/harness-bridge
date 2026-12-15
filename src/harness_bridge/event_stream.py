"""One read-only OpenCode service stream. Hints wake a durable history reader."""

import json
import queue
import subprocess
import threading
from harness_bridge.clients import HIDDEN, OC, oc_cli

TYPES = (
    "session.inbox.delivered",
    "session.inbox.enqueued",
    "session.synthetic",
    "session.step.ended",
    "session.step.failed",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.interrupted",
    "session.execution.failed",
    "session.deleted",
    "session.archived",
    "session.moved",
    "permission.asked",
    "permission.replied",
    "form.created",
    "form.replied",
    "form.cancelled",
)


def parse(line):
    if not line.startswith(b"data:"):
        return
    event = json.loads(line[5:])
    kind = event.get("type")
    data = event.get("data") or {}
    if kind == "server.connected":
        return ("", kind, None)
    sid = data.get("sessionID") or (data.get("form") or {}).get("sessionID")
    if sid and kind in TYPES:
        return (sid, kind, data.get("assistantMessageID") or data.get("id"))


class Stream:
    def __init__(self):
        self.hints = queue.Queue(256)
        self.stop = threading.Event()
        self.connected = False
        self.proc = None
        self.thread = threading.Thread(target=self.read, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
        self.thread.join(3)

    def read(self):
        if not OC:
            return
        delay = 1
        path = "/api/event?" + "&".join("types=" + x for x in TYPES)
        while not self.stop.is_set():
            try:
                with subprocess.Popen(
                    oc_cli("GET", path),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    creationflags=HIDDEN,
                ) as p:
                    self.proc = p
                    try:
                        if self.stop.is_set():
                            return
                        for line in p.stdout:
                            if self.stop.is_set():
                                return
                            item = parse(line)
                            if item:
                                self.connected = True
                                delay = 1
                                try:
                                    self.hints.put_nowait(item)
                                except queue.Full:
                                    pass  # The periodic scan also covers dropped hints.
                    finally:
                        if p.poll() is None:
                            p.terminate()
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            finally:
                self.connected = False
            self.stop.wait(delay)
            delay = min(30, delay * 2)
