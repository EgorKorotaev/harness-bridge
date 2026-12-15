import json
import queue
from unittest.mock import patch

from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.stats import App
from tests.test_store import Case, message


class PermissionCards(Case):
    def setUp(self):
        super().setUp()
        self.app = App(self.s, 1)
        register(self.s, ("sid", "codex", str(ROOT), "model", "A < B", self.t))
        self.s.sql(
            """insert into jobs values('j',?,12,'sid','codex','running','{}','turn',?,null)""",
            self.t,
            self.t,
        )
        self.turn = Turn(self.app.session("sid"), queue.Queue())
        self.app.live["j"] = self.turn

    def card(self, mid, request):
        while previous := self.s.claim():
            self.assertIn(
                previous["method"],
                ("answerCallbackQuery", "editMessageReplyMarkup", "setMessageReaction"),
            )
            self.s.atomic(self.s.receipt, previous, True)
        self.app.ask("j", request)
        row = self.s.claim()
        self.s.atomic(self.s.receipt, row, dict(message_id=mid))
        self.s.atomic(self.s.receipt, self.s.claim(), True)
        return json.loads(row["body"])

    def tap(self, body, mid, ordinal=0):
        key = body["reply_markup"]["inline_keyboard"][ordinal][0]["callback_data"]
        cb = {"id": "button", "data": key, "message": message(mid)["message"], "from": {"id": 1}}
        self.s.atomic(self.app.callback, cb)

    def deletions(self):
        return [
            json.loads(row[0])["message_id"]
            for row in self.s.sql("select body from outbox where method='deleteMessage'")
        ]

    def test_only_confirmed_permission(self):
        req = dict(
            id=14,
            method="item/commandExecution/requestApproval",
            params=dict(command='echo "A & B" > out', reason="A < B"),
        )
        self.card(80, dict(req, id=13))
        body = self.card(81, req)
        self.assertEqual(body["parse_mode"], "HTML")
        self.assertIn('<pre>echo "A &amp; B" &gt; out</pre>', body["text"])
        self.assertIn("A &lt; B", body["text"])
        self.tap(body, 81)
        op, (q, mid, result) = self.turn.commands.get_nowait()
        self.assertEqual(
            (op, result["id"], result["result"]["decision"]), ("approve", 14, "accept")
        )
        self.assertEqual(self.deletions(), [])
        self.app.event("j", "approval_sent", dict(q=q, mid=80))
        self.assertEqual(self.deletions(), [])
        for _ in range(2):
            self.app.event("j", "approval_sent", dict(q=q, mid=mid))
        self.tap(body, 81)
        self.assertEqual(self.deletions(), [81])
        self.assertTrue(self.turn.commands.empty())

    def test_once_does_not_repeat_policy_suggestions(self):
        command = "echo " + "x" * 2011
        params = dict(
            command=command,
            commandActions=[dict(command=command)],
            proposedExecpolicyAmendment=[command],
            availableDecisions=["accept", "decline", {"acceptWithExecpolicyAmendment": [command]}],
        )
        req = dict(id=14, method="item/commandExecution/requestApproval", params=params)
        body = self.card(80, req)
        self.assertEqual(body["text"].count(command), 1)
        self.assertEqual(len(body["reply_markup"]["inline_keyboard"]), 2)
        params["availableDecisions"] = ["decline"]
        self.assertEqual(len(self.card(81, req)["reply_markup"]["inline_keyboard"]), 1)

    def test_form_decline_and_old_button_stay(self):
        form = self.card(
            80,
            dict(
                id=10,
                method="form",
                params=dict(fields=[dict(type="boolean", key="choice", title="Да?")]),
            ),
        )
        self.assertNotIn("parse_mode", form)
        self.tap(form, 80)
        self.turn.commands.get_nowait()
        body = self.card(81, dict(id=11, method="permission", params=dict(action="shell")))
        self.tap(body, 81, 1)
        self.assertEqual(self.turn.commands.get_nowait()[1][2]["decision"], "reject")
        self.app.ask("j", dict(id=12, method="permission", params=dict(action="shell")))
        q = self.s.one("select id from questions where state='waiting'")[0]
        self.app.answer(q, True, True)
        self.assertEqual(self.turn.commands.get_nowait()[0], "answer")
        self.assertEqual(self.deletions(), [])

    def test_external(self):
        self.s.sql("update jobs set state='external'")
        self.s.put("notify:sid", True)
        req = dict(id="p", method="permission", params=dict(action="read", resources=["A&B"]))
        card = self.card(91, req)
        self.assertIn("A&amp;B", card["text"])
        with patch("harness_bridge.clients.oc", return_value={"data": [dict(id="p")]}) as api:
            self.tap(card, 91)
            self.assertEqual(api.call_count, 2)
        self.assertEqual(self.deletions(), [91])

    def test_truncation_or_sensitive(self):
        for raw in ("echo password=hidden", "😀" * 2200):
            body = self.card(
                90,
                dict(
                    id=1, method="item/commandExecution/requestApproval", params=dict(command=raw)
                ),
            )
            self.assertNotIn("hidden", body["text"])
            self.assertEqual(len(body["reply_markup"]["inline_keyboard"]), 1)
            self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["text"], "Отклонить")

    def test_retry_undelivered(self):
        from harness_bridge.clients import Offline
        from harness_bridge.transport import drain
        from unittest.mock import Mock

        bot = Mock(owner=1)
        bot.call.side_effect = Offline("sendMessage HTTP 400")
        self.app.ask("j", dict(id=4, method="permission", params=dict(action="read")))
        drain(self.s, bot)
        old = self.s.one("select id from questions where state='waiting'")[0]
        self.app.command("/status", "", 20)
        self.assertTrue(
            self.s.one("select id from buttons where json_extract(action,'$[0]')='retry_question'")
        )
        self.app.more("retry_question", old)
        self.assertEqual(self.s.one("select state from questions where id=?", old)[0], "expired")
        self.assertNotEqual(self.s.one("select id from questions where state='waiting'")[0], old)
        self.assertTrue(self.turn.commands.empty())
