"""Single local receiver. Adapter processes can outlive it."""

import json
import threading
import time

from harness_bridge.background import identity
from harness_bridge.clients import Bot, Offline
from harness_bridge.dialog_state import bootstrap
from harness_bridge.pairing import load_secret, PairingError
from harness_bridge.register import extend_menu
from harness_bridge.stats import App
from harness_bridge.store import Store, singleton
from harness_bridge.system_paths import DATA, executable
from harness_bridge.transport import Transport
from harness_bridge import worker


def config(s):
    import os

    if voice_python := s.get("voice_python"):
        os.environ["HARNESS_BRIDGE_VOICE"] = voice_python
    file = s.folder / "settings.json"
    if not file.exists():
        return
    try:
        options = json.loads(file.read_text("utf-8-sig"))
        for key in ("idle", "offline"):
            value = options.get(key)
            if type(value) is int and value >= 60:
                s.put(key, value)
    except (ValueError, AttributeError, OSError):
        s.event("bad_settings", source="bridge")


def pulse(app, net, ident):
    from harness_bridge.cli import VERSION

    s = app.s
    from harness_bridge.senders import degraded

    senders = net.health(s)
    state = (
        "paused" if s.get("pause") else
        "connecting" if not net.connected else
        "degraded" if degraded(senders) else "online"
    )
    s.put(
        "runtime", dict(ident, at=s.now(), connection=state, active=len(app.live), version=VERSION,
                        senders=senders)
    )
    (s.folder / "tray.txt").write_text(
        f"Harness Bridge · {state} · {len(app.live)}", encoding="utf-8"
    )
    if DATA == s.folder:
        from harness_bridge.i18n import current, label

        menu = [
            "Пауза / Продолжить",
            "Отозвать права",
            "Статистика",
            "Журнал",
            "Настройки",
            "Открыть папку",
            "Перезапуск моста",
            "Выход",
        ]
        (s.folder / "tray-menu.txt").write_text(
            "\n".join(label(v, current(s)) for v in menu), encoding="utf-8"
        )


def watch(net):
    from harness_bridge import reconcile

    reconcile_thread = threading.Thread(target=reconcile.pending, args=(net.stop,), daemon=True)
    reconcile_thread.start()
    net.threads.append(reconcile_thread)
    from harness_bridge import updates

    update = threading.Thread(target=updates.monitor, args=(net.stop,), daemon=True)
    update.start()
    net.threads.append(update)
    from harness_bridge.indexer import monitor

    thread = threading.Thread(target=monitor, args=(net.stop,), daemon=True)
    thread.start()
    net.threads.append(thread)
    from harness_bridge.codex_feed import run_codex
    from harness_bridge.session_feed import run_oc

    for name, run in (("codex", run_codex), ("opencode", run_oc)):
        if executable(name):
            thread = threading.Thread(target=run, args=(net.stop,), daemon=True)
            thread.start()
            net.threads.append(thread)


def menu(net):
    s = Store(net.app.s.folder)
    from harness_bridge.i18n import current

    language = None
    try:
        while not net.stop.wait(0.3):
            if not net.connected or current(s) == language:
                continue
            try:
                lang = current(s)
                extend_menu(net.bot, lang)
                s.put("menu", "ok")
                language = lang
            except RuntimeError:
                s.put("menu", "conflict")
                s.event("menu_conflict", source="bridge")
                return
            except Offline:
                net.stop.wait(15)
    finally:
        s.db.close()


def serve(s, bot, monitor=True):
    if not bot.owner or bot.owner != s.get("owner"):
        raise PairingError("different_bot")
    app = App(s, bot.owner)
    app.detached = True
    s.atomic(worker.resume, app)
    s.atomic(bootstrap, s)
    worker.drain(app)
    for key in ("last_fault", "control", "explicit_exit"):
        s.put(key, None)
    config(s)
    net = Transport(app, bot)
    ident = identity()
    # A previous process may have left a successful menu check in this profile.
    s.put("menu", "pending")
    net.start()
    background = threading.Thread(target=menu, args=(net,), daemon=True)
    background.start()
    net.threads.append(background)
    if monitor:
        watch(net)
    pulse(app, net, ident)
    refresh = 0
    try:
        while not net.stop.is_set():
            try:
                command = s.get("control")
                if command == "upgrade":
                    from harness_bridge import updates

                    if not updates.busy(s):
                        break
                    s.put("release_offer", dict(s.get("release_offer"), state="staged"))
                if command == "exit":
                    s.put("explicit_exit", s.now())
                    break
                if command:
                    s.put("control", None)
                    if command == "pause":
                        app.pause(not s.get("pause"))
                    elif command == "revoke":
                        app.revoke()
                if time.monotonic() >= refresh:
                    pulse(app, net, ident)
                    if net.connected and not s.get("pause"):
                        s.atomic(app.delivery_alerts)
                    config(s)
                    s.checkpoint()
                    refresh = time.monotonic() + 2
                app.pump()
            except Exception as exc:
                s.loop_error(exc)
                net.stop.wait(0.7)
            net.stop.wait(0.12)
    finally:
        net.stop.set()
        if getattr(net, "fault", None):
            s.put("last_fault", net.fault)
        if s.get("explicit_exit"):
            from harness_bridge.handoff import freeze

            freeze(app)
        deadline = time.monotonic() + 12
        for t in net.threads:
            t.join(max(0, deadline - time.monotonic()))
        s.put("runtime", None)
        s.put("control", None)
        s.event("exit", source="bridge")


def main():
    with singleton():
        s = Store()
        try:
            serve(s, Bot(load_secret(), s.get("owner")))
        except Exception as exc:
            s.put("last_fault", str(exc) if isinstance(exc, PairingError) else type(exc).__name__)
            s.put("runtime", None)
            return 2
        finally:
            s.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
