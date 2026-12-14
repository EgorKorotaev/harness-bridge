"""User-level command line. No system configuration or autostart changes."""
import argparse
import json
import locale
import os
from pathlib import Path
import sys
import time

from background import HERE, alive, spawn, wait_for
from clients import Bot, Offline
from pairing import identify, load_secret, pair, read_token, PairingError
from store import Store, singleton
from system_paths import DATA, WINDOWS, executable

VERSION = "0.1.0"
WARNING = {
    "ru": "Пока Harness Bridge работает, любой, у кого есть доступ к вашему аккаунту Telegram, "
    "может давать агентам поручения в пределах выданных прав. Закрытие терминала оставляет мост "
    "в фоне. Чтобы прекратить приём новых поручений, остановите мост на компьютере.",
    "en": "While Harness Bridge is running, anyone with access to your Telegram account can give "
    "your agents tasks within their granted permissions. Closing the terminal leaves the bridge "
    "running in the background. To stop accepting new tasks, stop the bridge on your computer.",
}
ERRORS = {
    "webhook_in_use": ("У бота уже настроен webhook.", "This bot already has a webhook."),
    "different_bot": ("Укажи новый токен того же бота.", "Enter a new token for the same bot."),
    "invalid_token": ("Проверь токен BotFather.", "Check the BotFather token."),
    "windows_user_key_unavailable": (
        "Windows не открывает ключ профиля. Запусти настройку в своём сеансе Windows.",
        "Windows cannot open your profile key. Run setup in your own Windows session."),
    "interactive_token_required": ("Открой терминал для привязки.", "Open a terminal to pair."),
    "challenge_expired": ("Код истёк. Запусти привязку снова.", "Code expired. Restart pairing."),
    "token_unavailable": ("Токен недоступен. Повтори привязку на ПК.", "Token unavailable. Pair again on the PC."),
    "private_folder_required": ("Закрой доступ к папке данных для других пользователей.",
                                "Restrict the data directory to its owner."),
    "busy": ("Приёмник уже работает.", "Receiver already running."),
    "poller": ("Бот уже используется другим получателем.", "Another receiver is using this bot."),
}


def language():
    value = os.getenv("HARNESS_BRIDGE_LANG") or locale.getlocale()[0] or ""
    return "ru" if value.lower().startswith(("ru", "russian")) else "en"


def local(ru, en):
    return ru if language() == "ru" else en


def clients():
    return {h: executable(h) for h in ("codex", "opencode")}


def describe(s):
    runtime = s.get("runtime")
    running = alive(runtime)
    print("Harness Bridge", VERSION, "·", local("запущен", "running") if running
          else local("остановлен", "stopped"))
    print(local("Данные", "Data"), DATA)
    for h, path in clients().items():
        print(h, path or local("не найден", "not found"))
    print("Agent Voice", os.getenv("HARNESS_BRIDGE_VOICE") or local("не подключён", "optional"))
    if running:
        print("PID", runtime["pid"], "· Telegram", runtime["connection"],
              "·", local("заданий", "jobs"), runtime["active"])
        if time.time() - runtime["at"] > 30:
            print(local("Давно нет ответа процесса.", "Process heartbeat overdue."))
    elif s.get("last_fault"):
        print(local("Последняя ошибка", "Last issue"), s.get("last_fault"))
    return running


def setup(s, replace=False):
    if not replace and s.get("owner"):
        try:
            load_secret()
            return
        except PairingError:
            print(local(*ERRORS["token_unavailable"]))
    print(WARNING[language()])
    print(local("Создай бота в @BotFather. Для отмены нажми Ctrl+C.",
                "Create a bot in @BotFather. Press Ctrl+C to cancel."))
    with singleton():
        while True:
            try:
                pair(s, read_token())
                print(local("Подключено", "Linked"), "@" + s.get("bot_username"))
                break
            except (Offline, PairingError) as e:
                explain(e)
                if not sys.stdin.isatty() or str(e) in ("windows_user_key_unavailable", "different_bot"):
                    raise SystemExit(2)
                if input(local("Повторить? [д/Н] ", "Try again? [y/N] ")).lower() not in ("д","y"):
                    raise SystemExit(2)


def explain(exc):
    key = str(exc)
    if key.endswith("HTTP 409"):
        key = "poller"
    elif key.endswith(("HTTP 401","HTTP 404")):
        key = "invalid_token"
    print(local(*ERRORS.get(key, ("Не удалось подключиться. Проверь сеть и настройки.",
                                  "Unable to connect. Check network and configuration."))), file=sys.stderr)


def start(s, tray=False):
    if describe(s):
        return 0
    if not any(clients().values()):
        print(local("Добавь клиент в PATH или задай путь через",
                    "Add a client to PATH or set its executable via"),
              "HARNESS_BRIDGE_CODEX / HARNESS_BRIDGE_OPENCODE")
        return 2
    setup(s)
    child = spawn("receiver.py")
    wait_for(lambda: alive(s.get("runtime")) or child.poll() is not None, 18)
    if not describe(s):
        return 2
    if tray and WINDOWS:
        launch_tray()
    return 0


def launch_tray():
    import subprocess
    exe = HERE / "target/release/bridge-tray.exe"
    if not exe.exists():
        exe = HERE / "bridge-tray.exe"
    if not exe.exists():
        print(local("Трей не собран.", "Tray not installed."))
        return
    subprocess.Popen([exe], cwd=HERE, env=dict(os.environ, HARNESS_BRIDGE_HOME=str(DATA),
                     HB_PYTHON=sys.executable, HB_CLI=str(HERE/"cli.py")), close_fds=True)


def stop(s):
    state = s.get("runtime")
    if not alive(state):
        print(local("Уже остановлен.", "Already stopped."))
        return 0
    s.put("control", "exit")
    if not wait_for(lambda: not alive(state), 75):
        print(local("Остановка пока не подтверждена.", "Stop not yet confirmed."))
        return 2
    print(local("Мост остановлен.", "Bridge stopped."))
    for entry in s.get("remaining", []):
        print(*entry)
    return 0


def run(cmd, s, tray=False):
    if cmd == "start":
        return start(s, tray)
    if cmd == "status":
        describe(s)
    elif cmd in ("stop", "exit"):
        return stop(s)
    elif cmd == "restart":
        return stop(s) or start(s)
    elif cmd == "pair":
        if describe(s):
            raise PairingError("busy")
        setup(s, True)
    elif cmd in ("revoke", "pause"):
        if not alive(s.get("runtime")):
            return 2
        s.put("control", cmd)
    elif WINDOWS and cmd in ("settings", "folder", "stats", "log"):
        import subprocess
        if cmd == "folder":
            os.startfile(DATA)
            return 0
        target = DATA / (cmd + ".txt")
        if cmd == "settings":
            target = DATA / "settings.json"
            if not target.exists():
                target.write_text('{"idle":900,"offline":1800}', encoding="utf-8")
        elif cmd == "log":
            rows = s.sql("select at,source,kind from events order by at desc limit 200")
            target.write_text("\n".join(" · ".join(map(str,row)) for row in rows),encoding="utf-8")
        else:
            from stats import summary
            target.write_text(str(summary(s)), encoding="utf-8")
        subprocess.Popen(["notepad.exe", str(target)])
    return 0


def main():
    parser = argparse.ArgumentParser(prog="harness-bridge")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--tray", action="store_true")
    parser.add_argument("command", nargs="?", default="start",
                        choices=["start","stop","status","pair","restart","revoke","pause",
                                 "exit","settings","folder","stats","log"])
    args = parser.parse_args()
    try:
        s = Store()
        try:
            return run(args.command, s, args.tray)
        finally:
            s.db.close()
    except (PairingError, Offline) as exc:
        explain(exc)
    except KeyboardInterrupt:
        print(local("Отменено.", "Cancelled."))
    except (OSError, RuntimeError) as exc:
        print(local("Ошибка запуска", "Startup error"), type(exc).__name__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
