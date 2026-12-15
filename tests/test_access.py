from tests import test_engine
import json
from harness_bridge.catalog import ROOT, register
from tests.test_store import Case, message
from harness_bridge.access import Access


class CurrentAccess(Case):
    def setUp(self):
        super().setUp()
        self.r = Access(self.s, 1)
        register(self.s, ("a", "codex", str(ROOT), "model", "Основная", 100))
        register(self.s, ("b", "opencode", str(ROOT), "model", "Чужая", 999))

    def test_no_guess_from_index(self):
        self.r.command("/access", "", 1)
        self.assertFalse(self.s.one("select id from buttons"))
        self.assertIsNone(self.r.current_session())

    def test_migration_and_grant(self):
        self.s.sql("insert into jobs(id,mid,sid,state) values('j',10,'a','done')")
        self.r.receive([])
        self.r.receive([message(11, "/access")])
        self.r.pump()
        row = self.s.claim()
        body = json.loads(row["body"])
        self.assertIn("Основная", body["text"])
        self.assertNotIn("Чужая", body["text"])
        key = body["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(key["text"], "Полный · на сессию")
        self.s.atomic(self.s.receipt, row, dict(message_id=12))
        self.r.callback(
            {"id": "cb", "message": message(12)["message"], "data": key["callback_data"]}
        )
        self.assertEqual(self.r.session("a")["mode"], "full")
        self.assertEqual(self.r.session("b")["mode"], "base")
        self.assertEqual(self.r.session("a")["until"], 0)
        methods = [row["method"] for row in self.s.sql("select method from outbox order by id")]
        self.assertEqual(methods[-2:], ["answerCallbackQuery", "deleteMessage"])
        self.assertNotIn("editMessageText", methods)
        self.assertEqual(self.s.get("cards:1"), [])

    def test_switch_blocks_old_buttons(self):
        self.s.put("current_session", "a")
        self.r.command("/access", "", 1)
        action = json.loads(self.s.one("select action from buttons order by rowid")[0])
        self.r.action("select", "b", None)
        self.r.action(*action)
        self.assertEqual(self.r.session("a")["mode"], "base")
        self.assertEqual(self.r.session("b")["mode"], "base")
        self.assertEqual(self.r.current_session(), "b")

    def test_reply_selects_context_without_changing_default(self):
        self.s.put("selected:codex", "a")
        self.s.put("current_session", "a")
        self.s.sql("insert into routes(mid,sid) values(51,'b')")
        self.r.message(message(52, "go", reply_to_message=dict(message_id=51))["message"])
        self.assertEqual(self.r.current_session(), "b")
        self.assertEqual(self.s.get("selected:codex"), "a")
        self.r.bind("b", "actual", "model", "base")
        self.assertEqual(self.r.current_session(), "actual")


class Modes(test_engine.Events):
    def test_expire(self):
        r = Access(self.s, 1)
        r.live = self.r.live
        self.s.put("current_session", "a")
        self.s.sql("update jobs set state='done' where id='a'")
        r.setmode("a", "full", 900)
        self.assertEqual(r.session("b")["mode"], "base")
        r.more("extend", "a", "full", self.t + 900)
        self.t += 901
        r.tick()
        self.assertEqual(r.session("a")["mode"], "full")
        self.s.sql("update jobs set state='running' where id='a'")
        self.t += 900
        r.tick()
        self.assertEqual(r.live["a"].commands.get_nowait()[0], "stop")
        self.assertEqual(r.session("a")["mode"], "base")
        self.s.sql("update jobs set state='done'")
        r.setmode("a", "auto", 0)
        self.s.atomic(self.s.recover)
        self.assertEqual(r.session("a")["mode"], "base")
