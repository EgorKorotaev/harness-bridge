import json
from unittest.mock import patch
from harness_bridge.stats import App
from tests.test_store import Case, message
from harness_bridge.catalog import ROOT, register


class Chat(Case):
    def setUp(self):
        super().setUp()
        self.app = App(self.s, 1)
        self.app.receive([])
        self.seq = 0

    def send(self, text, **opts):
        self.seq += 1
        self.app.receive([message(self.seq, text, **opts)])
        self.app.pump()

    def receive(self, method, mid):
        row = self.s.claim()
        self.assertEqual(row["method"], method)
        self.s.atomic(self.s.receipt, row, dict(message_id=mid) if mid else True)
        return json.loads(row["body"])

    def tap(self, body, mid, index=0, column=0):
        self.seq += 1
        key = body["reply_markup"]["inline_keyboard"][index][column]["callback_data"]
        cb = {"id": "fake", "data": key, "message": message(mid)["message"], "from": {"id": 1}}
        self.app.receive([dict(update_id=self.seq, callback_query=cb)])
        self.app.pump()
        return self.receive("answerCallbackQuery", None)

    def test_home_access_done(self):
        register(self.s, ("sid", "codex", str(ROOT), "model", "Ветка", 1))
        self.s.put("current_session", "sid")
        self.send("/menu")
        home = self.receive("sendMessage", 101)
        self.receive("deleteMessage", None)
        self.s.put("touch:sid", self.t)
        self.tap(home, 101, 1, 1)
        picker = self.receive("editMessageText", 101)
        self.tap(picker, 101)
        rights = self.receive("editMessageText", 101)
        self.tap(rights, 101, 2)
        warning = self.receive("editMessageText", 101)
        self.assertIn("ответственность", warning["text"])
        self.assertEqual(self.app.session("sid")["mode"], "base")
        self.tap(warning, 101)
        self.receive("editMessageText", 101)
        self.assertEqual(self.app.session("sid")["mode"], "full")
        self.assertEqual(self.tap(warning, 101)["text"], "Устарело")

    def test_numbered_dialogs_and_close(self):
        for i in range(7):
            register(
                self.s,
                (f"ses_longidentifier{i}", "codex", str(ROOT), "model", f"Диалог {i}", self.t + i),
            )
        self.send("/find Диалог")
        page = self.receive("sendMessage", 101)
        self.assertNotIn("identifier", page["text"])
        self.assertEqual(len(page["reply_markup"]["inline_keyboard"][0]), 6)
        self.tap(page, 101, 1)
        second = self.receive("editMessageText", 101)
        with patch("harness_bridge.catalog.latest_message", return_value=("assistant", "Ответ")):
            self.tap(second, 101)
        preview = self.receive("editMessageText", 101)
        self.assertIn("Ответ", preview["text"])
        self.assertIsNone(self.s.get("next"))
        self.tap(preview, 101, -1)
        self.receive("deleteMessage", None)
        self.assertIsNone(self.s.claim())

    def test_project_and_model(self):
        self.send("/new")
        menu = self.receive("sendMessage", 101)
        self.receive("deleteMessage", None)
        models = [("provider/long-model-name-" + str(i), ["low"]) for i in range(7)]
        with patch("harness_bridge.catalog.models", return_value=models):
            self.tap(menu, 101, 1)
            self.tap(self.receive("editMessageText", 101), 101, 1)
            self.tap(self.receive("editMessageText", 101), 101, 1)
            self.tap(self.receive("editMessageText", 101), 101)
            self.tap(self.receive("editMessageText", 101), 101, 2)
            self.tap(self.receive("editMessageText", 101), 101, 1)
        self.assertIn("long-model-name-6 · low", self.receive("editMessageText", 101)["text"])

    def test_help(self):
        self.send("/help")
        self.receive("sendMessage", 101)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 1)
        self.send("/stats", owner=2)
        self.assertIsNone(self.s.claim())
        self.s.atomic(self.s.recover)
        self.send("/status")
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 101)
        self.receive("sendMessage", 102)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 3)
        self.send("note")
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 102)
        self.receive("setMessageReaction", None)
        self.assertIsNone(self.s.claim())

    def test_late_receipt(self):
        self.send("/help")
        self.send("note")
        self.receive("sendMessage", 101)
        self.receive("setMessageReaction", None)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 1)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 101)

    def test_content_and_pending_choice_stay(self):
        self.app.say("question", route=dict(sid="a", job="j", question="q"))
        self.app.say("held", [("Continue", "select", "a", "j")])
        self.s.send("sendMessage", dict(sid="a", job="j"), text="result")
        for mid in (101, 102, 103):
            self.receive("sendMessage", mid)
        self.send("/help")
        self.receive("sendMessage", 104)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 1)
        self.assertIsNone(self.s.claim())
        self.assertTrue(self.s.one("select id from buttons where mid=102"))

    def test_menu(self):
        self.send("/voice")
        menu = self.receive("sendMessage", 101)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 1)
        self.tap(menu, 101)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 101)
        self.send("/help")
        self.receive("sendMessage", 102)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 3)
        self.assertIsNone(self.s.claim())

    def test_title_sources(self):
        from harness_bridge.catalog import describe

        r = dict(
            id="aaaaaaaa-123456789",
            cwd=str(ROOT),
            updatedAt=1700000000,
            preview="/goal Первая\nреплика",
        )
        self.assertEqual(describe("codex", r)[4], "Первая реплика")
        self.assertEqual(describe("codex", dict(r, name="Точное имя"))[4], "Точное имя")
        self.assertNotIn("123456789", describe("codex", dict(r, preview=""))[4])
        register(self.s, (r["id"], "codex", str(ROOT), "model", "123456789", 1))
        register(self.s, describe("codex", dict(r, name="Имя из клиента")))
        self.assertEqual(self.app.session(r["id"])["title"], "Имя из клиента")

    def test_provider_warmup(self):
        from harness_bridge.catalog import models

        ready = dict(data=[dict(providerID="local", id="sample", variants=[], enabled=True)])
        with patch("harness_bridge.catalog.time.sleep"), patch("harness_bridge.catalog.oc", side_effect=[dict(data=[]), ready]):
            self.assertEqual(models("opencode"), [("local/sample", [])])
        with patch("harness_bridge.catalog.models", return_value=[]):
            self.app.more("new", "opencode", str(ROOT), None)
            card = self.receive("sendMessage", 101)
            self.assertEqual(card["reply_markup"]["inline_keyboard"][0][0]["text"], "Обновить")

    def test_select_context_and_cleanup(self):
        register(self.s, ("test-id", "codex", str(ROOT), "model", "Нужная сессия", self.t))
        self.s.put("selected:codex", "test-id")
        self.s.put("touch:test-id", self.t)
        self.send("/chats")
        menu = self.receive("sendMessage", 101)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 1)
        with patch(
            "harness_bridge.catalog.latest_message", return_value=("assistant", "Готово<voice>Повтор</voice>")
        ):
            self.tap(menu, 101)
        shown = self.receive("editMessageText", 101)
        self.assertIn("Нужная сессия", shown["text"])
        self.assertIn("Codex", shown["text"])
        self.assertTrue(shown["text"].endswith("Готово"))
        self.assertIsNone(self.s.get("next"))
        self.send("/help")
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 101)
        self.receive("sendMessage", 102)
        self.assertEqual(self.receive("deleteMessage", None)["message_id"], 3)
        self.assertIsNone(self.s.get("next"))
        self.assertIsNone(self.s.one("select id from jobs"))

    def test_command_needs_delivery(self):
        self.s.put("bot_username", "example_bot")
        self.send("/opencode@Example_bot")
        row = self.s.claim()
        self.assertEqual(row["method"], "sendMessage")
        self.assertIsNone(self.s.claim())
        self.s.atomic(self.s.recover)
        self.assertIsNone(self.s.claim())

    def test_commands_with_content_stay(self):
        for text, extra in [
            ("/codex задание", {}),
            ("/voice codex", {}),
            ("/unknown", {}),
            ("/help", {"reply_to_message": {"message_id": 88}}),
            ("", {"caption": "/opencode", "document": {"file_id": "f"}}),
            ("/help", {"forward_origin": {"type": "user"}}),
        ]:
            self.send(text, **extra)
            while row := self.s.claim():
                if row["method"] == "deleteMessage":
                    self.assertGreater(json.loads(row["body"])["message_id"], 100)
                self.s.atomic(
                    self.s.receipt,
                    row,
                    dict(message_id=100 + row["id"]) if row["method"] == "sendMessage" else True,
                )

    def test_fallback_and_private(self):
        register(self.s, ("test-id", "opencode", str(ROOT), "model", "Имя", self.t))
        ses = self.app.session("test-id")
        self.s.sql("update sessions set preview='old' where sid='test-id'")
        with patch("harness_bridge.catalog.latest_message", side_effect=OSError) as read:
            preview = self.app.context(ses)
            self.assertIn("История недоступна", preview)
            self.assertNotIn("old", preview)
            self.s.put("private:test-id", True)
            self.assertFalse(self.app.context(ses))
            read.assert_called_once()
