"""Pair a private Telegram chat before enabling any inbox or history writes."""

import getpass
import hmac
import os
import re
import secrets
import sys
import tempfile
import time
import warnings
from pathlib import Path

from harness_bridge.clients import Bot, DATA
from harness_bridge.system_paths import WINDOWS, PairingError, private_directory

CODE_MINUTES = 5


def write_private(path, data):
    private_directory(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def save_secret(token, folder=DATA):
    raw = token.encode("utf8")
    if WINDOWS:
        import win32crypt

        try:
            protected = win32crypt.CryptProtectData(raw, "Harness Bridge", None, None, None, 1)
            if win32crypt.CryptUnprotectData(protected, None, None, None, 1)[1] != raw:
                raise ValueError()
            raw = protected
        except Exception:
            raise PairingError("windows_user_key_unavailable") from None
    write_private(folder / "bot.key", raw)


def load_secret(folder=DATA):
    private_directory(folder)
    try:
        path = folder / "bot.key"
        if path.is_symlink() or (not WINDOWS and path.stat().st_mode & 0o077):
            raise ValueError()
        raw = path.read_bytes()
        if WINDOWS:
            import win32crypt

            raw = win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
        return raw.decode("utf8")
    except Exception:
        raise PairingError("token_unavailable") from None


def interactive_terminal():
    return all(
        stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr)
    )


def read_token(prompt="BotFather token: "):
    if not interactive_terminal():
        raise PairingError("interactive_token_required")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            token = getpass.getpass(prompt).strip()
        except getpass.GetPassWarning:
            raise PairingError("interactive_token_required") from None
    if not re.fullmatch(r"[1-9]\d{3,19}:[A-Za-z0-9_-]{20,128}", token):
        raise PairingError("invalid_token")
    return token


def identify(bot, expected=None):
    me = bot.verify()
    if expected and expected != me["id"]:
        raise PairingError("different_bot")
    if bot.call("getWebhookInfo").get("url"):
        raise PairingError("webhook_in_use")
    return me


def private_user(message, user):
    chat = message.get("chat") or {}
    ident = user.get("id")
    if (
        type(ident) is int
        and ident > 0
        and not user.get("is_bot")
        and (chat.get("type") == "private" and chat.get("id") == ident)
    ):
        return ident


class Challenge:
    """One local challenge, one candidate, one bound confirmation."""

    def __init__(self, bot, clock=time.monotonic):
        self.bot = bot
        self.clock = clock
        self.expires = clock() + CODE_MINUTES * 60
        self.remaining = 5
        self.code = f"{secrets.randbelow(100_000_000):08}"
        self.confirm = "pair:" + secrets.token_hex(16)
        self.user = self.card = None
        self.used = False

    def check(self):
        if self.used or self.remaining < 1 or self.clock() >= self.expires:
            raise PairingError("challenge_expired")

    def accept(self, update):
        self.check()
        cb = update.get("callback_query")
        message = (cb or update).get("message") or {}
        sender = (cb or message).get("from") or {}
        ident = private_user(message, sender)
        if not ident or message.get("forward_origin") or message.get("via_bot"):
            return None
        ru = str(sender.get("language_code") or "").lower().split("-")[0] == "ru"
        if cb:
            if not self.user or ident != self.user or message.get("message_id") != self.card:
                return None
            if not hmac.compare_digest(str(cb.get("data", "")).encode(), self.confirm.encode()):
                return None
            self.used = True
            return ident, "ru" if ru else "en"
        text = message.get("text", "").strip()
        if self.user:
            return None
        if text == "/start":
            self.bot.call(
                "sendMessage",
                chat_id=ident,
                text=(
                    "Отправь сюда 8 цифр с экрана компьютера одним сообщением. Токен от @BotFather оставь на ПК."
                    if ru
                    else "Send the 8 digits on your computer screen here in one message. Keep the @BotFather token on your computer."
                ),
            )
        elif re.fullmatch(r"[0-9]{8}", text):
            if not hmac.compare_digest(self.code, text):
                self.remaining -= 1
                self.check()
                return None
            self.user = ident
            self.card = self.bot.call(
                "sendMessage",
                chat_id=ident,
                text=(
                    "Привязать этот аккаунт к Harness Bridge? У него будет доступ к агентам на компьютере."
                    if ru
                    else "Link this account to Harness Bridge? It will have access to agents on your computer."
                ),
                reply_markup={
                    "inline_keyboard": [
                        [
                            {
                                "text": "Подтвердить" if ru else "Confirm",
                                "callback_data": self.confirm,
                            }
                        ]
                    ]
                },
            )["message_id"]
        return None


def pair(s, token, display=print, factory=Bot, *, trail=None):
    """Called under the receiver lock. No pairing input enters the bridge inbox."""
    bot = factory(token)
    me = identify(bot, s.get("bot_id"))
    if s.get("owner"):
        if s.get("bot_id") != me["id"]:
            raise PairingError("different_bot")
        save_secret(token, s.folder)
        s.put("bot_username", me["username"])
        return s.get("owner")
    # Probe the receiver before showing a fresh code. Ignore old updates.
    save_secret(token, s.folder)
    backlog = bot.call("getUpdates", timeout=1)
    offset = max((u["update_id"] + 1 for u in backlog), default=0)
    while len(backlog) == 100:
        backlog = bot.call("getUpdates", offset=offset, timeout=0)
        offset = max((u["update_id"] + 1 for u in backlog), default=offset)
    challenge = Challenge(bot)
    if trail is None:
        display(f"https://t.me/{me['username']}\n{challenge.code}")
    else:
        trail.challenge(me["username"], challenge.code, CODE_MINUTES)
    while True:
        challenge.check()
        updates = bot.call(
            "getUpdates", offset=offset, timeout=5, allowed_updates=["message", "callback_query"]
        )
        for update in updates:
            offset = update["update_id"] + 1
            waiting = challenge.card is None
            confirmed = challenge.accept(update)
            if trail is not None and waiting and challenge.card is not None:
                trail.accepted()
            if not confirmed:
                continue
            owner, lang = confirmed

            def commit():
                if s.get("owner"):
                    raise PairingError("already_paired")
                for k, v in dict(
                    owner=owner,
                    bot_id=me["id"],
                    bot_username=me["username"],
                    telegram_language=lang,
                    offset=offset,
                    initialized=True,
                ).items():
                    s.put(k, v)
                s.send(
                    "editMessageText",
                    {"owner": owner},
                    message_id=challenge.card,
                    text=(
                        "Аккаунт привязан. Отправь /new, чтобы начать диалог, или /menu для всех действий."
                        if lang == "ru"
                        else "Account linked. Send /new to start a conversation or /menu for all actions."
                    ),
                )

            s.atomic(commit)
            return owner
