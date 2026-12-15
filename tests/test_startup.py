"""First-run transcript and pairing with an in-memory Telegram substitute."""

import io
import os
import re
import sys
import warnings
from contextlib import ExitStack, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from harness_bridge import cli
from harness_bridge import pairing
from harness_bridge.startup import Trail, terminal_color
from tests.test_pairing import FixtureBot, click
from tests.test_store import Case, message


class Screen(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


class Startup(Case):
    def setUp(self):
        super().setUp()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.use = self.stack.enter_context
        self.use(
            patch.dict(
                os.environ, HARNESS_BRIDGE_LANG="ru", NO_COLOR="1", TERM="xterm", COLUMNS="69"
            )
        )
        self.terminal = Screen()
        self.use(redirect_stdout(self.terminal))
        self.use(patch("sys.stderr", Screen()))
        self.use(patch("sys.stdin", Screen()))
        self.use(
            patch(
                "harness_bridge.cli.clients",
                return_value={"codex": "C:/qa/codex.exe", "opencode": "D:/qa/opencode.exe"},
            )
        )
        self.use(patch("harness_bridge.cli.voice_install.find", return_value=None))
        self.secret = "123456:" + "a" * 34
        self.token = self.use(patch("harness_bridge.pairing.getpass.getpass", return_value=self.secret))
        self.save = self.use(patch("harness_bridge.pairing.save_secret"))
        self.bot = FixtureBot()
        self.use(
            patch(
                "harness_bridge.cli.pair",
                side_effect=lambda s, t, trail: pairing.pair(
                    s, t, factory=lambda _: self.bot, trail=trail
                ),
            )
        )
        self.spawn = self.use(patch("harness_bridge.cli.spawn"))
        self.spawn.return_value.poll.return_value = None
        self.use(patch("harness_bridge.cli.alive", side_effect=bool))
        self.mock_input = self.use(
            patch("builtins.input", side_effect=AssertionError("unexpected question"))
        )

    def transcript(self):
        return self.terminal.getvalue()

    def prepare(self):
        challenge = pairing.Challenge(self.bot)
        challenge.code = "01234567"
        self.use(patch("harness_bridge.pairing.Challenge", return_value=challenge))
        self.bot.events = [
            [],
            [message(1, "/start", 77), message(2, challenge.code, 77)],
            [click(challenge.confirm)],
        ]

        def launch(script):
            self.s.put("runtime", {"pid": 712, "connection": "online"})
            self.s.put("menu", "ok")
            return SimpleNamespace(poll=lambda: None)

        self.spawn.side_effect = launch
        return challenge

    def test_linear_history_and_short_relaunch(self):
        self.prepare()
        self.assertEqual(cli.start(self.s), 0)
        out = self.transcript()
        self.assertNotIn(self.secret, out)
        self.assertNotIn("\033", out)
        self.assertEqual(out.count("01234567"), 1)
        self.assertEqual(out.count("https://t.me/example_bot"), 1)
        self.assertNotIn("остановлен", out)
        self.assertIn("✓", out)
        self.assertIn("│", out)
        self.assertIn("›", out)
        self.assertIn("Токен бота", self.token.call_args.args[0])
        last = -1
        for word in (
            "codex.exe",
            "opencode.exe",
            "Пока Harness",
            "@BotFather",
            "Проверяю",
            "Бот найден",
            "https://t.me/example_bot",
            "Начать",
            "01234567",
            "5 минут",
            "Жду код",
            "Код принят",
            "Подтвердить",
            "Аккаунт привязан",
            "Telegram подключён",
            "Новый диалог",
            "Окно можно закрыть",
        ):
            idx = out.index(word)
            self.assertGreater(idx, last, word)
            last = idx
        self.assertTrue(all(len(line) < 69 for line in out.splitlines()))
        self.assertNotIn("01234567", " ".join(self.s.db.iterdump()))
        self.assertEqual(cli.start(self.s), 0)
        repeat = self.transcript()[len(out) :]
        self.assertEqual(len(repeat.splitlines()), 1)
        self.assertIn("712", repeat)
        self.assertIn("на связи", repeat)
        self.spawn.assert_called_once()
        self.token.assert_called_once()

    def test_english_dumb_terminal_and_pair_only(self):
        self.prepare()
        os.environ.update(HARNESS_BRIDGE_LANG="en", TERM="dumb", COLUMNS="36")
        self.assertEqual(cli.start(self.s, pair_only=True), 0)
        out = self.transcript()
        self.assertRegex(out, r"\+ +Code accepted")
        self.assertNotRegex(out, r"[│✓›]")
        self.assertIn("01234567", out)
        self.assertIn("https://t.me/example_bot", out)
        self.assertNotIn("Telegram connected", out)
        self.spawn.assert_not_called()

    def test_code_accepted_only_after_confirm_card(self):
        c = self.prepare()
        self.bot.events = [[], [message(1, "/start", 77), message(2, "01234568", 77)]]
        self.bot.events.append([message(3, c.code, 77), click("wrong"), click(c.confirm)])
        original = self.bot.call

        def at_send(op, **kw):
            if op == "sendMessage":
                self.assertNotIn("Код принят", self.transcript())
            return original(op, **kw)

        self.bot.call = at_send
        self.assertEqual(cli.start(self.s), 0)
        self.assertEqual(self.transcript().count("Код принят"), 1)

    def test_expired_code_retries_without_second_token(self):
        expired = pairing.Challenge(self.bot)
        expired.expires = 0
        fresh = pairing.Challenge(self.bot)
        expired.code = "11111112"
        fresh.code = "00000013"
        self.use(patch("harness_bridge.pairing.Challenge", side_effect=[expired, fresh]))
        self.bot.events = [[], [], [message(1, fresh.code, 77), click(fresh.confirm)]]
        self.mock_input.side_effect = None
        self.mock_input.return_value = "д"
        self.assertEqual(cli.start(self.s, pair_only=True), 0)
        out = self.transcript()
        self.assertLess(out.index(expired.code), out.index("больше не действует"))
        self.assertLess(out.index("больше не действует"), out.index(fresh.code))
        self.token.assert_called_once()
        self.assertEqual(self.s.get("owner"), 77)

    def test_redirected_io_never_asks_for_secret(self):
        for stream in ("stdin", "stdout", "stderr"):
            with patch.object(sys, stream, io.StringIO()), self.assertRaises(pairing.PairingError):
                cli.start(self.s)
        self.token.assert_not_called()
        self.spawn.assert_not_called()
        self.save.assert_not_called()

    def test_echo_fallback_is_refused(self):
        def warn(prompt):
            warnings.warn("cannot hide", pairing.getpass.GetPassWarning)

        self.token.side_effect = warn
        with self.assertRaises(SystemExit):
            cli.start(self.s)
        self.save.assert_not_called()
        self.spawn.assert_not_called()

    def test_compatible_voice_is_optional(self):
        with (
            patch("harness_bridge.cli.voice_install.find", return_value="voice/python"),
            patch("harness_bridge.cli.voice_install.inspect", return_value=True),
        ):
            self.mock_input.side_effect = ["", "д"]
            cli.configure_voice(self.s, "auto", Trail())
            self.assertEqual(self.s.get("voice"), "text")
            cli.configure_voice(self.s, "auto", Trail())
            self.assertEqual(self.s.get("voice"), "both")
        self.assertIn("Только текст", self.transcript())
        self.assertIn("Текст и голос", self.transcript())

    def test_no_clients_and_storage_refusal(self):
        with patch("harness_bridge.cli.clients", return_value={"codex": None}):
            self.assertEqual(cli.start(self.s), 2)
        self.assertIn("Agent Voice", self.transcript())
        self.token.assert_not_called()
        self.save.side_effect = pairing.PairingError("windows_user_key_unavailable")
        with self.assertRaises(SystemExit):
            cli.start(self.s)
        self.assertNotIn("t.me/", self.transcript())
        self.assertNotIn(self.secret, self.transcript())
        self.assertNotIn("Telegram подключён", self.transcript())
        self.spawn.assert_not_called()

    def test_saved_account_offline_and_conflict(self):
        self.s.put("owner", 77)
        self.s.put("voice_python", "off")

        def connecting(ready, seconds):
            self.s.put("runtime", {"pid": 234, "connection": "connecting"})
            self.assertFalse(ready())
            return False

        with (
            patch("harness_bridge.cli.load_secret", return_value=self.secret),
            patch("harness_bridge.cli.wait_for", side_effect=connecting),
        ):
            self.assertEqual(cli.start(self.s), 0)
        self.token.assert_not_called()
        self.assertNotIn("Telegram подключён", self.transcript())
        self.assertIn("Жду соединения", self.transcript())
        Trail().result("online", "conflict")
        self.assertIn("другое меню", self.transcript())
        self.assertIn("/new", self.transcript())
        self.assertNotIn("выбери «Новый диалог»", self.transcript())

    def test_narrow_paths_and_cancellation(self):
        os.environ["COLUMNS"] = "27"
        path = "D:/sample/long path with  two spaces/another project/codex.exe "
        with patch("harness_bridge.cli.clients", return_value={"codex": path}):
            self.token.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                cli.start(self.s)
        self.assertIn(path, self.transcript())
        self.spawn.assert_not_called()
        self.save.assert_not_called()
        self.assertIsNone(self.s.get("owner"))

    def test_color_does_not_move_cursor(self):
        with terminal_color() as color:
            self.assertFalse(color)
        trail = Trail(True)
        trail.challenge("fixture_bot", "00001111", 5)
        plain = re.sub(r"\033\[[;0-9]+m", "", self.transcript())
        self.assertIn("00001111", plain)
        self.assertNotIn("\033", plain)
        self.assertNotIn("\r", plain)

    def test_existing_owner_and_paused_receiver(self):
        self.s.put("owner", 77)
        self.s.put("voice_python", "off")
        self.s.put("bot_id", 555)
        with patch("harness_bridge.cli.load_secret", side_effect=pairing.PairingError("token_unavailable")):
            self.assertEqual(cli.start(self.s, pair_only=True), 0)
        self.assertIn("Токен обновлён", self.transcript())
        self.assertNotIn("Жду код", self.transcript())
        self.assertEqual(self.s.get("owner"), 77)
        self.assertEqual(self.bot.sent, [])
        self.save.assert_called_once()
        self.spawn.assert_not_called()
        Trail().result("paused", "ok")
        self.assertIn("на паузе", self.transcript())
        self.assertNotIn("Telegram подключён", self.transcript())

    def test_launch_failure_and_interrupted_wait_are_not_success(self):
        self.s.put("last_fault", "poller")
        self.spawn.return_value.poll.return_value = 2
        self.assertEqual(cli.launch(self.s, False, Trail()), 2)
        self.assertIn("другим получателем", self.transcript())
        with patch("harness_bridge.cli.wait_for", side_effect=KeyboardInterrupt):
            self.assertEqual(cli.launch(self.s, False, Trail()), 2)
        self.assertIn("Проверь status", self.transcript())
        self.assertNotIn("Telegram подключён", self.transcript())
