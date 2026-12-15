import os
from unittest.mock import patch
from harness_bridge.pairing import Challenge, PairingError, pair, identify, load_secret, save_secret
from harness_bridge.register import extend_menu
from tests.test_store import Case, message


class FixtureBot:
    owner = 77

    def __init__(self):
        self.sent = []
        self.commands = []
        self.webhook = ""
        self.events = []

    def verify(self):
        return {"id": 555, "username": "example_bot", "is_bot": True}

    def call(self, op, **kw):
        if op == "sendMessage":
            self.sent.append(kw)
            return {"message_id": 51}
        if op == "getWebhookInfo":
            return {"url": self.webhook}
        if op == "getChatMenuButton":
            return {"type": "default"}
        if op == "getMyCommands":
            return self.commands.copy()
        if op == "setMyCommands":
            self.commands = kw["commands"]
            return True
        if op == "getUpdates":
            return self.events.pop(0)
        raise AssertionError(op)


def click(value, uid=77, mid=51):
    return {
        "update_id": 4,
        "callback_query": {
            "data": value,
            "from": {"id": uid},
            "message": {"message_id": mid, "chat": {"type": "private", "id": uid}},
        },
    }


class Link(Case):
    def setUp(self):
        super().setUp()
        self.b = FixtureBot()
        self.c = Challenge(self.b, lambda: self.t)

    def test_owner_only_once(self):
        self.c.accept(message(1, "/start", 88))
        group = message(2, self.c.code, 99)
        group["message"]["chat"]["type"] = "group"
        self.c.accept(group)
        self.c.accept(message(2, self.c.code, 88, forward_origin={"type": "user"}))
        self.assertIsNone(self.c.user)
        self.c.accept(message(3, self.c.code, 77))
        self.assertIsNone(self.c.accept(click(self.c.confirm, 88)))
        self.assertIsNone(self.c.accept(click(self.c.confirm, mid=52)))
        self.assertIsNone(self.c.accept(click("expired")))
        self.assertEqual(self.c.accept(click(self.c.confirm)), (77, "en"))
        with self.assertRaises(PairingError):
            self.c.accept(click(self.c.confirm))

    def test_expiry_and_limit(self):
        for i in range(4):
            self.c.accept(message(i, str((int(self.c.code) + 1) % 100000000).zfill(8)))
        with self.assertRaises(PairingError):
            self.c.accept(message(5, str((int(self.c.code) + 1) % 100000000).zfill(8)))
        c = Challenge(self.b, lambda: self.t)
        self.t += 301
        with self.assertRaises(PairingError):
            c.accept(message(8, c.code))

    def test_no_inbox_or_secrets(self):
        self.b.events = [
            [message(1, "old")],
            [message(2, "/start", 88), message(3, self.c.code, 77)],
            [click(self.c.confirm)],
        ]
        with patch("harness_bridge.pairing.Challenge", return_value=self.c), patch("harness_bridge.pairing.save_secret") as save:
            owner = pair(self.s, "fixture-token", lambda msg: None, lambda token: self.b)
            save.assert_called_once()
        self.assertEqual(owner, 77)
        self.assertEqual(self.s.get("offset"), 5)
        self.assertEqual(self.s.get("bot_username"), "example_bot")
        self.assertFalse(self.s.one("select 1 from inbox"))
        data = " ".join(self.s.db.iterdump())
        self.assertNotIn(self.c.code, data)
        self.assertNotIn("fixture-token", data)
        self.assertNotIn(self.c.confirm, data)
        with self.assertRaises(PairingError):
            identify(self.b, 123)

    def test_conflict(self):
        self.b.webhook = "https://example.invalid"
        with self.assertRaises(PairingError):
            identify(self.b)
        self.b.commands = [{"command": "help"}]
        with self.assertRaises(RuntimeError):
            extend_menu(self.b)
        self.assertEqual(self.b.commands, [{"command": "help"}])
        self.b.commands = []
        self.assertEqual(len(extend_menu(self.b)), 13)
        self.assertEqual(len(extend_menu(self.b)), 13)

    def test_changed_descriptions_preserved(self):
        from harness_bridge.register import shortcuts

        self.b.commands = shortcuts()
        self.b.commands[0]["description"] = "custom"
        with self.assertRaises(RuntimeError):
            extend_menu(self.b)
        self.assertEqual(self.b.commands[0]["description"], "custom")
        with patch("harness_bridge.register.check_menu", return_value=True):
            with self.assertRaises(RuntimeError):
                extend_menu(self.b)
        self.assertEqual(self.b.commands[0]["description"], "custom")

    def test_clean_profile(self):
        from harness_bridge.store import Store, singleton

        path = self.folder / "Профиль 1"
        with singleton(path):
            profile = Store(path)
            profile.db.close()
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
                save_secret("synthetic-value", path)
                self.assertEqual(load_secret(path), "synthetic-value")

    def test_secret_store(self):
        try:
            save_secret("synthetic-value", self.folder)
        except PairingError as exc:
            self.assertEqual(os.name, "nt")
            self.assertEqual(str(exc), "windows_user_key_unavailable")
            self.assertFalse((self.folder / "bot.key").exists())
            self.skipTest("DPAPI is unavailable in this logon session; fail-closed verified")
        self.assertEqual(load_secret(self.folder), "synthetic-value")
        path = self.folder / "bot.key"
        if os.name == "nt":
            self.assertNotIn(b"synthetic-value", path.read_bytes())
        else:
            path.chmod(0o644)
            with self.assertRaises(PairingError):
                load_secret(self.folder)

    def test_locked_storage_stops_before_challenge(self):
        self.b.events = [[]]
        with patch("harness_bridge.pairing.save_secret", side_effect=PairingError("locked")):
            with self.assertRaises(PairingError):
                pair(self.s, "synthetic", lambda msg: self.fail("Code shown"), lambda token: self.b)
        self.assertFalse(self.s.get("owner"))
        self.assertEqual(self.b.sent, [])
