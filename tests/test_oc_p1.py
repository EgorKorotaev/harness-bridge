from unittest.mock import Mock, patch
import json
from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline, RetryAfter
from harness_bridge.oc_history import Repetition
from harness_bridge.stats import App
from tests.test_store import Case
from harness_bridge.transport import drain


class Signals(Case):
    def event(self, i, offset=1, output="data", thought=""):
        return dict(
            id=str(i),
            time=dict(completed=i + 1),
            content=[
                dict(type="reasoning", text=thought),
                dict(
                    type="tool",
                    name="read",
                    state=dict(status="completed", input=dict(offset=offset), content=output),
                ),
            ],
        )

    def test_digest(self):
        for changed in ("offset", "output"):
            d = Repetition()
            for i in range(10):
                d.observe(self.event(i, **{changed: i}))
            self.assertFalse(d.reason)
        d = Repetition()
        for i in range(5):
            d.observe(self.event(i, i % 2))
        self.assertFalse(d.reason)
        d.observe(self.event(5, 1))
        self.assertIn("действий", d.reason)

    def test_long_blocks(self):
        d = Repetition()
        for i in range(3):
            for _ in range(4):
                d.observe(self.event(i, i, thought="a" * 3000))
            self.assertEqual(bool(d.reason), i == 2)
        self.assertNotIn("a" * 80, str(vars(d)))

    def test_incomplete(self):
        d = Repetition()
        for i in range(4):
            x = self.event(i)
            x["time"] = {}
            d.observe(x)
        self.assertFalse(d.reason)


class Delivery(Case):
    def setUp(self):
        super().setUp()
        self.a = App(self.s, 1)
        register(self.s, ("s", "opencode", str(ROOT), "model", "QA", self.t))
        self.s.sql(
            """insert into jobs values('j',?,19,'s','opencode','running','{"text":"x"}','turn',?,'start')""",
            self.t,
            self.t,
        )
        self.bot = Mock(owner=1)
        self.bot.call.return_value = True

    def test_callback_lane(self):
        self.s.send("sendChatAction", action="typing")
        self.s.send("answerCallbackQuery", callback_query_id="cb")
        self.assertTrue(drain(self.s, self.bot, True))
        self.bot.call.assert_called_once_with("answerCallbackQuery", callback_query_id="cb")
        self.t += 10
        drain(self.s, self.bot, False)
        self.assertEqual(self.bot.call.call_count, 1)

    def test_transient(self):
        self.s.send("setMessageReaction", message_id=1)
        self.bot.call.side_effect = RetryAfter(3)
        drain(self.s, self.bot)
        self.t += 4
        self.assertFalse(drain(self.s, self.bot))
        self.s.send("answerCallbackQuery", callback_query_id="test")
        self.bot.call.side_effect = Offline("answerCallbackQuery HTTP 400")
        drain(self.s, self.bot)
        self.assertFalse(self.s.one("select 1 from outbox where state='unknown'"))

    def test_ambiguous_result(self):
        self.s.put("voice", "text")
        self.a.deliver(self.a.job("j"), "Текст", {}, True)
        self.bot.call.side_effect = Offline("network")
        drain(self.s, self.bot)
        self.assertFalse(drain(self.s, self.bot))
        self.s.atomic(self.s.recover)
        self.assertFalse(list(App(self.s, 2).missed_results()))
        item = list(self.a.missed_results())[0]
        self.a.command("/status", "", 3)
        self.assertIn(
            "Повторить текст",
            json.loads(self.s.one("select body from outbox order by id desc")[0])["text"],
        )
        self.a.more("repeat_result", item["id"])
        self.a.more("repeat_result", item["id"])
        self.assertEqual(
            self.s.one(
                "select count(*) from outbox where state='ready' and json_extract(route,'$.result')=1"
            )[0],
            1,
        )
        self.assertEqual(self.s.one("select count(*) from jobs")[0], 1)

    def test_lost_voice(self):
        self.s.put("voice", "voice")
        self.a.deliver(self.a.job("j"), "Текст", {}, True)
        self.s.claim()
        self.s.atomic(self.s.recover)
        self.assertIsNone(self.s.claim())
        self.a.more("repeat_result", list(self.a.missed_results())[0]["id"])
        self.assertEqual(self.s.claim()["method"], "sendMessage")
        self.assertIsNone(self.s.claim())

    def test_warning(self):
        for _ in range(2):
            self.a.event("j", "repeat", dict(reason="повтор"))
        self.assertEqual(self.s.one("select count(*) from outbox")[0], 1)
        self.assertEqual(self.a.job("j")["state"], "running")
        self.a.event("j", "tool", dict(name="grep", failed=False))
        self.a.event(
            "j",
            "window",
            dict(window=dict(at=self.t, limit=4000, measured=3000, compactionTrigger=3300)),
        )
        self.t += 30
        self.a.event("j", "activity", dict(stage="running"))
        self.assertIn("grep · 30 с", self.a.status())
        self.assertIn("до сжатия 300", self.a.status())
        self.a.more("oc_continue", "j")
        self.assertEqual(self.a.job("j")["state"], "running")

    def test_window_failure(self):
        t = Turn(self.a.session("s"), self.a.events)
        with patch("harness_bridge.adapters.oc", side_effect=Offline("timeout")):
            t.sample_window("session/s/")
        self.assertEqual(t.metrics, {})

    def test_help_during_question(self):
        self.a.ask(
            "j", dict(id="r", method="permission", params=dict(action="read", resources=["x"]))
        )
        self.a.command("/help", "", 8)
        self.assertEqual(self.s.one("select count(*) from questions where state='waiting'")[0], 1)
        self.assertEqual(self.s.one("select count(*) from jobs")[0], 1)

    def test_menu_check_never_sets_commands(self):
        from harness_bridge.register import check_menu

        self.bot.call.side_effect = [
            {"type": "commands"},
            [{"command": "help"}],
            [{"command": "unknown"}],
        ]
        self.assertFalse(check_menu(self.bot))
        self.assertTrue(
            all(call.args[0].startswith("get") for call in self.bot.call.call_args_list)
        )

    def test_expired_button(self):
        self.a.say("old", [("click", "oc_continue", "j")], ttl=3)
        row = self.s.claim()
        self.s.receipt(row, dict(message_id=7))
        key = json.loads(row["body"])["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.t += 4
        self.a.callback(dict(id="callback", data=key, message=dict(message_id=7)))
        self.assertIn("/status", json.loads(self.s.claim()["body"])["text"])
