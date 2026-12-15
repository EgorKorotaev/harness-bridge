"""Append-only first-run transcript. Each completed step remains in scrollback."""

from contextlib import contextmanager
import locale
import os
import shutil
import sys
import textwrap

from harness_bridge.system_paths import WINDOWS


def language():
    value = os.getenv("HARNESS_BRIDGE_LANG") or locale.getlocale()[0] or ""
    return "ru" if value.lower().startswith(("ru", "russian")) else "en"


def local(ru, en):
    return ru if language() == "ru" else en


@contextmanager
def terminal_color():
    """Temporarily enable SGR on a Windows console that supports it."""
    if not sys.stdout.isatty() or os.getenv("NO_COLOR") or os.getenv("TERM") == "dumb":
        yield False
        return
    if not WINDOWS:
        yield True
        return
    import ctypes
    import msvcrt

    mode = ctypes.c_uint32()
    kernel = ctypes.windll.kernel32
    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdout.fileno()))
        readable = kernel.GetConsoleMode(handle, ctypes.byref(mode))
    except (AttributeError, OSError, ValueError):
        readable = False
    if not readable:
        yield False
        return
    vt = 4  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    changed = not (mode.value & vt) and kernel.SetConsoleMode(handle, mode.value | vt)
    try:
        yield bool(changed or mode.value & vt)
    finally:
        if changed:
            kernel.SetConsoleMode(handle, mode.value)


class Trail:
    def __init__(self, color=False):
        self.color = color
        plain = os.getenv("TERM") == "dumb" or not sys.stdout.isatty()
        try:
            "✓│›".encode(sys.stdout.encoding or "ascii")
        except UnicodeError:
            plain = True
        self.rule, self.check, self.arrow = ("|", "+", ">") if plain else ("│", "✓", "›")

    def paint(self, text, style):
        return f"\033[{style}m{text}\033[0m" if self.color else text

    def line(self, text="", *, mark=None, style=None, literal=False):
        # Never split a code, a command to copy or a Telegram URL.
        width = max(16, min(70, shutil.get_terminal_size().columns - 6))
        lines = [text] if literal else textwrap.wrap(text, width, break_on_hyphens=False)
        for i, part in enumerate(lines or [""]):
            marker = self.paint(mark, style) if mark and i == 0 else self.paint(self.rule, "90")
            value = self.paint(part, style) if style else part
            print(f"  {marker}  {value}" if value else f"  {marker}", flush=True)

    def begin(self, version):
        print(f"\n  {self.paint('Harness Bridge', '1;35')}  {version}", flush=True)
        self.line()

    def done(self, text):
        self.line(text, mark=self.check, style="1;32")

    def step(self, text):
        self.line()
        self.line(text, mark=self.arrow, style="1;35")

    def problem(self, text):
        self.line(text, mark="!", style="1;33")

    def prompt(self, text):
        return f"  {self.paint(self.rule, '90')}  {text} {self.paint(self.arrow, '1;35')} "

    def detected(self, paths, folder):
        from harness_bridge.drivers import title

        for name, path in paths.items():
            if path:
                self.done(title(name))
                self.line(str(path), literal=True)
            else:
                self.line(local(f"{title(name)} не найден", f"{title(name)} not found"))
        self.line(local("Данные", "Data") + "  " + str(folder), literal=True)

    def challenge(self, username, code, minutes):
        self.done(local("Бот найден", "Bot found") + "  @" + username)
        self.step(local("Открой личный чат в Telegram", "Open this private chat in Telegram"))
        self.line(f"https://t.me/{username}", style="1;36", literal=True)
        self.line()
        self.line(
            local(
                "Нажми «Начать» и отправь боту эти 8 цифр одним сообщением.",
                "Press Start and send the bot these 8 digits in one message.",
            )
        )
        self.line()
        self.line(local("Код  ", "Code  ") + code, style="1;32", literal=True)
        self.line(local(f"Действует {minutes} минут.", f"Valid for {minutes} minutes."))
        self.line()
        self.line(
            local(
                "Жду код в Telegram. Оставь это окно открытым.",
                "Waiting for the code in Telegram. Keep this window open.",
            )
        )

    def accepted(self):
        self.done(local("Код принят", "Code accepted"))
        self.step(local("Нажми «Подтвердить» в этом же чате", "Press Confirm in that same chat"))
        self.line(local("Жду подтверждения в Telegram.", "Waiting for confirmation in Telegram."))

    def result(self, connection, menu):
        if connection == "online":
            self.done(local("Telegram подключён", "Telegram connected"))
            if menu == "ok":
                self.line(
                    local(
                        "В чате бота открой меню и выбери «Новый диалог».",
                        "Open the bot menu and choose New conversation.",
                    )
                )
            else:
                if menu == "conflict":
                    self.problem(
                        local(
                            "У бота другое меню. Оставил его без изменений.",
                            "The bot has a different menu. It was kept unchanged.",
                        )
                    )
                self.line(
                    local(
                        "Отправь боту /new для первого диалога.",
                        "Send /new to the bot to start a conversation.",
                    )
                )
        elif connection == "paused":
            self.problem(local("Мост на паузе.", "The bridge is paused."))
        else:
            self.line(
                local(
                    "Привязка сохранена. Жду соединения с Telegram в фоне.",
                    "Account linked. Connecting to Telegram in the background.",
                )
            )
        self.line()
        self.line(
            local(
                "Окно можно закрыть. Мост продолжит работу в фоне.",
                "You can close this window. The bridge will keep running.",
            )
        )
        if os.getenv("HARNESS_BRIDGE_HOME"):
            self.line(
                local(
                    "Для остановки выполни stop в том же профиле.",
                    "Run stop with the same profile to stop the bridge.",
                )
            )
        else:
            self.line(local("Для остановки из папки моста", "To stop from the bridge directory"))
            self.line(
                r".\harness-bridge.cmd stop" if WINDOWS else "./harness-bridge stop", literal=True
            )
        print(flush=True)
