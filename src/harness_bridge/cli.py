"""User-level command line. No system configuration or autostart changes."""

import argparse
import os
import sys
import time
from harness_bridge import voice_install

from harness_bridge.background import HERE, alive, spawn, wait_for
from harness_bridge.clients import Offline
from harness_bridge.pairing import interactive_terminal, load_secret, pair, read_token, PairingError
from harness_bridge.store import Store, singleton
from harness_bridge.startup import Trail, language, local, terminal_color
from harness_bridge.system_paths import DATA, WINDOWS

VERSION = "0.1.1"
WARNING = {
    "ru": "Пока Harness Bridge работает, любой с доступом к твоему Telegram "
    "может давать агентам задачи в пределах выданных прав. "
    "Закрытие окна оставит мост в фоне. Остановить его можно на ПК.",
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
        "Windows cannot open your profile key. Run setup in your own Windows session.",
    ),
    "interactive_token_required": ("Открой терминал для привязки.", "Open a terminal to pair."),
    "challenge_expired": ("Этот код больше не действует.", "This code is no longer valid."),
    "token_unavailable": (
        "Токен недоступен. Повтори привязку на ПК.",
        "Token unavailable. Pair again on the PC.",
    ),
    "private_folder_required": (
        "Закрой доступ к папке данных для других пользователей.",
        "Restrict the data directory to its owner.",
    ),
    "busy": ("Приёмник уже работает.", "Receiver already running."),
    "check_bot": ("Проверь токен и webhook бота.", "Check the bot token and webhook."),
    "poller": ("Бот уже используется другим получателем.", "Another receiver is using this bot."),
}


def clients():
    from harness_bridge.drivers import ADAPTERS

    return {h: adapter.installed() for h, adapter in ADAPTERS.items()}


def describe(s):
    runtime = s.get("runtime")
    running = alive(runtime)
    print(
        "Harness Bridge",
        VERSION,
        "·",
        local("запущен", "running") if running else local("остановлен", "stopped"),
    )
    print(local("Данные", "Data"), DATA)
    for h, path in clients().items():
        print(h, path or local("не найден", "not found"))
    print(
        "Agent Voice",
        s.get("voice_python") or voice_install.find() or local("не подключён", "optional"),
    )
    if running:
        print(
            "PID",
            runtime["pid"],
            "· Telegram",
            runtime["connection"],
            "·",
            local("заданий", "jobs"),
            runtime["active"],
        )
        if time.time() - runtime["at"] > 30:
            print(local("Давно нет ответа процесса.", "Process heartbeat overdue."))
        for h in clients():
            check = s.get("client_status:" + h)
            if check:
                print(h, check["state"], "·", local("моделей", "models"), check["count"])
        if s.get("menu") == "conflict":
            print(
                local(
                    "Команды бота отличаются. Меню оставлено как есть.",
                    "Existing bot commands differ. Menu preserved.",
                )
            )
    elif s.get("last_fault"):
        fault = s.get("last_fault")
        print(
            local("Последняя ошибка", "Last issue"),
            local(*ERRORS[fault]) if fault in ERRORS else fault,
        )
    if s.get("update_status"):
        print(s.get("update_status"))
    return running


def failure_message(exc):
    key = str(exc)
    if key.endswith("HTTP 409"):
        key = "poller"
    elif key.endswith(("HTTP 401", "HTTP 404")):
        key = "invalid_token"
    return local(
        *ERRORS.get(
            key,
            (
                "Не удалось подключиться. Проверь сеть и настройки.",
                "Unable to connect. Check network and configuration.",
            ),
        )
    )


def explain(exc):
    print(failure_message(exc), file=sys.stderr)


def ask(trail, ru, en):
    if not interactive_terminal():
        return False
    return input(trail.prompt(local(ru + " [д/Н]", en + " [y/N]"))).strip().lower() in ("д", "y")


def setup(s, trail, replace=False):
    """The CLI owns prompts. Pairing reports steps only after Telegram accepts them."""
    with singleton(s.folder):
        trail.step(local("Подключи своего бота", "Connect your bot"))
        trail.line(WARNING[language()])
        trail.line()
        if s.get("owner"):
            trail.line(
                local(
                    "Вставь новый токен того же бота из @BotFather.",
                    "Paste a new token from @BotFather for the same bot.",
                )
            )
        else:
            trail.line(
                local(
                    "Создай бота в @BotFather и вставь сюда его токен.",
                    "Create a bot in @BotFather and paste its token here.",
                )
            )
        trail.line(
            local(
                "Символы скрыты. Enter — проверить, Ctrl+C — отменить.",
                "Input is hidden. Enter to check, Ctrl+C to cancel.",
            )
        )
        token = None
        while True:
            try:
                if not token:
                    token = read_token(trail.prompt(local("Токен бота", "Bot token")))
                trail.line(local("Проверяю бота…", "Checking the bot…"))
                pair(s, token, trail=trail)
                action = (
                    local("Токен обновлён", "Token updated")
                    if replace
                    else local("Аккаунт привязан", "Account linked")
                )
                trail.done(action + "  @" + s.get("bot_username"))
                return
            except (Offline, PairingError) as e:
                trail.problem(failure_message(e))
                if str(e) in (
                    "windows_user_key_unavailable",
                    "different_bot",
                    "interactive_token_required",
                ):
                    raise SystemExit(2)
                if str(e) == "challenge_expired":
                    if not ask(trail, "Получить новый код?", "Get a new code?"):
                        raise SystemExit(2)
                    continue
                token = None
                if not ask(trail, "Ввести токен заново?", "Re-enter the token?"):
                    raise SystemExit(2)


def configure_voice(s, choice, trail=None):
    found = voice_install.find(None if choice == "auto" else choice)
    enabled = False
    if choice != "off":
        if not found:
            note = local(
                "Для голоса установи Agent Voice отдельно.",
                "For speech install Agent Voice separately.",
            )
            note += " https://github.com/EgorKorotaev/agent-voice"
        elif not voice_install.inspect(found):
            note = local(
                "Проверь версию Agent Voice и модель.", "Check the Voice version and model."
            )
        else:
            note = None
            enabled = True
        if note:
            if not trail:
                print(note)
                return 2
            trail.line(note)
        elif trail:
            trail.step(local("Голосовые ответы", "Voice replies"))
            trail.line(
                local(
                    "Enter — только текст. Голос можно включить позже.",
                    "Enter for text only. You can enable speech later.",
                )
            )
            enabled = ask(trail, "Подключить Agent Voice?", "Connect Agent Voice?")
    s.put("voice_python", str(found) if enabled else "off")
    s.put("voice", "both" if enabled else "text")
    if trail:
        trail.done(
            local("Текст и голос", "Text and voice")
            if enabled
            else local("Только текст", "Text only")
        )
    return 0


def already_running(s):
    runtime = s.get("runtime")
    if not alive(runtime):
        return False
    print(
        "Harness Bridge",
        VERSION,
        "·",
        local("уже работает", "already running"),
        "· PID",
        runtime["pid"],
        "· Telegram",
        {
            "online": local("на связи", "online"),
            "degraded": local("задержка отправки", "delivery delayed"),
            "connecting": local("подключение", "connecting"),
            "paused": local("на паузе", "paused"),
        }.get(runtime.get("connection"), "…"),
    )
    return True


def launch(s, tray, trail):
    trail.step(local("Подключаюсь к Telegram…", "Connecting to Telegram…"))
    child = spawn("harness_bridge.receiver")

    def ready():
        if child.poll() is not None:
            return True
        state = s.get("runtime") or {}
        return alive(state) and (
            state.get("connection") == "paused"
            or state.get("connection") == "online"
            and s.get("menu") in ("ok", "conflict")
        )

    try:
        wait_for(ready, 12)
    except KeyboardInterrupt:
        trail.line(
            local(
                "Запуск уже начат. Проверь status перед повтором.",
                "Startup has begun. Check status before retrying.",
            )
        )
        return 2
    runtime = s.get("runtime")
    if not alive(runtime):
        if child.poll() is None:
            trail.problem(
                local(
                    "Запуск ещё не подтверждён. Проверь status.",
                    "Startup is still pending. Check status.",
                )
            )
        else:
            fault = s.get("last_fault")
            trail.problem(
                local(*ERRORS[fault])
                if fault in ERRORS
                else local(
                    "Приёмник не запустился. Проверь status.",
                    "Receiver failed to start. Check status.",
                )
            )
        return 2
    if tray and WINDOWS:
        launch_tray()
    trail.result(runtime["connection"], s.get("menu"))
    return 0


def start(s, tray=False, *, pair_only=False):
    if already_running(s):
        if pair_only:
            raise PairingError("busy")
        return 0
    with terminal_color() as color:
        trail = Trail(color)
        trail.begin(VERSION)
        known = bool(s.get("owner"))
        linked = False
        if known and not pair_only:
            try:
                load_secret(s.folder)
                linked = True
            except PairingError:
                trail.problem(local(*ERRORS["token_unavailable"]))
        paths = clients()
        available = any(paths.values())
        if not linked or not available:
            trail.detected(paths, s.folder)
            if pair_only or not available or s.get("voice_python"):
                found = s.get("voice_python") or voice_install.find()
                state = (
                    local("выключен", "off")
                    if found == "off"
                    else found or local("не найден", "not found")
                )
                trail.line("Agent Voice  " + str(state), literal=True)
        if not available and not pair_only:
            trail.problem(
                local(
                    "Добавь клиент в PATH или укажи путь через",
                    "Add a client to PATH or set its executable via",
                )
            )
            trail.line("HARNESS_BRIDGE_CODEX / HARNESS_BRIDGE_OPENCODE")
            return 2
        if not linked and not interactive_terminal():
            raise PairingError("interactive_token_required")
        if s.get("voice_python") is None and not pair_only:
            configure_voice(s, "auto", trail)
        if not linked:
            setup(s, trail, replace=known)
        if pair_only:
            trail.line(
                local("Теперь запусти мост командой start.", "Run start to launch the bridge.")
            )
            return 0
        return launch(s, tray, trail)


def launch_tray():
    import subprocess

    exe = HERE / "tray/target/release/bridge-tray.exe"
    if not exe.exists():
        exe = HERE / "bridge-tray.exe"
    if not exe.exists():
        print(local("Трей не собран.", "Tray not installed."))
        return
    subprocess.Popen(
        [exe],
        cwd=HERE,
        env=dict(
            os.environ,
            HARNESS_BRIDGE_HOME=str(DATA),
            HB_PYTHON=sys.executable,
            HB_CLI=str(HERE / "cli.py"),
        ),
        close_fds=True,
    )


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
    for row in s.sql(
        "select h,sid,turn,state from jobs where state in ('running','stopping','accepted','unknown')"
    ):
        print(*row)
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
        return start(s, pair_only=True)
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
            target.write_text(
                "\n".join(" · ".join(map(str, row)) for row in rows), encoding="utf-8"
            )
        else:
            from harness_bridge.stats import summary

            target.write_text(str(summary(s)), encoding="utf-8")
        subprocess.Popen(["notepad.exe", str(target)])
    return 0


def main():
    parser = argparse.ArgumentParser(prog="harness-bridge")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--tray", action="store_true")
    parser.add_argument(
        "command",
        nargs="?",
        default="start",
        choices=[
            "start",
            "stop",
            "status",
            "pair",
            "restart",
            "revoke",
            "pause",
            "voice",
            "mcp",
            "exit",
            "settings",
            "folder",
            "stats",
            "log",
        ],
    )
    parser.add_argument("value", nargs="?", default="auto")
    parser.add_argument("operation", nargs="?", choices=["on", "off"])
    args = parser.parse_args()
    try:
        s = Store()
        try:
            if args.command == "mcp":
                from harness_bridge import register

                if args.value not in ("codex", "opencode") or not args.operation:
                    parser.error("mcp {codex,opencode} {on,off}")
                if not clients().get(args.value):
                    print(local("Клиент не найден.", "Client not installed."))
                    return 2
                target = register.settings(args.value)
                try:
                    backup = register.change(target, args.operation == "on")
                except (ValueError, TypeError, AttributeError, RuntimeError):
                    print(
                        local(
                            "Конфликт настроек. Файл сохранён без изменений.",
                            "Configuration conflict. File kept unchanged.",
                        )
                    )
                    return 2
                print(target, backup or "")
                return 0
            if args.command == "voice":
                return configure_voice(s, args.value)
            return run(args.command, s, args.tray)
        finally:
            s.db.close()
    except (PairingError, Offline) as exc:
        explain(exc)
    except (KeyboardInterrupt, EOFError):
        print(local("Отменено.", "Cancelled."))
    except (OSError, RuntimeError) as exc:
        print(local("Ошибка запуска", "Startup error"), type(exc).__name__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
