import json
from unittest.mock import patch
from harness_bridge import i18n
from harness_bridge.stats import App
from tests.test_store import Case, message
from harness_bridge.register import shortcuts, change


class Languages(Case):
    def setUp(self):
        super().setUp()
        self.s.put("bot_id", 78123)
        self.s.put("owner", 1)
        self.app = App(self.s, 1)

    def draw(self, fn, *args):
        fn(*args)
        row = self.s.claim()
        body = json.loads(row["body"])
        self.s.atomic(self.s.receipt, row, {"message_id": 111})
        return body

    def test_ui_not_model_language(self):
        i18n.validate()
        self.assertEqual(i18n.current(self.s), "en")
        self.assertIn("Main menu", self.draw(self.app.home)["text"])
        self.assertIn("Open /new", self.draw(self.app.guide, 0)["text"])
        self.assertIn("Unknown command", self.draw(self.app.open_ui, "unknown")["text"])
        self.assertIn("General settings", self.draw(self.app.open_ui, "general")["text"])
        with patch("harness_bridge.drivers.CodexAdapter.installed", return_value="fixture"):
            self.assertIn("New conversation", self.draw(self.app.open_ui, "new")["text"])
        self.assertEqual(
            [x["command"] for x in shortcuts("ru")], [x["command"] for x in shortcuts("en")]
        )
        self.assertIn("Общие настройки", self.draw(self.app.action, "language", "ru")["text"])
        self.s.atomic(self.s.recover, 1)
        self.assertIn("главное меню", self.draw(self.app.home)["text"])
        m = message(32, "/new")
        m["message"]["from"]["language_code"] = "en"
        self.s.accept(1, [m])
        self.assertEqual(i18n.current(self.s), "ru")
        self.assertIn("General settings", self.draw(self.app.action, "language", "auto")["text"])
        m = message(33, "/new")
        m["message"]["from"]["language_code"] = "ru-RU"
        self.s.accept(1, [m])
        self.assertEqual(i18n.current(self.s), "ru")
        self.s.accept(1, [message(34, "text", owner=2)])
        self.assertEqual(i18n.current(self.s), "ru")
        self.s.accept(1, [message(35, "text")])
        self.assertEqual(i18n.current(self.s), "en")

    def test_agent_text_unchanged(self):
        from harness_bridge.catalog import register, ROOT

        register(self.s, ("sid", "codex", str(ROOT), "model", "Проект", 1000))
        self.s.put("voice", "text")
        self.s.sql(
            "insert into jobs values('j',10,1,'sid','codex','done',?,null,10,null)",
            json.dumps(dict(text="hello")),
        )
        body = self.draw(
            self.app.deliver, self.app.job("j"), "Общие настройки\nНовый диалог", {}, True
        )
        self.assertIn("Общие настройки", body["text"])

    def test_project_title_and_folder_unchanged(self):
        from harness_bridge.catalog import register, ROOT
        from harness_bridge import properties

        register(self.s, ("sid", "codex", str(ROOT), "model", "Общие настройки", 1000))
        body = self.draw(properties.sheet, self.app, "sid")
        self.assertIn("Общие настройки", body["text"])
        self.assertIn("Basic", str(body["reply_markup"]))

    def test_all_guide_and_primary_pages(self):
        from harness_bridge import menu_spec
        from harness_bridge import properties
        from harness_bridge import catalog

        for i in range(len(menu_spec.GUIDE)):
            body = self.draw(self.app.guide, i)
            self.assertNotRegex(str(body), "[А-Яа-я]")
        with (
            patch("harness_bridge.catalog.models", return_value=[("fixture", ["high"])]),
            patch("harness_bridge.properties.documents", return_value=catalog.ROOT),
        ):
            for name in (
                "menu",
                "general",
                "chats",
                "help",
                "voice",
                "new",
                "more",
                "status",
                "clear",
                "pc",
                "access",
                "stop",
                "find",
                "unknown",
            ):
                self.assertNotRegex(str(self.draw(self.app.open_ui, name)), "[А-Яа-я]")
            for key in ["", "voice", "model", "access", "clean"]:
                body = self.draw(properties.sheet, self.app, "codex", key)
                if key == "":
                    self.assertIn(str(catalog.ROOT), body["text"])
                body["text"] = body["text"].replace(str(catalog.ROOT), "")
                self.assertNotRegex(str(body), "[А-Яа-я]")

    def test_reversible_mcp(self):
        for name in ("config.toml", "opencode.json"):
            p = self.folder / name
            change(p, True)
            self.assertIn("harness-bridge", p.read_text())
            change(p, False)
            self.assertFalse(p.exists())
            p.write_text("{}" if name.endswith("json") else "# Custom file\n", encoding="utf-8")
            before = p.read_bytes()
            backup = change(p, True)
            self.assertEqual(backup.read_bytes(), before)
            change(p, False)
            self.assertEqual(p.read_bytes(), before)
        p = self.folder / "other.toml"
        p.write_text('[mcp_servers.harness-bridge]\ncommand="other"\n')
        before = p.read_bytes()
        with self.assertRaises(RuntimeError):
            change(p, True)
        self.assertEqual(before, p.read_bytes())
