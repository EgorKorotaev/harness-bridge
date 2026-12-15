"""Keep the two Telegram senders independent. Only retry local work after an API call."""

import threading
import time


class Sender:
    def __init__(self, callbacks):
        self.callbacks = callbacks
        self.name = "buttons" if callbacks else "messages"
        self.thread = None
        self.progress = time.monotonic()
        self.pending = None
        self.error = None
        self.failures = 0

    def failed(self, exc):
        self.error = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
        self.failures += 1

    def run(self, net, store, drain):
        s = None
        while not net.stop.is_set():
            self.progress = time.monotonic()
            try:
                if s is None:
                    s = store(net.app.s.folder)
                # A known receipt still needs committing during a network outage or pause.
                if self.pending is None and (not net.connected or s.get("pause")):
                    net.stop.wait(0.2)
                    continue
                work = drain(s, net.bot, self.callbacks, self)
                self.progress = time.monotonic()
                if self.error:
                    s.event("sender_recovered", source="bridge", lane=self.name,
                            error=self.error, attempts=self.failures)
                    self.error = None
                    self.failures = 0
                if not work:
                    net.stop.wait(0.1 if self.callbacks else 0.3)
            except Exception as exc:
                self.failed(exc)
                if s is not None:
                    s.db.close()
                    s = None
                net.stop.wait(min(3, 0.15 * 2 ** min(self.failures - 1, 5)))
        if s is not None:
            s.db.close()


class Workers:
    """The receiver's heartbeat replaces exited threads, never a slow live sender."""

    def __init__(self):
        self.senders = [Sender(False), Sender(True)]
        self.threads = []

    def start(self):
        self.threads = [threading.Thread(target=self.poll, name="telegram-poll", daemon=True)]
        for lane in self.senders:
            lane.thread = self.new_sender(lane)
            self.threads.append(lane.thread)
        for thread in self.threads:
            thread.start()

    def new_sender(self, lane):
        return threading.Thread(target=self.send_loop, args=(lane.callbacks,),
                                name="telegram-" + lane.name, daemon=True)

    def health(self, s):
        if not self.threads or self.stop.is_set():
            return {}
        if not self.threads[0].is_alive():
            self.connected = False
            self.threads[0] = threading.Thread(target=self.poll, name="telegram-poll", daemon=True)
            self.threads[0].start()
            s.event("poll_restarted", source="bridge")
        now = time.monotonic()
        stats = {}
        for index, lane in enumerate(self.senders, 1):
            if not lane.thread.is_alive() and not self.stop.is_set():
                lane.failed(RuntimeError("thread exited"))
                lane.thread = self.threads[index] = self.new_sender(lane)
                lane.thread.start()
                s.event("sender_restarted", source="bridge", lane=lane.name)
            count, oldest = s.one(
                """select count(*),min(at) from outbox where state in ('ready','sending')
                   and (method='answerCallbackQuery')=?""", lane.callbacks,
            )
            age = max(0, int(s.now() - oldest)) if count else 0
            quiet = max(0, int(now - lane.progress))
            delayed = age >= (5 if lane.callbacks else 45) or quiet >= 45
            stats[lane.name] = dict(
                alive=lane.thread.is_alive(), age=age, pending=count, idle=quiet,
                error=lane.error, delayed=delayed,
            )
        return stats


def degraded(stats):
    return any(not d["alive"] or d["error"] or d["delayed"] for d in stats.values())


def warnings(stats, english=False):
    for name, d in stats.items():
        if not degraded({name: d}):
            continue
        if english:
            label = "Button responses" if name == "buttons" else "Messages"
            status = "recovering" if d["error"] or not d["alive"] else "delayed"
            yield f"{label} · {status} · {d['pending']} pending · {d['age']} s"
        else:
            label = "Подтверждения кнопок" if name == "buttons" else "Сообщения"
            status = "восстановление" if d["error"] or not d["alive"] else "задержка"
            yield f"{label} · {status} · в очереди {d['pending']} · {d['age']} с"
